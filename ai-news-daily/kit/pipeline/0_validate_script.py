#!/usr/bin/env python3
"""Step 0a: Preflight Script Validator & Auto-Normalizer (v3).

Checks & auto-repairs common schema mismatches BEFORE TTS / rendering:
  1. Strips duplicate trailing outro sign-off from body items when meta.outroNarration exists.
  2. Ensures highlightWord matches a substring inside headline (fuzzy fallback if not).
  3. Normalizes evidence.anchors (supports legacy focusKeywords shorthand).
  4. Auto-marks standout bar & unit (%) in bar-chart when omitted.
  5. Auto-annotates key numbers / entities with 【】 in narration if none exist.
"""

import argparse
import copy
import json
import re
from pathlib import Path


OUTRO_DUP_RE = re.compile(
    r"[，,。！!？?\s]*今天的\s*A\s*I\s*快讯就到这里[，,。！!？?\s]*我们明天见[，,。！!？?\s]*$",
    re.IGNORECASE,
)


def strip_duplicate_outro(narr: str, outro_narr: str) -> tuple[str, bool]:
    if not narr or not outro_narr:
        return narr, False
    cleaned = OUTRO_DUP_RE.sub("", narr).strip()
    if cleaned != narr.strip():
        if cleaned and cleaned[-1] not in "。！？!?":
            cleaned += "。"
        return cleaned, True
    return narr, False


def best_highlight_in_headline(headline: str, hl: str) -> str:
    if not headline:
        return ""
    if hl and hl in headline:
        return hl
    if hl:
        tokens = re.findall(r"[A-Za-z0-9._%+<>-]+|[\u4e00-\u9fff]{2,}", hl)
        for tok in sorted(tokens, key=len, reverse=True):
            if len(tok) >= 2 and tok in headline:
                return tok
    m = re.search(r"(?<![A-Za-z])([<>≤≥$]?\d+(?:\.\d+)?\s*(?:%|万行|万次|亿|万|倍|周|种语言|GB|TB|TOPS|km))", headline)
    if m:
        return m.group(1).strip()
    for sep in (":", "："):
        if sep in headline:
            tail = headline.split(sep, 1)[1].strip()
            if 2 <= len(tail) <= 14:
                return tail
    parts = [p.strip() for p in re.split(r"[，,：:·\s]+", headline) if p.strip()]
    if len(parts) >= 2:
        cand = " ".join(parts[-2:]) if all(p.isascii() for p in parts[-2:]) else parts[-1]
        if cand in headline and len(cand) >= 2:
            return cand
    return headline[-min(4, len(headline)):]


def auto_bracket_keywords(text: str) -> str:
    if not text or "【" in text:
        return text
    patterns = [
        r"(?<!【)(\d+(?:\.\d+)?(?:\s*(?:%|亿|万行|万次|万|倍|周|种语言|类行为|个|GB|TB|B|M|美元|亿元)))",
        r"(?<!【)(GPT-\d+(?:\.\d+)?(?:\s+(?:Sol|Astra|Luna))?|Claude\s+[A-Z][a-z]+|Google\s+Wallet|Connected\s+Apps|AI\s+Mode|Agentic\s+AI|Hy-MT\d*|OpenAI|Anthropic|SpaceX|Nvidia|Grok|DeepSeek|Qwen\d*(?:\.\d+)?|Gemini|FCA|只读授权|强制金融授权|全责)",
    ]
    count = 0
    out = text
    for pat in patterns:
        def repl(m):
            nonlocal count
            if count >= 2:
                return m.group(0)
            tok = m.group(1)
            if "【" in tok or "】" in tok:
                return m.group(0)
            count += 1
            return f"【{tok}】"
        out = re.sub(pat, repl, out)
        if count >= 2:
            break
    return out


def validate_and_normalize(sb: dict, auto_highlight: bool = True) -> tuple[dict, list[str]]:
    data = copy.deepcopy(sb)
    notes: list[str] = []

    meta = data.setdefault("meta", {})
    meta.setdefault("brand", "AI 快讯")
    meta.setdefault("theme", "red")
    outro_narr = meta.get("outroNarration", "")

    if auto_highlight and meta.get("coverNarration"):
        meta["coverNarration"] = auto_bracket_keywords(meta["coverNarration"])
    if auto_highlight and outro_narr:
        meta["outroNarration"] = auto_bracket_keywords(outro_narr)

    items = data.get("items", [])
    if not items:
        raise ValueError("剧本 items 为空，无法渲染")

    for idx, item in enumerate(items, start=1):
        item.setdefault("id", f"{idx:02d}")
        headline = item.get("headline", "")
        old_hl = item.get("highlightWord", "")
        new_hl = best_highlight_in_headline(headline, old_hl)
        if old_hl and old_hl != new_hl:
            notes.append(f"Item {item['id']}: highlightWord '{old_hl}' 未出现在 headline 中 -> 自动修正为 '{new_hl}'")
        item["highlightWord"] = new_hl

        subs = item.get("subScenes", [])
        if not subs:
            raise ValueError(f"Item {item['id']} 缺少 subScenes")

        for j, sub in enumerate(subs, start=1):
            narr = sub.get("narration") or sub.get("pointText") or ""
            narr, stripped_outro = strip_duplicate_outro(narr, outro_narr)
            if stripped_outro:
                notes.append(f"Item {item['id']} sub {j}: 自动移除正文末尾与 outro 重复的结束语")
            if auto_highlight:
                narr = auto_bracket_keywords(narr)
            sub["narration"] = narr

            # Normalize evidence anchors if legacy focusKeywords is used
            ev = sub.get("evidence") or (item.get("evidence") if j == 1 else None)
            if isinstance(ev, dict) and not ev.get("anchors") and ev.get("focusKeywords"):
                ev["anchors"] = [
                    {"matchDom": kw, "triggerBy": kw, "label": f"原文焦点：{kw}"}
                    for kw in ev["focusKeywords"] if kw
                ]
                sub["evidence"] = ev

            vis = sub.get("visual") or {}
            vtype = vis.get("type", "quote-card")
            if vtype == "bar-chart":
                bars = vis.get("bars", [])
                if bars and not any(b.get("highlight") for b in bars):
                    title_s = (vis.get("title") or "") + (vis.get("subtitle") or "")
                    if any(k in title_s for k in ("降至", "防御", "降低", "攻击成功率")):
                        bars[-1]["highlight"] = True
                    else:
                        best_i = max(range(len(bars)), key=lambda k: float(bars[k].get("value") or 0))
                        bars[best_i]["highlight"] = True
                    notes.append(f"Item {item['id']} sub {j}: bar-chart 自动标记重点高亮柱")
                if "unit" not in vis:
                    title_s = (vis.get("title") or "") + (vis.get("subtitle") or "")
                    if any(k in title_s for k in ("%", "率", "占比")):
                        vis["unit"] = "%"

            sub["visual"] = vis

    return data, notes


def main() -> None:
    ap = argparse.ArgumentParser(description="剧本预检与字段规范化 (v3)")
    ap.add_argument("--input", required=True)
    ap.add_argument("--output", required=True)
    ap.add_argument("--no-auto-highlight", action="store_true")
    args = ap.parse_args()

    sb = json.loads(Path(args.input).read_text(encoding="utf-8"))
    fixed, notes = validate_and_normalize(sb, auto_highlight=not args.no_auto_highlight)

    out_path = Path(args.output)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(fixed, ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"[Step 0a 预检通过] 共 {len(fixed['items'])} 条新闻 -> {out_path}")
    for n in notes:
        print(f"  [自动修复] {n}")


if __name__ == "__main__":
    main()
