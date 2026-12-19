# -*- coding: utf-8 -*-
"""AIHOT 24h 每日快讯候选池拉取与原文正文预抓脚本。

衔接上游 weekly-report 自建 AIHOT (:3000) 只读接口，自动完成：
1. 探活 + 翻页拉取 /api/v1/items（含 gzip 解压）及 /api/v1/hot-topics 热点聚类；
2. 按 id 与归一化原文 URL 去重；
3. 按「SOTA 优先」信号桶（sota_changelog / github_hot / ai_media / video_social）
   结合配额保障、AIHOT 评分/精选、热点聚类与时效性进行排序筛池；
4. 并发预抓候选原文页面，提取干净正文片段与页面发布日期（JSON-LD / meta / <time> / URL），
   单条遇反爬/超时/非 HTML 优雅降级保留 AIHOT 摘要与精选理由；
5. 原子输出结构化候选池 JSON 与配套 Markdown 审校简报，供大模型单次审校产出
   raw-topics-MMDD.json（衔接 work/kit_daily_chain.py）或 kinetic_demo/content/ai-news-MMDD.json。

纯 Python 3 标准库实现，零第三方依赖，跨平台可用。

用法示例:
  python3 src/fetch_aihot_candidates.py
  python3 src/fetch_aihot_candidates.py --date 1202 --limit 25 --window 24h
  python3 src/fetch_aihot_candidates.py --no-fetch-body --output /tmp/candidates.json
  AIHOT_API_BASE=https://hot.5945.top python3 src/fetch_aihot_candidates.py --limit 30
"""
from __future__ import annotations

import argparse
import concurrent.futures
import datetime as dt
import gzip
import html
import json
import os
import re
import socket
import sys
import urllib.error
import urllib.parse
import urllib.request
import zlib
from collections import Counter
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_API_BASE = "https://hot.5945.top"
API_USER_AGENT = "ai-news-daily/1.0"
PAGE_USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)

BUCKET_SOTA = "sota_changelog"
BUCKET_GITHUB = "github_hot"
BUCKET_AI_MEDIA = "ai_media"
BUCKET_VIDEO_SOCIAL = "video_social"

VIDEO_SOCIAL_SOURCES = frozenset({
    "B站综合热门",
    "B站本周AI新视频",
    "B站视频剪辑教程",
    "抖音热搜",
})

OFFICIAL_LAB_KEYWORDS = (
    "openai",
    "anthropic",
    "google deepmind",
    "google research",
    "google ai",
    "meta ai",
    "github blog",
    "hugging face",
    "deepseek",
    "qwen",
    "mistral",
    "xai",
    "nvidia",
    "berkeley ai research",
    "microsoft research",
)

BUCKET_WEIGHTS: dict[str, float] = {
    BUCKET_SOTA: 60.0,
    BUCKET_GITHUB: 40.0,
    BUCKET_AI_MEDIA: 10.0,
    BUCKET_VIDEO_SOCIAL: -5.0,
}

BUCKET_PRIORITY_ORDER: dict[str, int] = {
    BUCKET_SOTA: 4,
    BUCKET_GITHUB: 3,
    BUCKET_AI_MEDIA: 2,
    BUCKET_VIDEO_SOCIAL: 1,
}

BUCKET_LABELS: dict[str, str] = {
    BUCKET_SOTA: "SOTA 官方更新",
    BUCKET_GITHUB: "GitHub AI 爆款",
    BUCKET_AI_MEDIA: "AI 媒体/官方博客",
    BUCKET_VIDEO_SOCIAL: "视频/社媒热榜",
}

CATEGORY_WEIGHTS: dict[str, float] = {
    "ai-models": 6.0,
    "ai-products": 4.0,
    "industry": 2.0,
    "paper": 1.0,
    "tip": 0.0,
    "opinion": -1.0,
}

TRACKING_QUERY_KEYS = frozenset({
    "utm_source",
    "utm_medium",
    "utm_campaign",
    "utm_term",
    "utm_content",
    "utm_id",
    "ref",
    "ref_src",
    "source",
    "fbclid",
    "gclid",
    "mc_cid",
    "mc_eid",
    "spm",
    "vd_source",
    "share_source",
    "si",
})

ALLOWED_TEXT_CONTENT_TYPES = (
    "text/html",
    "application/xhtml+xml",
    "text/plain",
    "text/markdown",
    "application/xml",
    "text/xml",
)

BLOCKED_MARKERS = (
    "just a moment...",
    "cf-browser-verification",
    "attention required! | cloudflare",
    "enable javascript and cookies to continue",
    "verify you are human",
    "access denied",
    "please verify you are a human",
    "checking your browser before accessing",
    "px-captcha",
    "datadome",
)

MAX_PAGE_BYTES = 1_500_000
TZ_CN = dt.timezone(dt.timedelta(hours=8))


# ---------------------------------------------------------------------------
# 时间与日期工具
# ---------------------------------------------------------------------------


def parse_issue_date(date_arg: str | None, now: dt.datetime | None = None) -> dt.date:
    """解析 --date 参数，支持 YYYY-MM-DD / YYYYMMDD / MMDD，默认当前北京日期。"""
    ref = now or dt.datetime.now(TZ_CN)
    if ref.tzinfo is None:
        ref = ref.replace(tzinfo=TZ_CN)
    ref_cn = ref.astimezone(TZ_CN)
    if not date_arg:
        return ref_cn.date()

    raw = date_arg.strip()
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw):
        return dt.date.fromisoformat(raw)
    if re.fullmatch(r"\d{8}", raw):
        return dt.date(int(raw[:4]), int(raw[4:6]), int(raw[6:8]))
    if re.fullmatch(r"\d{4}", raw):
        month, day = int(raw[:2]), int(raw[2:4])
        return dt.date(ref_cn.year, month, day)
    raise ValueError(f"不支持的日期格式: {date_arg!r}，请使用 YYYY-MM-DD、YYYYMMDD 或 MMDD")


def parse_datetime_flexible(value: str | None) -> dt.datetime | None:
    """尽最大努力将 ISO-8601 / RFC-2822 / 常见日期字符串解析为带时区 datetime。"""
    if not value or not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None

    # 纯日期 YYYY-MM-DD
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        try:
            d = dt.date.fromisoformat(text)
            return dt.datetime(d.year, d.month, d.day, tzinfo=dt.timezone.utc)
        except ValueError:
            return None

    # ISO-8601 (含 Z / 毫秒 / 时区偏移)
    iso_candidate = text.replace("Z", "+00:00")
    iso_candidate = re.sub(r"([+-]\d{2})(\d{2})$", r"\1:\2", iso_candidate)
    try:
        parsed = dt.datetime.fromisoformat(iso_candidate)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=dt.timezone.utc)
        return parsed
    except ValueError:
        pass

    # RFC 2822 (如 Tue, 02 Dec 2026 12:30:00 GMT)
    try:
        parsed = parsedate_to_datetime(text)
        if parsed is not None:
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=dt.timezone.utc)
            return parsed
    except (TypeError, ValueError):
        pass

    # 文本中嵌入 YYYY-MM-DD 或 YYYY/MM/DD
    m = re.search(r"\b(20\d{2})[-/.](0?[1-9]|1[0-2])[-/.](0?[1-9]|[12]\d|3[01])\b", text)
    if m:
        try:
            return dt.datetime(
                int(m.group(1)), int(m.group(2)), int(m.group(3)),
                tzinfo=dt.timezone.utc,
            )
        except ValueError:
            return None

    # 英文月份如 "Dec 1, 2026" / "December 1, 2026"
    for fmt in ("%b %d, %Y", "%B %d, %Y", "%d %b %Y", "%d %B %Y"):
        try:
            parsed = dt.datetime.strptime(text[:30].strip(), fmt)
            return parsed.replace(tzinfo=dt.timezone.utc)
        except ValueError:
            continue
    return None


