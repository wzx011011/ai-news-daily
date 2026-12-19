#!/usr/bin/env python3
"""Step 1.5 / 成片 QC 门禁 (v2 Pro):
  - 支持 --mode audio (推荐：在渲染前直接检 build/clips_qwen/stitched/*.wav，大幅节省渲染时间)
  - 支持 --auto-retry N (哪幕 hard_cer 超标，自动重录该幕短句并重拼时间轴再检)
  - 自动优先复用外部仓库 ai-news-daily/src/av_qc.py；若无外部仓库则自动切换内置 pypinyin hard_cer 算法
  - 保留 --mode video --video xxx.mp4 向后兼容
"""

import argparse
import difflib
import json
import re
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from config_loader import load_config, pick_python, resolve_path
from kit_bridge_tts import apply_pronunciation


def _builtin_normalize_spoken(text: str) -> str:
    s = re.sub(r"[【】]", "", text or "")
    s = re.sub(r"[\s\W_]+", "", s, flags=re.UNICODE)
    return s.lower()


def _to_pinyin(ch: str) -> str:
    try:
        from pypinyin import lazy_pinyin
        return "".join(lazy_pinyin(ch))
    except Exception:
        return ch


def _builtin_hard_cer(want: str, got: str) -> tuple[int, int]:
    """Compute hard character errors ignoring Chinese homophones."""
    w = _builtin_normalize_spoken(want)
    g = _builtin_normalize_spoken(got)
    if not w:
        return 0, 1
    sm = difflib.SequenceMatcher(None, w, g)
    hard = 0
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag == "equal":
            continue
        elif tag == "delete":
            hard += (i2 - i1)
        elif tag == "insert":
            hard += (j2 - j1)
        elif tag == "replace":
            seg_w = w[i1:i2]
            seg_g = g[j1:j2]
            # If same length and identical pinyin -> homophone, not a hard error
            if len(seg_w) == len(seg_g) and _to_pinyin(seg_w) == _to_pinyin(seg_g):
                continue
            hard += max(len(seg_w), len(seg_g))
    return hard, len(w)


def load_qc_scorer(external_repo: Path):
    av_qc_dir = external_repo / "src"
    if (av_qc_dir / "av_qc.py").exists():
        sys.path.insert(0, str(av_qc_dir))
        try:
            from av_qc import chapter_diff, normalize_spoken

            def scorer(want_raw: str, got_raw: str) -> tuple[int, int]:
                want = normalize_spoken(re.sub(r"[【】]", "", want_raw or ""))
                got = normalize_spoken(got_raw or "")
                diff = chapter_diff(want, got)
                hard = (
                    sum(len(s["expected"]) for s in diff["substitutions"] if not s["homophone"])
                    + sum(len(x["expected"]) for x in diff["missing"])
                    + sum(len(e["got"]) for e in diff["insertions"])
                )
                return hard, max(1, diff["expected_chars"])

            print("[qc] 已加载外部仓库 av_qc.py 评分器", flush=True)
            return scorer
        except Exception as e:
            print(f"[qc] 外部 av_qc 加载失败 ({e})，回退到内置 pypinyin 评分器", flush=True)
    else:
        print("[qc] 使用内置 pypinyin hard_cer 评分器", flush=True)
    return _builtin_hard_cer


def transcribe_wav(model, wav_path: Path) -> str:
    segs, _ = model.transcribe(str(wav_path), language="zh", beam_size=5, vad_filter=True)
    return "".join(s.text for s in segs)


