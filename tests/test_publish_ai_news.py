"""publish_ai_news 简介页脚单测:追加 GitHub 与网页端 AI 日报地址并去重。

不触外网:只测纯函数 _append_desc_footer,不调用真实发布接口。
"""
from __future__ import annotations

import sys
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC))

import publish_ai_news as pan

GITHUB_LINE = "项目地址：https://github.com/wzx011011/ai-news-daily"
WEB_LINE = "网页端 AI 日报：https://hot.5945.top"


def test_constants_are_the_confirmed_urls():
    assert pan.GITHUB_URL == "https://github.com/wzx011011/ai-news-daily"
    assert pan.AI_NEWS_WEB_URL == "https://hot.5945.top"


def test_appends_both_lines_when_no_links():
    desc = "今日 AI 快讯正文。\n第二行。"
    assert pan._append_desc_footer(desc) == f"{desc}\n\n{GITHUB_LINE}\n{WEB_LINE}"


def test_does_not_duplicate_github_url():
    desc = f"正文。\n{GITHUB_LINE}"
    out = pan._append_desc_footer(desc)
    assert out == f"{desc}\n\n{WEB_LINE}"
    assert out.count(pan.GITHUB_URL) == 1


def test_does_not_duplicate_web_url():
    desc = f"正文。\n{WEB_LINE}"
    out = pan._append_desc_footer(desc)
    assert out == f"{desc}\n\n{GITHUB_LINE}"
    assert out.count(pan.AI_NEWS_WEB_URL) == 1


def test_both_present_unchanged_except_trailing_whitespace():
    desc = f"正文。\n\n{GITHUB_LINE}\n{WEB_LINE}\n\n  "
    assert pan._append_desc_footer(desc) == \
        f"正文。\n\n{GITHUB_LINE}\n{WEB_LINE}"


def test_empty_desc_returns_only_footer():
    assert pan._append_desc_footer("") == f"{GITHUB_LINE}\n{WEB_LINE}"
    assert pan._append_desc_footer("  \n\n ") == f"{GITHUB_LINE}\n{WEB_LINE}"


def test_social_links_fit_with_disclosure_and_topics():
    from ai_news_links import social_text
    for body in ("快讯", "正文" * 600, "文" * 890 + GITHUB_LINE + "文" * 300,
                 GITHUB_LINE + "\n" + WEB_LINE):
        out = social_text(body, "AI快讯,人工智能", "本期使用 AI 配音。")
        assert len(out) <= 1000
        assert out.count(pan.GITHUB_URL) == out.count(pan.AI_NEWS_WEB_URL) == 1
        assert out.endswith("#AI快讯 #人工智能")
        assert "本期使用 AI 配音。" in out
