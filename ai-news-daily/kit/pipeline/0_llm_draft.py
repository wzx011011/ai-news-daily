#!/usr/bin/env python3
"""Step 0-LLM: 模型无关的自动化编剧草稿生成器 (0_llm_draft.py)。

彻底去除写死模型/厂商逻辑，完全由 config.json -> llm 或 CLI 参数驱动：
  - provider = "openai_compatible": 任意 OpenAI 兼容接口 (baseUrl + model + apiKeyEnv)
  - provider = "gemini": Google Gemini API (model + apiKeyEnv，支持标准 REST 调用)
  - provider = "ollama": 本地 Ollama /api/chat (model="auto" 时动态读取本机已装模型)
  - provider = "rule": 零 API 成本确定性规则编排（离线兜底或无 Key 预览）
  - provider = "auto": 仅当配置了有效 model 与对应凭据（或本地有 Ollama 模型）时调用在线/本地 LLM，
                       否则自动降级为确定性规则编排，绝不写死第三方模型名。

也支持 --draft-file 直接复用已有草稿跳过 LLM 请求。
"""

import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from config_loader import load_config


SYSTEM_PROMPT = """你是「AI 快讯」报刊杂志风短视频总编。
请根据每条新闻的原始事实与已预抓编号的网页原文区块 [B1]..[B16]，输出严格合法的纯 JSON 草稿（不要输出任何 Markdown 围栏或多余解释）。

输出 JSON 结构：
{
  "meta": {
    "coverTitle": "简短主标题（10~18字）",
    "coverSubtitle": "本期导读一句话",
    "coverNarration": "开场导读口播（涵盖全部新闻主线，不要出现结束语）",
    "outroTitle": "今日速览回顾",
    "outroNarration": "今天的 AI 快讯就到这里，我们明天见。"
  },
  "items": [
    {
      "id": "01",
      "category": "栏目名（2~4字）",
      "headline": "主标题（10~20字）",
      "highlightWord": "必须逐字出现在 headline 中的关键词",
      "summary": "左侧摘要（40~70字）",
      "bigMetric": "主数字或核心词（如 102 种 / 43%）",
      "bigMetricLabel": "指标说明（6~14字）",
      "beats": [
        {
          "tag": "KEY FACT",
          "pointText": "卡片短要点（35~65字）",
          "say": "自然流畅的口播短句，用【】标出1~2个核心词，结尾不要写「今天的AI快讯就到这里」",
          "block": "B1",
          "label": "镜头锁框简短中文标注（如：原文公告：核心数据）",
          "cardType": "metric-hero | repo-card | quote-card | bar-chart | timeline-flow | comparison-table",
          "cardData": {}
        }
      ]
    }
  ]
}
注意：每条新闻输出 1~2 个 beats；如果该新闻提供了 [B1]..[B16] 区块，请为每个 beat 选择最匹配的 block 编号；若未提供区块则留空字符串 ""。"""


def strip_think_and_fences(raw: str) -> str:
    txt = re.sub(r"<think>[\s\S]*?</think>", "", raw or "", flags=re.IGNORECASE).strip()
    m = re.search(r"```(?:json)?\s*([\s\S]*?)```", txt, flags=re.IGNORECASE)
    if m:
        txt = m.group(1).strip()
    start = txt.find("{")
    end = txt.rfind("}")
    if start != -1 and end > start:
        txt = txt[start : end + 1]
    txt = re.sub(r",\s*([}\]])", r"\1", txt)
    return txt


