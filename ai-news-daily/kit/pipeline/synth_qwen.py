#!/usr/bin/env python3
"""Qwen3-TTS 0.6B (MLX 8bit) 批量合成驱动。
模型仅加载一次；支持按 config.json 或命令行参数指定模型与参考音色。
输入 JSON: [{"id": "seg_000_c00", "text": "..."}] 或 [{"id": 0, "text": "..."}]
输出: <outdir>/<id>.wav (若 id 为整数则输出 item_XXXX.wav 保持兼容)
"""

import argparse
import glob
import json
import os
import sys
import tempfile
import time
from pathlib import Path

import numpy as np
import soundfile as sf
from mlx_audio.tts.generate import generate_audio
from mlx_audio.tts.utils import load_model

sys.path.insert(0, str(Path(__file__).resolve().parent))
from config_loader import load_config, resolve_path


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("items_json", help="待合成文本列表 JSON")
    ap.add_argument("outdir", help="输出 WAV 目录")
    ap.add_argument("--config", default="", help="可选 config.json 路径")
    ap.add_argument("--model-dir", default="", help="覆盖 Qwen3-TTS 模型目录")
    ap.add_argument("--ref-audio", default="", help="覆盖参考音频路径")
    ap.add_argument("--ref-text", default="", help="覆盖参考逐字稿文本")
    args = ap.parse_args()

    cfg, repo_root = load_config(args.config or None)
    paths = cfg.get("paths", {})
    default_lang = str((cfg.get("tts", {}) or {}).get("langCode") or "auto").strip()

    model_dir = str(resolve_path(args.model_dir or paths.get("qwenModelDir"), repo_root))
    ref_audio = str(resolve_path(args.ref_audio or paths.get("refAudio"), repo_root))

    if args.ref_text:
        ref_text = args.ref_text
    else:
        ref_txt_path = resolve_path(paths.get("refTranscript"), repo_root)
        ref_text = ref_txt_path.read_text(encoding="utf-8").strip() if ref_txt_path.exists() else (
            "你好，我是小智，这个家的智能管家，今晚有点凉，要不要我把空调调高一点？"
        )

    items = json.loads(Path(args.items_json).read_text(encoding="utf-8"))
    outdir = Path(args.outdir)
    outdir.mkdir(parents=True, exist_ok=True)

    t0 = time.time()
    model = load_model(model_path=model_dir)
    print(f"[qwen] 模型加载完成 ({time.time() - t0:.1f}s) | 共 {len(items)} 条短句", flush=True)

    for it in items:
        raw_id = it["id"]
        text = (it.get("text") or "").strip()
        fname = f"item_{int(raw_id):04d}.wav" if isinstance(raw_id, int) or str(raw_id).isdigit() else f"{raw_id}.wav"
        out_path = outdir / fname

        if not text:
            # 0.3s silence fallback for empty text
            sf.write(str(out_path), np.zeros(int(24000 * 0.3), dtype=np.float32), 24000)
            continue

        tmp = tempfile.mkdtemp(prefix="q3t_")
        try:
            generate_audio(
                text=text,
                model=model,
                lang_code=str(it.get("lang_code") or default_lang),
                ref_audio=ref_audio,
                ref_text=ref_text,
                output_path=tmp,
                verbose=False,
            )
            wavs = sorted(glob.glob(os.path.join(tmp, "*.wav")))
            if not wavs:
                raise RuntimeError(f"Qwen3-TTS 未输出音频: id={raw_id}, text={text}")
            data = [sf.read(w, dtype="float32")[0] for w in wavs]
            sr = sf.info(wavs[0]).samplerate
            audio = np.concatenate(data)
            sf.write(str(out_path), audio, sr)
            print(f"[qwen] {fname:24s} ({len(text):2d}字 -> {len(audio)/sr:4.2f}s) {text[:24]}", flush=True)
        finally:
            for f in glob.glob(os.path.join(tmp, "*")):
                try:
                    os.remove(f)
                except OSError:
                    pass
            try:
                os.rmdir(tmp)
            except OSError:
                pass

    print("[qwen] 批量合成全部完成", flush=True)


if __name__ == "__main__":
    main()