def run_audio_qc(model, scorer, build: Path, overall_th: float, item_th: float, cfg: dict | None = None) -> tuple[bool, float, list[dict]]:
    chunks_meta = json.loads((build / "chunks_meta.json").read_text(encoding="utf-8"))
    pron = ((cfg or {}).get("tts", {}) or {}).get("pronunciationDict", {})
    # 中文音译映射（如 Sol -> 索尔）在 QC 评分时视同期望等价词，防止正确音译被误判成错字
    zh_aliases = {k: v for k, v in pron.items() if any(ord(c) > 127 for c in str(v))}
    tot_err = 0
    tot_chr = 0
    bad_segs = []

    with tempfile.TemporaryDirectory() as td:
        for seg in chunks_meta:
            src_wav = Path(seg["wav"])
            wav16 = Path(td) / f"{seg['seg_id']}_16k.wav"
            subprocess.run([
                "ffmpeg", "-y", "-v", "error",
                "-i", str(src_wav), "-ac", "1", "-ar", "16000", str(wav16),
            ], check=True)
            got = transcribe_wav(model, wav16)
            expected = seg["expected_text"]
            for k, v in zh_aliases.items():
                expected = re.sub(rf"(?<![A-Za-z0-9]){re.escape(k)}(?![A-Za-z0-9])", str(v), expected)
            hard, exp_n = scorer(expected, got)
            cer = hard / max(1, exp_n)
            tot_err += hard
            tot_chr += exp_n
            flag = " [超标]" if cer > item_th else ""
            print(f"[qc] {seg['seg_id']:18s} hard_cer={cer:.2%}{flag}", flush=True)
            if cer > item_th:
                bad_segs.append(seg)

    overall = tot_err / max(1, tot_chr)
    ok = (overall <= overall_th) and (len(bad_segs) == 0)
    return ok, overall, bad_segs


def retry_bad_segments(bad_segs: list[dict], storyboard_path: Path, build: Path, cfg: dict, repo_root: Path, config_arg: str, no_intro: bool = False) -> None:
    clips_dir = build / "clips_qwen"
    retry_items = []
    for seg in bad_segs:
        sid = seg.get("synth_id")
        if sid:
            # 整段合成流程:按 seg 级重录整段(item_{synth_id}.wav,与桥接命名一致);
            # 英文串两侧补空格扰动输出,避免逐位复刻同一坏结果
            pron = (cfg.get("tts", {}) or {}).get("pronunciationDict", {}) if isinstance(cfg, dict) else {}
            t = apply_pronunciation(seg.get("raw_text") or "", pron)
            t = re.sub(r"([A-Za-z0-9]+)", r" \1 ", t)
            t = re.sub(r"\s+", " ", t).strip()
            retry_items.append({"id": sid, "text": t})
            continue
        for ch in seg.get("chunks", []):
            # 旧按句流程兜底:重录单句
            t = re.sub(r"([A-Za-z0-9]+)", r" \1 ", ch["tts_text"])
            t = re.sub(r"\s+", " ", t).strip()
            retry_items.append({"id": ch["chunk_id"], "text": t})

    if not retry_items:
        return

    retry_json = build / "tts_retry_items.json"
    retry_json.write_text(json.dumps(retry_items, ensure_ascii=False, indent=2), encoding="utf-8")

    qwen_py = pick_python(cfg, repo_root, "ttsPython")
    pipe_dir = Path(__file__).resolve().parent
    print(f"[qc 自愈] 自动重录 {len(bad_segs)} 个超标分镜（共 {len(retry_items)} 句）...", flush=True)

    cmd_synth = [qwen_py, str(pipe_dir / "synth_qwen.py"), str(retry_json), str(clips_dir)]
    if config_arg:
        cmd_synth.extend(["--config", config_arg])
    subprocess.run(cmd_synth, check=True)

    cmd_stitch = [
        qwen_py, str(pipe_dir / "kit_bridge_tts.py"),
        "--input", str(storyboard_path),
        "--build-dir", str(build),
        "--restitch-only",
    ]
    if no_intro:
        cmd_stitch.append("--no-intro")
    if config_arg:
        cmd_stitch.extend(["--config", config_arg])
    subprocess.run(cmd_stitch, check=True)


