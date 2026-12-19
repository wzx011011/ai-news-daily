# AI 快讯日报 · ai-news-daily

本仓只维护 AI 快讯。生产操作见 [日更指南](docs/guides/ai-news.md)，独立安装与示例见 [快讯包](ai-news-daily/README.md)。

- 每日从 `https://hot.5945.top` 拉取候选，补搜厂商和 GitHub，核对北京时间 T-1 正文日期、二次来源和前一期去重。不要把 publishedTime 当作正文证据。按当期候选 ID 记录采用来源，报告补搜占比。
- 新闻和产品画面使用官方、榜单或社区真实素材。封面关键信息放在 x=260 至 1660 范围，检查 cover_feed_preview.jpg。
- Mac 渲染前停用占用内存的 Ollama 模型。保留本地适配的 kit_bridge_tts.py。ASR 回环 hard CER 整体不超过 6%，单条不超过 12%。
- 生产唯一入口为 work/kit_daily_chain.py。保留同日排他锁和原子完成标记。重跑需人工明确指定 --force。提交不明先查回执，禁止重放写操作。
- B 站使用 HTTP 接口。浏览器自动化只用本机共享 Ego Lite。登录、权限或验证码交给本人处理。分平台报告投稿回执、审核状态与公开可见性。
- 三平台简介使用 src/ai_news_links.py 中的仓库和日报网址。群晖传输使用 scp -O，归档后核对 MD5。
- 凭据、登录状态、音色、素材、模型和运行记录不得提交。离线测试使用 python -m pytest tests -q。
