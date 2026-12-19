# -*- coding: utf-8 -*-
"""AIHOT 每日快讯候选池拉取与正文预抓脚本离线单元测试（兼容 unittest / pytest）。"""
from __future__ import annotations

import datetime as dt
import gzip
import io
import json
import socket
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

SRC = Path(__file__).resolve().parents[1] / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

import fetch_aihot_candidates as fac  # noqa: E402


class _FakeHTTPResponse:
    """模拟 urllib.request.urlopen 上下文管理器响应对象。"""

    def __init__(
        self,
        body: bytes,
        headers: dict[str, str] | None = None,
        status: int = 200,
    ) -> None:
        self._body = body
        self.headers = headers or {}
        self.status = status

    def read(self, amt: int = -1) -> bytes:
        if amt is None or amt < 0:
            return self._body
        return self._body[:amt]

    def __enter__(self) -> _FakeHTTPResponse:
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        return False


def _make_item(
    item_id: str,
    *,
    title: str = "测试新闻标题",
    source_name: str = "The Verge · AI",
    url: str | None = None,
    score: float = 70.0,
    selected: bool = False,
    category: str = "ai-products",
    published_at: str = "2026-12-01T12:00:00.000Z",
    summary: str = "AIHOT 中文摘要",
    reason: str = "AIHOT 精选理由",
) -> dict:
    return {
        "id": item_id,
        "title": title,
        "originalTitle": f"Original {title}",
        "summary": summary,
        "source": {"name": source_name},
        "links": {
            "original": url or f"https://example.com/2026/12/01/{item_id}",
            "aihot": f"https://example.org/items/{item_id}",
        },
        "publishedAt": published_at,
        "discoveredAt": published_at,
        "category": category,
        "score": score,
        "selected": selected,
        "reason": reason,
    }


class TestGzipAndPagination(unittest.TestCase):
    def test_gzip_decompression_and_required_headers(self) -> None:
        payload = {"ok": True, "db": "ok", "ms": 2}
        gz_bytes = gzip.compress(json.dumps(payload).encode("utf-8"))
        seen_requests = []

        def fake_urlopen(req, timeout=15.0):
            seen_requests.append(req)
            return _FakeHTTPResponse(
                gz_bytes,
                headers={"Content-Encoding": "gzip", "Content-Type": "application/json"},
            )

        with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
            res = fac.http_get_json("http://example.local:3000/api/health")

        self.assertEqual(res, payload)
        self.assertEqual(len(seen_requests), 1)
        hdrs = {k.lower(): v for k, v in seen_requests[0].header_items()}
        self.assertEqual(hdrs.get("accept-encoding"), "gzip")
        self.assertEqual(hdrs.get("user-agent"), "ai-news-daily/1.0")

    def test_gzip_magic_bytes_without_header(self) -> None:
        raw = gzip.compress(b'{"items": []}')
        self.assertEqual(fac.decompress_body(raw, None), b'{"items": []}')

    def test_cursor_pagination_and_cycle_guard(self) -> None:
        pages_by_cursor = {
            None: {
                "items": [_make_item("a1"), _make_item("a2")],
                "page": {"count": 2, "hasMore": True, "nextCursor": "cur_2"},
            },
            "cur_2": {
                "items": [_make_item("a3")],
                "page": {"count": 1, "hasMore": True, "nextCursor": "cur_3"},
            },
            "cur_3": {
                "items": [_make_item("a4")],
                "page": {"count": 1, "hasMore": False, "nextCursor": None},
            },
        }
        seen_urls = []

        def fake_get(url: str, timeout: float = 15.0):
            seen_urls.append(url)
            qs = fac.urllib.parse.parse_qs(fac.urllib.parse.urlsplit(url).query)
            cursor = qs.get("cursor", [None])[0]
            return pages_by_cursor[cursor]

        with mock.patch.object(fac, "http_get_json", side_effect=fake_get):
            items, page_count = fac.fetch_all_items("https://example.org", page_size=2)

        self.assertEqual(page_count, 3)
        self.assertEqual([it["id"] for it in items], ["a1", "a2", "a3", "a4"])
        self.assertIn("cursor=cur_2", seen_urls[1])
        self.assertIn("cursor=cur_3", seen_urls[2])

        # 验证异常重复 cursor 不会死循环
        loop_payload = {
            "items": [_make_item("loop1")],
            "page": {"count": 1, "hasMore": True, "nextCursor": "stuck_cursor"},
        }
        with mock.patch.object(fac, "http_get_json", return_value=loop_payload):
            items2, pages2 = fac.fetch_all_items("https://example.org", max_pages=10)
        self.assertEqual(pages2, 2)
        self.assertEqual(len(items2), 2)