def http_json(url: str, payload: dict | None = None, headers: dict | None = None, timeout: int = 120) -> dict:
    hdrs = {"Content-Type": "application/json", **(headers or {})}
    data = None if payload is None else json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=hdrs, method="POST" if payload is not None else "GET")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def build_user_prompt(prefetched: dict) -> str:
    meta = prefetched.get("meta") or {}
    topics = prefetched.get("topics") or []
    lines = []
    if meta.get("date") or meta.get("brand"):
        lines.append(f"刊期信息：brand={meta.get('brand', 'AI 快讯')} date={meta.get('date', '')}")
    for idx, t in enumerate(topics, start=1):
        tid = t.get("id") or f"{idx:02d}"
        lines.append(f"\n=== 选题 {tid} ===")
        lines.append(f"栏目：{t.get('category', '行业动态')}")
        lines.append(f"标题：{t.get('title') or t.get('headline') or ''}")
        if t.get("source"):
            lines.append(f"来源：{t['source']}")
        if t.get("facts") or t.get("summary"):
            facts = t.get("facts") or t.get("summary")
            if isinstance(facts, list):
                lines.append("事实要点：\n" + "\n".join(f"- {f}" for f in facts))
            else:
                lines.append(f"事实要点：{facts}")
        pf = t.get("prefetched") or {}
        blocks = pf.get("blocks") or []
        if blocks:
            lines.append("预抓网页原文区块（请从中挑 block 编号）：")
            for b in blocks:
                lines.append(f"  [{b['id']}] ({b['kind']}) {b['text']}")
        else:
            lines.append("预抓网页原文区块：无（将渲染为结构化代码卡片，block 留空）")
    return "\n".join(lines)


def call_openai_compatible(prompt: str, llm_cfg: dict) -> dict:
    base_url = (llm_cfg.get("baseUrl") or os.environ.get("LLM_BASE_URL") or "").strip().rstrip("/")
    model = (llm_cfg.get("model") or os.environ.get("LLM_MODEL") or "").strip()
    key_env = (llm_cfg.get("apiKeyEnv") or "LLM_API_KEY").strip()
    api_key = (llm_cfg.get("apiKey") or os.environ.get(key_env) or os.environ.get("OPENAI_API_KEY") or "").strip()

    if not base_url or not model:
        raise RuntimeError("openai_compatible 模式必须配置 baseUrl 和 model（config.json -> llm 或 CLI 参数）")
    if not api_key:
        raise RuntimeError(f"未找到 API Key，请设置环境变量 {key_env}")

    endpoint = base_url if base_url.endswith("/chat/completions") else f"{base_url}/chat/completions"
    body = {
        "model": model,
        "temperature": float(llm_cfg.get("temperature", 0.2)),
        "max_tokens": int(llm_cfg.get("maxTokens", 4096)),
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": prompt},
        ],
    }
    extra = llm_cfg.get("extraBody") or {}
    if isinstance(extra, dict):
        body.update(extra)

    res = http_json(
        endpoint,
        payload=body,
        headers={"Authorization": f"Bearer {api_key}"},
        timeout=int(llm_cfg.get("timeoutSec", 120)),
    )
    content = res["choices"][0]["message"]["content"]
    return json.loads(strip_think_and_fences(content))


def call_gemini(prompt: str, llm_cfg: dict) -> dict:
    model = (llm_cfg.get("model") or os.environ.get("LLM_MODEL") or "").strip()
    key_env = (llm_cfg.get("apiKeyEnv") or "GEMINI_API_KEY").strip()
    api_key = (llm_cfg.get("apiKey") or os.environ.get(key_env) or "").strip()

    if not model:
        raise RuntimeError("gemini 模式必须配置 model（config.json -> llm.model 或 --llm-model）")
    if not api_key:
        raise RuntimeError(f"未找到 Gemini API Key，请设置环境变量 {key_env}")

    endpoint = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    body = {
        "systemInstruction": {"parts": [{"text": SYSTEM_PROMPT}]},
        "contents": [{"role": "user", "parts": [{"text": prompt}]}],
        "generationConfig": {
            "temperature": float(llm_cfg.get("temperature", 0.2)),
            "maxOutputTokens": int(llm_cfg.get("maxTokens", 4096)),
            "responseMimeType": "application/json",
        },
    }
    res = http_json(
        endpoint,
        payload=body,
        headers={"x-goog-api-key": api_key},
        timeout=int(llm_cfg.get("timeoutSec", 120)),
    )
    text = "".join(p.get("text", "") for p in res["candidates"][0]["content"]["parts"])
    return json.loads(strip_think_and_fences(text))


def discover_ollama_models(base_url: str) -> list[str]:
    try:
        res = http_json(f"{base_url.rstrip('/')}/api/tags", timeout=5)
        return [m["name"] for m in res.get("models", []) if m.get("name")]
    except Exception:
        return []


