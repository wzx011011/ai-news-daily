#!/usr/bin/env python3
"""
Step 3: Audio Mixing & Final MP4 Muxer (FFmpeg)

Combines:
  - build/video_only.mp4
  - build/narration.wav
  - optional BGM (--bgm assets/bgm.mp3) with automatic sidechain ducking + smooth outro fade
  - optional page-turn SFX (--sfx assets/page_turn.wav) triggered at every news boundary
Outputs broadcast-ready MP4 with strictly monotonic non-negative timestamps & +faststart.
"""

import argparse
from collections import Counter
import json
import struct
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from config_loader import load_config, pick_python, resolve_path

SELECTED_MUX_FLAGS = [
    "-use_editlist", "0",
    "-avoid_negative_ts", "make_non_negative",
    "-movflags", "+faststart",
]


def run_cmd(cmd: list[str]) -> None:
    res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    if res.returncode != 0:
        print(f"[错误] FFmpeg 混音失败:\n{res.stderr}", file=sys.stderr)
        sys.exit(res.returncode)


def has_audio_stream(media_path: Path) -> bool:
    res = subprocess.run(
        [
            "ffprobe", "-v", "error", "-select_streams", "a",
            "-show_entries", "stream=index", "-of", "csv=p=0", str(media_path),
        ],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    return bool(res.stdout.strip())


def supports_videotoolbox() -> bool:
    res = subprocess.run(["ffmpeg", "-hide_banner", "-encoders"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    return "h264_videotoolbox" in (res.stdout or "")


def build_video_encode_args() -> list[str]:
    vcodec = (
        ["-c:v", "h264_videotoolbox", "-b:v", "8M", "-bf", "0"]
        if supports_videotoolbox()
        else ["-c:v", "libx264", "-crf", "17", "-preset", "fast", "-bf", "0"]
    )
    return [
        *vcodec,
        "-pix_fmt", "yuv420p",
        "-color_range", "tv",
        "-colorspace", "bt709",
        "-color_primaries", "bt709",
        "-color_trc", "bt709",
        "-fps_mode", "cfr",
        "-r", "30",
        "-video_track_timescale", "15360",
    ]


def probe_dur(media_path: Path) -> float:
    res = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "default=nw=1:nk=1", str(media_path)],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, check=True,
    )
    return float(res.stdout.strip())


def probe_stream_dur(media_path: Path, stream_sel: str = "v:0") -> float:
    res = subprocess.run(
        [
            "ffprobe", "-v", "error", "-select_streams", stream_sel,
            "-show_entries", "stream=duration", "-of", "default=nw=1:nk=1", str(media_path),
        ],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    raw = (res.stdout or "").strip()
    if res.returncode == 0 and raw and raw != "N/A":
        try:
            val = float(raw.splitlines()[0].strip())
            if val > 0.0:
                return val
        except ValueError:
            pass
    return probe_dur(media_path)


def probe_mean_volume(media_path: Path) -> float:
    res = subprocess.run(
        ["ffmpeg", "-v", "info", "-i", str(media_path), "-af", "volumedetect", "-f", "null", "-"],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    for line in (res.stderr or "").splitlines():
        if "mean_volume:" in line:
            try:
                val = line.split("mean_volume:")[1].strip().split()[0]
                return -120.0 if val == "-inf" else float(val)
            except Exception:
                pass
    return -120.0


def _builtin_verify_timestamps(media_path: Path) -> list[str]:
    """Fallback self-check if externalRepo src/video_timestamp_check.py is unavailable."""
    errors: list[str] = []
    size = media_path.stat().st_size
    moov_off = mdat_off = None
    with media_path.open("rb") as fh:
        pos = 0
        while pos + 8 <= size:
            fh.seek(pos)
            hdr = fh.read(8)
            if len(hdr) < 8:
                break
            box_sz, box_type_b = struct.unpack(">I4s", hdr)
            box_type = box_type_b.decode("latin1", errors="replace")
            if box_sz == 1:
                box_sz = struct.unpack(">Q", fh.read(8))[0]
            elif box_sz == 0:
                box_sz = size - pos
            if box_type == "moov" and moov_off is None:
                moov_off = pos
            elif box_type == "mdat" and mdat_off is None:
                mdat_off = pos
            if box_sz < 8:
                break
            pos += box_sz
    if moov_off is None or mdat_off is None or moov_off >= mdat_off:
        errors.append(f"faststart 校验失败: moov={moov_off}, mdat={mdat_off}")

    meta_r = subprocess.run(
        ["ffprobe", "-v", "error", "-show_format", "-show_streams", "-of", "json", str(media_path)],
        capture_output=True, text=True, check=True,
    )
    meta = json.loads(meta_r.stdout or "{}")
    streams = meta.get("streams") or []
    vs = next((s for s in streams if s.get("codec_type") == "video"), None)
    aus = next((s for s in streams if s.get("codec_type") == "audio"), None)
    if not vs or not aus:
        errors.append("缺少视频流或音频流")
        return errors
    sr = int(aus.get("sample_rate") or 0)
    if sr not in (44100, 48000):
        errors.append(f"audio sample_rate={sr}Hz 非标准 (要求 44100/48000)")
    v_dur = float(vs.get("duration") or 0.0)
    a_dur = float(aus.get("duration") or 0.0)
    if abs(v_dur - a_dur) > 0.25:
        errors.append(f"音画时长不一致: video={v_dur:.3f}s vs audio={a_dur:.3f}s")

    pkt_r = subprocess.run(
        [
            "ffprobe", "-v", "error", "-show_packets",
            "-show_entries", "packet=stream_index,codec_type,pts,pts_time,dts,dts_time,duration",
            "-of", "compact=p=0", str(media_path),
        ],
        capture_output=True, text=True, check=True,
    )
    v_pkts: list[tuple[int, int, float, float]] = []
    a_pkts: list[tuple[int, int, float, int]] = []
    v_idx, a_idx = int(vs["index"]), int(aus["index"])
    for line in pkt_r.stdout.splitlines():
        if not line.strip():
            continue
        kv = dict(tok.split("=", 1) for tok in line.split("|") if "=" in tok)
        sidx = int(kv["stream_index"])
        pts, dts = int(kv["pts"]), int(kv["dts"])
        pts_t, dts_t = float(kv["pts_time"]), float(kv["dts_time"])
        dur = int(kv["duration"])
        if pts < 0 or dts < 0:
            errors.append(f"stream {sidx} 存在负时间戳: pts={pts}, dts={dts}")
            break
        if sidx == v_idx:
            v_pkts.append((pts, dts, pts_t, dts_t))
        elif sidx == a_idx:
            a_pkts.append((pts, dts, pts_t, dur))

    for i in range(1, len(v_pkts)):
        if v_pkts[i][1] <= v_pkts[i - 1][1] or abs((v_pkts[i][3] - v_pkts[i - 1][3]) - 1.0 / 30.0) > 0.017:
            errors.append(f"video pkt #{i} DTS 异常/跳变: {v_pkts[i-1][3]:.6f}s -> {v_pkts[i][3]:.6f}s")
            break
    if len(a_pkts) >= 2:
        nom = Counter(p[3] for p in a_pkts[:-1]).most_common(1)[0][0]
        tol = int(round(0.005 * sr))
        for i in range(1, len(a_pkts)):
            dd = a_pkts[i][1] - a_pkts[i - 1][1]
            dp = a_pkts[i][0] - a_pkts[i - 1][0]
            if dd <= 0 or dp <= 0 or abs(dd - nom) > tol or abs(dp - nom) > tol or abs(a_pkts[i - 1][3] - nom) > tol:
                errors.append(
                    f"audio pkt #{i-1}->#{i} 时间戳跳变 (t={a_pkts[i-1][2]:.6f}s): "
                    f"dd={dd}, dp={dp}, dur={a_pkts[i-1][3]}, nominal={nom}"
                )
                break
    return errors


def verify_output_timestamps(media_path: Path) -> None:
    """Verify output MP4 has no negative timestamps, jumps, or missing faststart."""
    cfg, repo_root = load_config()
    ext_raw = (cfg.get("paths") or {}).get("externalRepo", "")
    ext_repo = resolve_path(ext_raw, repo_root) if ext_raw else None
    checker_path = (ext_repo / "src" / "video_timestamp_check.py") if ext_repo else None

    if checker_path and checker_path.exists():
        src_dir = str(checker_path.parent)
        if src_dir not in sys.path:
            sys.path.insert(0, src_dir)
        from video_timestamp_check import check_video_timestamps

        rep = check_video_timestamps(media_path)
        if not rep["ok"]:
            for err in rep["errors"]:
                print(f"[时间戳自检 ERROR] {err}", file=sys.stderr)
            sys.exit(1)
        vs = rep["streams"].get("video") or {}
        aus = rep["streams"].get("audio") or {}
        print(
            f"[Step 3 时间戳自检 PASS] v={vs.get('duration', 0):.3f}s/{vs.get('packets', 0)}pkts "
            f"a={aus.get('duration', 0):.3f}s/{aus.get('packets', 0)}pkts({aus.get('sample_rate')}Hz) "
            f"faststart={rep['faststart']}",
            flush=True,
        )
        return

    errs = _builtin_verify_timestamps(media_path)
    if errs:
        for err in errs:
            print(f"[时间戳自检 ERROR] {err}", file=sys.stderr)
        sys.exit(1)
    print(f"[Step 3 时间戳自检 PASS] {media_path.name} 无负时间戳/无跳变/faststart=OK", flush=True)


def concat_intro_and_main(intro_path: Path, main_path: Path, out_path: Path, sfx_path: Path | None = None) -> None:
    """Normalize intro & prepend frame-accurately onto main video (zero duration drift).
    If dynamic TV-zoom assets (`intro_host_raw_plate.mp4` + `intro_zoom.py`) exist,
    renders this episode's own Frame 0 inside the host studio TV screen and zooms out smoothly."""
    tmp_dyn_dir: tempfile.TemporaryDirectory | None = None
    assets_dir = intro_path.parent
    raw_plate = assets_dir / "intro_host_raw_plate.mp4"
    clean_studio = assets_dir / "intro_clean_studio.jpg"
    wx_overlay = assets_dir / "intro_weather_board.png"
    zoom_script = Path(__file__).resolve().parent / "intro_zoom.py"

    active_intro = intro_path
    is_dynamic_pre_norm = False
    if raw_plate.exists() and clean_studio.exists() and wx_overlay.exists() and zoom_script.exists():
        cfg, repo_root = load_config()
        mac_py = pick_python(cfg, repo_root, "macPython")
        tmp_dyn_dir = tempfile.TemporaryDirectory()
        dyn_intro = Path(tmp_dyn_dir.name) / "dynamic_intro.mp4"
        zcmd = [
            mac_py, str(zoom_script),
            "--raw-plate", str(raw_plate),
            "--clean-studio", str(clean_studio),
            "--weather-overlay", str(wx_overlay),
            "--target-frame", str(main_path),
            "--output", str(dyn_intro),
        ]
        if sfx_path and sfx_path.exists():
            zcmd.extend(["--sfx", str(sfx_path)])
        print("[Step 3] 正在把本期正片首帧嵌入开场电视屏幕并生成平滑推近转场...", flush=True)
        run_cmd(zcmd)
        active_intro = dyn_intro
        is_dynamic_pre_norm = True

    try:
        has_a = has_audio_stream(active_intro)
        intro_v_dur = probe_stream_dur(active_intro, "v:0")
        main_v_dur = probe_stream_dur(main_path, "v:0")
        cmd = ["ffmpeg", "-y", "-i", str(active_intro), "-i", str(main_path)]
        if not has_a:
            cmd.extend(["-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo"])

        v_intro = (
            "[0:v]scale=1920:1080:force_original_aspect_ratio=decrease:"
            "in_range=auto:out_range=tv:out_color_matrix=bt709,"
            "pad=1920:1080:(ow-iw)/2:(oh-ih)/2:color=#F5F3EE,"
            "fps=30,format=yuv420p,setsar=1,settb=1/15360,setpts=PTS-STARTPTS[v0]"
        )
        v_main = (
            "[1:v]scale=1920:1080:in_range=auto:out_range=tv:out_color_matrix=bt709,"
            "fps=30,format=yuv420p,setsar=1,settb=1/15360,setpts=PTS-STARTPTS[v1]"
        )
        if has_a:
            mean_db = probe_mean_volume(active_intro)
            if is_dynamic_pre_norm or mean_db <= -65.0:
                a_intro = (
                    "[0:a]aresample=48000:async=1:first_pts=0,"
                    "aformat=sample_rates=48000:channel_layouts=stereo,"
                    f"apad=whole_dur={intro_v_dur:.6f},atrim=0:{intro_v_dur:.6f},asettb=1/48000,asetpts=N[a0]"
                )
            else:
                a_intro = (
                    "[0:a]loudnorm=I=-16:TP=-1.5:LRA=11,asetpts=N/SR/TB,"
                    "aresample=48000:async=1:first_pts=0,"
                    "aformat=sample_rates=48000:channel_layouts=stereo,"
                    f"apad=whole_dur={intro_v_dur:.6f},atrim=0:{intro_v_dur:.6f},asettb=1/48000,asetpts=N[a0]"
                )
        else:
            a_intro = (
                f"[2:a]atrim=0:{intro_v_dur:.6f},"
                "aresample=48000,aformat=sample_rates=48000:channel_layouts=stereo,"
                "asettb=1/48000,asetpts=N[a0]"
            )
        a_main = (
            "[1:a]aresample=48000:async=1:first_pts=0,"
            "aformat=sample_rates=48000:channel_layouts=stereo,"
            f"apad=whole_dur={main_v_dur:.6f},atrim=0:{main_v_dur:.6f},asettb=1/48000,asetpts=N[a1]"
        )

        fc = ";".join([
            v_intro, v_main, a_intro, a_main,
            "[v0][a0][v1][a1]concat=n=2:v=1:a=1[vcat_raw][acat_raw]",
            "[vcat_raw]fps=30,settb=1/15360,setpts=N/(30*TB)[vcat]",
            "[acat_raw]aresample=48000,aformat=sample_rates=48000:channel_layouts=stereo,asettb=1/48000,asetpts=N[acat]",
        ])
        cmd.extend([
            "-filter_complex", fc,
            "-map", "[vcat]", "-map", "[acat]",
            *build_video_encode_args(),
            "-c:a", "aac", "-ar", "48000", "-ac", "2", "-b:a", "192k",
            *SELECTED_MUX_FLAGS,
            str(out_path),
        ])
        run_cmd(cmd)
    finally:
        if tmp_dyn_dir is not None:
            tmp_dyn_dir.cleanup()


def main() -> None:
    parser = argparse.ArgumentParser(description="合成画面、配音、BGM（自动闪避）与翻页音效")
    parser.add_argument("--video", default="build/video_only.mp4", help="无声视频路径")
    parser.add_argument("--narration", default="build/narration.wav", help="主配音轨路径")
    parser.add_argument("--manifest", default="build/manifest.json", help="Step 1 生成的 manifest.json")
    parser.add_argument("--bgm", default="", help="可选背景音乐路径 (.mp3/.wav)")
    parser.add_argument("--bgm-volume", type=float, default=0.14, help="BGM 音量系数（默认 0.14）")
    parser.add_argument("--sfx", default="", help="可选翻页音效路径 (.wav/.mp3)")
    parser.add_argument("--intro-video", default="", help="可选片头视频路径（缺省读 manifest._pipeline.introVideo）")
    parser.add_argument("--no-intro", action="store_true", help="忽略片头拼接")
    parser.add_argument("--skip-verify", action="store_true", help="跳过输出 MP4 的 ffprobe 时间戳连续性自检")
    parser.add_argument("--output", default="output/final_daily.mp4", help="最终成品 MP4 输出路径")
    args = parser.parse_args()

    video_path = Path(args.video).resolve()
    narr_path = Path(args.narration).resolve()
    out_path = Path(args.output).resolve()
    out_path.parent.mkdir(parents=True, exist_ok=True)

    manifest = json.loads(Path(args.manifest).resolve().read_text(encoding="utf-8"))
    pipe_meta = manifest.get("_pipeline", {})
    total_dur = float(pipe_meta.get("totalDuration", 60.0))
    boundaries = pipe_meta.get("sceneBoundaries", [])
    main_v_dur = probe_stream_dur(video_path, "v:0")

    intro_raw = "" if args.no_intro else (args.intro_video or pipe_meta.get("introVideo") or "")
    intro_path = Path(intro_raw).resolve() if intro_raw else None
    has_intro = bool(intro_path and intro_path.exists() and intro_path.is_file() and intro_path.stat().st_size > 0)
    mux_target = (out_path.parent / f".tmp_main_{out_path.name}") if has_intro else out_path

    has_bgm = bool(args.bgm) and Path(args.bgm).exists()
    has_sfx = bool(args.sfx) and Path(args.sfx).exists() and len(boundaries) > 0

    cmd = ["ffmpeg", "-y", "-i", str(video_path), "-i", str(narr_path)]
    filter_parts = []
    mix_inputs = ["[narr_main]"]

    # loudnorm 上采样至 192kHz 且 EOF 刷新帧常带 +10~90ms PTS 跳变；必须先 asetpts=N/SR/TB 再重采样回 48kHz
    narr_norm = (
        "[1:a]loudnorm=I=-16:TP=-1.5:LRA=11,"
        "asetpts=N/SR/TB,"
        "aresample=48000,aformat=sample_rates=48000:channel_layouts=stereo,"
        "asettb=1/48000,asetpts=N"
    )
    if has_bgm:
        filter_parts.append(f"{narr_norm},asplit=2[narr_main][narr_sc]")
    else:
        filter_parts.append(f"{narr_norm}[narr_main]")

    next_input_idx = 2

    if has_bgm:
        bgm_path = Path(args.bgm).resolve()
        cmd.extend(["-stream_loop", "-1", "-i", str(bgm_path)])
        fade_start = max(0.0, total_dur - 2.5)
        filter_parts.append(
            f"[{next_input_idx}:a]atrim=0:{total_dur:.3f},"
            "aresample=48000,aformat=sample_rates=48000:channel_layouts=stereo,"
            f"asettb=1/48000,asetpts=N,volume={args.bgm_volume:.3f},"
            f"afade=t=in:st=0:d=1.2,afade=t=out:st={fade_start:.3f}:d=2.2[bgm_raw]"
        )
        # Duck BGM smoothly when narration is active
        filter_parts.append(
            "[bgm_raw][narr_sc]sidechaincompress=threshold=0.03:ratio=4:attack=25:release=350[bgm_ducked]"
        )
        mix_inputs.append("[bgm_ducked]")
        next_input_idx += 1

    if has_sfx:
        sfx_path = Path(args.sfx).resolve()
        for idx, ts in enumerate(boundaries):
            cmd.extend(["-i", str(sfx_path)])
            delay_ms = int(round(ts * 1000))
            lbl = f"[sfx_{idx}]"
            filter_parts.append(
                f"[{next_input_idx}:a]aresample=48000,aformat=sample_rates=48000:channel_layouts=stereo,"
                f"volume=0.38,adelay={delay_ms}|{delay_ms}{lbl}"
            )
            mix_inputs.append(lbl)
            next_input_idx += 1

    if len(mix_inputs) > 1:
        filter_parts.append(
            f"{''.join(mix_inputs)}amix=inputs={len(mix_inputs)}:duration=first:normalize=0,"
            "aresample=48000,aformat=sample_rates=48000:channel_layouts=stereo,"
            f"apad=whole_dur={main_v_dur:.6f},atrim=0:{main_v_dur:.6f},asettb=1/48000,asetpts=N[aout]"
        )
    else:
        filter_parts.append(
            "[narr_main]aresample=48000,aformat=sample_rates=48000:channel_layouts=stereo,"
            f"apad=whole_dur={main_v_dur:.6f},atrim=0:{main_v_dur:.6f},asettb=1/48000,asetpts=N[aout]"
        )

    if has_intro:
        cmd.extend([
            "-filter_complex", ";".join(filter_parts),
            "-map", "0:v:0",
            "-map", "[aout]",
            "-c:v", "copy",
            "-c:a", "aac",
            "-ar", "48000",
            "-ac", "2",
            "-b:a", "192k",
            "-movflags", "+faststart",
            str(mux_target),
        ])
    else:
        filter_parts.insert(
            0,
            "[0:v]scale=1920:1080:in_range=auto:out_range=tv:out_color_matrix=bt709,"
            "fps=30,format=yuv420p,setsar=1,settb=1/15360,setpts=N/(30*TB)[vout]",
        )
        cmd.extend([
            "-filter_complex", ";".join(filter_parts),
            "-map", "[vout]",
            "-map", "[aout]",
            *build_video_encode_args(),
            "-c:a", "aac",
            "-ar", "48000",
            "-ac", "2",
            "-b:a", "192k",
            *SELECTED_MUX_FLAGS,
            str(mux_target),
        ])

    print(f"[Step 3] 正在合成正片视频（BGM: {'开' if has_bgm else '无'}, 翻页音效: {'开' if has_sfx else '无'}）...")
    run_cmd(cmd)
    if has_intro and intro_path is not None:
        print(f"[Step 3] 检测到片头 {intro_path.name}，正在无缝拼接到成片最前端...")
        concat_intro_and_main(intro_path, mux_target, out_path, sfx_path=Path(args.sfx).resolve() if has_sfx else None)
        try:
            mux_target.unlink()
        except OSError:
            pass

    if not args.skip_verify:
        verify_output_timestamps(out_path)
    print(f"[Step 3 完成] 广播级成品视频已生成: {out_path}")


if __name__ == "__main__":
    main()