def to_cn_date_str(dt_obj: dt.datetime | None) -> str | None:
    if dt_obj is None:
        return None
    if dt_obj.tzinfo is None:
        dt_obj = dt_obj.replace(tzinfo=dt.timezone.utc)
    return dt_obj.astimezone(TZ_CN).date().isoformat()


# ---------------------------------------------------------------------------
# HTTP 请求与解压工具
# ---------------------------------------------------------------------------


def decompress_body(raw: bytes, content_encoding: str | None) -> bytes:
    """解压 gzip / deflate HTTP 响应体；兼容未声明头但实际为 gzip 魔数的情况。"""
    enc = (content_encoding or "").lower().strip()
    if "gzip" in enc or raw[:2] == b"\x1f\x8b":
        try:
            return gzip.decompress(raw)
        except OSError:
            return raw
    if "deflate" in enc:
        for wbits in (zlib.MAX_WBITS, -zlib.MAX_WBITS):
            try:
                return zlib.decompress(raw, wbits)
            except zlib.error:
                continue
    return raw


def http_get_json(url: str, timeout: float = 15.0) -> dict[str, Any]:
    """GET AIHOT JSON 接口，固定携带 gzip 与 ai-news-daily UA。"""
    req = urllib.request.Request(
        url,
        headers={
            "Accept": "application/json",
            "Accept-Encoding": "gzip",
            "User-Agent": API_USER_AGENT,
        },
        method="GET",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read()
        data = decompress_body(raw, resp.headers.get("Content-Encoding"))
        return json.loads(data.decode("utf-8"))


def fetch_health(api_base: str, timeout: float = 10.0) -> dict[str, Any]:
    url = f"{api_base.rstrip('/')}/api/health"
    return http_get_json(url, timeout=timeout)


def fetch_hot_topics(api_base: str, timeout: float = 15.0) -> list[dict[str, Any]]:
    url = f"{api_base.rstrip('/')}/api/v1/hot-topics"
    payload = http_get_json(url, timeout=timeout)
    items = payload.get("items")
    return items if isinstance(items, list) else []


def fetch_all_items(
    api_base: str,
    *,
    mode: str = "all",
    window: str = "24h",
    by: str = "timeline",
    page_size: int = 100,
    category: str | None = None,
    query: str | None = None,
    max_pages: int = 20,
    timeout: float = 15.0,
) -> tuple[list[dict[str, Any]], int]:
    """自动按 cursor 翻页拉取 /api/v1/items 全量结果。"""
    base = api_base.rstrip("/")
    page_size = max(1, min(100, int(page_size)))
    all_items: list[dict[str, Any]] = []
    seen_cursors: set[str] = set()
    cursor: str | None = None
    pages = 0

    while pages < max_pages:
        params: dict[str, Any] = {
            "mode": mode,
            "window": window,
            "by": by,
            "limit": page_size,
        }
        if category:
            params["category"] = category
        if query:
            params["q"] = query
        if cursor:
            params["cursor"] = cursor

        url = f"{base}/api/v1/items?{urllib.parse.urlencode(params)}"
        payload = http_get_json(url, timeout=timeout)
        pages += 1

        batch = payload.get("items")
        if isinstance(batch, list):
            all_items.extend(x for x in batch if isinstance(x, dict))

        page_info = payload.get("page") or {}
        has_more = bool(page_info.get("hasMore"))
        next_cursor = page_info.get("nextCursor")
        if not has_more or not next_cursor or next_cursor in seen_cursors:
            break
        seen_cursors.add(str(next_cursor))
        cursor = str(next_cursor)

    return all_items, pages


# ---------------------------------------------------------------------------
# 来源信号识别、URL 归一化、去重与 SOTA 优先排序
# ---------------------------------------------------------------------------


def classify_source_bucket(source_name: str | None) -> str:
    """按上游 AIHOT source.name 精确归入信号桶。"""
    name = (source_name or "").strip()
    if name.startswith("SOTA 更新 · "):
        return BUCKET_SOTA
    if name.startswith("GitHub AI 爆款 · "):
        return BUCKET_GITHUB
    if name in VIDEO_SOCIAL_SOURCES:
        return BUCKET_VIDEO_SOCIAL
    return BUCKET_AI_MEDIA


def is_official_lab_source(source_name: str | None) -> bool:
    low = (source_name or "").strip().lower()
    return any(kw in low for kw in OFFICIAL_LAB_KEYWORDS)


def normalize_url(url: str | None) -> str:
    """归一化原文 URL 用于去重：去 fragment、常见追踪参数、默认端口、末尾斜杠。"""
    if not url or not isinstance(url, str):
        return ""
    raw = url.strip()
    if not raw:
        return ""
    try:
        parts = urllib.parse.urlsplit(raw)
    except ValueError:
        return raw.lower()
    if not parts.scheme or not parts.netloc:
        return raw.lower()

    scheme = parts.scheme.lower()
    host = (parts.hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]
    port = parts.port
    if (scheme == "http" and port == 80) or (scheme == "https" and port == 443):
        port = None
    netloc = f"{host}:{port}" if port else host

    path = re.sub(r"/{2,}", "/", parts.path or "/")
    if path != "/" and path.endswith("/"):
        path = path[:-1]

    query_pairs = urllib.parse.parse_qsl(parts.query, keep_blank_values=False)
    filtered = sorted(
        (k, v)
        for k, v in query_pairs
        if k.lower() not in TRACKING_QUERY_KEYS and not k.lower().startswith("utm_")
    )
    query = urllib.parse.urlencode(filtered)
    return urllib.parse.urlunsplit((scheme, netloc, path, query, ""))


def _item_quality_key(item: dict[str, Any]) -> tuple[int, int, float, int]:
    """去重冲突时决定保留哪一条的比较键（越大越优先）。"""
    source_name = ((item.get("source") or {}).get("name") or "").strip()
    bucket = classify_source_bucket(source_name)
    return (
        BUCKET_PRIORITY_ORDER.get(bucket, 0),
        1 if item.get("selected") else 0,
        float(item.get("score") or 0),
        len((item.get("summary") or "")) + len((item.get("reason") or "")),
    )


def deduplicate_items(items: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], int]:
    """按 id 和归一化 links.original 去重，冲突时保留信号更强/质量更高条目。"""
    by_id: dict[str, dict[str, Any]] = {}
    id_order: list[str] = []
    removed = 0

    for item in items:
        item_id = str(item.get("id") or "").strip()
        if item_id:
            if item_id in by_id:
                removed += 1
                if _item_quality_key(item) > _item_quality_key(by_id[item_id]):
                    by_id[item_id] = item
                continue
            by_id[item_id] = item
            id_order.append(item_id)
        else:
            synthetic = f"__noid_{len(id_order)}"
            by_id[synthetic] = item
            id_order.append(synthetic)

    # 再按归一化 original URL 去重
    by_url: dict[str, int] = {}
    unique: list[dict[str, Any]] = []
    for key in id_order:
        item = by_id[key]
        orig_url = (item.get("links") or {}).get("original")
        norm = normalize_url(orig_url)
        if not norm:
            unique.append(item)
            continue
        if norm in by_url:
            removed += 1
            idx = by_url[norm]
            if _item_quality_key(item) > _item_quality_key(unique[idx]):
                unique[idx] = item
        else:
            by_url[norm] = len(unique)
            unique.append(item)

    return unique, removed