def call_ollama(prompt: str, llm_cfg: dict) -> dict:
    base_url = (llm_cfg.get("baseUrl") or "http://127.0.0.1:11434").strip().rstrip("/")
    model = (llm_cfg.get("model") or os.environ.get("LLM_MODEL") or "").strip()
    if not model or model == "auto":
        installed = discover_ollama_models(base_url)
        if not installed:
            raise RuntimeError(f"Ollama ({base_url}) 无可用模型，请先拉取模型或显式指定 --llm-model")
        model = installed[0]
        print(f"[Step 0-LLM] Ollama 自动选用已安装模型: {model}", flush=True)

    body = {
        "model": model,
        "stream": False,
        "format": "json",
        "options": {"temperature": float(llm_cfg.get("temperature", 0.2))},
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": prompt},
        ],
    }
    res = http_json(f"{base_url}/api/chat", payload=body, timeout=int(llm_cfg.get("timeoutSec", 180)))
    return json.loads(strip_think_and_fences(res["message"]["content"]))


def pick_best_blocks(topic: dict, keywords: list[str], limit: int = 2) -> list[dict]:
    blocks = (topic.get("prefetched") or {}).get("blocks") or []
    if not blocks:
        return []
    scored = []
    kws = [k.lower() for k in keywords if len(k) >= 2]
    for idx, b in enumerate(blocks):
        txt = (b.get("text") or "").lower()
        score = sum(3 for kw in kws if kw in txt)
        if b.get("kind") == "heading":
            score += 2
        elif b.get("kind") == "quote":
            score += 1
        scored.append((score, -idx, b))
    scored.sort(reverse=True)
    chosen = [item[2] for item in scored[:limit]]
    chosen.sort(key=lambda b: int(re.sub(r"\D", "", b["id"]) or 0))
    return chosen


def clean_snippet(txt: str, limit: int) -> str:
    s = re.sub(r"\s+", " ", (txt or "")).strip()
    if len(s) <= limit:
        return s
    cut = s[:limit]
    for sep in ("。", "；", "，", " "):
        idx = cut.rfind(sep)
        if idx >= limit // 2:
            return cut[:idx].rstrip("。；， ")
    return cut


