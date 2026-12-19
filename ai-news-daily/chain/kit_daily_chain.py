#!/usr/bin/env python3
"""AI 快讯 · 报刊版全自动单命令生产链 (v2 Pro · 16GB M6 Mac mini 最佳实践版)。

全自动严格串行流程（保护 16GB 统一内存，杜绝 OOM）:
  Step 0a: 剧本预检与字段自动修复 (0_validate_script.py)
  Step 0b: 全自动抓取真实原文截图 / DOM 荧光笔坐标 / 真实头图 / 短视频 (0_fetch_evidence.mjs)
  Step 1 : 按句切分 Qwen3-TTS 0.6B (MLX) 配音 + 生成单行 captions[] + 自动 desc.txt (kit_bridge_tts.py)
  Step 1.5: 渲染前 Whisper QC 门禁 + 超标分镜自动重录自愈 (qc_kit.py --mode audio --auto-retry 2)
  Step 2 : Apple Silicon VideoToolbox 硬件加速逐帧渲染 + 静态帧复用 + 自动导出封面缩略图 (2_render_frames.mjs)
  Step 3 : 广播级混流（-16 LUFS 人声 + 轻 BGM 自动闪避 + 翻页音效）(3_mux_audio.py)
  Step 4 : 封面生成 (优先调用外围仓库 make_cover_magazine.py，无则复用 item1 抽帧)
  Step 5 : B 站自动发布 (优先使用外部 desc，若无则自动使用带章节时间戳的 build/desc.txt)
  Step 6 : NAS scp -O 归档 + md5sum 强校验

用法:
  python3 chain/kit_daily_chain.py \
    --input data/ai-news-1124-v2-example.json \
    --mmdd 1124 --date 2026.11.24 \
    --title "AI快讯·11月24日:黄仁勋复职×Claude Ship" \
    --tags "AI快讯,人工智能,大模型"
"""

import argparse
import hashlib
import json
import os
import re
import shutil
import socket
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlparse

if "/opt/homebrew/bin" not in os.environ.get("PATH", ""):
    os.environ["PATH"] = f"/opt/homebrew/bin:/usr/local/bin:{os.environ.get('PATH', '')}"

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "kit" / "pipeline"))
from config_loader import load_config, pick_python, resolve_path


def usable_proxy(proxy_url: str) -> str:
    """Return proxy_url if local proxy port is reachable; else '' (supports Clash TUN mode)."""
    if not proxy_url or proxy_url.strip().lower() in ("none", "direct", "off"):
        return ""
    u = urlparse(proxy_url.strip())
    host = u.hostname or "127.0.0.1"
    port = u.port
    if not port:
        return proxy_url.strip()
    s = socket.socket()
    s.settimeout(1.5)
    try:
        s.connect((host, port))
        s.close()
        return proxy_url.strip()
    except OSError:
        return ""


def probe_duration(path: Path) -> float:
    if not path.exists() or not path.is_file() or path.stat().st_size == 0:
        return 0.0
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "default=nw=1:nk=1", str(path)],
            capture_output=True, text=True, check=True,
        ).stdout.strip()
        return float(out)
    except Exception:
        return 0.0


def run(cmd: list, cwd: Path | None = None) -> None:
    str_cmd = [str(c) for c in cmd]
    print("+", " ".join(str_cmd), flush=True)
    r = subprocess.run(str_cmd, cwd=str(cwd) if cwd else None)
    if r.returncode != 0:
        sys.exit(f"[chain] 步骤失败 (exit {r.returncode}): {str_cmd[0]}")


def format_pill(mmdd: str) -> str:
    digits = "".join(ch for ch in mmdd if ch.isdigit())
    if len(digits) == 4:
        return f"{int(digits[:2])}.{int(digits[2:]):02d} 新闻"
    return f"{mmdd} 新闻"