def run_video_qc(model, scorer, video_path: str, manifest_path: Path, overall_th: float, item_th: float) -> tuple[bool, float, list[str]]:
    m = json.loads(manifest_path.read_text(encoding="utf-8"))
    segs = [("cover", m["meta"].get("coverNarration", ""), m["meta"].get("coverDuration", 0))]
    for it in m.get("items", []):
        for j, sub in enumerate(it.get("subScenes", [])):
            segs.append((f"{it['id']}_sub{j+1}", sub.get("narration") or sub.get("pointText", ""), sub.get("duration", 0)))
    segs.append(("outro", m["meta"].get("outroNarration", ""), m["meta"].get("outroDuration", 0)))

    tot_err = tot_chr = 0
    bad = []
    with tempfile.TemporaryDirectory() as td:
        t0 = 0.0
        for name, text, dur in segs:
            wav = Path(td) / f"{name}.wav"
            subprocess.run([
                "ffmpeg", "-y", "-v", "error",
                "-ss", f"{t0:.3f}", "-t", f"{max(0.1, dur):.3f}",
                "-i", video_path, "-vn", "-ac", "1", "-ar", "16000", str(wav),
            ], check=True)
            got = transcribe_wav(model, wav)
            hard, exp_n = scorer(text, got)
            cer = hard / max(1, exp_n)
            tot_err += hard
            tot_chr += exp_n
            flag = " [超标]" if cer > item_th else ""
            print(f"[qc] {name:14s} hard_cer={cer:.2%}{flag}", flush=True)
            if cer > item_th:
                bad.append(name)
            t0 += dur

    overall = tot_err / max(1, tot_chr)
    return (overall <= overall_th and not bad), overall, bad


def main() -> None:
    ap = argparse.ArgumentParser(description="音频前移 QC 门禁（支持超标自动重录自愈）")
    ap.add_argument("--mode", choices=["audio", "video"], default="audio")
    ap.add_argument("--build-dir", default="build", help="audio 模式下的 build 目录")
    ap.add_argument("--input", default="", help="audio 模式自动重录所需的剧本 JSON 路径")
    ap.add_argument("--video", default="", help="video 模式下的成片 MP4 路径")
    ap.add_argument("--manifest", default="build/manifest.json")
    ap.add_argument("--config", default="")
    ap.add_argument("--overall", type=float, default=0.06)
    ap.add_argument("--item", type=float, default=0.12)
    ap.add_argument("--auto-retry", type=int, default=2, help="audio 模式超标自动重录最大次数")
    ap.add_argument("--no-intro", action="store_true", help="重拼时间轴时忽略片头偏移")
    args = ap.parse_args()

    cfg, repo_root = load_config(args.config or None)
    paths = cfg.get("paths", {})
    ext_repo = resolve_path(paths.get("externalRepo"), repo_root)
    whisper_dir = resolve_path(paths.get("whisperModelDir"), repo_root)

    scorer = load_qc_scorer(ext_repo)
    from faster_whisper import WhisperModel
    model = WhisperModel(str(whisper_dir), device="cpu", compute_type="int8")

    if args.mode == "video":
        ok, overall, bad = run_video_qc(model, scorer, args.video, Path(args.manifest), args.overall, args.item)
        print(f"[qc] {'PASS' if ok else 'FAIL'} overall={overall:.2%} bad_items={bad}", flush=True)
        sys.exit(0 if ok else 1)

    build = Path(args.build_dir).resolve()
    for attempt in range(args.auto_retry + 1):
        ok, overall, bad_segs = run_audio_qc(model, scorer, build, args.overall, args.item, cfg=cfg)
        bad_names = [b["seg_id"] for b in bad_segs]
        if ok:
            print(f"[qc] PASS (第 {attempt + 1} 轮) overall={overall:.2%}", flush=True)
            sys.exit(0)
        print(f"[qc] 第 {attempt + 1} 轮未通过 overall={overall:.2%} bad={bad_names}", flush=True)
        if attempt < args.auto_retry and args.input and bad_segs:
            # Free Whisper RAM before launching MLX Qwen3-TTS retry!
            del model
            import gc
            gc.collect()
            retry_bad_segments(bad_segs, Path(args.input).resolve(), build, cfg, repo_root, args.config, no_intro=args.no_intro)
            model = WhisperModel(str(whisper_dir), device="cpu", compute_type="int8")
        else:
            break

    print(f"[qc] FAIL overall={overall:.2%} bad_items={bad_names}", flush=True)
    sys.exit(1)


if __name__ == "__main__":
    main()
