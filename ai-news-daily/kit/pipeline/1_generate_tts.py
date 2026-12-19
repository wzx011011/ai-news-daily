#!/usr/bin/env python3
"""
Step 1: Audio-Driven Timeline Generator (Edge-TTS + FFprobe + FFmpeg)

Reads a storyboard JSON (e.g. data/sample-news-ai.json), synthesizes high-quality
Chinese narration via edge-tts for every segment (cover, each news sub-scene, outro),
measures exact audio durations, adds breathing pauses, and outputs:
  - build/manifest.json   (updated storyboard with exact TTS-driven durations & scene timestamps)
  - build/narration.wav   (sample-accurate 48kHz stereo narration track)
  - build/subtitles.srt   (synced SRT subtitle file)
"""

import argparse
import asyncio
import copy
import json
import re
import subprocess
import sys
from pathlib import Path

try:
    import edge_tts
except ImportError:
    print("[错误] 未安装 edge-tts，请先运行: pip install -r pipeline/requirements.txt", file=sys.stderr)
    sys.exit(1)


def strip_brackets(text: str) -> str:
    return re.sub(r"[【】]", "", text or "").strip()


def run_cmd(cmd: list[str]) -> str:
    res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    if res.returncode != 0:
        raise RuntimeError(f"命令执行失败: {' '.join(cmd)}\n{res.stderr}")
    return res.stdout.strip()


def probe_duration(audio_path: Path) -> float:
    out = run_cmd([
        "ffprobe", "-v", "error",
        "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1",
        str(audio_path)
    ])
    return float(out)