def build_hot_topic_index(
    hot_topics: list[dict[str, Any]],
) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    """建立 hot-topics 按 id 与归一化 URL 的快速索引。"""
    by_id: dict[str, dict[str, Any]] = {}
    by_url: dict[str, dict[str, Any]] = {}
    for idx, topic in enumerate(hot_topics, start=1):
        if not isinstance(topic, dict):
            continue
        info = {
            "rank": int(topic.get("rank") or idx),
            "source_count": int(topic.get("sourceCount") or 0),
            "participant_count": int(topic.get("participantCount") or 0),
            "source_names": list(topic.get("sourceNames") or []),
            "story_url": (topic.get("links") or {}).get("story"),
            "title": topic.get("title") or "",
        }
        tid = str(topic.get("id") or "").strip()
        if tid:
            by_id[tid] = info
        norm = normalize_url((topic.get("links") or {}).get("original"))
        if norm:
            by_url[norm] = info
    return by_id, by_url


def score_item(
    item: dict[str, Any],
    *,
    hot_by_id: dict[str, dict[str, Any]],
    hot_by_url: dict[str, dict[str, Any]],
    now: dt.datetime,
) -> tuple[str, float, dict[str, float], dict[str, Any] | None]:
    """计算单条候选的 SOTA 优先综合分与分数拆解。"""
    source_name = ((item.get("source") or {}).get("name") or "").strip()
    bucket = classify_source_bucket(source_name)

    aihot_score = float(item.get("score") or 0.0)
    bucket_bonus = BUCKET_WEIGHTS.get(bucket, 0.0)
    selected_bonus = 15.0 if item.get("selected") else 0.0
    category = (item.get("category") or "").strip()
    category_bonus = CATEGORY_WEIGHTS.get(category, 0.0)
    official_bonus = (
        5.0 if bucket == BUCKET_AI_MEDIA and is_official_lab_source(source_name) else 0.0
    )

    # 热点聚类匹配
    item_id = str(item.get("id") or "").strip()
    orig_url = (item.get("links") or {}).get("original")
    hot_info = hot_by_id.get(item_id) or hot_by_url.get(normalize_url(orig_url))
    hot_bonus = 0.0
    if hot_info:
        rank = max(1, int(hot_info.get("rank") or 10))
        src_cnt = max(0, int(hot_info.get("source_count") or 0))
        hot_bonus = round(10.0 + max(0, 11 - rank) * 0.6 + min(src_cnt, 5) * 1.5, 2)

    # 时效分（优先 24~36h 内的新鲜内容，明显早于 72h 的旧闻降权）
    pub_dt = parse_datetime_flexible(item.get("publishedAt")) or parse_datetime_flexible(
        item.get("discoveredAt")
    )
    freshness_bonus = 0.0
    if pub_dt is not None:
        ref = now if now.tzinfo else now.replace(tzinfo=dt.timezone.utc)
        age_hours = (ref.astimezone(dt.timezone.utc) - pub_dt.astimezone(dt.timezone.utc)).total_seconds() / 3600.0
        if age_hours < -24:
            freshness_bonus = 0.0
        elif age_hours <= 24:
            freshness_bonus = 6.0
        elif age_hours <= 36:
            freshness_bonus = 4.0
        elif age_hours <= 48:
            freshness_bonus = 1.0
        elif age_hours <= 72:
            freshness_bonus = -4.0
        else:
            freshness_bonus = -15.0

    total = round(
        aihot_score
        + bucket_bonus
        + selected_bonus
        + category_bonus
        + official_bonus
        + hot_bonus
        + freshness_bonus,
        2,
    )
    breakdown = {
        "aihot_score": round(aihot_score, 2),
        "bucket_bonus": bucket_bonus,
        "selected_bonus": selected_bonus,
        "category_bonus": category_bonus,
        "official_bonus": official_bonus,
        "hot_topic_bonus": hot_bonus,
        "freshness_bonus": freshness_bonus,
    }
    return bucket, total, breakdown, hot_info


def select_candidates(
    items: list[dict[str, Any]],
    *,
    hot_topics: list[dict[str, Any]],
    limit: int = 25,
    now: dt.datetime | None = None,
) -> tuple[list[dict[str, Any]], Counter[str]]:
    """按 SOTA 优先策略与桶配额保障筛出 Top-N 候选池。"""
    ref_now = now or dt.datetime.now(TZ_CN)
    hot_by_id, hot_by_url = build_hot_topic_index(hot_topics)

    scored: list[dict[str, Any]] = []
    bucket_counts_all: Counter[str] = Counter()

    for raw in items:
        bucket, total, breakdown, hot_info = score_item(
            raw, hot_by_id=hot_by_id, hot_by_url=hot_by_url, now=ref_now
        )
        bucket_counts_all[bucket] += 1
        scored.append({
            "raw": raw,
            "bucket": bucket,
            "rank_score": total,
            "score_breakdown": breakdown,
            "hot_topic": hot_info,
        })

    # 组内按综合分降序，同分按 AIHOT 原始 score、publishedAt 降序保证确定性
    def _sort_key(entry: dict[str, Any]) -> tuple[float, float, str, str]:
        raw = entry["raw"]
        return (
            entry["rank_score"],
            float(raw.get("score") or 0.0),
            str(raw.get("publishedAt") or raw.get("discoveredAt") or ""),
            str(raw.get("id") or ""),
        )

    by_bucket: dict[str, list[dict[str, Any]]] = {
        BUCKET_SOTA: [],
        BUCKET_GITHUB: [],
        BUCKET_AI_MEDIA: [],
        BUCKET_VIDEO_SOCIAL: [],
    }
    for entry in scored:
        by_bucket[entry["bucket"]].append(entry)
    for lst in by_bucket.values():
        lst.sort(key=_sort_key, reverse=True)

    limit = max(1, int(limit))
    picked: list[dict[str, Any]] = []
    picked_ids: set[int] = set()

    # 1) 保障 SOTA 官方 changelog 配额（至少保底 30%，最少 4 条，不超过 limit）
    sota_quota = min(len(by_bucket[BUCKET_SOTA]), limit, max(4, round(limit * 0.30)))
    for entry in by_bucket[BUCKET_SOTA][:sota_quota]:
        picked.append(entry)
        picked_ids.add(id(entry))

    # 2) 保障 GitHub AI 爆款配额（保底 20%，最少 3 条，不超过剩余额度）
    remaining_slots = max(0, limit - len(picked))
    gh_quota = min(len(by_bucket[BUCKET_GITHUB]), remaining_slots, max(3, round(limit * 0.20)))
    for entry in by_bucket[BUCKET_GITHUB][:gh_quota]:
        picked.append(entry)
        picked_ids.add(id(entry))

    # 3) 剩余槽位按综合分全局补足，适度限制 video_social 占比（除非总候选不足）
    social_cap = max(2, round(limit * 0.12))
    social_count = sum(1 for e in picked if e["bucket"] == BUCKET_VIDEO_SOCIAL)

    rest = [e for e in scored if id(e) not in picked_ids]
    rest.sort(key=_sort_key, reverse=True)

    deferred_social: list[dict[str, Any]] = []
    for entry in rest:
        if len(picked) >= limit:
            break
        if entry["bucket"] == BUCKET_VIDEO_SOCIAL and social_count >= social_cap:
            deferred_social.append(entry)
            continue
        picked.append(entry)
        picked_ids.add(id(entry))
        if entry["bucket"] == BUCKET_VIDEO_SOCIAL:
            social_count += 1

    # 若总量仍不满 limit，再用暂缓的 video_social 补齐
    for entry in deferred_social:
        if len(picked) >= limit:
            break
        picked.append(entry)
        picked_ids.add(id(entry))

    # 最终按综合分排序，并赋予全局 rank 与桶内 bucket_rank
    picked.sort(key=_sort_key, reverse=True)
    bucket_rank_counter: Counter[str] = Counter()
    results: list[dict[str, Any]] = []
    for idx, entry in enumerate(picked, start=1):
        b = entry["bucket"]
        bucket_rank_counter[b] += 1
        raw = entry["raw"]
        links = raw.get("links") or {}
        source_name = ((raw.get("source") or {}).get("name") or "").strip()
        results.append({
            "rank": idx,
            "bucket": b,
            "bucket_label": BUCKET_LABELS.get(b, b),
            "bucket_rank": bucket_rank_counter[b],
            "rank_score": entry["rank_score"],
            "score_breakdown": entry["score_breakdown"],
            "id": str(raw.get("id") or ""),
            "title": (raw.get("title") or "").strip(),
            "original_title": (raw.get("originalTitle") or "").strip(),
            "source_name": source_name,
            "category": raw.get("category"),
            "score": raw.get("score"),
            "selected": bool(raw.get("selected")),
            "summary": (raw.get("summary") or "").strip(),
            "reason": (raw.get("reason") or "").strip(),
            "original_url": (links.get("original") or "").strip(),
            "aihot_url": (links.get("aihot") or "").strip(),
            "published_at": raw.get("publishedAt"),
            "discovered_at": raw.get("discoveredAt"),
            "hot_topic": entry["hot_topic"],
        })

    return results, bucket_counts_all


