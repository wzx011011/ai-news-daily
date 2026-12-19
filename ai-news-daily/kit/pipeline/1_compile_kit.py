#!/usr/bin/env python3
"""Step 0-Compile: 纯代码总编导演器 (1_compile_kit.py)。

把极简草稿 (llm_draft.json) 与预抓网页区块 (prefetched_topics.json) 合成完整 v3 storyboard.json：
  1. 统一组装 meta（封面/片尾），确保正文绝不重复结尾口播。
  2. 将 beats[] 映射为 subScenes[]，自动按需补齐 【】 高亮词与 highlightWord。
  3. 依据预抓区块精确把 block 编号 (B1..B16) 映射为百分比高亮坐标与 triggerBy；
     若草稿选错编号则自动顺延选用有效区块，杜绝越界或空锁框。
  4. 无网页抓图时按「防同质化轮转」自动挑选视觉卡片 (metric-hero / repo-card / bar-chart /
     timeline-flow / comparison-table / quote-card)，且 metric-hero 不编造假 trend。
"""

import argparse
import json
import re
from pathlib import Path
from urllib.parse import urlparse

OUTRO_PAT = re.compile(
    r"[，,。！!？?\s]*今天的\s*A\s*I\s*快讯就到这里[，,。！!？?\s]*我们明天见[，,。！!？?\s]*$",
    re.IGNORECASE,
)
CARD_ROTATION = ["repo-card", "metric-hero", "timeline-flow", "quote-card", "bar-chart", "comparison-table"]


def extract_trigger_token(block_text: str, say_text: str, fallback: str) -> str:
    clean_say = re.sub(r"[【】]", "", say_text or "")
    # Prefer English/multi-digit entities present in both block text and spoken text
    tokens = re.findall(r"[A-Za-z][A-Za-z0-9.-]{2,}|(?<!第)\d+(?:\.\d+)?%|\b\d{2,}\b", clean_say)
    blk_low = (block_text or "").lower()
    for tok in tokens:
        if tok.lower() in blk_low:
            return tok
    # Next prefer 【bracketed】 phrases in narration
    m = re.search(r"【([^】]{2,16})】", say_text or "")
    if m:
        return m.group(1)
    return fallback


def _extract_subscene_clauses(beat: dict, item: dict) -> list[str]:
    """Extract clean, untruncated clauses strictly from THIS beat/subScene (never other beats)."""
    raw = str(beat.get("say") or beat.get("narration") or beat.get("pointText") or item.get("summary") or "").strip()
    raw = re.sub(r"[【】]", "", raw)
    # Strip spoken ordinal lead like "第一条来看，...。" so card rows focus on core facts
    raw = re.sub(r"^第[一二三四五六七八九十\d]+条来看[，,]\s*[^。！？!?]+[。！？!?]\s*", "", raw).strip()
    if not raw:
        raw = str(beat.get("pointText") or item.get("headline") or "").strip()
    parts = [p.strip(" 。；;，,") for p in re.split(r"[。！？；;]+", raw) if len(p.strip(" 。；;，,")) >= 6]
    if len(parts) <= 1 and raw:
        # Split on comma only if clauses remain informative and non-fragmented
        cparts = [p.strip(" 。；;，,") for p in re.split(r"[，,]+", raw) if len(p.strip(" 。；;，,")) >= 8]
        if len(cparts) >= 2:
            parts = cparts
    return parts[:3] or ([raw] if raw else [item.get("headline", "")])