def fmt_srt_time(seconds: float) -> str:
    ms = int(round(max(0.0, seconds) * 1000))
    h, rem = divmod(ms, 3600_000)
    m, rem = divmod(rem, 60_000)
    s, ms = divmod(rem, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


async def synth_clip(text: str, out_mp3: Path, voice: str, rate: str) -> None:
    communicate = edge_tts.Communicate(text=text, voice=voice, rate=rate)
    await communicate.save(str(out_mp3))


def convert_with_padding(in_mp3: Path | None, out_wav: Path, target_dur: float) -> None:
    """Convert MP3 to 48kHz stereo WAV padded with exact trailing silence to match target_dur."""
    if in_mp3 and in_mp3.exists():
        run_cmd([
            "ffmpeg", "-y", "-i", str(in_mp3),
            "-af", f"apad=whole_dur={target_dur:.4f}",
            "-t", f"{target_dur:.4f}",
            "-ar", "48000", "-ac", "2", "-c:a", "pcm_s16le",
            str(out_wav)
        ])
    else:
        run_cmd([
            "ffmpeg", "-y", "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo",
            "-t", f"{target_dur:.4f}",
            "-c:a", "pcm_s16le",
            str(out_wav)
        ])


async def build_audio_timeline(args: argparse.Namespace) -> None:
    input_path = Path(args.input).resolve()
    build_dir = Path(args.build_dir).resolve()
    clips_dir = build_dir / "clips"
    clips_dir.mkdir(parents=True, exist_ok=True)

    storyboard = json.loads(input_path.read_text(encoding="utf-8"))
    manifest = copy.deepcopy(storyboard)

    segments = []

    # 1. Cover
    segments.append({
        "id": "00_cover",
        "kind": "cover",
        "text": storyboard.get("meta", {}).get("coverNarration", ""),
        "pad": args.scene_pad,
        "min_dur": 3.5,
        "setter": lambda d: manifest["meta"].__setitem__("coverDuration", round(d, 3)),
    })

    # 2. Items & SubScenes
    for i, item in enumerate(storyboard.get("items", [])):
        subs = item.get("subScenes", [])
        for j, sub in enumerate(subs):
            is_last_sub = (j == len(subs) - 1)
            pad = args.scene_pad if is_last_sub else args.sub_pad

            def make_setter(ii: int, jj: int):
                return lambda d: manifest["items"][ii]["subScenes"][jj].__setitem__("duration", round(d, 3))

            segments.append({
                "id": f"item_{i+1:02d}_sub_{j+1:02d}",
                "kind": "news",
                "is_item_start": (j == 0),
                "text": sub.get("narration") or sub.get("pointText") or "",
                "pad": pad,
                "min_dur": 4.0,
                "setter": make_setter(i, j),
            })

    # 3. Outro
    segments.append({
        "id": "99_outro",
        "kind": "outro",
        "text": storyboard.get("meta", {}).get("outroNarration", ""),
        "pad": 0.8,
        "min_dur": 4.0,
        "setter": lambda d: manifest["meta"].__setitem__("outroDuration", round(d, 3)),
    })

    wav_files: list[Path] = []
    srt_lines: list[str] = []
    scene_boundaries: list[float] = []
    cursor = 0.0

    print(f"[Step 1] 开始合成 {len(segments)} 段配音（音色: {args.voice}, 语速: {args.rate}）...")

    for idx, seg in enumerate(segments, start=1):
        clean_text = strip_brackets(seg["text"])
        mp3_path = clips_dir / f"{seg['id']}.mp3"
        wav_path = clips_dir / f"{seg['id']}.wav"

        if seg.get("is_item_start") or seg["kind"] == "outro":
            scene_boundaries.append(round(cursor, 3))

        if clean_text:
            await synth_clip(clean_text, mp3_path, args.voice, args.rate)
            speech_dur = probe_duration(mp3_path)
            seg_dur = max(seg["min_dur"], speech_dur + seg["pad"])
            convert_with_padding(mp3_path, wav_path, seg_dur)
        else:
            seg_dur = seg["min_dur"]
            convert_with_padding(None, wav_path, seg_dur)

        seg["setter"](seg_dur)
        wav_files.append(wav_path)

        if clean_text:
            srt_lines.append(
                f"{idx}\n{fmt_srt_time(cursor)} --> {fmt_srt_time(cursor + seg_dur - 0.1)}\n{clean_text}\n"
            )

        print(f"  [{idx:02d}/{len(segments):02d}] {seg['id']:16s} -> {seg_dur:5.2f}s | {clean_text[:28]}...")
        cursor += seg_dur

    # Concatenate all WAVs sample-accurately
    concat_list = build_dir / "concat.txt"
    concat_list.write_text(
        "\n".join(f"file '{p.as_posix()}'" for p in wav_files) + "\n",
        encoding="utf-8"
    )
    narration_wav = build_dir / "narration.wav"
    run_cmd([
        "ffmpeg", "-y", "-f", "concat", "-safe", "0",
        "-i", str(concat_list),
        "-c", "copy",
        str(narration_wav)
    ])

    # Save timing metadata inside manifest for Step 2 & Step 3
    manifest["_pipeline"] = {
        "totalDuration": round(cursor, 3),
        "sceneBoundaries": scene_boundaries,
        "voice": args.voice,
        "rate": args.rate
    }

    manifest_path = build_dir / "manifest.json"
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")

    srt_path = build_dir / "subtitles.srt"
    srt_path.write_text("\n".join(srt_lines), encoding="utf-8")

    print(f"[Step 1 完成] 总时长: {cursor:.2f}s")
    print(f"  - Manifest: {manifest_path}")
    print(f"  - 配音轨:   {narration_wav}")
    print(f"  - 字幕文件: {srt_path}")


def main() -> None:
    parser = argparse.ArgumentParser(description="生成 Edge-TTS 配音并输出音频驱动时间轴 Manifest")
    parser.add_argument("--input", required=True, help="输入分镜 JSON 路径")
    parser.add_argument("--build-dir", default="build", help="中间产物目录")
    parser.add_argument("--voice", default="zh-CN-YunxiNeural", help="Edge-TTS 音色（如 zh-CN-YunxiNeural / zh-CN-XiaoxiaoNeural）")
    parser.add_argument("--rate", default="+8%", help="语速调整（如 +0%, +8%, +15%）")
    parser.add_argument("--sub-pad", type=float, default=0.35, help="同条新闻子分镜间停顿秒数")
    parser.add_argument("--scene-pad", type=float, default=0.65, help="切换新闻章节时的停顿秒数")
    args = parser.parse_args()
    asyncio.run(build_audio_timeline(args))


if __name__ == "__main__":
    main()
