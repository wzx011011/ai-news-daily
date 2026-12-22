# 日报生产链媒体组件适配

日更入口 `work/.venv-mac/bin/python work/kit_daily_chain.py` 调用本机 `work/ai-daily-video-kit-v2pro/chain/kit_daily_chain.py`。内层调用 `kit/pipeline/3_mux_audio.py`，沿用原配音、字幕、片头和发布门禁。安装工具用经过验收的源文件摘要限制可打补丁的版本。公开的示例 kit 可用于独立演示，生产安装要求另行提供通过摘要核验的本机生产 kit。

## 前置条件

准备 Python 3.11 或更新版本、Git、FFmpeg 和 FFprobe。生产链依赖另行合法获取的兼容 kit、配置、本机虚拟环境、TTS/Whisper 模型和授权素材。安装工具只接入 Step 3，适配现有的生产环境，不创建这些依赖。轮包需从可信渠道事先取得，安装过程完全离线。

| 制品 | SHA-256 |
| --- | --- |
| `media_kit_batch-0.3.0-py3-none-any.whl` | `7e2b76ce63929f74716512f7ae455917c60fee31f9091aeb8ad4b454f6bf3c9a` |
| `media_kit-0.2.0-py3-none-any.whl` | `367af1a0dfa13253c8b694f2bceb0c152d2137fab6eeee193aab57d0d931afad` |

从包含本适配的 checkout 执行。填写已准备好的制品目录。指定 `--root` 可以操作另一份具备这些前置条件、且入口已含共享构建锁的 checkout。

```sh
python3 tools/daily_media/install.py install --wheel-dir /path/to/verified-wheels
python3 tools/daily_media/install.py status
python3 tools/daily_media/install.py disable
python3 tools/daily_media/install.py enable
python3 tools/daily_media/install.py restore
```

请停止生产链后再执行安装或恢复。工具与生产入口使用同一共享锁。两份 wheel 存在 `work/.media-kit`，生产解释器直接从已核验的 wheel 导入。工具识别已验收的原版和已安装版本，重复安装可无操作完成。未知基线、损坏制品或被另行修改的文件会导致工具拒绝覆盖。若进程被中断并留下待恢复事务，执行 `python3 tools/daily_media/install.py recover` 后再安装或恢复。完整恢复还原两个内层脚本并移除适配器和本次专用制品。原配置继续有效，工具保留 `audio.mediaKitEnabled` 以供再次安装时使用。

## 门禁和报告

安装后的开关为 `config.json` 中的 `audio.mediaKitEnabled`，缺省启用。禁用仅恢复旧时长探测并关闭附加质检。原 Whisper QC 超标且重试耗尽时停止，原时间戳检查照常阻断。组件不可用或运行异常时，混音可在写成片前回到旧时长。实际解码报告拒绝、无效时间轴和明显时长差异停止该制作步骤。附加报告保留所有原始质量问题，包括静音，独立于原门禁。

查阅成片旁的 `<成片名>.<唯一后缀>.verify.json` 及日志。报告含原 Whisper QC、旧时间戳门禁、混音采用版本和回退原因，以及 0.2.0 附加质检。运行 `python -m pytest tests -q` 可复核离线单元测试。
