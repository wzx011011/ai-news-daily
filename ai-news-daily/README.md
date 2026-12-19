# AI快讯日报（ai-news-daily）

把当天的 AI 要闻——核过发布日期、配好真实素材——自动编成一条报刊风口播视频：
整段配音 + 词级字幕对齐 + 原文证据上屏 + 杂志封面，一条命令出片。

![成片封面](docs/assets/cover.jpg)

- 代表成片（报刊版）：[BV1Guyfz7ES2](https://www.bilibili.com/video/BV1Guyfz7ES2/)
- 编辑方法论（这套链真正的壁垒）：[`docs/editorial-rules.md`](docs/editorial-rules.md)

## 特点

- **所见即对齐**：旁白按幕整段合成（Qwen3-TTS/MLX），再用 Whisper 词级时间戳
  反向切出 8~24 字单行字幕，画面卡在旁白的字上；
- **证据上屏**：抓原文长图 + DOM 锚点荧光笔，讲到哪、原句高亮到哪；
- **渲染前 QC 自愈**：ASR 回环校验 hard CER（整体 ≤6% / 单条 ≤12%），超标自动重录；
- **同日防重**：进程锁 + 原子完成标记，重跑须显式 `--force`，不会重复配音/投稿；
- **可选片头**：演播室大屏动态推近（素材自备，见 `kit/assets/README.md`）；
- **封面安全区**：标题/卡片压进 4:3 信息流安全区，并自动产出裁切自检图。

## 流水线

```text
候选池(fetch_aihot_candidates.py, AIHOT /api/v1/items)
  → 大模型/规则编排审校(raw-topics 或 v3 剧本, 见 kit/data/llm-script-prompt.md)
  → 0a 剧本预检 → 0b 证据抓取(原文截图/DOM/OG 图, 空白页门禁)
  → 1 整段 TTS + Whisper 词级对齐 → 1.5 音频 QC(超标重录)
  → 2 逐帧渲染(VideoToolbox 硬编) → 3 混流(-16 LUFS 人声 + BGM 闪避)
  → 4 杂志封面 → 5 发布(可选) → 6 NAS 归档 + md5 校验(可选)
```

入口分工：`daily_chain.py` 是外壳（当日锁/完成标记/代理预检/内存纪律），
`chain/kit_daily_chain.py` 是本体全流程（支持 `--raw-topics` 选题直出与 `--input` 剧本双模）。

## 环境要求

| 场景 | 要求 |
|---|---|
| 只看网页预览 | Python 3.10+、Node 18+（`cd kit/pipeline && npm install`） |
| 完整出片 | Apple Silicon Mac（VideoToolbox 硬编 + MLX TTS）、ffmpeg/ffprobe、Playwright Chromium |

完整出片另需自备（见下「素材与模型自备」）：Qwen3-TTS-0.6B（MLX）、
faster-whisper 模型、参考音色、片头/BGM（可选）、字体（可选）。

## 快速开始

```bash
cd ai-news-daily
cp config.example.json config.json   # 按下表改 paths 后再跑完整链
cd kit/pipeline && npm install && cd ../..
pip install -r requirements.txt      # 完整出片才需要
```

`config.json` 必填项（相对路径以本包根目录为基准；Python 路径留空 = 用当前解释器）：

| 键 | 说明 |
|---|---|
| `paths.ttsPython` / `qcPython` / `macPython` / `muxPython` | 各阶段 venv 的 python（可同填一个 venv） |
| `paths.qwenModelDir` | Qwen3-TTS-0.6B MLX 模型目录 |
| `paths.whisperModelDir` | faster-whisper 模型目录 |
| `paths.refAudio` / `refTranscript` | 你的参考音色与逐字稿（见 `refs/README.md`） |
| `llm.*`（raw-topics 模式） | provider/baseUrl/model/apiKeyEnv；不配时 `auto` 回退确定性规则编排 |

先出网页预览核版式（不需要 TTS 与模型）：

```bash
python3 daily_chain.py \
  --input kit/data/sample-news-ai.json \
  --mmdd 1125 --date 2026.11.25 \
  --title "AI快讯·11月25日:示例" \
  --preview-only --skip-evidence --no-intro
# 产物：kit/output/preview_1125.html
```

完整出片（先关发布与归档自检）：

```bash
# 方式一：v3 剧本（样例在 kit/data/sample-news-ai.json）
python3 daily_chain.py \
  --input kit/data/sample-news-ai.json \
  --mmdd 1125 --date 2026.11.25 \
  --title "AI快讯·11月25日:主打一×主打二" --tags "AI快讯,人工智能" \
  --no-publish --skip-nas

# 方式二：v4 选题直出（自动抓区块 + LLM/规则编排分镜，文案规范见 llm-script-prompt.md）
python3 daily_chain.py \
  --raw-topics <你的 raw-topics JSON 路径> \
  --mmdd 1125 --date 2026.11.25 \
  --title "AI快讯·11月25日:主打一×主打二" --tags "AI快讯,人工智能" \
  --no-publish --skip-nas
# 产物：kit/output/ai_daily_1125_qwen.mp4、cover.jpg、cover_feed_preview.jpg
```

候选池（可选上游）：`fetch_aihot_candidates.py` 对接自建 AIHOT 只读接口
（约定见脚本头：`GET /api/v1/items`、`GET /api/v1/hot-topics`），
部署地址用 `AIHOT_API_BASE` 注入；没有该服务可跳过本步，直接写 `raw-topics` JSON。
日期与选材红线见 [`docs/editorial-rules.md`](docs/editorial-rules.md)。

## 发布与归档（可选，默认关闭）

- **发布**：去掉 `--no-publish` 且 `externalRepo` 指向有 `src/publish_ai_news.py`
  的仓库根目录时，按 `--video/--cover/--title/--tags/--desc-file/--tid` 接口调用；
  缺脚本自动跳过。杂志封面脚本同理：`externalRepo/kinetic_demo/make_cover_magazine.py`
  存在时调用，否则用首条高清抽帧当封面。小红书脚本接口相同，`xiaohongshu.enabled` 默认关闭。
- **归档**：去掉 `--skip-nas` 且配好 `nas.host`（ssh 别名）/`nas.dir` 后，
  `scp -O` 推送并 `ssh md5sum` 强校验。
- 附带门禁（存在才跑）：`externalRepo/src/video_timestamp_check.py`；
  QC 用 `externalRepo/src/av_qc.py`，缺席时自动切换内置 pypinyin 评分器
  （README 的 `--skip-qc` 仅调试用，正式出片不要关）。

## 素材与模型自备

本包只含代码与两份虚构样例剧本（`kit/data/sample-news-*.json`），
以下内容不随包分发、请自行准备：

- **参考音色**：`refs/`（见 `refs/README.md`），请只用授权音色；
- **片头/BGM/音效**：`kit/assets/`（见该目录 README，全部可选）；
- **字体二进制**：`kit/web/fonts/*.woff2`（见该目录 README）；
- **模型权重**：Qwen3-TTS-0.6B（MLX 8bit）、faster-whisper-large-v3-turbo，
  放到 `models/` 并在 `config.json` 指向。

## 目录结构

```text
ai-news-daily/
├── daily_chain.py            # 外壳：当日锁 + 完成标记 + 委托内层链
├── fetch_aihot_candidates.py # 候选池拉取与正文预抓（纯标准库）
├── chain/kit_daily_chain.py  # 本体全流程 0a→6
├── kit/pipeline/             # 各阶段脚本（预检/证据/TTS 对齐/QC/渲染/混流/封面图层）
├── kit/web/ai-daily-studio.html  # 报刊风舞台模板（f:帧函数驱动，确定性渲染）
├── kit/data/                 # 文案规范 llm-script-prompt.md + 样例剧本
├── config.example.json       # 配置模板（cp 为 config.json 后改 paths）
└── docs/editorial-rules.md   # 采编与质检红线
```

## 与原仓库的关系

本包是作者生产仓库 `ai-news-daily` 中 `work/ai-daily-video-kit-v2pro`
（及外壳 `work/kit_daily_chain.py`、候选池 `src/fetch_aihot_candidates.py`）
的脱敏自包含快照：绝对路径改为配置/环境变量驱动，私产素材与凭据全部剔除，
`daily_chain.py` 另有两处可移植化修正（解释器解析、ollama/Clash 拉起的缺失保护）。
后续迭代以原仓库为源头，同步时保持本包自包含约定。

License：待作者确定后补充；素材（音色/片头/BGM/字体）不在本包内、各自权利归其权利人。
