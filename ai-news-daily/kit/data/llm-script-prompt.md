# 大模型分镜脚本生成指南（v4 定稿规范 · 支持视觉语音严格对齐 + 自动大屏片头）

日常制作优先采用 **v4 `--raw-topics` 原始选题输入**（由 `0_prefetch_blocks.mjs` → `0_llm_draft.py` → `1_compile_kit.py` 自动预抓区块并编排）；若直接生成完整分镜，也可使用 **v3 `--input` 剧本格式**。

---

## 一、口播与视觉对齐硬约束（v4 / v3 通用）

1. **片头欢迎语不重复**
   - 当前流水线默认启用 4.40s 演播室大屏推近片头（已含「大家好，欢迎来到今天的AI每日分享」），`meta.coverNarration` 直接用 **「本期【AI 快讯】，今日精选 N 条重要动态：……」** 开篇，不要再写「欢迎收看/来到」。
   - `meta.outroNarration` 固定单独放在结尾，正文 `say`/`narration` 结尾绝不重复「今天的 AI 快讯就到这里，我们明天见。」

2. **每条 2 个 `subScenes` / `beats`，画面与声音 100% 同步**
   - 第一幕（`KEY FACT`）只讲本条的核心事件与事实，右侧只锁死对应这一幕实证区块（`anchors`）或主视觉卡；
   - 第二幕（`DEEP DIVE` / `BENCHMARK` / `HANDOVER` / `ROLLOUT` / `ACCOUNTABILITY`）只讲对比数据、价位排期或合规红线，右侧卡片（`cardType` / `cardData`）必须严格对应该幕口播内容，禁止前后错位或复用同一指标。
   - **日期型主数字**（如 `12.23 退役`、`11.24`）在 `metric-hero` 里用 `staticValue` 静态直出，不用递增 `value` 动画。

3. **口播标点与专名**
   - 按自然中文短句与标点书写即可（流水线会按 `subScene` **整段合成 Qwen3-TTS** 保证韵律连贯，并用 Whisper `word_timestamps=True` 反齐 8~24 字单行显示字幕）。
   - 用 `【关键词】` 标出 1~2 个核心词供字幕与实时焦点框高亮（TTS 送入时会自动剥离括号）。
   - 连字符日期如 `11-23` 与 `config.json` `tts.pronunciationDict` 内的专名（`Hy-MT3`、`Sol`、`GPT-6.2`、`GGUF`、`FCA` 等）由 `kit_bridge_tts.py` 自动转换读法，字幕仍保留专业写法。

4. **标题高亮精确命中**
   - `highlightWord` **必须是 `title`/`headline` 中逐字出现的子串**，荧光笔动效才能准确划线。

---

## 二、v4 `--raw-topics` 推荐结构（参考 `data/raw-topics-1125-example.json`）

```json
{
  "meta": {
    "brand": "AI 快讯",
    "date": "2026.11.25",
    "theme": "red",
    "coverNarration": "本期【AI 快讯】，今日精选……下面逐条拆解详情。"
  },
  "topics": [
    {
      "id": "01",
      "category": "开源模型",
      "categoryColor": "accent",
      "title": "主标题",
      "highlightWord": "必在title中的子串",
      "url": "https://真实核验过发布日期的原文链接",
      "source": "来源：站点 (2026.11.24)",
      "bigMetric": "核心指标",
      "bigMetricLabel": "简短说明",
      "focusKeywords": ["关键词1", "关键词2"],
      "beats": [
        {
          "tag": "KEY FACT",
          "bigMetric": "指标1",
          "bigMetricLabel": "说明1",
          "pointText": "左侧要点卡片文字",
          "say": "这一幕的口播，用【】标出重点",
          "anchors": [
            { "matchDom": "原文页面英文/中文句子片段", "triggerBy": "口播触发词", "label": "原文焦点：简短说明" }
          ]
        },
        {
          "tag": "BENCHMARK",
          "bigMetric": "指标2",
          "bigMetricLabel": "说明2",
          "pointText": "第二幕要点",
          "say": "第二幕口播",
          "preferCard": true,
          "cardType": "repo-card | metric-hero | quote-card | timeline-flow | bar-chart | comparison-table",
          "cardData": {}
        }
      ]
    }
  ]
}
```

- 只输出纯 JSON，不要包裹多余解释；若目标网页被反爬/仅有标题无正文（如 Discourse 跳转页），设 `"preferCard": true` 并写好结构化 `cardType`/`cardData` 卡片，避免强抓空白截图。