def main() -> None:
    ap = argparse.ArgumentParser(description="AI 快讯全自动日更生产链 (支持 v3 剧本 / 模型无关 v4 采编 / 网页预览)")
    ap.add_argument("--input", default="", help="v3 标准剧本 JSON 路径")
    ap.add_argument("--raw-topics", default="", help="v4 原始选题 JSON 路径（自动抓区块 + LLM/规则编排）")
    ap.add_argument("--draft-file", default="", help="可选：跳过 LLM 调用，直接复用草稿 JSON")
    ap.add_argument("--mmdd", required=True, help="日期 MMDD，如 1124 / 1201")
    ap.add_argument("--date", required=True, help="刊头日期，如 2026.11.24")
    ap.add_argument("--title", required=True, help="B 站投稿标题")
    ap.add_argument("--tags", default="AI快讯,人工智能")
    ap.add_argument("--config", default="", help="可选自定义 config.json 路径")
    ap.add_argument("--fps", type=int, default=0, help="覆盖帧率（0 表示读取 config.json）")
    ap.add_argument("--pill", default="", help="封面角标文案（默认自动解析 MM.DD 新闻）")
    ap.add_argument("--llm-provider", default="", help="覆盖 config.json llm.provider")
    ap.add_argument("--llm-base-url", default="", help="覆盖 config.json llm.baseUrl")
    ap.add_argument("--llm-model", default="", help="覆盖 config.json llm.model")
    ap.add_argument("--llm-api-key-env", default="", help="覆盖 config.json llm.apiKeyEnv")
    ap.add_argument("--preview-only", action="store_true", help="只出网页版效果预览，不跑 TTS/视频渲染")
    ap.add_argument("--preview-out", default="", help="可选自定义预览 HTML 输出路径")
    ap.add_argument("--output", default="", help="可选自定义成片 MP4 输出路径（默认 output/ai_daily_<mmdd>_qwen.mp4）")
    ap.add_argument("--build-dir", default="", help="可选自定义 build 目录（默认正式走 kit/build，--preview-only 走 kit/build_preview）")
    ap.add_argument("--no-intro", action="store_true", help="禁用片头视频拼接")
    ap.add_argument("--skip-evidence", action="store_true", help="跳过自动抓真实截图/视频")
    ap.add_argument("--skip-qc", action="store_true", help="跳过 Whisper QC（仅调试用）")
    ap.add_argument("--no-bgm", action="store_true", help="禁用背景音乐与翻页音效")
    ap.add_argument("--no-publish", action="store_true", help="只出片归档，不自动发布 B 站与小红书")
    ap.add_argument("--no-xhs", action="store_true", help="跳过小红书发布（仍发布 B 站）")
    ap.add_argument("--skip-nas", action="store_true", help="跳过 NAS 归档")
    a = ap.parse_args()

    if not a.input and not a.raw_topics:
        ap.error("请至少指定 --input (v3 剧本) 或 --raw-topics (v4 选题)")

    cfg, cfg_root = load_config(a.config or None)
    cfg_arg = str((Path(a.config).resolve()) if a.config else (cfg_root / "config.json"))
    paths = cfg.get("paths", {})
    render_cfg = cfg.get("render", {})
    qc_cfg = cfg.get("qc", {})
    ev_cfg = cfg.get("evidence", {})
    audio_cfg = cfg.get("audio", {})
    nas_cfg = cfg.get("nas", {})
    bili_cfg = cfg.get("bilibili", {})
    xhs_cfg = cfg.get("xiaohongshu", {})

    kit_dir = resolve_path(paths.get("kitDir", "./kit"), cfg_root)
    pipe_dir = kit_dir / "pipeline"
    ext_repo = resolve_path(paths.get("externalRepo"), cfg_root)

    tts_py = pick_python(cfg, cfg_root, "ttsPython")
    qc_py = pick_python(cfg, cfg_root, "qcPython")
    mac_py = pick_python(cfg, cfg_root, "macPython")
    mux_py = pick_python(cfg, cfg_root, "muxPython")

    build = Path(a.build_dir).resolve() if a.build_dir else (kit_dir / ("build_preview" if a.preview_only else "build"))
    out_dir = kit_dir / "output"
    out_dir.mkdir(parents=True, exist_ok=True)

    final_mp4 = Path(a.output).resolve() if a.output else (out_dir / f"ai_daily_{a.mmdd}_qwen.mp4")
    preview_html = Path(a.preview_out).resolve() if a.preview_out else (out_dir / f"preview_{a.mmdd}.html")
    cover_jpg = out_dir / "cover.jpg"
    thumb_jpg = out_dir / "frames" / "item1.jpg"
    fps = a.fps or int(render_cfg.get("fps", 30))

    # Clean build dir cleanly
    shutil.rmtree(build, ignore_errors=True)
    build.mkdir(parents=True, exist_ok=True)

    validated_json = build / "storyboard_validated.json"
    enriched_json = build / "storyboard_enriched.json"
    active_proxy = usable_proxy(str(ev_cfg.get("proxy", "")))

    if a.raw_topics:
        raw_path = Path(a.raw_topics).resolve()
        prefetched_json = build / "prefetched_topics.json"
        draft_json = build / "llm_draft.json"
        compiled_json = build / "storyboard_compiled.json"

        pf_cmd = [
            "node", pipe_dir / "0_prefetch_blocks.mjs",
            "--raw-topics", raw_path,
            "--output", prefetched_json,
            "--assets-dir", build / "assets",
            "--timeout-ms", str(ev_cfg.get("timeoutMs", 18000)),
            "--video-max-sec", str(ev_cfg.get("videoMaxDurationSec", 12)),
            "--max-height", str(ev_cfg.get("maxScreenshotHeight", 2200)),
        ]
        if active_proxy:
            pf_cmd.extend(["--proxy", active_proxy])
        if a.skip_evidence or not ev_cfg.get("enabled", True):
            pf_cmd.append("--skip")
        run(pf_cmd, cwd=pipe_dir)

        draft_cmd = [
            mac_py, pipe_dir / "0_llm_draft.py",
            "--prefetched", prefetched_json,
            "--output", draft_json,
            "--config", cfg_arg,
        ]
        if a.draft_file:
            draft_cmd.extend(["--draft-file", str(Path(a.draft_file).resolve())])
        if a.llm_provider:
            draft_cmd.extend(["--provider", a.llm_provider])
        if a.llm_base_url:
            draft_cmd.extend(["--base-url", a.llm_base_url])
        if a.llm_model:
            draft_cmd.extend(["--model", a.llm_model])
        if a.llm_api_key_env:
            draft_cmd.extend(["--api-key-env", a.llm_api_key_env])
        if a.no_intro:
            draft_cmd.append("--no-intro")
        run(draft_cmd, cwd=kit_dir)

        run([
            mac_py, pipe_dir / "1_compile_kit.py",
            "--prefetched", prefetched_json,
            "--draft", draft_json,
            "--output", compiled_json,
            "--date", a.date,
            "--edition", f"Vol.{a.mmdd}",
        ], cwd=kit_dir)

        run([
            tts_py, pipe_dir / "0_validate_script.py",
            "--input", compiled_json,
            "--output", validated_json,
        ], cwd=kit_dir)
        shutil.copy2(validated_json, enriched_json)
    else:
        input_json = Path(a.input).resolve()
        # Step 0a: Preflight Schema Validation & Auto-Normalization
        run([
            tts_py, pipe_dir / "0_validate_script.py",
            "--input", input_json,
            "--output", validated_json,
        ], cwd=kit_dir)

        # Step 0b: Auto Evidence Capture (Screenshots + DOM Highlights + OG Clip / Video)
        ev_cmd = [
            "node", pipe_dir / "0_fetch_evidence.mjs",
            "--input", validated_json,
            "--output", enriched_json,
            "--assets-dir", build / "assets",
            "--timeout-ms", str(ev_cfg.get("timeoutMs", 18000)),
            "--video-max-sec", str(ev_cfg.get("videoMaxDurationSec", 12)),
            "--max-height", str(ev_cfg.get("maxScreenshotHeight", 2200)),
        ]
        if active_proxy:
            ev_cmd.extend(["--proxy", active_proxy])
        if a.skip_evidence or not ev_cfg.get("enabled", True):
            ev_cmd.append("--skip")
        run(ev_cmd, cwd=pipe_dir)

    intro_raw = paths.get("introVideo", "")
    intro_dur = 0.0 if (a.no_intro or not intro_raw) else probe_duration(resolve_path(intro_raw, cfg_root))

    # Build interactive web preview BEFORE heavy TTS/video rendering
    run([
        mac_py, pipe_dir / "build_preview_html.py",
        "--storyboard", enriched_json,
        "--studio-html", kit_dir / "web" / "ai-daily-studio.html",
        "--output", preview_html,
        "--label", f"预览 · {a.mmdd} ({a.date})",
        "--intro-duration", f"{intro_dur:.3f}",
    ], cwd=kit_dir)

    if a.preview_only:
        print(f"\n[chain] 网页预览版已就绪 (--preview-only): {preview_html}")
        return

    # Step 1: Sentence-Split Qwen3-TTS Synthesis + Captions + Auto desc.txt
    tts_cmd = [
        tts_py, pipe_dir / "kit_bridge_tts.py",
        "--input", enriched_json,
        "--build-dir", build,
        "--config", cfg_arg,
    ]
    if a.no_intro:
        tts_cmd.append("--no-intro")
    run(tts_cmd, cwd=kit_dir)

    # Step 1.5: Pre-Render Audio QC Gate + Targeted Auto-Retry (Before heavy rendering!)
    if not a.skip_qc:
        qc_cmd = [
            qc_py, pipe_dir / "qc_kit.py",
            "--mode", "audio",
            "--build-dir", build,
            "--input", enriched_json,
            "--config", cfg_arg,
            "--overall", str(qc_cfg.get("overallMaxCer", 0.06)),
            "--item", str(qc_cfg.get("itemMaxCer", 0.12)),
            "--auto-retry", str(qc_cfg.get("maxRetriesPerBadClip", 2)),
        ]
        if a.no_intro:
            qc_cmd.append("--no-intro")
        run(qc_cmd, cwd=kit_dir)

    # Step 2: M6 Hardware-Accelerated Deterministic Frame Rendering + Cover Thumb Export
    render_cmd = [
        "node", pipe_dir / "2_render_frames.mjs",
        "--manifest", build / "manifest.json",
        "--html", kit_dir / "web" / "ai-daily-studio.html",
        "--output", build / "video_only.mp4",
        "--thumb-out", thumb_jpg,
        "--fps", str(fps),
        "--encoder", str(render_cfg.get("encoder", "h264_videotoolbox")),
        "--bitrate", str(render_cfg.get("bitrate", "8M")),
        "--frame-format", str(render_cfg.get("frameFormat", "jpeg")),
        "--jpeg-quality", str(render_cfg.get("jpegQuality", 94)),
    ]
    if not render_cfg.get("staticFrameSkip", True):
        render_cmd.append("--no-static-skip")
    run(render_cmd, cwd=pipe_dir)

    # Step 3: Audio Mixing (Narration -16 LUFS + Subtle Editorial BGM Ducking + Page-Turn SFX)
    mux_cmd = [
        mux_py, pipe_dir / "3_mux_audio.py",
        "--video", build / "video_only.mp4",
        "--narration", build / "narration.wav",
        "--manifest", build / "manifest.json",
        "--bgm-volume", str(audio_cfg.get("bgmVolume", 0.14)),
        "--output", final_mp4,
    ]
    if not a.no_bgm:
        bgm_path = resolve_path(paths.get("bgm"), cfg_root)
        sfx_path = resolve_path(paths.get("sfx"), cfg_root)
        if bgm_path.exists():
            mux_cmd.extend(["--bgm", bgm_path])
        if sfx_path.exists():
            mux_cmd.extend(["--sfx", sfx_path])
    if a.no_intro:
        mux_cmd.append("--no-intro")
    run(mux_cmd, cwd=kit_dir)

    # Step 3.5: FFprobe 时间戳连续性与 faststart 门禁（阻断含时间戳跳变的成片上传 B 站）
    ts_checker = ext_repo / "src" / "video_timestamp_check.py"
    if ts_checker.exists():
        run([mac_py, ts_checker, final_mp4])

    # Step 4: Magazine Cover Generation (Auto multi-line title, date badge, bullets & 3 right-panel cards)
    cover_script = ext_repo / "kinetic_demo" / "make_cover_magazine.py"
    if cover_script.exists():
        mf_path = build / "manifest.json"
        mf_data = json.loads(mf_path.read_text(encoding="utf-8")) if mf_path.exists() else {}
        mf_meta = mf_data.get("meta", {})
        mf_items = mf_data.get("items", [])

        # 标题优先取命令行 --title（剥去「AI快讯·M月D日:」前缀），无有效主体时再回退 meta.coverTitle
        m = re.match(r"^AI快讯·[\d.月日:：]+[:：]\s*(.+)$", a.title or "")
        cli_subject = m.group(1).strip() if m else (a.title or "").strip()
        cover_title = cli_subject or mf_meta.get("coverTitle") or "AI 快讯"

        digits = "".join(ch for ch in a.mmdd if ch.isdigit())
        badge_date = f"{int(digits[:2])}月{int(digits[2:]):d}日早报" if len(digits) == 4 else (mf_meta.get("date") or "AI早报")
        item_cnt = len(mf_items)
        pill_val = a.pill or (f"{format_pill(a.mmdd)} · {item_cnt} 条要闻" if item_cnt else format_pill(a.mmdd))

        cover_args = [
            mac_py, cover_script,
            "--out-dir", str(out_dir),
            "--seed", a.mmdd,
            "--badge", mf_meta.get("brand", "AI 快讯"), badge_date,
            "--pill", pill_val,
            "--title", cover_title,
        ]
        for it in mf_items[:3]:
            hl = (it.get("headline") or "").strip()
            if hl:
                cover_args.extend(["--bullet", hl])

        frames_dir = thumb_jpg.parent
        card_thumbs = [frames_dir / f"cover_card_{k}.jpg" for k in (1, 2, 3) if (frames_dir / f"cover_card_{k}.jpg").exists()]
        if card_thumbs:
            for ct in card_thumbs:
                cover_args.extend(["--thumb", str(ct)])
        elif thumb_jpg.exists():
            cover_args.extend(["--thumb", str(thumb_jpg)])
        run(cover_args)
    elif thumb_jpg.exists():
        shutil.copy2(thumb_jpg, cover_jpg)
        print(f"[chain] 未找到外部封面脚本，已直接使用首条高清抽帧作为封面 -> {cover_jpg}")

    # Step 5: Bilibili + Xiaohongshu Auto Publish (Uses external desc if exists, else auto-generated chapter desc!)
    if not a.no_publish:
        ext_desc = ext_repo / f"work/studio/ai-news-{a.mmdd}-desc.txt"
        desc_file = ext_desc if ext_desc.exists() else (build / "desc.txt")

        pub_script = ext_repo / "src" / "publish_ai_news.py"
        if not pub_script.exists():
            print(f"[chain] 跳过 B 站发布：未找到外部发布脚本 {pub_script}")
        else:
            run([
                mac_py, pub_script,
                "--video", final_mp4,
                "--cover", cover_jpg,
                "--title", a.title,
                "--tags", a.tags,
                "--desc-file", desc_file,
                "--tid", str(bili_cfg.get("tid", 95)),
            ])

        # Step 5b: Xiaohongshu Auto Draft/Publish (非阻塞：小红书异常不影响后续 NAS 归档；默认使用共享 Ego Lite 存草稿)
        if not a.no_xhs and xhs_cfg.get("enabled", False):
            xhs_script = ext_repo / "src" / "ego_xhs_draft.py"
            if not xhs_script.exists():
                print(f"[chain] 跳过小红书：未找到 {xhs_script}")
            else:
                xhs_mode = str(xhs_cfg.get("mode", "draft")).strip().lower()
                xhs_cmd = [
                    str(mac_py), str(xhs_script),
                    "--account", str(xhs_cfg.get("account", "default")),
                    "--video", str(final_mp4),
                    "--cover", str(cover_jpg),
                    "--title", a.title,
                    "--tags", a.tags,
                    "--desc-file", str(desc_file),
                ]
                if xhs_mode == "prepare":
                    xhs_cmd.append("--prepare-only")
                elif xhs_mode == "publish":
                    xhs_cmd.append("--publish")
                else:
                    xhs_cmd.append("--draft")
                print("\n+", " ".join(xhs_cmd), flush=True)
                xr = subprocess.run(xhs_cmd)
                if xr.returncode != 0:
                    print(f"[chain] ⚠ 小红书处理失败 (exit {xr.returncode})，已记录告警，继续执行后续归档", flush=True)

    # Step 6: NAS Archive + MD5 Integrity Verification
    if not a.skip_nas:
        nas_host = nas_cfg.get("host", "nas")
        nas_dir = nas_cfg.get("dir", "/volume1/share/AI快讯")
        remote_mp4 = f"{nas_dir}/AI快讯-2026{a.mmdd}.mp4"
        remote_cov = f"{nas_dir}/AI快讯-2026{a.mmdd}-封面.jpg"
        run(["scp", "-O", "-q", final_mp4, f"{nas_host}:{remote_mp4}"])
        if cover_jpg.exists():
            run(["scp", "-O", "-q", cover_jpg, f"{nas_host}:{remote_cov}"])
        local_md5 = hashlib.md5(final_mp4.read_bytes()).hexdigest()
        remote_out = subprocess.run(
            ["ssh", nas_host, f"md5sum '{remote_mp4}'"],
            capture_output=True, text=True, check=True,
        ).stdout.strip()
        remote_md5 = remote_out.split()[0] if remote_out else ""
        if local_md5 != remote_md5:
            sys.exit(f"[chain] NAS md5 校验失败! local={local_md5} remote={remote_md5}")
        print(f"[chain] NAS 归档完成且 md5 校验一致: {local_md5}")

    print(f"\n[chain] 全部完成! 成片: {final_mp4}")
    print(f"[chain] 字幕: {build / 'subtitles.srt'}")
    print(f"[chain] 章节简介: {build / 'desc.txt'}")


if __name__ == "__main__":
    main()