class TestSignalBucketsDedupAndRanking(unittest.TestCase):
    def test_classify_source_buckets(self) -> None:
        self.assertEqual(fac.classify_source_bucket("SOTA 更新 · Antigravity"), fac.BUCKET_SOTA)
        self.assertEqual(fac.classify_source_bucket("SOTA 更新 · Claude Code"), fac.BUCKET_SOTA)
        self.assertEqual(fac.classify_source_bucket("SOTA 更新 · Codex"), fac.BUCKET_SOTA)
        self.assertEqual(fac.classify_source_bucket("GitHub AI 爆款 · 日榜"), fac.BUCKET_GITHUB)
        self.assertEqual(fac.classify_source_bucket("GitHub AI 爆款 · 新锐黑马"), fac.BUCKET_GITHUB)
        self.assertEqual(fac.classify_source_bucket("GitHub AI 爆款 · 重点 Release"), fac.BUCKET_GITHUB)
        for src in ("B站综合热门", "B站本周AI新视频", "B站视频剪辑教程", "抖音热搜"):
            self.assertEqual(fac.classify_source_bucket(src), fac.BUCKET_VIDEO_SOCIAL)
        for src in ("Berkeley AI Research", "The Verge · AI", "OpenAI News", "TechCrunch · AI"):
            self.assertEqual(fac.classify_source_bucket(src), fac.BUCKET_AI_MEDIA)

    def test_deduplicate_by_id_and_normalized_url(self) -> None:
        items = [
            _make_item("dup1", source_name="The Verge · AI", score=60, url="https://www.example.com/post/1/?utm_source=x#top"),
            _make_item("dup1", source_name="The Verge · AI", score=80, selected=True, url="https://example.com/post/1"),
            _make_item("dup_url", source_name="SOTA 更新 · Cursor", score=55, url="https://example.com/post/1?ref=hn"),
            _make_item("uniq", source_name="OpenAI News", score=75, url="https://openai.com/index/demo/"),
        ]
        unique, removed = fac.deduplicate_items(items)
        self.assertEqual(removed, 2)
        self.assertEqual(len(unique), 2)
        # SOTA 更新优先级更高，URL 冲突时保留 SOTA 条目
        by_id = {it["id"]: it for it in unique}
        self.assertIn("dup_url", by_id)
        self.assertIn("uniq", by_id)

    def test_sota_and_github_priority_and_quota(self) -> None:
        now = dt.datetime(2026, 12, 2, 8, 0, tzinfo=fac.TZ_CN)
        items = []
        # 大量高分普通媒体与社媒条目
        for i in range(15):
            items.append(_make_item(f"media_{i}", source_name="TechCrunch · AI", score=82 + (i % 5), selected=True))
        for i in range(8):
            items.append(_make_item(f"social_{i}", source_name="B站综合热门", score=95))
        # SOTA 与 GitHub 爆款条目（即便 AIHOT 原分略低，仍应拿到高排位和配额）
        items.append(_make_item("sota_1", source_name="SOTA 更新 · Claude Code", score=65, category="ai-products"))
        items.append(_make_item("sota_2", source_name="SOTA 更新 · Antigravity", score=62, category="ai-models"))
        items.append(_make_item("gh_1", source_name="GitHub AI 爆款 · 新锐黑马", score=64, category="ai-products"))
        items.append(_make_item("gh_2", source_name="GitHub AI 爆款 · 重点 Release", score=60, category="ai-models"))
        # 一条明显旧闻
        items.append(_make_item("old_1", source_name="The Verge · AI", score=85, published_at="2026-11-20T00:00:00Z"))

        hot_topics = [
            {
                "rank": 1,
                "id": "media_0",
                "title": "热点新闻",
                "sourceCount": 4,
                "sourceNames": ["The Verge · AI", "TechCrunch · AI"],
                "links": {"original": "https://example.com/2026/12/01/media_0", "story": "https://example.org/story/1"},
            }
        ]

        selected, bucket_all = fac.select_candidates(items, hot_topics=hot_topics, limit=10, now=now)
        self.assertEqual(len(selected), 10)
        self.assertEqual(bucket_all[fac.BUCKET_SOTA], 2)
        self.assertEqual(bucket_all[fac.BUCKET_GITHUB], 2)

        selected_ids = [c["id"] for c in selected]
        # SOTA 与 GitHub 条目全部入选且排名前列
        for must_id in ("sota_1", "sota_2", "gh_1", "gh_2"):
            self.assertIn(must_id, selected_ids)
        # SOTA 条目排在所有非热点常规媒体前面
        sota_ranks = [c["rank"] for c in selected if c["bucket"] == fac.BUCKET_SOTA]
        plain_media_ranks = [
            c["rank"] for c in selected if c["bucket"] == fac.BUCKET_AI_MEDIA and not c["hot_topic"]
        ]
        self.assertTrue(sota_ranks and plain_media_ranks)
        self.assertLess(max(sota_ranks), min(plain_media_ranks))
        # 热点条目获得 hot_topic 关联与加权
        media0 = next(c for c in selected if c["id"] == "media_0")
        self.assertIsNotNone(media0["hot_topic"])
        self.assertEqual(media0["hot_topic"]["rank"], 1)
        self.assertGreater(media0["score_breakdown"]["hot_topic_bonus"], 0)
        # video_social 受到占比上限控制
        social_selected = [c for c in selected if c["bucket"] == fac.BUCKET_VIDEO_SOCIAL]
        self.assertLessEqual(len(social_selected), 2)
        # 旧闻被降权未进入前 10
        self.assertNotIn("old_1", selected_ids)


