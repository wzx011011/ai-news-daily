# AI 快讯日更与发布指南

### 新闻来源与日报核验

从 `https://hot.5945.top` 的 24 小时列表和热点聚合筛选候选，另查厂商与 GitHub。ECS 的 `aihot-bridge.timer` 每 30 分钟运行，厂商更新、GitHub 热榜、新锐与重点 Release 均走 AIHOT 正常审核。入库数量与公开候选数量分别统计。

写 `raw-topics-MMDD.json` 时，对池内事件在对应 topic 记录 `candidate_id`，采用同一事件的另一篇原文也保留该 ID。仅池外补搜条目填 `"discovery":"search"`。只增加交叉信源不算补搜。日期与 T-1 证据仍需独立核验。

运行 `python3 src/news_source_report.py --date YYYY-MM-DD`。把 `work/studio/kit-daily-MMDD-sources.md` 纳入当日生产日报，将同名 JSON 写入核验文件的 `source_audit`。补搜占比按最终采用条数计算，有待核项或没有选题时不计算。可用 `--topics` 指定历史复核副本，无需重跑生产链。

- **本机的每日链共用 Ego Lite**。从 `work/kit_daily_chain.py` 进入。取得当日锁并通过完成标记检查后，`src/ego_daily.py` 在共享实例中建立本次任务的 Space，供正文截图、证据定位和逐帧渲染复用。B 站沿用 HTTP 投稿。小红书由 `src/ego_xhs_draft.py` 在共享登录态内操作。日更链按本地 kit 的 `xiaohongshu.mode` 执行，当前为 `publish`，默认自动发布。单次跳过用 `--no-xhs`，恢复默认暂存可将配置改为 `draft`。单独调用上传脚本仍默认暂存。未登录或无法确认提交时单独报告，不重投 B 站。
- **抖音投稿**在本地 kit 配置 `douyin.enabled` 和指定抖音号，复用共享 Ego Lite，仅在发布开启且未跳过 QC 时运行。检查作品列表后上传，声明 AI 生成。按制作日核对 `work/studio/douyin-receipts/YYYY.MM.DD.json`。遇到短信验证或 pending 时仅核查，禁止重复投稿。作品管理记录和公开可见性分别汇报。
- **AI 快讯简介**由 `src/ai_news_links.py` 为 B 站、小红书和抖音统一补齐项目 GitHub 与 https://hot.5945.top 。外部简介无需手写这两条链接。小红书和抖音优先保留链接、AI 配音说明和话题。
- **单独投小红书**用 `work/.venv-mac/bin/python src/ego_xhs_draft.py --video 成片.mp4 --title "标题" --desc-file 简介.txt --tags "AI快讯,人工智能" --publish`。仅填表验收时将末尾开关换成 `--prepare-only`。当前使用平台默认视频封面。按视频 SHA-256 在 `work/studio/xhs-receipts/` 独占写入记录。pending 表示需到笔记管理核查，submitted 表示进入发布成功页，公开可见性以平台审核为准。两种记录都会阻止重复发布。

## 生产与质检

本机生产包位于 `work/ai-daily-video-kit-v2pro`，配置与运行数据不进 Git。独立制作包及样例见 [使用说明](../../ai-news-daily/README.md)。本机任务使用 24 小时候选池，再按北京时间 T-1 复核日期。选题需有正文日期及交叉来源，排除复用旧闻。

片头、每章语音与字幕须对齐。回环识别 hard CER 整体不超过 6%，单条不超过 12%。使用真实画面并检查封面裁切，核心内容保持在 x=260 至 1660。发布前检查成片时间戳。模型、登录状态、渲染素材与备用音色留在本机。

以 `work/kit_daily_chain.py` 启动生产。按日期加锁和检查完成标记，生产完成后写入 `work/studio/kit-daily-MMDD.done.json`。只在明确确认当日未投稿且需要重跑时手工使用 `--force`。先核实回执再处理异常，禁止为了某个平台重跑整条链。NAS 归档使用 `scp -O` 并核对 MD5。
