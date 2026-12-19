# -*- coding: utf-8 -*-
"""AI 快讯成片 QC 门禁(Mac 每日链;比对内核复用 av_qc)。

逐条目从成片音频切窗转写(PC 教训:整段转写 whisper 长段跨条串扰,CER 虚高),
hard CER 门禁:整体 ≤6%、单条 ≤12%;另查结尾「我们明天见」完整、
连字符「杠」音残留;broll 窗口抽帧仅作目检参考,不卡门禁。

用法(须 work/cosy-venv:持 faster_whisper + pypinyin):
  work/cosy-venv/bin/python src/ai_news_qc.py --slug ai-news-1110 \
      [--cer-max 0.06] [--item-cer-max 0.12]
输入约定:kinetic_demo/content/<slug>.json + kinetic_demo/<slug>_data.json
        + kinetic_demo/<slug>_video.mp4
输出:kinetic_demo/<slug>_video/qc_report.json;exit 0=PASS 1=FAIL
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent  # 仓库根(src/ 的上一级;av_qc 是对文件路径取 parents[1],别混)
sys.path.insert(0, str(HERE))
from av_qc import chapter_diff, drop_hallucination, normalize_spoken  # noqa: E402

TAIL_WINDOW = 12.0  # 结尾完整性强制的窗口(秒)


def _load_model():
    cand = ROOT / "work/models/faster-whisper-large-v3-turbo"
    from faster_whisper import WhisperModel
    if cand.exists():
        return WhisperModel(str(cand), device="cpu", compute_type="int8")
    return WhisperModel("large-v3-turbo", device="cpu", compute_type="int8")


def _probe_dur(path: Path) -> float:
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration",
         "-of", "default=nw=1:nk=1", str(path)],
        capture_output=True, text=True, check=True)
    return float(out.stdout.strip())


def _slice_audio(video: Path, t0: float, t1: float, dst: Path) -> Path:
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-ss", f"{t0:.3f}",
                    "-t", f"{max(0.1, t1 - t0):.3f}", "-i", str(video),
                    "-vn", "-ac", "1", "-ar", "16000", str(dst)], check=True)
    return dst


def _asr_text(model, wav: Path) -> str:
    segs, _info = model.transcribe(str(wav), language="zh", beam_size=5,
                                   vad_filter=True)
    kept = drop_hallucination([(s.start, s.end, s.text) for s in segs])
    return "".join(s[2] for s in kept)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--slug", required=True)
    ap.add_argument("--cer-max", type=float, default=0.06)
    ap.add_argument("--item-cer-max", type=float, default=0.12)
    args = ap.parse_args()

    kd = ROOT / "kinetic_demo"
    content = json.loads((kd / "content" / f"{args.slug}.json").read_text(
        encoding="utf-8"))
    data = json.loads((kd / f"{args.slug}_data.json").read_text(
        encoding="utf-8"))
    video = kd / f"{args.slug}_video.mp4"
    assert video.exists(), f"成片不存在: {video}"
    work = kd / f"{args.slug}_video"
    qc_frames = kd / f"{args.slug}_qc"
    qc_frames.mkdir(exist_ok=True)

    items = {it["id"]: it for it in content["items"]}
    model = _load_model()

    per_item, tot_err, tot_chars = [], 0, 0
    gang_hits = []
    with tempfile.TemporaryDirectory() as td:
        for seg in data["segments"]:
            it = items[seg["id"]]
            expected = normalize_spoken(it.get("tts") or it["text"])
            wav = _slice_audio(video, seg["start"], seg["end"] + 0.2,
                               Path(td) / f"item_{seg['id']:04d}.wav")
            got = normalize_spoken(_asr_text(model, wav))
            diff = chapter_diff(expected, got)
            # hard 按字符加权(与 av_qc 同源):异音替换按 expected 长度、
            # 缺字按 expected 长度、插入按 got 长度——事件计数会把大段 babble
            # 算成 1 错,垃圾音频曾因此混过门禁(2026-11-10 实证)
            hard = (sum(len(s["expected"]) for s in diff["substitutions"] if not s["homophone"])
                    + sum(len(m_["expected"]) for m_ in diff["missing"])
                    + sum(len(e["got"]) for e in diff["insertions"]))
            hard_cer = hard / max(1, diff["expected_chars"])
            tot_err += hard
            tot_chars += diff["expected_chars"]
            if "杠" in got and "杠" not in expected:
                gang_hits.append({"id": seg["id"], "context": got[:60]})
            per_item.append({
                "id": seg["id"], "label": seg.get("label", ""),
                "hard_cer": round(hard_cer, 4),
                "missing": diff["missing"][:5],
                "insertions": diff["insertions"][:5],
                "non_homophone_subs": [
                    {k: s[k] for k in ("expected", "got", "context")}
                    for s in diff["substitutions"] if not s["homophone"]][:5],
            })
            print(f"[qc] item{seg['id']} hard_cer={hard_cer:.2%} "
                  f"({hard}/{diff['expected_chars']})", flush=True)

        dur = _probe_dur(video)
        tail_wav = _slice_audio(video, max(0.0, dur - TAIL_WINDOW), dur,
                                Path(td) / "tail.wav")
        tail_text = normalize_spoken(_asr_text(model, tail_wav))
    tail_ok = "明天见" in tail_text
    print(f"[qc] tail: {'OK' if tail_ok else 'MISS 明天见'} ({tail_text[:30]})")

    # broll 目检帧(参考项):每条故事 broll 窗口中点 + 末帧
    stories = content.get("content", {}).get("stories", [])
    frames = []
    for pos, seg in enumerate(data["segments"]):
        if len(frames) >= 3 or pos >= len(stories):
            break
        for b in (stories[pos].get("broll") or [])[:1]:
            # f1/f2 是"视觉进度"坐标(news_stage 的 visP = 墙钟进度 + 0.12 前移),
            # 抽帧必须换算到同一坐标,否则中点落在窗外拍空(2026-11-11 实证)
            vis_mid = min(1.0, (b["f1"] + b["f2"]) / 2 + 0.12)
            t = seg["start"] + vis_mid * (seg["end"] - seg["start"])
            out = qc_frames / f"broll_seg{pos:02d}.jpg"
            subprocess.run(["ffmpeg", "-y", "-v", "error", "-ss", f"{t:.3f}",
                            "-i", str(video), "-frames:v", "1", str(out)],
                           check=True)
            frames.append(str(out))
    last = qc_frames / "last_frame.jpg"
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-ss", f"{max(0.0, dur - 1):.3f}",
                    "-i", str(video), "-frames:v", "1", str(last)], check=True)
    frames.append(str(last))

    overall = tot_err / max(1, tot_chars)
    ok_overall = overall <= args.cer_max
    ok_items = all(p["hard_cer"] <= args.item_cer_max for p in per_item)
    passed = ok_overall and ok_items and tail_ok and not gang_hits
    report = {
        "slug": args.slug,
        "pass": passed,
        "overall_hard_cer": round(overall, 4),
        "thresholds": {"overall": args.cer_max, "item": args.item_cer_max},
        "tail_ok": tail_ok, "tail_text": tail_text,
        "gang_artifacts": gang_hits,
        "per_item": per_item,
        "frames": frames,
        "duration": round(dur, 1),
    }
    out = work / "qc_report.json"
    out.write_text(json.dumps(report, ensure_ascii=False, indent=1),
                   encoding="utf-8")
    print(f"[qc] {'PASS' if passed else 'FAIL'} overall_hard={overall:.2%} "
          f"-> {out}")
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