# ---------------------------------------------------------------------------
# HTML 正文与发布日期提取（纯标准库 HTMLParser）
# ---------------------------------------------------------------------------


class _ArticleHTMLParser(HTMLParser):
    """提取 meta/time/json-ld 与干净正文段落。"""

    SKIP_TAGS = frozenset({
        "script", "style", "noscript", "svg", "nav", "footer",
        "aside", "form", "iframe", "template", "button", "select", "option",
    })
    BLOCK_TAGS = frozenset({
        "p", "h1", "h2", "h3", "h4", "li", "blockquote", "pre", "figcaption",
    })
    MAIN_TAGS = frozenset({"article", "main"})

    VOID_TAGS = frozenset({
        "area", "base", "br", "col", "embed", "hr", "img", "input",
        "link", "meta", "param", "source", "track", "wbr",
    })

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.meta_tags: list[dict[str, str]] = []
        self.time_tags: list[dict[str, str]] = []
        self.json_ld_blocks: list[str] = []
        self.title_parts: list[str] = []

        self.main_blocks: list[str] = []
        self.all_blocks: list[str] = []

        self._skip_depth = 0
        self._elem_depth = 0
        self._main_depths: list[int] = []
        self._in_title = False
        self._in_json_ld = False
        self._json_ld_buf: list[str] = []
        self._in_time = False
        self._time_attrs: dict[str, str] = {}
        self._time_text: list[str] = []

        self._block_stack: list[str] = []
        self._cur_block_parts: list[str] = []
        self._cur_block_in_main = False

    def _flush_block(self) -> None:
        if not self._cur_block_parts:
            return
        text = re.sub(r"\s+", " ", "".join(self._cur_block_parts)).strip()
        self._cur_block_parts.clear()
        if len(text) < 20:
            return
        if self._cur_block_in_main:
            self.main_blocks.append(text)
        self.all_blocks.append(text)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        attr_map = {k.lower(): (v or "").strip() for k, v in attrs if k}

        if tag == "meta":
            self.meta_tags.append(attr_map)
            return

        if tag not in self.VOID_TAGS:
            self._elem_depth += 1

        if tag == "script":
            stype = attr_map.get("type", "").lower()
            if "ld+json" in stype:
                self._in_json_ld = True
                self._json_ld_buf = []
            self._skip_depth += 1
            return

        if tag == "title" and self._skip_depth == 0:
            self._in_title = True

        if tag == "time" and self._skip_depth == 0:
            self._in_time = True
            self._time_attrs = attr_map
            self._time_text = []

        if tag in self.SKIP_TAGS:
            self._skip_depth += 1
            return

        if tag in self.MAIN_TAGS or attr_map.get("role", "").lower() == "main":
            self._main_depths.append(self._elem_depth)

        if self._skip_depth == 0 and tag in self.BLOCK_TAGS:
            self._flush_block()
            self._block_stack.append(tag)
            self._cur_block_in_main = bool(self._main_depths)

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()

        if tag == "script":
            if self._in_json_ld:
                raw_ld = "".join(self._json_ld_buf).strip()
                if raw_ld:
                    self.json_ld_blocks.append(raw_ld)
                self._in_json_ld = False
                self._json_ld_buf = []
            if self._skip_depth > 0:
                self._skip_depth -= 1
            if self._elem_depth > 0:
                self._elem_depth -= 1
            return

        if tag == "title":
            self._in_title = False

        if tag == "time" and self._in_time:
            info = dict(self._time_attrs)
            info["_text"] = re.sub(r"\s+", " ", "".join(self._time_text)).strip()
            info["_in_main"] = "1" if self._main_depths else "0"
            info["_blocks_before"] = str(len(self.main_blocks) if self._main_depths else len(self.all_blocks))
            self.time_tags.append(info)
            self._in_time = False
            self._time_attrs = {}
            self._time_text = []

        if tag in self.SKIP_TAGS:
            if self._skip_depth > 0:
                self._skip_depth -= 1
            if self._elem_depth > 0:
                self._elem_depth -= 1
            return

        if self._skip_depth == 0 and tag in self.BLOCK_TAGS:
            self._flush_block()
            if self._block_stack:
                self._block_stack.pop()

        while self._main_depths and self._main_depths[-1] >= self._elem_depth:
            self._main_depths.pop()

        if tag not in self.VOID_TAGS and self._elem_depth > 0:
            self._elem_depth -= 1

    def handle_data(self, data: str) -> None:
        if self._in_json_ld:
            self._json_ld_buf.append(data)
            return
        if self._skip_depth > 0:
            return
        if self._in_title:
            self.title_parts.append(data)
        if self._in_time:
            self._time_text.append(data)
        if self._block_stack:
            self._cur_block_parts.append(data)


def _iter_json_ld_dates(obj: Any) -> list[tuple[str, str]]:
    """递归从 JSON-LD 提取日期字段，返回 [(field_name, value), ...]。"""
    found: list[tuple[str, str]] = []
    if isinstance(obj, dict):
        for key in ("datePublished", "dateCreated", "uploadDate", "dateModified"):
            val = obj.get(key)
            if isinstance(val, str) and val.strip():
                found.append((key, val.strip()))
        for v in obj.values():
            if isinstance(v, (dict, list)):
                found.extend(_iter_json_ld_dates(v))
    elif isinstance(obj, list):
        for item in obj:
            found.extend(_iter_json_ld_dates(item))
    return found


