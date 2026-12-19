#!/usr/bin/env python3
"""生成独立可打开的网页预览版 (build_preview_html.py)。

把编排好的 storyboard / manifest 与本地素材 (截图/视频) 打包到
<out-dir>/preview_<mmdd>.html + preview_assets_<mmdd>/,
让用户在跑耗时 TTS / 逐帧视频渲染前先在浏览器核查文案、卡片轮转、
安全区标尺与虚拟摄像机锁定框。
"""

import argparse
import copy
import json
import shutil
from pathlib import Path


def stage_assets(manifest: dict, assets_out: Path, rel_prefix: str) -> dict:
    data = copy.deepcopy(manifest)
    assets_out.mkdir(parents=True, exist_ok=True)
    for item in data.get("items", []):
        for sub in item.get("subScenes", []):
            vis = sub.get("visual")
            if not isinstance(vis, dict):
                continue
            src = vis.get("src")
            if not src or str(src).startswith(("http://", "https://", "data:", "blob:")):
                continue
            p = Path(src)
            if p.exists() and p.is_file():
                dst = assets_out / p.name
                if dst.resolve() != p.resolve():
                    shutil.copy2(p, dst)
                vis["src"] = f"{rel_prefix}/{p.name}"
    return data


def main() -> None:
    ap = argparse.ArgumentParser(description="生成 AI 快讯交互式网页预览版")
    ap.add_argument("--storyboard", required=True, help="storyboard / manifest JSON 路径")
    ap.add_argument("--studio-html", required=True, help="kit/web/ai-daily-studio.html 路径")
    ap.add_argument("--output", required=True, help="输出预览 HTML 路径")
    ap.add_argument("--label", default="当前编排预览", help="舞台右上角预设下拉显示名")
    ap.add_argument("--intro-duration", type=float, default=0.0, help="若有片头，展示片头时长标识")
    args = ap.parse_args()

    sb = json.loads(Path(args.storyboard).resolve().read_text(encoding="utf-8"))
    out_html = Path(args.output).resolve()
    out_html.parent.mkdir(parents=True, exist_ok=True)

    rel_dir_name = f"{out_html.stem}_assets"
    staged = stage_assets(sb, out_html.parent / rel_dir_name, rel_dir_name)
    if args.intro_duration > 0:
        staged.setdefault("_pipeline", {})["introDuration"] = round(args.intro_duration, 3)

    studio_html = Path(args.studio_html).resolve().read_text(encoding="utf-8")
    payload = json.dumps({"label": args.label, "manifest": staged}, ensure_ascii=False)
    # Prevent closing script tag inside JSON strings
    payload = payload.replace("</", "<\\/")
    inject = f"<script>window.__STUDIO_PRESET_OVERRIDE__ = {payload};</script>\n"

    marker = "<script>\n(() => {"
    if marker in studio_html:
        final_html = studio_html.replace(marker, inject + marker, 1)
    elif "<script>" in studio_html:
        idx = studio_html.rfind("<script>")
        final_html = studio_html[:idx] + inject + studio_html[idx:]
    else:
        raise RuntimeError("studio html 中未找到 <script> 入口")

    out_html.write_text(final_html, encoding="utf-8")
    print(f"[Preview] 交互式网页预览已生成 -> {out_html}")


if __name__ == "__main__":
    main()
