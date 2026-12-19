#!/usr/bin/env python3
"""Step 1: Qwen3-TTS 配音桥接器 (v3 · 语音节拍锚点绑定 × 整段合成韵律版)。

核心升级:
  1. 按 句号/问号/感叹号/分号 及全角冒号 `：` 切分为 10~24 字短句字幕,消除溢出与长导语。
  2. 整段合成(韵律连贯,修复流畅度回退),whisper 句级对齐回填每句精确起止时间
     captions: [{start, end, text, beat}] 写入 manifest.json。
  3. 自动匹配 visual.highlights[].triggerBy → 绑定精确触发时刻 triggerTime,
     驱动前端虚拟摄像机紧跟语音节奏推镜锁死原文段落。
  4. 仅对喂给 TTS 的文本剥离【】并套用 pronunciationDict,画面字幕保留原始拼写。
  5. 自动生成 subtitles.srt 与带 B 站章节时间戳的 desc.txt;支持 --restitch-only。
"""

import argparse
import copy
import json
import re
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from config_loader import load_config, pick_python, resolve_path


def strip_brackets(text: str) -> str:
    return re.sub(r"[【】]", "", text or "").strip()


def dedup_cover_welcome(text: str) -> str:
    """When an intro clip already greeted the audience, avoid repeating '欢迎收看/来到' in 00_cover."""
    s = (text or "").strip()
    if not s:
        return s
    cleaned = re.sub(
        r"^(?:大家好[，,。！!\s]*)?欢迎(?:收看|来到)(?:本期|今天的)?\s*",
        "",
        s,
    ).strip()
    if cleaned != s and cleaned:
        if cleaned.startswith(("【", "AI", "A I")):
            cleaned = f"本期{cleaned}"
        return cleaned
    return s


def apply_pronunciation(text: str, pron_dict: dict[str, str]) -> str:
    out = strip_brackets(text)
    # Replace standalone English acronyms safely using word boundaries
    for k, v in pron_dict.items():
        out = re.sub(rf"(?<![A-Za-z0-9]){re.escape(k)}(?![A-Za-z0-9])", v, out)
    # Normalize dash dates like 11-23 -> 11月23日 for smoother TTS
    out = re.sub(r"(?<!\d)(\d{1,2})-(\d{1,2})(?!\d)", r"\1月\2日", out)
    # Smooth slashes & remaining alphanumeric hyphens for natural speech fluency
    out = re.sub(r"\s*/\s*", "、", out)
    for _ in range(2):
        out = re.sub(r"([A-Za-z0-9])-([A-Za-z0-9])", r"\1 \2", out)
    # Collapse spurious spaces inside Chinese phrases / dates / CJK-alnum boundaries (prevents choppy micro-pauses)
    for _ in range(2):
        out = re.sub(r"([\u4e00-\u9fff])\s+([\u4e00-\u9fff])", r"\1\2", out)
        out = re.sub(r"([\u4e00-\u9fff])\s+([A-Za-z0-9])", r"\1\2", out)
        out = re.sub(r"([A-Za-z0-9])\s+([\u4e00-\u9fff])", r"\1\2", out)
    return re.sub(r"\s+", " ", out).strip()


def visible_len(text: str) -> int:
    """Count display width (Chinese char = 1, 2 ASCII chars = 1) ignoring 【】."""
    clean = strip_brackets(text)
    w = 0.0
    for ch in clean:
        w += 1.0 if ord(ch) > 127 else 0.52
    return int(round(w))


def split_on_colons(text: str) -> list[str]:
    """Split on colons (： or :) outside 【】 and not part of URL/time, keeping colon attached."""
    out: list[str] = []
    buf = ""
    in_b = False
    n = len(text)
    for i, ch in enumerate(text):
        buf += ch
        if ch == "【":
            in_b = True
        elif ch == "】":
            in_b = False
        elif not in_b and ch in ("：", ":"):
            prev_ch = text[i - 1] if i > 0 else ""
            next_ch = text[i + 1] if i + 1 < n else ""
            # Skip URLs (http:) and timecodes (12:30)
            if next_ch == "/" or (prev_ch.isdigit() and next_ch.isdigit()):
                continue
            rem = text[i + 1:].strip()
            if visible_len(buf) >= 6 and visible_len(rem) >= 6:
                out.append(buf.strip())
                buf = ""
    if buf.strip():
        out.append(buf.strip())
    return out


