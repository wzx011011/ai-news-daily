# 片头 / BGM / 音效（全部自备、可选）

把自有素材按以下文件名放到本目录（不进 Git）：

| 文件 | 说明 | 缺省行为 |
|---|---|---|
| `intro_host.mp4` | 演播室片头视频（约 4.4s 量级） | 缺失自动无片头 |
| `intro_host_raw_plate.mp4` | 片头空镜底片（动态大屏推近用） | 缺失不用动态推近 |
| `intro_clean_studio.jpg` | 演播室空景图 | 同上 |
| `intro_weather_board.png` | 演播室屏幕图 | 同上 |
| `bgm_editorial.wav` | 背景音乐 | 缺失静音混流 |
| `page_turn.wav` | 翻页音效 | 缺失静音混流 |

也可直接在 `config.json` 改 `paths.bgm` / `paths.sfx` / `paths.introVideo`，
或用 `--no-intro` / `--no-bgm` 完全关掉。