def _extract_date_from_url(url: str | None) -> str | None:
    if not url:
        return None
    m = re.search(r"/(20\d{2})/(0[1-9]|1[0-2])/(0[1-9]|[12]\d|3[01])(?:/|$|\?)", url)
    if m:
        return f"{m.group(1)}-{m.group(2)}-{m.group(3)}"
    m2 = re.search(r"/(20\d{2})-(0[1-9]|1[0-2])-(0[1-9]|[12]\d|3[01])(?:/|-|_|$|\?)", url)
    if m2:
        return f"{m2.group(1)}-{m2.group(2)}-{m2.group(3)}"
    return None


def _extract_embedded_json_date(html_text: str) -> tuple[str | None, str | None]:
    """兜底从 SSR/hydration 脚本中提取常见发布日期键（兼容 Next.js/React 博客）。"""
    patterns = (
        ("datePublished", r'\\?"datePublished\\?"\s*:\s*\\?"([^"\\]{6,40})\\?"'),
        ("publicationDate", r'\\?"publicationDate\\?"\s*:\s*\\?"([^"\\]{6,40})\\?"'),
        ("publicationDateText", r'\\?"publicationDateText\\?"\s*:\s*\\?"([^"\\]{6,40})\\?"'),
    )
    for key, pat in patterns:
        m = re.search(pat, html_text)
        if m:
            val = m.group(1).strip()
            if parse_datetime_flexible(val) is not None:
                return val, f"embedded_json:{key}"
    return None, None


def extract_published_at_from_parser(
    parser: _ArticleHTMLParser,
    url: str | None = None,
    html_text: str = "",
) -> tuple[str | None, str | None]:
    """按 JSON-LD > meta > 文首 <time> > 嵌入 JSON > URL 优先级提取页面发布日期。"""
    # 1) JSON-LD
    priority = {"datePublished": 4, "dateCreated": 3, "uploadDate": 2, "dateModified": 1}
    best_ld: tuple[int, str, str] | None = None
    for block in parser.json_ld_blocks:
        try:
            data = json.loads(block)
        except json.JSONDecodeError:
            continue
        for field, val in _iter_json_ld_dates(data):
            if parse_datetime_flexible(val) is None:
                continue
            rank = priority.get(field, 0)
            if best_ld is None or rank > best_ld[0]:
                best_ld = (rank, field, val)
    if best_ld is not None:
        return best_ld[2], f"json_ld:{best_ld[1]}"

    # 2) <meta> 标签
    meta_keys = (
        "article:published_time",
        "og:published_time",
        "article:published",
        "datepublished",
        "pubdate",
        "publishdate",
        "publish-date",
        "parsely-pub-date",
        "sailthru.date",
        "cxenseparse:recs:publishtime",
        "dc.date.issued",
        "dcterms.created",
        "dc.date",
        "date",
    )
    meta_map: dict[str, str] = {}
    for m in parser.meta_tags:
        content = m.get("content", "").strip()
        if not content:
            continue
        for attr_name in ("property", "name", "itemprop"):
            k = m.get(attr_name, "").lower().strip()
            if k and k not in meta_map:
                meta_map[k] = content

    for k in meta_keys:
        val = meta_map.get(k)
        if val and parse_datetime_flexible(val) is not None:
            return val, f"meta:{k}"

    # 3) 文首 <time datetime="...">（过滤正文末尾“相关推荐/Keep reading”卡片里的 <time>）
    header_times = [
        t for t in parser.time_tags
        if int(t.get("_blocks_before") or 0) <= 3
        or "pub" in (t.get("itemprop", "") + " " + t.get("class", "")).lower()
    ]
    ordered_times = sorted(
        header_times,
        key=lambda t: (
            1 if "pub" in (t.get("itemprop", "") + " " + t.get("class", "")).lower() else 0,
            1 if t.get("_in_main") == "1" else 0,
            1 if t.get("datetime") else 0,
        ),
        reverse=True,
    )
    for t in ordered_times:
        cand = t.get("datetime") or t.get("_text") or ""
        if cand and parse_datetime_flexible(cand) is not None:
            return cand, "time_tag"

    # 4) SSR / hydration 嵌入 JSON 日期字段
    if html_text:
        emb_val, emb_src = _extract_embedded_json_date(html_text)
        if emb_val:
            return emb_val, emb_src

    # 5) URL 路径中的日期兜底
    url_date = _extract_date_from_url(url)
    if url_date:
        return url_date, "url_path"

    return None, None


def _truncate_text(text: str, max_chars: int) -> str:
    if len(text) <= max_chars:
        return text
    cut = text[:max_chars]
    # 尝试在句末或换行处优雅截断
    for sep in ("\n\n", "。", ". ", "！", "!", "？", "?", "\n", " "):
        idx = cut.rfind(sep)
        if idx >= int(max_chars * 0.72):
            return cut[: idx + len(sep)].rstrip() + "…"
    return cut.rstrip() + "…"