def rule_based_draft(prefetched: dict, has_intro: bool = False) -> dict:
    """Deterministic zero-API draft generator using topic facts + prefetched blocks."""
    raw_meta = prefetched.get("meta") or {}
    topics = prefetched.get("topics") or []
    items = []
    title_heads = []
    short_heads = []

    for idx, t in enumerate(topics, start=1):
        tid = str(t.get("id") or f"{idx:02d}")
        headline = (t.get("headline") or t.get("title") or f"今日热点 {tid}").strip()
        summary = (t.get("summary") or "").strip()
        facts = t.get("facts") or []
        if not summary and isinstance(facts, list) and facts:
            summary = "；".join(str(f).strip().rstrip("。；;") for f in facts[:2]) + "。"
        if not summary:
            summary = (t.get("prefetched") or {}).get("ogDesc") or headline

        hl = t.get("highlightWord") or ""
        if not hl or hl not in headline:
            m = re.search(r"(\d+(?:\.\d+)?\s*(?:%|亿|万|倍|种语言|GB|TB|TOPS|项|条)|[A-Za-z][A-Za-z0-9.-]{2,})", headline)
            hl = m.group(1) if m else headline[-min(6, len(headline)):]

        kws = list(t.get("focusKeywords") or [])
        kws.extend(re.findall(r"[A-Za-z][A-Za-z0-9.-]{2,}|\d+(?:\.\d+)?%?", headline + " " + summary))
        picked_blocks = pick_best_blocks(t, kws, limit=2)

        raw_beats = t.get("beats") or []
        beats = []
        if raw_beats:
            for bi, rb in enumerate(raw_beats[:2]):
                blk = rb.get("block") or (picked_blocks[bi]["id"] if bi < len(picked_blocks) else "")
                bm = rb.get("bigMetric") if rb.get("bigMetric") is not None else (
                    (t.get("bigMetric") or t.get("keyFigure") or "") if bi == 0 else ""
                )
                bml = rb.get("bigMetricLabel") if rb.get("bigMetricLabel") is not None else (
                    (t.get("bigMetricLabel") or t.get("keyFigureUnit") or "") if bi == 0 else ""
                )
                beats.append({
                    "tag": rb.get("tag") or ("KEY FACT" if bi == 0 else "DEEP DIVE"),
                    "pointText": rb.get("pointText") or summary,
                    "say": rb.get("say") or rb.get("narration") or rb.get("pointText") or summary,
                    "block": blk,
                    "anchors": rb.get("anchors") or [],
                    "label": rb.get("label") or f"原文实证：{hl}",
                    "cardType": rb.get("cardType") or "",
                    "cardData": rb.get("cardData") or {},
                    "preferCard": bool(rb.get("preferCard")),
                    "bigMetric": bm,
                    "bigMetricLabel": bml,
                })
        else:
            b1_id = picked_blocks[0]["id"] if len(picked_blocks) >= 1 else ""
            b1_say = facts[0] if isinstance(facts, list) and facts else summary
            lbl1 = f"原文焦点：{hl}"
            spoken_head = headline.replace("：", "，").replace(":", "，")
            ord_cn = ["一", "二", "三", "四", "五", "六", "七", "八"][idx - 1] if idx <= 8 else str(idx)
            beats.append({
                "tag": "KEY FACT",
                "pointText": clean_snippet(str(b1_say), 120),
                "say": f"第{ord_cn}条来看，{spoken_head}。{b1_say}",
                "block": b1_id,
                "label": lbl1,
                "cardType": t.get("cardType") or "",
                "cardData": t.get("cardData") or {},
            })
            if (isinstance(facts, list) and len(facts) >= 2) or len(picked_blocks) >= 2:
                b2_say = facts[1] if isinstance(facts, list) and len(facts) >= 2 else (
                    picked_blocks[1]["text"][:110] if len(picked_blocks) >= 2 else summary
                )
                b2_id = picked_blocks[1]["id"] if len(picked_blocks) >= 2 else ""
                lbl2 = f"细节补充：{t.get('category', '快讯')}"
                beats.append({
                    "tag": "DEEP DIVE",
                    "pointText": clean_snippet(str(b2_say), 120),
                    "say": str(b2_say),
                    "block": b2_id,
                    "label": lbl2,
                    "cardType": "",
                    "cardData": {},
                })

        title_heads.append(headline)
        short_heads.append(clean_snippet(re.split(r"[：:]", headline)[-1].strip(), 20))
        items.append({
            "id": tid,
            "category": t.get("category") or "AI 快讯",
            "categoryColor": t.get("categoryColor") or "accent",
            "headline": headline,
            "highlightWord": hl,
            "summary": clean_snippet(summary, 220),
            "bigMetric": t.get("bigMetric") or t.get("keyFigure") or hl,
            "bigMetricLabel": t.get("bigMetricLabel") or t.get("keyFigureUnit") or (t.get("category") or "核心焦点"),
            "beats": beats,
        })

    cover_title = raw_meta.get("coverTitle") or (" × ".join(short_heads[:2]) if short_heads else "今日 AI 快讯")
    cover_sub = raw_meta.get("coverSubtitle") or f"本期 {len(items)} 条：" + " · ".join(short_heads[:4])
    intro_prefix = "本期【AI 快讯】，" if has_intro else "欢迎收看本期【AI 快讯】，"
    cover_narr = raw_meta.get("coverNarration") or (
        f"{intro_prefix}今日精选 {len(items)} 条重要动态："
        + "；".join(it["headline"].replace("：", "，").replace(":", "，") for it in items[:4])
        + "。下面逐条拆解详情。"
    )
    return {
        "meta": {
            "brand": raw_meta.get("brand", "AI 快讯"),
            "edition": raw_meta.get("edition", ""),
            "date": raw_meta.get("date", ""),
            "theme": raw_meta.get("theme", "red"),
            "coverKicker": raw_meta.get("coverKicker", "AI DAILY EDITORIAL BRIEFING"),
            "coverTitle": cover_title,
            "coverSubtitle": cover_sub,
            "coverNarration": cover_narr,
            "outroTitle": raw_meta.get("outroTitle", f"今日 {len(items)} 条速览回顾"),
            "outroSubtitle": raw_meta.get("outroSubtitle", "原文核验 · 报刊杂志风网页逐帧引擎"),
            "outroNarration": raw_meta.get("outroNarration", "今天的 AI 快讯就到这里，我们明天见。"),
        },
        "items": items,
    }