def split_into_captions(text: str, max_chars: int = 24, min_chars: int = 8) -> list[str]:
    """Split narration into crisp 1-line caption chunks without breaking 【】 or numbers."""
    raw = (text or "").strip()
    if not raw:
        return []

    # Step 1: Split on strong sentence boundaries & colons
    # Avoid splitting decimal dots like 0.2 or dates like 2026.11.24
    parts = re.split(r"(?<=[。！？；;])\s*", raw)
    pre: list[str] = []
    for p in parts:
        p = p.strip()
        if p:
            pre.extend(split_on_colons(p))

    chunks: list[str] = []
    for part in pre:
        part = part.strip()
        if not part:
            continue
        if visible_len(part) <= max_chars:
            chunks.append(part)
            continue

        # Step 2: Further split long sentences at commas (outside 【】)
        sub_tokens: list[str] = []
        buf = ""
        in_bracket = False
        for ch in part:
            buf += ch
            if ch == "【":
                in_bracket = True
            elif ch == "】":
                in_bracket = False
            elif (not in_bracket) and ch in ("，", ","):
                if visible_len(buf) >= min_chars:
                    sub_tokens.append(buf.strip())
                    buf = ""
        if buf.strip():
            sub_tokens.append(buf.strip())

        # Re-merge short comma fragments if combined fits within max_chars
        merged: list[str] = []
        for tok in sub_tokens:
            if merged and visible_len(merged[-1] + tok) <= max_chars:
                merged[-1] = merged[-1] + tok
            else:
                merged.append(tok)
        chunks.extend(merged)

    # Step 3: Merge trailing orphan fragments shorter than min_chars
    final_chunks: list[str] = []
    for c in chunks:
        if final_chunks and visible_len(c) < min_chars and visible_len(final_chunks[-1] + c) <= max_chars + 5:
            final_chunks[-1] = final_chunks[-1] + c
        else:
            final_chunks.append(c)

    # Fix any accidental unclosed 【】 across splits
    cleaned: list[str] = []
    for c in final_chunks:
        c = c.strip()
        if c.count("【") > c.count("】"):
            c += "】"
        elif c.count("】") > c.count("【"):
            c = "【" + c
        if c:
            cleaned.append(c)
    return cleaned


def run_cmd(cmd: list[str]) -> str:
    res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    if res.returncode != 0:
        raise RuntimeError(f"命令失败: {' '.join(cmd)}\n{res.stderr}")
    return res.stdout.strip()


def probe(path: Path) -> float:
    out = run_cmd([
        "ffprobe", "-v", "error",
        "-show_entries", "format=duration",
        "-of", "default=nw=1:nk=1",
        str(path),
    ])
    return float(out)


def make_silence_wav(out_wav: Path, dur: float) -> None:
    run_cmd([
        "ffmpeg", "-y", "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo",
        "-t", f"{max(0.02, dur):.4f}",
        "-c:a", "pcm_s16le", str(out_wav),
    ])


def normalize_clip_48k(in_wav: Path, out_wav: Path, pad_tail: float = 0.0) -> float:
    dur = probe(in_wav) + max(0.0, pad_tail)
    run_cmd([
        "ffmpeg", "-y", "-i", str(in_wav),
        "-af", f"apad=whole_dur={dur:.4f}",
        "-t", f"{dur:.4f}",
        "-ar", "48000", "-ac", "2", "-c:a", "pcm_s16le",
        str(out_wav),
    ])
    return dur


def pad_to(in_wav: Path, out_wav: Path, target: float) -> None:
    run_cmd([
        "ffmpeg", "-y", "-i", str(in_wav),
        "-af", f"apad=whole_dur={target:.4f}",
        "-t", f"{target:.4f}",
        "-ar", "48000", "-ac", "2", "-c:a", "pcm_s16le",
        str(out_wav),
    ])