class TestHTMLExtractionAndBodyFetch(unittest.TestCase):
    def test_extract_article_json_ld_and_clean_body(self) -> None:
        sample_html = """<!doctype html>
        <html>
          <head>
            <title>OpenAI Launches New Agent</title>
            <meta property="article:published_time" content="2026-11-30T10:00:00Z" />
            <script type="application/ld+json">
              {"@context": "https://schema.org", "@graph": [
                {"@type": "NewsArticle", "datePublished": "2026-12-01T14:20:00Z", "headline": "Test"}
              ]}
            </script>
            <style>.hidden { display: none; }</style>
          </head>
          <body>
            <nav><p>Home About Pricing Sign In Subscribe Newsletter</p></nav>
            <article>
              <header>
                <h1>OpenAI Launches New Agent</h1>
                <span aria-hidden="true">Icon</span>
                <time datetime="2026-12-01T14:20:00Z">Dec 1, 2026</time>
              </header>
              <p>OpenAI announced today that its new autonomous agent is rolling out globally to Plus subscribers with major reasoning upgrades.</p>
              <p>The release introduces faster tool orchestration, deterministic sandbox execution, and enterprise audit logs across Europe and Asia.</p>
              <p>Independent benchmarks show a 28 percent reduction in latency while preserving accuracy on multi-step coding tasks.</p>
            </article>
            <footer><p>Copyright 2026 Example Media All Rights Reserved.</p></footer>
          </body>
        </html>"""

        info = fac.extract_article_info(sample_html, url="https://example.com/news/agent", max_chars=2000)
        self.assertFalse(info["is_blocked"])
        self.assertEqual(info["extracted_published_at"], "2026-12-01T14:20:00Z")
        self.assertEqual(info["extracted_published_source"], "json_ld:datePublished")
        self.assertIn("autonomous agent is rolling out globally", info["body_excerpt"])
        self.assertIn("28 percent reduction in latency", info["body_excerpt"])
        self.assertNotIn("Subscribe Newsletter", info["body_excerpt"])
        self.assertNotIn("Copyright 2026 Example Media", info["body_excerpt"])

    def test_extract_meta_and_time_fallbacks(self) -> None:
        html_meta = """<html><head>
          <meta property="article:published_time" content="2026-12-01T08:30:00+00:00">
        </head><body><main><p>This is a detailed engineering post about model quantization and speculative decoding speedups in production.</p></main></body></html>"""
        info1 = fac.extract_article_info(html_meta)
        self.assertEqual(info1["extracted_published_source"], "meta:article:published_time")
        self.assertEqual(info1["extracted_published_at"], "2026-12-01T08:30:00+00:00")

        html_time = """<html><body><article>
          <time datetime="2026-12-01">December 1, 2026</time>
          <p>Release notes for version 2.4 include native MCP integration, streaming diffs, and lower memory footprint.</p>
        </article></body></html>"""
        info2 = fac.extract_article_info(html_time)
        self.assertEqual(info2["extracted_published_source"], "time_tag")
        self.assertEqual(info2["extracted_published_at"], "2026-12-01")

    def test_ignores_related_footer_time_and_uses_embedded_json_date(self) -> None:
        ssr_html = """<html><body>
          <main>
            <p>First long paragraph about the new assistant launch across global subscribers.</p>
            <p>Second long paragraph explaining enterprise controls and regional rollout details.</p>
            <p>Third long paragraph covering privacy boundaries and default behavior for teams.</p>
            <p>Fourth long paragraph describing API integration and upcoming roadmap milestones.</p>
            <section>
              <h2>Keep reading</h2>
              <time datetime="2026-11-10T10:00:00Z">Nov 10, 2026</time>
            </section>
          </main>
          <script>self.__next_f.push([1, "{\\"publicationDateText\\":\\"December 2, 2026\\"}"])</script>
        </body></html>"""
        info = fac.extract_article_info(ssr_html)
        self.assertEqual(info["extracted_published_at"], "December 2, 2026")
        self.assertEqual(info["extracted_published_source"], "embedded_json:publicationDateText")

    def test_cloudflare_challenge_degrades_gracefully(self) -> None:
        cf_html = "<html><head><title>Just a moment...</title></head><body>Enable JavaScript and cookies to continue</body></html>"
        info = fac.extract_article_info(cf_html, url="https://blocked.example.com/2026/12/01/post")
        self.assertTrue(info["is_blocked"])
        self.assertEqual(info["extracted_published_at"], "2026-12-01")
        self.assertEqual(info["extracted_published_source"], "url_path")

    def test_concurrent_fetch_isolates_failures(self) -> None:
        candidates = [
            {
                "id": "ok1",
                "original_url": "https://good.example.com/article",
                "published_at": "2026-12-01T10:00:00Z",
                "summary": "摘要1",
            },
            {
                "id": "err403",
                "original_url": "https://cf.example.com/2026/12/01/post",
                "published_at": "2026-12-01T11:00:00Z",
                "summary": "摘要2",
            },
            {
                "id": "timeout1",
                "original_url": "https://slow.example.com/post",
                "published_at": "2026-12-01T12:00:00Z",
                "summary": "摘要3",
            },
            {
                "id": "pdf1",
                "original_url": "https://arxiv.example.com/paper.pdf",
                "published_at": "2026-12-01T09:00:00Z",
                "summary": "摘要4",
            },
        ]

        ok_html = (
            "<html><head><meta property='article:published_time' content='2026-12-01T10:00:00Z'></head>"
            "<body><article><p>" + ("Detailed AI benchmark results and architecture notes. " * 6) + "</p></article></body></html>"
        ).encode("utf-8")

        def fake_urlopen(req, timeout=15.0):
            u = req.full_url
            if "good.example.com" in u:
                return _FakeHTTPResponse(gzip.compress(ok_html), headers={"Content-Type": "text/html; charset=utf-8", "Content-Encoding": "gzip"})
            if "cf.example.com" in u:
                raise urllib.error.HTTPError(u, 403, "Forbidden", hdrs=None, fp=io.BytesIO(b""))
            if "slow.example.com" in u:
                raise socket.timeout("timed out")
            if "arxiv.example.com" in u:
                return _FakeHTTPResponse(b"%PDF-1.7", headers={"Content-Type": "application/pdf"})
            raise AssertionError(f"Unexpected URL {u}")

        with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
            stats = fac.enrich_candidates_with_bodies(
                candidates,
                issue_date=dt.date(2026, 12, 2),
                target_news_date=dt.date(2026, 12, 1),
                fetch_body=True,
                timeout=3.0,
                workers=4,
            )

        self.assertEqual(stats["ok"], 1)
        self.assertEqual(stats["blocked"], 1)
        self.assertEqual(stats["timeout"], 1)
        self.assertEqual(stats["skipped_non_html"], 1)

        by_id = {c["id"]: c for c in candidates}
        self.assertGreater(by_id["ok1"]["body_char_count"], 120)
        self.assertEqual(by_id["ok1"]["date_check"]["assessment"], "match_t1")
        # 失败条保留 AIHOT 摘要，且 URL 路径日期仍被兜底提取
        self.assertEqual(by_id["err403"]["summary"], "摘要2")
        self.assertEqual(by_id["err403"]["extracted_published_at"], "2026-12-01")
        self.assertEqual(by_id["timeout1"]["body_fetch_status"], "timeout")
        self.assertEqual(by_id["pdf1"]["body_fetch_status"], "skipped_non_html")


