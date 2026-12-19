"""Shared AI news description links for Bilibili, Xiaohongshu and Douyin."""
GITHUB_URL = "https://github.com/wzx011011/ai-news-daily"
AI_NEWS_WEB_URL = "https://hot.5945.top"


def append_desc_footer(desc: str) -> str:
    """在简介末尾追加项目地址与网页端 AI 日报页脚,已包含的 URL 不重复。"""
    body = desc.rstrip()
    missing = []
    if GITHUB_URL not in body:
        missing.append(f"项目地址：{GITHUB_URL}")
    if AI_NEWS_WEB_URL not in body:
        missing.append(f"网页端 AI 日报：{AI_NEWS_WEB_URL}")
    if not missing:
        return body
    footer = "\n".join(missing)
    if not body:
        return footer
    return f"{body}\n\n{footer}"


def social_text(desc: str, tags: str, disclosure: str = "") -> str:
    """Reserve space for both URLs, the disclosure and tags before shortening copy."""
    hashtags = " ".join("#" + t.strip().lstrip("#") for t in tags.split(",") if t.strip())
    suffix = ("\n" + hashtags) if hashtags else ""
    body = desc.strip()
    def render(copy):
        if disclosure and disclosure not in copy:
            copy = (copy + "\n\n" + disclosure).strip()
        return append_desc_footer(copy) + suffix

    text = render(body)
    if len(text) <= 1000:
        return text
    budget = 1000 - len(render("…"))
    if budget < 1:
        raise ValueError("标签与固定简介超过平台字数限制")
    cut = body[:budget].rstrip()
    for url in (GITHUB_URL, AI_NEWS_WEB_URL):
        start = body.rfind(url, 0, budget + len(url))
        if 0 <= start < budget < start + len(url):
            cut = cut[:start].rstrip()
    return render(cut + "…")
