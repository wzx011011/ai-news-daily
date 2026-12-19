# AI 快讯日报 · ai-news-daily

从 [AI 日报](https://hot.5945.top) 的候选新闻中选题，核对原文与交叉来源，制作带中文旁白、字幕和原文画面的报刊视频。成片通过质检后可发布到 B 站、小红书和抖音。

[观看样片](https://www.bilibili.com/video/BV1tvUzzaE9d) · [安装与制作教程](ai-news-daily/README.md) · [日更与发布指南](docs/guides/ai-news.md)

![AI 快讯视频封面](ai-news-daily/docs/assets/cover.jpg)

## 开始使用

初次使用请从 [独立制作包](ai-news-daily/) 开始。按包内说明准备音色、模型和字体，复制配置示例，先用样例运行预览。独立包默认不提供账号或私有素材。

## 每日制作

1. 用 `src/fetch_aihot_candidates.py` 拉取资讯和热点，补充厂商更新与 GitHub 动态。
2. 按北京时间前一天的正文日期筛选，核对二次来源和前一期选题。用 `src/news_source_report.py` 汇总来源。
3. 使用 Qwen3-TTS 合成旁白，Whisper 对齐字幕，逐帧渲染视频。检查语音识别误差、音画时间戳和封面裁切。
4. 用同一份成片分别投稿并核实回执，再归档校验。

本机生产入口 `work/kit_daily_chain.py` 依赖独立配置的生产环境。仓库不包含运行凭据、私有模型、历史素材或发布记录。

## 测试

```sh
python3 -m pip install -r requirements.txt
python3 -m pytest tests -q
```

测试不发布视频。