def make_fallback_visual(topic: dict, item: dict, beat: dict, last_code_card_type: str, s_idx: int = 0) -> tuple[dict, str]:
    source = topic.get("source") or f"来源：{urlparse(topic.get('url', '')).netloc or item.get('category', '公开报道')}"
    raw_type = (beat.get("cardType") or (topic.get("cardType") if s_idx == 0 else "") or "").strip()
    raw_data = beat.get("cardData") or (topic.get("cardData") if s_idx == 0 else {}) or {}

    if s_idx == 0 and isinstance(topic.get("visual"), dict) and topic["visual"].get("type"):
        vis = dict(topic["visual"])
        vis.setdefault("source", source)
        return vis, vis["type"]

    sub_metric = str(raw_data.get("value") or beat.get("bigMetric") or (item.get("bigMetric") if s_idx == 0 else "") or "").strip()
    has_numeric_metric = isinstance(raw_data.get("value"), (int, float)) or bool(re.search(r"\d", sub_metric))
    sub_clauses = _extract_subscene_clauses(beat, item)
    sub_desc = beat.get("pointText") or "；".join(sub_clauses)

    chosen = raw_type if raw_type and raw_type != last_code_card_type else ""
    if not chosen:
        for cand in CARD_ROTATION:
            if cand == last_code_card_type:
                continue
            if cand == "metric-hero" and not has_numeric_metric:
                continue
            if cand == "bar-chart" and not (isinstance(raw_data.get("bars"), list) and raw_data["bars"]):
                continue
            if cand == "comparison-table" and not (raw_data.get("columns") and raw_data.get("rows")):
                continue
            chosen = cand
            break
    if not chosen:
        chosen = "quote-card" if last_code_card_type != "quote-card" else "repo-card"

    if chosen == "metric-hero":
        raw_metric = sub_metric
        # 日期型指标 (如 12.23 退役 / 11.24) 直接静态展示，避免浮点小数截断与从 0 递增的违和感
        date_m = re.match(r"^(\d{1,2}\.\d{1,2})(?:\s*(.*))$", raw_metric)
        if date_m and not isinstance(raw_data.get("value"), (int, float)):
            return {
                "type": "metric-hero",
                "source": source,
                "badge": raw_data.get("badge") or (item.get("category") or "KEY METRIC").upper(),
                "staticValue": date_m.group(1),
                "prefix": raw_data.get("prefix", ""),
                "suffix": raw_data.get("suffix", f" {date_m.group(2)}".rstrip() if date_m.group(2) else ""),
                "title": raw_data.get("title") or item.get("headline", ""),
                "subtitle": raw_data.get("subtitle") or sub_desc,
            }, "metric-hero"

        val_m = re.search(r"([<>≤≥$]?)(\d+(?:\.\d+)?)\s*([^\d\s]{0,8})", raw_metric)
        val_num = float(val_m.group(2)) if val_m else 0
        if isinstance(val_num, float) and val_num.is_integer():
            val_num = int(val_num)
        suf_raw = val_m.group(3) if val_m else ""
        suf_fmt = raw_data.get("suffix", f" {suf_raw}" if suf_raw and not suf_raw.startswith(("%", " ")) else suf_raw)
        return {
            "type": "metric-hero",
            "source": source,
            "badge": raw_data.get("badge") or (item.get("category") or "KEY METRIC").upper(),
            "value": raw_data.get("value") if isinstance(raw_data.get("value"), (int, float)) else val_num,
            "prefix": raw_data.get("prefix", val_m.group(1) if val_m else ""),
            "suffix": suf_fmt,
            "title": raw_data.get("title") or item.get("headline", ""),
            "subtitle": raw_data.get("subtitle") or sub_desc,
        }, "metric-hero"

    if chosen == "repo-card":
        rows = raw_data.get("rows") or sub_clauses
        return {
            "type": "repo-card",
            "source": source,
            "badge": raw_data.get("badge") or item.get("category", "HIGHLIGHT"),
            "title": raw_data.get("title") or item.get("headline", ""),
            "subtitle": raw_data.get("subtitle") or beat.get("bigMetricLabel") or item.get("bigMetricLabel", ""),
            "rows": rows,
        }, "repo-card"

    if chosen == "timeline-flow":
        steps = raw_data.get("steps")
        if not steps:
            steps = [
                {"step": f"{i + 1:02d}", "title": f"重点 {i + 1}", "desc": cl}
                for i, cl in enumerate(sub_clauses[:3]) if cl
            ]
        return {
            "type": "timeline-flow",
            "source": source,
            "badge": raw_data.get("badge") or "TIMELINE",
            "title": raw_data.get("title") or item.get("headline", ""),
            "subtitle": raw_data.get("subtitle") or "关键脉络拆解",
            "steps": steps,
        }, "timeline-flow"

    if chosen == "bar-chart" and isinstance(raw_data.get("bars"), list) and raw_data["bars"]:
        return {
            "type": "bar-chart",
            "source": source,
            "badge": raw_data.get("badge") or "DATA BENCHMARK",
            "title": raw_data.get("title") or item.get("headline", ""),
            "subtitle": raw_data.get("subtitle") or item.get("bigMetricLabel", ""),
            "unit": raw_data.get("unit", "%"),
            "bars": raw_data["bars"],
        }, "bar-chart"

    if chosen == "comparison-table" and raw_data.get("columns") and raw_data.get("rows"):
        return {
            "type": "comparison-table",
            "source": source,
            "badge": raw_data.get("badge") or "SPEC COMPARISON",
            "title": raw_data.get("title") or item.get("headline", ""),
            "subtitle": raw_data.get("subtitle") or "",
            "columns": raw_data["columns"],
            "rows": raw_data["rows"],
        }, "comparison-table"

    # Quote card fallback (clean attribution + no empty takeaway)
    q_vis = {
        "type": "quote-card",
        "source": source,
        "badge": raw_data.get("badge") or "EDITORIAL BRIEF",
        "quote": raw_data.get("quote") or sub_desc or item.get("headline"),
        "attribution": raw_data.get("attribution") or source.replace("来源：", ""),
    }
    if raw_data.get("author"):
        q_vis["author"] = raw_data["author"]
    if raw_data.get("handle"):
        q_vis["handle"] = raw_data["handle"]
    if isinstance(raw_data.get("metrics"), list) and raw_data["metrics"]:
        q_vis["metrics"] = raw_data["metrics"]
    if raw_data.get("takeaway"):
        q_vis["takeaway"] = raw_data["takeaway"]
    return q_vis, "quote-card"