def resolve_auto_provider(llm_cfg: dict) -> str:
    base_url = (llm_cfg.get("baseUrl") or os.environ.get("LLM_BASE_URL") or "").strip()
    model = (llm_cfg.get("model") or os.environ.get("LLM_MODEL") or "").strip()
    key_env = (llm_cfg.get("apiKeyEnv") or "").strip()

    if base_url and model:
        k = os.environ.get(key_env or "LLM_API_KEY") or os.environ.get("OPENAI_API_KEY") or ""
        if k:
            return "openai_compatible"
    if model and os.environ.get(key_env or "GEMINI_API_KEY"):
        return "gemini"
    ollama_url = base_url or "http://127.0.0.1:11434"
    if discover_ollama_models(ollama_url) and model:
        return "ollama"
    return "rule"


def main() -> None:
    ap = argparse.ArgumentParser(description="模型无关的自动化编剧草稿生成器")
    ap.add_argument("--prefetched", required=True, help="Step 0-pre 输出的 prefetched_topics.json")
    ap.add_argument("--output", required=True, help="输出草稿 JSON 路径")
    ap.add_argument("--config", default="", help="可选 config.json 路径")
    ap.add_argument("--draft-file", default="", help="复用已有草稿文件（跳过 LLM 调用）")
    ap.add_argument("--provider", default="", help="覆盖 llm.provider (auto/openai_compatible/gemini/ollama/rule)")
    ap.add_argument("--base-url", default="", help="覆盖 llm.baseUrl")
    ap.add_argument("--model", default="", help="覆盖 llm.model")
    ap.add_argument("--api-key-env", default="", help="覆盖 llm.apiKeyEnv")
    ap.add_argument("--no-intro", action="store_true", help="禁用片头时保留完整欢迎导语")
    args = ap.parse_args()

    out_path = Path(args.output).resolve()
    out_path.parent.mkdir(parents=True, exist_ok=True)

    if args.draft_file:
        src = Path(args.draft_file).resolve()
        draft = json.loads(src.read_text(encoding="utf-8"))
        out_path.write_text(json.dumps(draft, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"[Step 0-LLM] 已直接复用草稿 {src} -> {out_path}")
        return

    cfg, _ = load_config(args.config or None)
    llm_cfg = dict(cfg.get("llm") or {})
    if args.provider:
        llm_cfg["provider"] = args.provider
    if args.base_url:
        llm_cfg["baseUrl"] = args.base_url
    if args.model:
        llm_cfg["model"] = args.model
    if args.api_key_env:
        llm_cfg["apiKeyEnv"] = args.api_key_env

    prefetched = json.loads(Path(args.prefetched).resolve().read_text(encoding="utf-8"))
    provider = (llm_cfg.get("provider") or "auto").strip().lower()
    if provider == "auto":
        provider = resolve_auto_provider(llm_cfg)

    print(f"[Step 0-LLM] provider={provider}" + (f" model={llm_cfg.get('model')}" if llm_cfg.get("model") else ""), flush=True)

    prompt = build_user_prompt(prefetched)
    if provider == "openai_compatible":
        draft = call_openai_compatible(prompt, llm_cfg)
    elif provider == "gemini":
        draft = call_gemini(prompt, llm_cfg)
    elif provider == "ollama":
        draft = call_ollama(prompt, llm_cfg)
    elif provider == "rule":
        print("[Step 0-LLM] 未配置外部 LLM 模型/凭据或指定 rule 模式，使用确定性规则编排。", flush=True)
        intro_cfg = (cfg.get("paths", {}) or {}).get("introVideo", "")
        has_intro = False
        if not args.no_intro and intro_cfg:
            ip = Path(intro_cfg).expanduser()
            if not ip.is_absolute():
                ip = (Path(args.config).resolve().parent if args.config else Path(__file__).resolve().parent.parent.parent) / ip
            has_intro = ip.exists() and ip.is_file() and ip.stat().st_size > 0
        draft = rule_based_draft(prefetched, has_intro=has_intro)
    else:
        raise ValueError(f"未知 llm.provider: {provider}")

    draft["_llmMeta"] = {"provider": provider, "model": llm_cfg.get("model") or "deterministic-rule"}
    out_path.write_text(json.dumps(draft, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[Step 0-LLM 完成] 输出草稿 ({len(draft.get('items', []))} 条) -> {out_path}")


if __name__ == "__main__":
    main()