class TestDateCheckAndCLI(unittest.TestCase):
    def test_evaluate_date_check_detects_stale_republish(self) -> None:
        res = fac.evaluate_date_check(
            "2026-12-01T12:00:00Z",
            "2026-11-20T09:00:00Z",
            issue_date=dt.date(2026, 12, 2),
            target_news_date=dt.date(2026, 12, 1),
        )
        self.assertTrue(res["date_mismatch"])
        self.assertEqual(res["assessment"], "stale_republish_suspected")

    def test_cli_end_to_end_no_fetch_body(self) -> None:
        health_resp = {"ok": True, "db": "ok", "ms": 1}
        items_resp = {
            "items": [
                _make_item("sota1", title="Claude Code 发布 1.5", source_name="SOTA 更新 · Claude Code", score=72, selected=True),
                _make_item("gh1", title="开源 Agent 框架爆火", source_name="GitHub AI 爆款 · 日榜", score=68),
            ],
            "page": {"count": 2, "hasMore": False, "nextCursor": None},
        }
        hot_resp = {"items": []}

        def fake_get_json(url: str, timeout: float = 15.0):
            if "/api/health" in url:
                return health_resp
            if "/api/v1/hot-topics" in url:
                return hot_resp
            if "/api/v1/items" in url:
                return items_resp
            raise AssertionError(url)

        with tempfile.TemporaryDirectory() as tmpdir:
            out_json = Path(tmpdir) / "candidates-1202.json"
            with mock.patch.object(fac, "http_get_json", side_effect=fake_get_json):
                rc = fac.main([
                    "--date", "2026-12-02",
                    "--limit", "10",
                    "--no-fetch-body",
                    "--output", str(out_json),
                    "--api-base", "http://mock-aihot:3000",
                ])
            self.assertEqual(rc, 0)
            self.assertTrue(out_json.exists())
            out_md = out_json.with_suffix(".md")
            self.assertTrue(out_md.exists())

            data = json.loads(out_json.read_text(encoding="utf-8"))
            self.assertEqual(data["issue_mmdd"], "1202")
            self.assertEqual(data["target_news_date"], "2026-12-01")
            self.assertEqual(data["stats"]["selected_count"], 2)
            self.assertEqual(data["candidates"][0]["bucket"], fac.BUCKET_SOTA)
            self.assertEqual(data["candidates"][1]["bucket"], fac.BUCKET_GITHUB)

            md_text = out_md.read_text(encoding="utf-8")
            self.assertIn("Claude Code 发布 1.5", md_text)
            self.assertIn("sota_changelog", md_text)
            self.assertIn("github_hot", md_text)


if __name__ == "__main__":
    unittest.main()