def compile_storyboard(prefetched_data: dict, draft_data: dict, date_str: str = "", edition: str = "") -> dict:
    raw_meta = prefetched_data.get("meta") or {}
    draft_meta = draft_data.get("meta") or {}
    topics = {str(t.get("id") or f"{i + 1:02d}"): t for i, t in enumerate(prefetched_data.get("topics") or [])}

    final_date = date_str or draft_meta.get("date") or raw_meta.get("date") or ""
    final_edition = edition or draft_meta.get("edition") or raw_meta.get("edition") or (
        f"Vol.{final_date.replace('.', '')[-4:]}" if final_date else "Vol.01"
    )

    out_meta = {
        "brand": draft_meta.get("brand") or raw_meta.get("brand") or "AI 快讯",
        "edition": final_edition,
        "date": final_date,
        "theme": draft_meta.get("theme") or raw_meta.get("theme") or "red",
        "coverKicker": draft_meta.get("coverKicker") or raw_meta.get("coverKicker") or "AI DAILY EDITORIAL BRIEFING",
        "coverTitle": draft_meta.get("coverTitle") or raw_meta.get("coverTitle") or "今日 AI 快讯",
        "coverSubtitle": draft_meta.get("coverSubtitle") or raw_meta.get("coverSubtitle") or "",
        "coverNarration": OUTRO_PAT.sub("", draft_meta.get("coverNarration") or "").strip(),
        "outroTitle": draft_meta.get("outroTitle") or f"今日 {len(draft_data.get('items', []))} 条速览回顾",
        "outroSubtitle": draft_meta.get("outroSubtitle") or "原文核验 · 报刊杂志风网页逐帧引擎",
        "outroNarration": draft_meta.get("outroNarration") or "今天的 AI 快讯就到这里，我们明天见。",
    }

    compiled_items = []
    last_code_card_type = ""

    for idx, d_item in enumerate(draft_data.get("items") or [], start=1):
        tid = str(d_item.get("id") or f"{idx:02d}")
        topic = topics.get(tid, {})
        pf = topic.get("prefetched") or {}
        blocks_by_id = {b["id"]: b for b in (pf.get("blocks") or [])}
        all_blocks = pf.get("blocks") or []

        headline = d_item.get("headline") or topic.get("headline") or topic.get("title") or f"新闻 {tid}"
        hl_word = d_item.get("highlightWord") or topic.get("highlightWord") or ""
        if not hl_word or hl_word not in headline:
            hl_word = headline[-min(6, len(headline)):]

        beats = d_item.get("beats") or [{
            "tag": "KEY FACT",
            "pointText": d_item.get("summary") or headline,
            "say": d_item.get("summary") or headline,
            "block": all_blocks[0]["id"] if all_blocks else "",
            "label": f"原文焦点：{hl_word}",
        }]

        # Group into max 2 subScenes if draft produced >2 beats
        sub_scenes = []
        if len(beats) <= 2:
            groups = [[b] for b in beats]
        else:
            mid = (len(beats) + 1) // 2
            groups = [beats[:mid], beats[mid:]]

        total_subs = len(groups)
        for s_idx, grp in enumerate(groups):
            first_b = grp[0]
            say_joined = " ".join(OUTRO_PAT.sub("", (b.get("say") or b.get("pointText") or "")).strip() for b in grp).strip()
            point_text = first_b.get("pointText") or re.sub(r"[【】]", "", say_joined)[:80]

            # Resolve visual: use prefetched web evidence on primary subScene when available
            visual = None
            mode = pf.get("mode")
            has_body_blocks = any(b.get("kind") != "heading" for b in all_blocks)
            use_evidence_img = (s_idx == 0 and mode == "evidence-image" and pf.get("assetPath") and all_blocks and has_body_blocks and not first_b.get("preferCard"))
            if use_evidence_img:
                highlights = []
                used_ids = set()
                explicit_anchors = [a for b in grp for a in (b.get("anchors") or [])]
                if not explicit_anchors and isinstance(topic.get("anchors"), list):
                    explicit_anchors = list(topic["anchors"])

                if explicit_anchors:
                    for a in explicit_anchors:
                        bid = str(a.get("block") or "").strip()
                        blk = blocks_by_id.get(bid) if bid else None
                        if not blk:
                            md = str(a.get("matchDom") or a.get("keyword") or "").strip().lower()
                            if md:
                                blk = next(
                                    (cand for cand in all_blocks if cand["id"] not in used_ids and md in (cand.get("text") or "").lower()),
                                    None,
                                ) or next(
                                    (cand for cand in all_blocks if md in (cand.get("text") or "").lower()),
                                    None,
                                )
                        if not blk:
                            blk = next((cand for cand in all_blocks if cand["id"] not in used_ids), all_blocks[0])
                        used_ids.add(blk["id"])
                        trig = str(a.get("triggerBy") or "").strip() or extract_trigger_token(blk["text"], say_joined, hl_word)
                        highlights.append({
                            "x": blk["x"],
                            "y": blk["y"],
                            "w": blk["w"],
                            "h": blk["h"],
                            "blockId": blk["id"],
                            "keyword": blk["text"][:32],
                            "triggerBy": trig,
                            "label": str(a.get("label") or f"原文焦点：{trig}").strip(),
                            "beatIndex": len(highlights),
                        })
                else:
                    for b in grp:
                        bid = str(b.get("block") or "").strip()
                        blk = blocks_by_id.get(bid)
                        if not blk:
                            # Pick next unused valid block as deterministic fallback
                            blk = next((cand for cand in all_blocks if cand["id"] not in used_ids), all_blocks[0])
                        used_ids.add(blk["id"])
                        trig = extract_trigger_token(blk["text"], b.get("say") or say_joined, hl_word)
                        highlights.append({
                            "x": blk["x"],
                            "y": blk["y"],
                            "w": blk["w"],
                            "h": blk["h"],
                            "blockId": blk["id"],
                            "keyword": blk["text"][:32],
                            "triggerBy": trig,
                            "label": b.get("label") or f"原文焦点：{trig}",
                            "beatIndex": len(highlights),
                        })
                visual = {
                    "type": "evidence-image",
                    "src": pf["assetPath"],
                    "source": topic.get("source") or f"来源：{pf.get('domain') or topic.get('url', '')}",
                    "domain": pf.get("domain") or "",
                    "pageTitle": pf.get("pageTitle") or headline,
                    "natW": pf.get("captureW") or 1280,
                    "natH": pf.get("captureH") or 920,
                    "highlights": highlights,
                }
            elif s_idx == 0 and mode == "editorial-clip" and pf.get("assetPath"):
                visual = {
                    "type": "editorial-clip",
                    "src": pf["assetPath"],
                    "source": topic.get("source") or f"来源：{pf.get('domain', '')}",
                    "site": pf.get("site") or pf.get("domain") or "PRESS CLIP",
                    "title": headline,
                    "excerpt": point_text or pf.get("ogDesc") or "",
                }
            elif s_idx == 0 and mode == "video" and pf.get("assetPath"):
                visual = {
                    "type": "video",
                    "src": pf["assetPath"],
                    "source": topic.get("source") or f"来源：{pf.get('domain', '')}",
                    "domain": pf.get("domain") or "SOURCE VIDEO",
                    "badge": "SOURCE VIDEO",
                }
            else:
                visual, last_code_card_type = make_fallback_visual(topic, d_item, first_b, last_code_card_type, s_idx=s_idx)

            sub_scenes.append({
                "tag": first_b.get("tag") or ("KEY FACT" if s_idx == 0 else "SIGNIFICANCE"),
                "keyFigure": str(first_b.get("bigMetric") or (d_item.get("bigMetric") if s_idx == 0 else hl_word) or hl_word),
                "keyFigureUnit": str(first_b.get("bigMetricLabel") or (d_item.get("bigMetricLabel") if s_idx == 0 else d_item.get("category", "")) or ""),
                "pointLabel": f"POINT {s_idx + 1} / {total_subs}",
                "pointText": point_text,
                "narration": say_joined,
                "visual": visual,
            })

        compiled_items.append({
            "id": tid,
            "category": d_item.get("category") or topic.get("category") or "AI 快讯",
            "categoryColor": d_item.get("categoryColor") or topic.get("categoryColor") or "accent",
            "headline": headline,
            "highlightWord": hl_word,
            "summary": d_item.get("summary") or topic.get("summary") or "",
            "subScenes": sub_scenes,
        })

    return {"meta": out_meta, "items": compiled_items}


def main() -> None:
    ap = argparse.ArgumentParser(description="纯代码总编：将草稿与预抓区块合成为标准 v3 storyboard.json")
    ap.add_argument("--prefetched", required=True)
    ap.add_argument("--draft", required=True)
    ap.add_argument("--output", required=True)
    ap.add_argument("--date", default="")
    ap.add_argument("--edition", default="")
    args = ap.parse_args()

    prefetched = json.loads(Path(args.prefetched).resolve().read_text(encoding="utf-8"))
    draft = json.loads(Path(args.draft).resolve().read_text(encoding="utf-8"))
    sb = compile_storyboard(prefetched, draft, date_str=args.date, edition=args.edition)

    out_path = Path(args.output).resolve()
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(sb, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[Step 0-Compile 完成] 合成标准分镜 ({len(sb['items'])} 条) -> {out_path}")


if __name__ == "__main__":
    main()