def _dedup_blocks(blocks: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for b in blocks:
        norm = b.lower()
        if norm in seen:
            continue
        seen.add(norm)
        out.append(b)
    return out


def extract_article_info(
    html_text: str,
    url: str | None = None,
    max_chars: int = 2000,
) -> dict[str, Any]:
    """从 HTML 提取干净正文片段、页面发布日期与反爬标记判断。"""
    parser = _ArticleHTMLParser()
    parser.feed(html_text)
    parser.close()

    # 优先使用 <article>/<main> 段落；若过短则回退全页段落
    main_blocks = _dedup_blocks(parser.main_blocks)
    main_joined = "\n\n".join(main_blocks)
    if len(main_joined) >= 240:
        body = main_joined
    else:
        all_blocks = _dedup_blocks(parser.all_blocks)
        body = "\n\n".join(all_blocks)

    # 再兜底 meta description
    if len(body) < 80:
        for m in parser.meta_tags:
            k = (m.get("name") or m.get("property") or "").lower()
            if k in ("description", "og:description", "twitter:description"):
                desc = html.unescape(m.get("content", "")).strip()
                if len(desc) > len(body):
                    body = desc

    page_title = re.sub(r"\s+", " ", "".join(parser.title_parts)).strip()
    low_probe = (page_title + "\n" + html_text[:6000]).lower()
    is_blocked = len(body) < 200 and any(marker in low_probe for marker in BLOCKED_MARKERS)

    extracted_pub, extracted_src = extract_published_at_from_parser(
        parser, url=url, html_text=html_text
    )
    excerpt = _truncate_text(body, max_chars) if body else ""

    return {
        "page_title": page_title,
        "body_excerpt": excerpt,
        "body_char_count": len(excerpt),
        "extracted_published_at": extracted_pub,
        "extracted_published_source": extracted_src,
        "is_blocked": is_blocked,
    }


def _detect_charset(content_type: str | None, raw_prefix: bytes) -> str:
    if content_type:
        m = re.search(r"charset=([^\s;\"']+)", content_type, re.I)
        if m:
            return m.group(1).strip()
    head = raw_prefix[:4096].decode("ascii", errors="ignore")
    m2 = re.search(r'<meta[^>]+charset=["\']?([A-Za-z0-9._-]+)', head, re.I)
    if m2:
        return m2.group(1).strip()
    return "utf-8"


def fetch_article_body(
    url: str | None,
    *,
    timeout: float = 15.0,
    max_chars: int = 2000,
) -> dict[str, Any]:
    """抓取单条原文链接正文与日期元信息，全异常隔离、优雅降级。"""
    if not url or not isinstance(url, str) or not url.strip().startswith(("http://", "https://")):
        return {
            "body_fetch_status": "no_url",
            "body_fetch_error": "缺少有效原文 URL",
            "body_excerpt": "",
            "body_char_count": 0,
            "extracted_published_at": None,
            "extracted_published_source": None,
        }

    req = urllib.request.Request(
        url.strip(),
        headers={
            "User-Agent": PAGE_USER_AGENT,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,text/plain;q=0.8,*/*;q=0.5",
            "Accept-Language": "zh-CN,zh;q=0.9,en-US;q=0.8,en;q=0.7",
            "Accept-Encoding": "gzip, deflate",
        },
        method="GET",
    )

    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            ctype = (resp.headers.get("Content-Type") or "").lower()
            if ctype and not any(t in ctype for t in ALLOWED_TEXT_CONTENT_TYPES):
                url_date = _extract_date_from_url(url)
                return {
                    "body_fetch_status": "skipped_non_html",
                    "body_fetch_error": f"非文本响应: {ctype.split(';')[0].strip()}",
                    "body_excerpt": "",
                    "body_char_count": 0,
                    "extracted_published_at": url_date,
                    "extracted_published_source": "url_path" if url_date else None,
                }

            raw = resp.read(MAX_PAGE_BYTES)
            raw = decompress_body(raw, resp.headers.get("Content-Encoding"))
            charset = _detect_charset(ctype, raw)
            try:
                text = raw.decode(charset, errors="replace")
            except LookupError:
                text = raw.decode("utf-8", errors="replace")

            if "text/plain" in ctype or "text/markdown" in ctype:
                cleaned = re.sub(r"\n{3,}", "\n\n", text.strip())
                excerpt = _truncate_text(cleaned, max_chars)
                url_date = _extract_date_from_url(url)
                return {
                    "body_fetch_status": "ok" if len(excerpt) >= 80 else "degraded_short",
                    "body_fetch_error": None,
                    "body_excerpt": excerpt,
                    "body_char_count": len(excerpt),
                    "extracted_published_at": url_date,
                    "extracted_published_source": "url_path" if url_date else None,
                }

            info = extract_article_info(text, url=url, max_chars=max_chars)
            if info["is_blocked"]:
                return {
                    "body_fetch_status": "blocked",
                    "body_fetch_error": "遇到反爬/JS 校验页，已降级保留 AIHOT 摘要",
                    "body_excerpt": "",
                    "body_char_count": 0,
                    "extracted_published_at": info["extracted_published_at"],
                    "extracted_published_source": info["extracted_published_source"],
                }

            status = "ok" if info["body_char_count"] >= 120 else "degraded_short"
            return {
                "body_fetch_status": status,
                "body_fetch_error": None if status == "ok" else "页面可提取正文较短，建议结合 AIHOT 摘要核对",
                "body_excerpt": info["body_excerpt"],
                "body_char_count": info["body_char_count"],
                "extracted_published_at": info["extracted_published_at"],
                "extracted_published_source": info["extracted_published_source"],
            }

    except urllib.error.HTTPError as exc:
        code = exc.code
        reason = exc.reason
        try:
            exc.close()
        except Exception:  # noqa: BLE001
            pass
        status = "blocked" if code in (401, 403, 429, 451) else "http_error"
        url_date = _extract_date_from_url(url)
        return {
            "body_fetch_status": status,
            "body_fetch_error": f"HTTP {code} {reason}".strip(),
            "body_excerpt": "",
            "body_char_count": 0,
            "extracted_published_at": url_date,
            "extracted_published_source": "url_path" if url_date else None,
        }
    except (socket.timeout, TimeoutError):
        url_date = _extract_date_from_url(url)
        return {
            "body_fetch_status": "timeout",
            "body_fetch_error": f"请求超时 ({timeout:.1f}s)",
            "body_excerpt": "",
            "body_char_count": 0,
            "extracted_published_at": url_date,
            "extracted_published_source": "url_path" if url_date else None,
        }
    except urllib.error.URLError as exc:
        reason = exc.reason
        is_to = isinstance(reason, (socket.timeout, TimeoutError)) or "timed out" in str(reason).lower()
        url_date = _extract_date_from_url(url)
        return {
            "body_fetch_status": "timeout" if is_to else "network_error",
            "body_fetch_error": f"网络错误: {reason}"[:160],
            "body_excerpt": "",
            "body_char_count": 0,
            "extracted_published_at": url_date,
            "extracted_published_source": "url_path" if url_date else None,
        }
    except Exception as exc:  # noqa: BLE001 — 单条抓取必须彻底隔离
        url_date = _extract_date_from_url(url)
        return {
            "body_fetch_status": "network_error",
            "body_fetch_error": f"{type(exc).__name__}: {exc}"[:160],
            "body_excerpt": "",
            "body_char_count": 0,
            "extracted_published_at": url_date,
            "extracted_published_source": "url_path" if url_date else None,
        }


def evaluate_date_check(
    aihot_published_at: str | None,
    extracted_published_at: str | None,
    *,
    issue_date: dt.date,
    target_news_date: dt.date,
) -> dict[str, Any]:
    """核验 AIHOT 发布日期与页面提取日期是否符合 T-1 昨日窗口红线。"""
    aihot_dt = parse_datetime_flexible(aihot_published_at)
    page_dt = parse_datetime_flexible(extracted_published_at)
    aihot_ymd = to_cn_date_str(aihot_dt)
    page_ymd = to_cn_date_str(page_dt)

    effective_ymd = page_ymd or aihot_ymd
    target_str = target_news_date.isoformat()
    issue_str = issue_date.isoformat()

    mismatch = bool(aihot_ymd and page_ymd and abs((dt.date.fromisoformat(aihot_ymd) - dt.date.fromisoformat(page_ymd)).days) >= 2)

    if effective_ymd is None:
        assessment = "unverified"
    else:
        eff_d = dt.date.fromisoformat(effective_ymd)
        if mismatch and eff_d < target_news_date:
            assessment = "stale_republish_suspected"
        elif eff_d == target_news_date:
            assessment = "match_t1"
        elif eff_d == issue_date:
            assessment = "match_issue_day"
        elif eff_d < target_news_date:
            assessment = "older_than_t1"
        else:
            assessment = "future_date"

    return {
        "aihot_published_date_cn": aihot_ymd,
        "extracted_published_date_cn": page_ymd,
        "target_news_date": target_str,
        "issue_date": issue_str,
        "date_mismatch": mismatch,
        "assessment": assessment,
    }


def enrich_candidates_with_bodies(
    candidates: list[dict[str, Any]],
    *,
    issue_date: dt.date,
    target_news_date: dt.date,
    fetch_body: bool = True,
    timeout: float = 15.0,
    workers: int = 8,
    max_body_chars: int = 2000,
) -> Counter[str]:
    """并发预抓原文正文与日期，就地补充到候选列表并返回状态统计。"""
    status_counter: Counter[str] = Counter()

    if not fetch_body:
        for item in candidates:
            url_date = _extract_date_from_url(item.get("original_url"))
            item.update({
                "body_fetch_status": "skipped_disabled",
                "body_fetch_error": None,
                "body_excerpt": "",
                "body_char_count": 0,
                "extracted_published_at": url_date,
                "extracted_published_source": "url_path" if url_date else None,
                "date_check": evaluate_date_check(
                    item.get("published_at"),
                    url_date,
                    issue_date=issue_date,
                    target_news_date=target_news_date,
                ),
            })
            status_counter["skipped_disabled"] += 1
        return status_counter

    max_workers = max(1, min(int(workers), max(1, len(candidates))))
    with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as pool:
        future_map = {
            pool.submit(
                fetch_article_body,
                item.get("original_url"),
                timeout=timeout,
                max_chars=max_body_chars,
            ): item
            for item in candidates
        }
        for future in concurrent.futures.as_completed(future_map):
            item = future_map[future]
            try:
                res = future.result()
            except Exception as exc:  # noqa: BLE001
                res = {
                    "body_fetch_status": "network_error",
                    "body_fetch_error": f"{type(exc).__name__}: {exc}"[:160],
                    "body_excerpt": "",
                    "body_char_count": 0,
                    "extracted_published_at": None,
                    "extracted_published_source": None,
                }
            item.update(res)
            item["date_check"] = evaluate_date_check(
                item.get("published_at"),
                item.get("extracted_published_at"),
                issue_date=issue_date,
                target_news_date=target_news_date,
            )
            status_counter[res["body_fetch_status"]] += 1

    return status_counter


# ---------------------------------------------------------------------------
# 输出构建（JSON + Markdown 简报）
# ---------------------------------------------------------------------------


def render_markdown_brief(payload: dict[str, Any]) -> str:
    """生成可直接喂给大模型单次审校写稿的 Markdown 候选简报。"""
    stats = payload["stats"]
    lines: list[str] = [
        f"# AI 快讯候选池 · {payload['issue_date']}（MM/DD: {payload['issue_mmdd']}）",
        "",
        f"- **目标新闻窗口（T-1 红线）**: `{payload['target_news_date']}`（早报制作日 `{payload['issue_date']}`，拉取窗口 `{payload['query']['window']}`）",
        f"- **上游接口**: `{payload['api_base']}`（拉取 {stats['pages_fetched']} 页 / 原始 {stats['raw_item_count']} 条 → 去重后 {stats['unique_item_count']} 条 → 入选 **{stats['selected_count']}** 条）",
        f"- **信号桶分布（入选/全量）**: "
        + " | ".join(
            f"`{b}` {stats['bucket_counts_selected'].get(b, 0)}/{stats['bucket_counts_all'].get(b, 0)}"
            for b in (BUCKET_SOTA, BUCKET_GITHUB, BUCKET_AI_MEDIA, BUCKET_VIDEO_SOCIAL)
        ),
        f"- **正文预抓统计**: {json.dumps(stats['body_fetch_stats'], ensure_ascii=False)}",
        "",
        "> 审校提示：请优先核验 `date_check.assessment`（T-1 红线，淘汰旧闻翻新），优先覆盖 `sota_changelog` 与 `github_hot` 高价值更新，最终浓缩为当日 `raw-topics-{mmdd}.json` / `kinetic_demo/content/ai-news-{mmdd}.json`。"
        .format(mmdd=payload["issue_mmdd"]),
        "",
    ]

    hot_topics = payload.get("hot_topics") or []
    if hot_topics:
        lines.append("## 热点聚类 Top 10（AIHOT hot-topics）")
        lines.append("")
        lines.append("| 排名 | 标题 | 多源数 | 来源 |")
        lines.append("|---:|---|---:|---|")
        for ht in hot_topics[:10]:
            rank = ht.get("rank", "")
            title = str(ht.get("title") or "").replace("|", "\\|")
            sc = ht.get("sourceCount", 0)
            srcs = ", ".join(ht.get("sourceNames") or []) or ((ht.get("source") or {}).get("name") or "")
            lines.append(f"| {rank} | {title} | {sc} | {srcs} |")
        lines.append("")

    lines.append("## 候选池详情（按 SOTA 优先综合分排序）")
    lines.append("")
    for c in payload.get("candidates") or []:
        dc = c.get("date_check") or {}
        hot_tag = f" · 🔥热点#{c['hot_topic']['rank']}" if c.get("hot_topic") else ""
        sel_tag = " · ★精选" if c.get("selected") else ""
        lines.append(
            f"### #{c['rank']} [{c['bucket']} / {c['bucket_label']}] {c['title']}{sel_tag}{hot_tag}"
        )
        lines.append(
            f"- **来源**: {c['source_name']} | **分类**: `{c['category']}` | "
            f"**综合分**: `{c['rank_score']}` (AIHOT `{c['score']}`)"
        )
        lines.append(
            f"- **日期核验**: AIHOT=`{c['published_at']}` (CN `{dc.get('aihot_published_date_cn')}`) | "
            f"页面提取=`{c.get('extracted_published_at')}` (`{c.get('extracted_published_source')}`, CN `{dc.get('extracted_published_date_cn')}`) | "
            f"判定=`{dc.get('assessment')}`"
        )
        lines.append(f"- **原文链接**: {c['original_url']}")
        if c.get("original_title") and c["original_title"] != c["title"]:
            lines.append(f"- **原标题**: {c['original_title']}")
        if c.get("summary"):
            lines.append(f"- **AIHOT 摘要**: {c['summary']}")
        if c.get("reason"):
            lines.append(f"- **精选理由**: {c['reason']}")
        lines.append(
            f"- **正文预抓**: `{c['body_fetch_status']}`"
            + (f" ({c['body_fetch_error']})" if c.get("body_fetch_error") else f" ({c['body_char_count']} 字)")
        )
        if c.get("body_excerpt"):
            lines.append("")
            lines.append("```text")
            lines.append(c["body_excerpt"])
            lines.append("```")
        lines.append("")

    return "\n".join(lines).strip() + "\n"


def atomic_write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(content, encoding="utf-8")
    tmp.replace(path)


# ---------------------------------------------------------------------------
# 主流程与 CLI
# ---------------------------------------------------------------------------


def run_pipeline(
    *,
    api_base: str,
    issue_date: dt.date,
    window: str = "24h",
    mode: str = "all",
    by: str = "timeline",
    category: str | None = None,
    query: str | None = None,
    limit: int = 25,
    page_size: int = 100,
    max_pages: int = 20,
    fetch_body: bool = True,
    timeout: float = 15.0,
    workers: int = 8,
    max_body_chars: int = 2000,
    now: dt.datetime | None = None,
) -> dict[str, Any]:
    """执行完整拉取 → 去重 → 排序 → 并发正文预抓，返回结构化 payload。"""
    ref_now = now or dt.datetime.now(TZ_CN)
    target_news_date = issue_date - dt.timedelta(days=1)
    issue_mmdd = issue_date.strftime("%m%d")

    # 1) 探活（记录健康信息，若不可达直接清晰报错）
    health = fetch_health(api_base, timeout=min(timeout, 15.0))

    # 2) 拉取全量分页 items
    raw_items, pages_fetched = fetch_all_items(
        api_base,
        mode=mode,
        window=window,
        by=by,
        page_size=page_size,
        category=category,
        query=query,
        max_pages=max_pages,
        timeout=timeout,
    )

    # 3) 拉取热点聚类（非致命，失败降级为空列表）
    hot_topics_error: str | None = None
    try:
        hot_topics = fetch_hot_topics(api_base, timeout=timeout)
    except Exception as exc:  # noqa: BLE001
        hot_topics = []
        hot_topics_error = f"{type(exc).__name__}: {exc}"[:160]

    # 4) 去重 + SOTA 优先排序筛池
    unique_items, dedup_removed = deduplicate_items(raw_items)
    candidates, bucket_counts_all = select_candidates(
        unique_items,
        hot_topics=hot_topics,
        limit=limit,
        now=ref_now,
    )

    # 5) 并发预抓原文正文与日期元信息
    body_stats = enrich_candidates_with_bodies(
        candidates,
        issue_date=issue_date,
        target_news_date=target_news_date,
        fetch_body=fetch_body,
        timeout=timeout,
        workers=workers,
        max_body_chars=max_body_chars,
    )

    bucket_counts_selected = Counter(c["bucket"] for c in candidates)

    return {
        "schema_version": 1,
        "generated_at": ref_now.isoformat(timespec="seconds"),
        "issue_date": issue_date.isoformat(),
        "issue_mmdd": issue_mmdd,
        "target_news_date": target_news_date.isoformat(),
        "api_base": api_base.rstrip("/"),
        "query": {
            "mode": mode,
            "window": window,
            "by": by,
            "category": category,
            "q": query,
            "limit": limit,
        },
        "stats": {
            "health": health,
            "pages_fetched": pages_fetched,
            "raw_item_count": len(raw_items),
            "dedup_removed": dedup_removed,
            "unique_item_count": len(unique_items),
            "selected_count": len(candidates),
            "source_counts_all": dict(Counter(
                (item.get("source") or {}).get("name") or "未知" for item in unique_items
            )),
            "bucket_counts_all": dict(bucket_counts_all),
            "bucket_counts_selected": dict(bucket_counts_selected),
            "hot_topics_count": len(hot_topics),
            "hot_topics_error": hot_topics_error,
            "body_fetch_enabled": fetch_body,
            "body_fetch_stats": dict(body_stats),
        },
        "hot_topics": hot_topics,
        "candidates": candidates,
    }


def build_arg_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        description="对接 AIHOT (:3000) 24h 接口，拉取每日快讯候选池并并发预抓正文片段与发布日期。"
    )
    ap.add_argument(
        "--date",
        default=None,
        help="早报制作日期（YYYY-MM-DD / YYYYMMDD / MMDD，默认今日；T-1 自动作为目标新闻日）",
    )
    ap.add_argument(
        "--window",
        default="24h",
        choices=("24h", "7d"),
        help="AIHOT 时间窗口（默认 24h）",
    )
    ap.add_argument(
        "--mode",
        default="all",
        choices=("all", "selected"),
        help="AIHOT 拉取模式（默认 all）",
    )
    ap.add_argument(
        "--by",
        default="timeline",
        choices=("timeline", "published"),
        help="AIHOT 排序依据（默认 timeline）",
    )
    ap.add_argument(
        "--category",
        default=None,
        choices=("ai-models", "ai-products", "industry", "paper", "tip", "opinion"),
        help="可选分类过滤",
    )
    ap.add_argument(
        "-q",
        "--query",
        default=None,
        help="可选搜索关键词（2-200 字符）",
    )
    ap.add_argument(
        "--limit",
        type=int,
        default=25,
        help="最终入选候选池条数（默认 25，推荐 20-30）",
    )
    ap.add_argument(
        "--page-size",
        type=int,
        default=100,
        help="AIHOT 单页拉取条数（1-100，默认 100）",
    )
    ap.add_argument(
        "--max-pages",
        type=int,
        default=20,
        help="cursor 自动翻页上限（默认 20）",
    )
    ap.add_argument(
        "--output",
        default=None,
        help="候选池 JSON 输出路径（默认 work/ai-news-candidates/candidates-MMDD.json）",
    )
    ap.add_argument(
        "--markdown-output",
        default=None,
        help="配套 Markdown 简报输出路径（默认与 --output 同目录同名 .md）",
    )
    ap.add_argument(
        "--no-markdown",
        action="store_true",
        help="不生成配套 Markdown 简报",
    )
    ap.add_argument(
        "--api-base",
        default=None,
        help=f"AIHOT API 根地址（默认读环境变量 AIHOT_API_BASE，否则 {DEFAULT_API_BASE}）",
    )
    ap.add_argument(
        "--no-fetch-body",
        action="store_true",
        help="仅拉取并排序候选列表，跳过原文正文并发抓取",
    )
    ap.add_argument(
        "--timeout",
        type=float,
        default=15.0,
        help="单次 HTTP 请求超时秒数（默认 15.0）",
    )
    ap.add_argument(
        "--workers",
        type=int,
        default=8,
        help="正文预抓并发线程数（默认 8）",
    )
    ap.add_argument(
        "--max-body-chars",
        type=int,
        default=2000,
        help="单条正文片段最大字符数（默认 2000）",
    )
    return ap


def main(argv: list[str] | None = None) -> int:
    ap = build_arg_parser()
    args = ap.parse_args(argv)

    if args.query is not None and not (2 <= len(args.query.strip()) <= 200):
        print("错误: --query 长度需在 2-200 字符之间", file=sys.stderr)
        return 2

    try:
        issue_date = parse_issue_date(args.date)
    except ValueError as exc:
        print(f"错误: {exc}", file=sys.stderr)
        return 2

    api_base = (args.api_base or os.environ.get("AIHOT_API_BASE") or DEFAULT_API_BASE).strip()
    mmdd = issue_date.strftime("%m%d")
    out_json = (
        Path(args.output)
        if args.output
        else ROOT / "work" / "ai-news-candidates" / f"candidates-{mmdd}.json"
    )
    out_md = (
        None
        if args.no_markdown
        else (Path(args.markdown_output) if args.markdown_output else out_json.with_suffix(".md"))
    )

    try:
        payload = run_pipeline(
            api_base=api_base,
            issue_date=issue_date,
            window=args.window,
            mode=args.mode,
            by=args.by,
            category=args.category,
            query=args.query,
            limit=args.limit,
            page_size=args.page_size,
            max_pages=args.max_pages,
            fetch_body=not args.no_fetch_body,
            timeout=args.timeout,
            workers=args.workers,
            max_body_chars=args.max_body_chars,
        )
    except Exception as exc:  # noqa: BLE001
        print(f"拉取 AIHOT 候选池失败 ({api_base}): {exc}", file=sys.stderr)
        return 1

    atomic_write_text(out_json, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
    if out_md is not None:
        atomic_write_text(out_md, render_markdown_brief(payload))

    st = payload["stats"]
    print(
        f"[OK] {payload['issue_date']} (T-1={payload['target_news_date']}) | "
        f"raw={st['raw_item_count']} unique={st['unique_item_count']} "
        f"selected={st['selected_count']} | "
        f"buckets={json.dumps(st['bucket_counts_selected'], ensure_ascii=False)} | "
        f"body={json.dumps(st['body_fetch_stats'], ensure_ascii=False)}"
    )
    print(f"  JSON: {out_json}")
    if out_md is not None:
        print(f"  MD:   {out_md}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
