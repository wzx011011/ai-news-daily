#!/usr/bin/env python3
"""标准化可复用片头资产工具 (build_intro_asset.py)。

支持两种输入生成 1920x1080 / 30fps / 48kHz stereo / -16 LUFS 的 kit/assets/intro_host.mp4：
  1. 静默或原始虚拟主播视频 (--video plate.mp4) + 可选配音台词 (--text "...") 或音频 (--audio voice.wav)
  2. 静态人物/卡片图片 (--image host.png) + 配音台词 (--text "...") 或音频 (--audio voice.wav)
配音默认调用 config.json 中的 Qwen3-TTS + paths.refAudio（如 refs/anchor_host.wav），保证片头与正片音色一致。
"""

import argparse
import json
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from config_loader import load_config, pick_python, resolve_path


def run(cmd: list[str]) -> None:
    res = subprocess.run([str(c) for c in cmd], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    if res.returncode != 0:
        raise RuntimeError(f"命令失败:\n{' '.join(str(c) for c in cmd)}\n{res.stderr}")


def probe_dur(p: Path) -> float:
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "default=nw=1:nk=1", str(p)],
        capture_output=True, text=True, check=True,
    ).stdout.strip()
    return float(out)


def main() -> None:
    ap = argparse.ArgumentParser(description="生成标准化片头资产 kit/assets/intro_host.mp4")
    ap.add_argument("--video", default="", help="虚拟主播视频底板 (.mp4)")
    ap.add_argument("--image", default="", help="或静态立绘/封面图 (.png/.jpg)")
    ap.add_argument("--audio", default="", help="现成片头配音 WAV（不传且有 --text 时自动走 Qwen3-TTS）")
    ap.add_argument("--text", default="", help="片头台词，自动用 config.json 的 Qwen3-TTS 合成")
    ap.add_argument("--duration", type=float, default=0.0, help="强制目标时长（默认随音频，无音频默认 6s）")
    ap.add_argument("--bg-color", default="#F5F3EE", help="非 16:9 底板留白填充色")
    ap.add_argument("--config", default="", help="可选 config.json 路径")
    ap.add_argument("--output", default="", help="输出 MP4（默认写入 paths.introVideo）")
    args = ap.parse_args()

    if not args.video and not args.image:
        raise SystemExit("请至少提供 --video 或 --image 作为画面底板")

    cfg, repo_root = load_config(args.config or None)
    out_path = Path(args.output).resolve() if args.output else resolve_path(
        cfg.get("paths", {}).get("introVideo", "./kit/assets/intro_host.mp4"), repo_root
    )
    out_path.parent.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory() as td:
        tdir = Path(td)
        wav_path: Path | None = Path(args.audio).resolve() if args.audio else None

        if not wav_path and args.text.strip():
            tts_py = pick_python(cfg, repo_root, "ttsPython")
            synth = Path(__file__).resolve().parent / "synth_qwen.py"
            items_json = tdir / "intro_tts.json"
            items_json.write_text(json.dumps([{"id": "intro_voice", "text": args.text.strip()}], ensure_ascii=False), encoding="utf-8")
            cmd = [tts_py, str(synth), str(items_json), str(tdir)]
            if args.config:
                cmd.extend(["--config", str(Path(args.config).resolve())])
            run(cmd)
            wav_path = tdir / "intro_voice.wav"

        dur = args.duration or (probe_dur(wav_path) + 0.45 if wav_path and wav_path.exists() else 6.0)

        vf = (
            f"scale=1920:1080:force_original_aspect_ratio=decrease:in_range=auto:out_range=tv:out_color_matrix=bt709,"
            f"pad=1920:1080:(ow-iw)/2:(oh-ih)/2:color={args.bg_color},"
            f"fps=30,format=yuv420p,setsar=1,settb=1/15360,setpts=N/(30*TB)"
        )
        cmd = ["ffmpeg", "-y"]
        if args.video:
            cmd.extend(["-stream_loop", "-1", "-i", str(Path(args.video).resolve())])
        else:
            cmd.extend(["-loop", "1", "-framerate", "30", "-i", str(Path(args.image).resolve())])

        if wav_path and wav_path.exists():
            cmd.extend(["-i", str(wav_path)])
            af = (
                f"apad=whole_dur={dur:.3f},atrim=0:{dur:.3f},"
                "loudnorm=I=-16:TP=-1.5:LRA=11,asetpts=N/SR/TB,"
                "aresample=48000,aformat=sample_rates=48000:channel_layouts=stereo,asettb=1/48000,asetpts=N[aout]"
            )
            cmd.extend(["-filter_complex", f"[0:v]{vf}[vout];[1:a]{af}", "-map", "[vout]", "-map", "[aout]"])
        else:
            cmd.extend(["-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo"])
            cmd.extend(["-vf", vf, "-map", "0:v:0", "-map", "1:a:0"])

        cmd.extend([
            "-t", f"{dur:.3f}",
            "-c:v", "h264_videotoolbox", "-b:v", "8M", "-bf", "0",
            "-pix_fmt", "yuv420p", "-color_range", "tv", "-colorspace", "bt709", "-color_primaries", "bt709", "-color_trc", "bt709",
            "-fps_mode", "cfr", "-r", "30", "-video_track_timescale", "15360",
            "-c:a", "aac", "-ar", "48000", "-ac", "2", "-b:a", "192k",
            "-use_editlist", "0", "-avoid_negative_ts", "make_non_negative", "-movflags", "+faststart",
            str(out_path),
        ])
        run(cmd)

    print(f"[build_intro_asset] 已生成标准化片头 ({probe_dur(out_path):.2f}s) -> {out_path}")


if __name__ == "__main__":
    main()
