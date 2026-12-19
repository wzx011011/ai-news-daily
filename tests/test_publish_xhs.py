"""小红书文案与投稿模式测试。"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import publish_xhs as px

SAMPLE_DESC = """《AI 快讯》12月2日早报(内容窗口:昨天 12月1日 全天+今晨)

1. 模型发布 · Amazon Ergo(1.1T 总参)
2. 开源生态 · DeepSeek DeepInfer 适配昇腾 950

每条新闻均经正文级日期核对，只覆盖昨天一整天。
本版为报刊引擎 v4:动态演播室片头 + 配音句级对齐逐句字幕。
配音由本地 Qwen3-TTS 克隆音色「小智」生成。
自制资讯播报,只装昨天的新闻。
"""


class PublishXhsTests(unittest.TestCase):
    def test_adapt_title_handles_short_and_long_titles(self):
        short, truncated = px.adapt_title("短标题测试")
        self.assertEqual(short, "短标题测试")
        self.assertFalse(truncated)

        full = "AI快讯·12月2日:亚马逊Ergo开源×DeepSeek适配昇腾"
        compact, truncated = px.adapt_title(full)
        self.assertTrue(truncated)
        self.assertLessEqual(len(compact), 20)
        self.assertIn("亚马逊Ergo", compact)

    def test_strip_automation_boilerplate_and_adapt_desc(self):
        cleaned = px.strip_automation_boilerplate(SAMPLE_DESC)
        self.assertIn("Amazon Ergo", cleaned)
        self.assertIn("每条新闻均经正文级日期核对", cleaned)
        self.assertNotIn("报刊引擎", cleaned)
        self.assertNotIn("Qwen3-TTS", cleaned)
        self.assertNotIn("自制资讯播报", cleaned)

        full_title = "AI快讯·12月2日:亚马逊Ergo开源×DeepSeek适配昇腾"
        adapted = px.adapt_desc(SAMPLE_DESC, full_title, title_truncated=True)
        self.assertTrue(adapted.startswith(full_title))
        self.assertNotIn("Qwen3-TTS", adapted)

        raw_kept = px.adapt_desc(SAMPLE_DESC, full_title, title_truncated=False, strip_boilerplate=False)
        self.assertIn("Qwen3-TTS", raw_kept)

    def test_adapt_tags_deduplicates_and_caps_at_ten(self):
        raw = "#AI快讯, 人工智能, #AI快讯, " + ", ".join(f"标签{i}" for i in range(15))
        tags = px.adapt_tags(raw).split(",")
        self.assertEqual(len(tags), 10)
        self.assertEqual(tags[0], "AI快讯")
        self.assertEqual(tags[1], "人工智能")

    def test_explicit_modes(self):
        for opts, mode in [([], "draft"), (["--prepare-only"], "prepare"), (["--publish"], "publish")]:
            args = px.build_parser().parse_args(["--video", "video.mp4", "--title", "AI快讯", *opts])
            self.assertEqual(args.submit_mode, mode)