def fmt_srt_time(t: float) -> str:
    ms = int(round(max(0.0, t) * 1000))
    h, rem = divmod(ms, 3600_000)
    m, rem = divmod(rem, 60_000)
    s, ms = divmod(rem, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def fmt_mmss(t: float) -> str:
    sec = int(round(max(0.0, t)))
    return f"{sec // 60:02d}:{sec % 60:02d}"


def bind_highlights_to_captions(visual: dict | None, captions: list[dict], total_dur: float) -> None:
    """Bind each visual.highlights[] item to the exact spoken caption start timestamp."""
    if not isinstance(visual, dict):
        return
    highlights = visual.get("highlights")
    if not isinstance(highlights, list) or not highlights:
        return

    n = len(highlights)
    usable_start = min(0.95, total_dur * 0.12)
    usable_end = max(usable_start + 1.0, total_dur - 1.6)
    step = (usable_end - usable_start) / max(1, n)

    last_t = -1.0
    for idx, h in enumerate(highlights):
        trig_kw = str(h.get("triggerBy") or h.get("keyword") or "").strip().lower()
        matched_t = None
        if trig_kw and captions:
            for cap in captions:
                cap_plain = strip_brackets(cap.get("text", "")).lower()
                if trig_kw in cap_plain and float(cap["start"]) >= last_t - 0.1:
                    matched_t = float(cap["start"])
                    break

        if matched_t is None:
            matched_t = usable_start + idx * step

        # Enforce monotonic spacing so camera has time to dwell on each lock
        if last_t >= 0 and matched_t < last_t + 1.35:
            matched_t = min(usable_end, last_t + 1.35)

        h["triggerTime"] = round(matched_t, 3)
        h["beatIndex"] = idx
        last_t = matched_t


def build_segments_plan(sb: dict, tts_cfg: dict, has_intro: bool = False) -> tuple[dict, list[dict]]:
    manifest = copy.deepcopy(sb)
    max_c = int(tts_cfg.get("maxCaptionChars", 24))
    min_c = int(tts_cfg.get("minCaptionChars", 8))
    sub_pad = float(tts_cfg.get("subPadSec", 0.35))
    scene_pad = float(tts_cfg.get("scenePadSec", 0.65))
    pron_dict = tts_cfg.get("pronunciationDict", {})

    segs = []

    def add_seg(seg_id: str, kind: str, raw_text: str, pad: float, min_dur: float,
                setter, cap_setter, visual_ref=None, is_item_start: bool = False, item_title: str = ""):
        display_chunks = split_into_captions(raw_text, max_chars=max_c, min_chars=min_c)
        chunks_plan = []
        for ci, disp in enumerate(display_chunks):
            chunks_plan.append({
                "chunk_id": f"{seg_id}__c{ci:02d}",
                "display_text": disp,
                "tts_text": apply_pronunciation(disp, pron_dict),
                "beat": ci,
            })
        segs.append({
            "id": seg_id,
            "kind": kind,
            "is_item_start": is_item_start,
            "item_title": item_title,
            "raw_text": raw_text,
            "pron_dict": pron_dict,
            "pad": pad,
            "min_dur": min_dur,
            "chunks": chunks_plan,
            "set_dur": setter,
            "set_captions": cap_setter,
            "visual_ref": visual_ref,
        })

    # Cover
    cover_raw = sb.get("meta", {}).get("coverNarration", "")
    if has_intro:
        cover_raw = dedup_cover_welcome(cover_raw)
        manifest.setdefault("meta", {})["coverNarration"] = cover_raw
    add_seg(
        "00_cover", "cover",
        cover_raw,
        pad=scene_pad, min_dur=3.5,
        setter=lambda d: manifest["meta"].__setitem__("coverDuration", round(d, 3)),
        cap_setter=lambda c: manifest["meta"].__setitem__("coverCaptions", c),
    )

    # Items & subScenes
    for i, item in enumerate(sb.get("items", [])):
        subs = item.get("subScenes", [])
        for j, sub in enumerate(subs):
            pad = scene_pad if j == len(subs) - 1 else sub_pad
            def mk_dur(ii, jj):
                return lambda d: manifest["items"][ii]["subScenes"][jj].__setitem__("duration", round(d, 3))
            def mk_cap(ii, jj):
                return lambda c: manifest["items"][ii]["subScenes"][jj].__setitem__("captions", c)
            add_seg(
                f"item_{i+1:02d}_sub_{j+1:02d}", "news",
                sub.get("narration") or sub.get("pointText") or "",
                pad=pad, min_dur=4.0,
                setter=mk_dur(i, j),
                cap_setter=mk_cap(i, j),
                visual_ref=manifest["items"][i]["subScenes"][j].get("visual"),
                is_item_start=(j == 0),
                item_title=f"{item.get('id', f'{i+1:02d}')} {item.get('headline', '')}",
            )

    # Outro
    add_seg(
        "99_outro", "outro",
        sb.get("meta", {}).get("outroNarration", ""),
        pad=0.8, min_dur=3.8,
        setter=lambda d: manifest["meta"].__setitem__("outroDuration", round(d, 3)),
        cap_setter=lambda c: manifest["meta"].__setitem__("outroCaptions", c),
    )

    return manifest, segs


def resolve_intro(cfg: dict, repo_root: Path, disable_intro: bool = False) -> tuple[str, float]:
    """Resolve optional introVideo path and probe exact duration via ffprobe."""
    if disable_intro:
        return "", 0.0
    raw = (cfg.get("paths", {}) or {}).get("introVideo", "")
    if not raw:
        return "", 0.0
    p = resolve_path(raw, repo_root)
    if not p.exists() or not p.is_file() or p.stat().st_size == 0:
        return "", 0.0
    try:
        dur = probe(p)
        if dur > 0.05:
            return str(p), dur
    except Exception:
        pass
    return "", 0.0


def stitch_all(manifest: dict, segs: list[dict], build: Path, clips_dir: Path, sent_gap: float,
               cosy_python: str = "", whisper_model: str = "",
               intro_video: str = "", intro_offset: float = 0.0,
               voice_name: str = "anchor_host") -> None:
    seg_wavs: list[Path] = []
    bounds: list[float] = []
    chapters: list[tuple[float, str]] = (
        [(0.0, "开场导览"), (intro_offset, "本期导读")] if intro_offset > 0.0 else [(0.0, "开场导览")]
    )
    chunks_meta: list[dict] = []

    cursor = 0.0

    for idx, seg in enumerate(segs, start=1):
        if seg.get("is_item_start") or seg["kind"] == "outro":
            bounds.append(round(cursor, 3))
        if seg.get("is_item_start"):
            chapters.append((intro_offset + cursor, seg["item_title"]))
        elif seg["kind"] == "outro":
            chapters.append((intro_offset + cursor, "今日速览回顾"))

        seg_dir = clips_dir / "stitched"
        seg_dir.mkdir(parents=True, exist_ok=True)
        seg_out_wav = seg_dir / f"{seg['id']}.wav"

        if seg["chunks"]:
            # 整段合成产物(韵律连贯);句级 captions 由 whisper 对齐回填
            raw_wav = clips_dir / f"item_{seg['wav_id']}.wav"
            norm_wav = seg_dir / f"{seg['wav_id']}_48k.wav"
            ch_dur = normalize_clip_48k(raw_wav, norm_wav)
            total_seg_dur = max(seg["min_dur"], ch_dur + seg["pad"])
            pad_to(norm_wav, seg_out_wav, total_seg_dur)
        else:
            total_seg_dur = seg["min_dur"]
            make_silence_wav(seg_out_wav, total_seg_dur)

        seg["_dur"] = total_seg_dur
        seg["_start"] = cursor
        seg["set_dur"](total_seg_dur)
        seg_wavs.append(seg_out_wav)

        chunks_meta.append({
            "seg_id": seg["id"],
            "kind": seg["kind"],
            "wav": str(seg_out_wav),
            "synth_id": seg.get("wav_id"),
            "raw_text": seg["raw_text"],
            "expected_text": strip_brackets(seg["raw_text"]),
            "duration": round(total_seg_dur, 3),
            "chunks": seg["chunks"],
            "captions_pending": True,
        })

        print(f"  [{idx:02d}/{len(segs):02d}] {seg['id']:18s} -> {total_seg_dur:5.2f}s ({len(seg['chunks'])} 句)")
        cursor += total_seg_dur

    # Final master narration.wav
    concat = build / "concat.txt"
    concat.write_text("\n".join(f"file '{p.as_posix()}'" for p in seg_wavs) + "\n", encoding="utf-8")
    run_cmd([
        "ffmpeg", "-y", "-f", "concat", "-safe", "0",
        "-i", str(concat), "-c", "copy", str(build / "narration.wav"),
    ])

    manifest["_pipeline"] = {
        "totalDuration": round(cursor, 3),
        "sceneBoundaries": bounds,
        "voice": f"qwen3-tts-0.6b-mlx8-{voice_name}",
        "sentenceSplit": True,
        "wholeSegmentSynth": True,
        "anchorAudioSync": True,
        "introVideo": intro_video,
        "introDuration": round(intro_offset, 3),
    }

    # ── whisper 句级对齐:为所有"整段合成"的 seg 回填 captions,并绑定镜头锚点 ──
    if cosy_python and whisper_model:
        align_items = []
        for seg in segs:
            if not seg.get("chunks"):
                continue
            wav48 = clips_dir / "stitched" / f"{seg['wav_id']}_48k.wav"
            if not wav48.exists():
                continue
            align_items.append({
                "id": seg["wav_id"],
                "wav": str(wav48),
                "chunks": [c["display_text"] for c in seg["chunks"]],
            })
        if align_items:
            batch_json = build / "align_batch.json"
            batch_json.write_text(json.dumps(align_items, ensure_ascii=False, indent=1), encoding="utf-8")
            align_out = build / "align_out.json"
            print(f"[对齐] whisper 句级对齐 {len(align_items)} 段...", flush=True)
            run_cmd([cosy_python, str(Path(__file__).resolve().parent / "align_whisper.py"),
                     "--batch", str(batch_json), "--whisper-model", whisper_model,
                     "--out", str(align_out)])
            aligned = json.loads(align_out.read_text(encoding="utf-8"))
            for seg in segs:
                caps = aligned.get(seg.get("wav_id"))
                if not caps:
                    caps = []
                seg["_caps"] = caps
                seg["set_captions"](caps)
        else:
            for seg in segs:
                seg["_caps"] = []
    else:
        print("[对齐][警告] 缺 qcPython/whisperModelDir,句级对齐跳过,captions 将为空!", flush=True)
        for seg in segs:
            seg["_caps"] = []

    # 镜头锚点绑定:triggerBy → triggerTime(基于对齐后的 captions)
    for seg in segs:
        bind_highlights_to_captions(seg.get("visual_ref"), seg.get("_caps", []), seg.get("_dur", 0.0))

    # ── SRT:用对齐后的 captions 重建(含段级绝对偏移 + 可选片头时长顺延) ──
    srt_lines: list[str] = []
    srt_idx = 1
    for seg in segs:
        base = intro_offset + seg.get("_start", 0.0)
        for cap in seg.get("_caps", []):
            s = base + float(cap["start"])
            e = base + float(cap["end"])
            text = strip_brackets(cap.get("text", "")).strip()
            if not text:
                continue
            srt_lines.append(
                f"{srt_idx}\n{fmt_srt_time(s)} --> {fmt_srt_time(max(s + 0.1, e - 0.05))}\n{text}\n"
            )
            srt_idx += 1

    (build / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    (build / "subtitles.srt").write_text("\n".join(srt_lines), encoding="utf-8")
    (build / "chunks_meta.json").write_text(json.dumps(chunks_meta, ensure_ascii=False, indent=2), encoding="utf-8")

    # Auto-generate Bilibili chapter description (desc.txt)
    meta = manifest.get("meta", {})
    desc_lines = [
        f"{meta.get('brand', 'AI 快讯')} · {meta.get('date', '')}",
        meta.get("coverSubtitle", ""),
        "",
        "【本期时间轴】",
    ]
    for ts, label in chapters:
        desc_lines.append(f"{fmt_mmss(ts)} {label}")
    desc_lines.extend(["", "本视频由自动化报刊逐帧引擎与本地 Qwen3-TTS 生成。"])
    (build / "desc.txt").write_text("\n".join(desc_lines).strip() + "\n", encoding="utf-8")
    print(f"[Step 1 完成] 总时长 {cursor:.2f}s | manifest / narration.wav / subtitles.srt / desc.txt 已就绪")


def main() -> None:
    ap = argparse.ArgumentParser(description="Qwen3-TTS 整段配音 + whisper 句级对齐 + 镜头锚点绑定 (v3)")
    ap.add_argument("--input", required=True, help="剧本 JSON 路径")
    ap.add_argument("--build-dir", required=True, help="build 输出目录")
    ap.add_argument("--config", default="", help="可选 config.json 路径")
    ap.add_argument("--restitch-only", action="store_true", help="跳过 TTS 合成，直接用已有整段 WAV 重拼时间轴")
    ap.add_argument("--no-intro", action="store_true", help="忽略片头时长顺延")
    args = ap.parse_args()

    cfg, repo_root = load_config(args.config or None)
    tts_cfg = cfg.get("tts", {})
    sent_gap = float(tts_cfg.get("sentenceGapSec", 0.14))
    intro_video, intro_offset = resolve_intro(cfg, repo_root, disable_intro=args.no_intro)
    if intro_offset > 0:
        print(f"[Step 1] 检测到片头 ({intro_offset:.2f}s)，SRT 与 B 站章节时间轴将自动顺延 +{intro_offset:.2f}s", flush=True)

    build = Path(args.build_dir).resolve()
    clips_dir = build / "clips_qwen"
    clips_dir.mkdir(parents=True, exist_ok=True)

    sb = json.loads(Path(args.input).resolve().read_text(encoding="utf-8"))
    manifest, segs = build_segments_plan(sb, tts_cfg, has_intro=(intro_offset > 0.0))

    # wav_id 与分镜顺序严格绑定,restitch-only 也必须一致才能对上已合成 WAV
    for n, seg in enumerate(segs, start=1):
        seg["wav_id"] = f"{n:04d}"

    if not args.restitch_only:
        all_segs = []
        for seg in segs:
            seg_tts_text = apply_pronunciation(seg["raw_text"], seg.get("pron_dict", {}))
            all_segs.append({"id": seg["wav_id"], "text": seg_tts_text})
        items_json = build / "tts_items.json"
        items_json.write_text(json.dumps(all_segs, ensure_ascii=False, indent=2), encoding="utf-8")

        qwen_py = pick_python(cfg, repo_root, "ttsPython")
        synth_script = Path(__file__).resolve().parent / "synth_qwen.py"
        print(f"[Step 1] Qwen3-TTS 整段合成(韵律连贯): {len(segs)} 段...", flush=True)
        cmd = [qwen_py, str(synth_script), str(items_json), str(clips_dir)]
        if args.config:
            cmd.extend(["--config", str(Path(args.config).resolve())])
        subprocess.run(cmd, check=True)

    qc_python = pick_python(cfg, repo_root, "qcPython")
    wm = cfg.get("paths", {}).get("whisperModelDir")
    whisper_model = str(resolve_path(wm, repo_root)) if wm else ""
    ref_raw = (cfg.get("paths", {}) or {}).get("refAudio", "")
    voice_name = Path(ref_raw).stem if ref_raw else "anchor_host"
    stitch_all(manifest, segs, build, clips_dir, sent_gap,
               cosy_python=qc_python, whisper_model=whisper_model,
               intro_video=intro_video, intro_offset=intro_offset,
               voice_name=voice_name)


if __name__ == "__main__":
    main()
