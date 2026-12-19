"""AI 快讯的小红书标题、正文与话题适配。提交由 ego_xhs_draft.py 执行。"""
from __future__ import annotations

import argparse
import re
from pathlib import Path

XHS_MAX_TITLE_LEN = 20
XHS_MAX_DESC_LEN = 1000
XHS_MAX_TAGS = 10

_XHS_BOT_LINE_PATTERNS = (
    re.compile(r"^本版为.*引擎.*$"),
    re.compile(r"^配音由本地.*生成.*$"),
    re.compile(r"^自制资讯播报.*$"),
    re.compile(r".*(Qwen3-TTS|克隆音色|报刊引擎).*"),
)


def log(message: str) -> None:
    print(f"[xhs] {message}", flush=True)


def adapt_title(raw_title: str, max_len: int = XHS_MAX_TITLE_LEN) -> tuple[str, bool]:
    """小红书标题上限 20 字；超长时优先简写日期与按分隔符压缩，并标记是否已压缩。"""
    t = re.sub(r"\s+", " ", raw_title).strip()
    if len(t) <= max_len:
        return t, False
    compact = re.sub(r"^AI快讯·?(\d{1,2})月(\d{1,2})日[:：]?", r"\1.\2 AI快讯:", t, count=1)
    if compact == t:
        compact = re.sub(r"·?(\d{1,2})月(\d{1,2})日[:：]?", r"\1.\2:", t, count=1)
    if len(compact) <= max_len:
        return compact, True
    for cand in (compact, t):
        for sep in ("×", "，", ",", "｜", "|", "；", ";"):
            if sep in cand:
                head = cand.split(sep, 1)[0].strip()
                if 6 <= len(head) <= max_len:
                    return head, True
    shorter = re.sub(r"^(\d{1,2}\.\d{1,2})\s*AI快讯:", r"\1 AI:", compact)
    if "×" in shorter:
        head = shorter.split("×", 1)[0].strip()
        if 6 <= len(head) <= max_len:
            return head, True
    return compact[:max_len].rstrip("：:，,、 "), True


def strip_automation_boilerplate(raw_desc: str) -> str:
    """过滤易触发「AI 托管发文」判定的工程化/合成音色尾注行，保留新闻正文与来源说明。"""
    kept_lines: list[str] = []
    for line in raw_desc.splitlines():
        s = line.strip()
        if any(pat.match(s) for pat in _XHS_BOT_LINE_PATTERNS):
            continue
        kept_lines.append(line.rstrip())
    cleaned = "\n".join(kept_lines).strip()
    return re.sub(r"\n{3,}", "\n\n", cleaned)


def adapt_desc(
    raw_desc: str,
    full_title: str,
    title_truncated: bool,
    *,
    strip_boilerplate: bool = True,
) -> str:
    """标题被压缩时把完整标题补到正文首行，并去除技术尾注，限制在 1000 字以内。"""
    body = strip_automation_boilerplate(raw_desc) if strip_boilerplate else raw_desc.strip()
    if title_truncated and full_title.strip() and full_title.strip() not in body:
        body = f"{full_title.strip()}\n\n{body}" if body else full_title.strip()
    if len(body) > XHS_MAX_DESC_LEN:
        body = body[: XHS_MAX_DESC_LEN - 1].rstrip() + "…"
    return body


def adapt_tags(raw_tags: str) -> str:
    parts = [t.strip().lstrip("#") for t in re.split(r"[,，\s]+", raw_tags) if t.strip()]
    dedup: list[str] = []
    for p in parts:
        if p and p not in dedup:
            dedup.append(p)
    return ",".join(dedup[:XHS_MAX_TAGS])



def build_parser():
    ap = argparse.ArgumentParser(description="共享 Ego Lite 小红书投稿")
    ap.add_argument("--account", default="default", choices=["default"])
    ap.add_argument("--video", required=True, type=Path)
    ap.add_argument("--title", required=True)
    ap.add_argument("--tags", default="AI快讯,人工智能")
    ap.add_argument("--desc-file", type=Path)
    ap.add_argument("--desc", default="")
    ap.add_argument("--cover", help="日更链传入的封面路径，当前由平台自动选帧")
    modes = ap.add_mutually_exclusive_group()
    for flag, mode in [("--draft","draft"), ("--prepare-only","prepare"), ("--publish","publish")]:
        modes.add_argument(flag, dest="submit_mode", action="store_const", const=mode)
    ap.set_defaults(submit_mode="draft")
    return ap
