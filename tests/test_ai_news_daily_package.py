"""ai-news-daily/ 独立推广包离线单元测试。

锁定三件事:核心文件齐备、包内无本机私有路径/IP/凭据痕迹、
外壳 daily_chain.py 在脱敏布局下仍能解析链路径并完成锁/标记往返。
"""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PKG = ROOT / "ai-news-daily"

CORE_FILES = [
    "README.md",
    ".gitignore",
    "requirements.txt",
    "config.example.json",
    "daily_chain.py",
    "fetch_aihot_candidates.py",
    "chain/kit_daily_chain.py",
    "kit/pipeline/config_loader.py",
    "kit/pipeline/kit_bridge_tts.py",
    "kit/pipeline/qc_kit.py",
    "kit/pipeline/2_render_frames.mjs",
    "kit/web/ai-daily-studio.html",
    "kit/web/fonts/local-fonts.css",
    "kit/data/llm-script-prompt.md",
    "kit/data/sample-news-ai.json",
    "docs/editorial-rules.md",
    "docs/assets/cover.jpg",
    "refs/README.md",
    "kit/assets/README.md",
]

PRIVATE_MARKERS = ["/Users/", "/home/", "192.168.", "BEGIN PRIVATE KEY"]


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def test_core_files_exist() -> None:
    missing = [rel for rel in CORE_FILES if not (PKG / rel).is_file()]
    assert missing == []


def test_no_private_markers_in_package_text() -> None:
    offenders: list[str] = []
    for path in sorted(PKG.rglob("*")):
        if not path.is_file() or path.suffix not in {".py", ".json", ".md", ".mjs", ".html", ".txt", ".css"}:
            continue
        if "node_modules" in path.parts:
            continue
        text = path.read_text(encoding="utf-8", errors="ignore")
        for marker in PRIVATE_MARKERS:
            if marker in text:
                offenders.append(f"{path.relative_to(PKG)}: {marker}")
    assert offenders == []


def test_config_example_sanitized() -> None:
    cfg = json.loads((PKG / "config.example.json").read_text(encoding="utf-8"))
    paths = cfg["paths"]
    for key, value in paths.items():
        assert not str(value).startswith("/Users/"), f"paths.{key} 未脱敏"
    assert paths["externalRepo"] == ""
    assert cfg["nas"] == {"host": "", "dir": ""}
    assert cfg["xiaohongshu"]["enabled"] is False


def test_all_python_files_compile() -> None:
    for path in sorted(PKG.rglob("*.py")):
        if "node_modules" in path.parts:
            continue
        compile(path.read_text(encoding="utf-8"), str(path), "exec")


def test_sample_script_is_valid_input_shape() -> None:
    sample = json.loads((PKG / "kit/data/sample-news-ai.json").read_text(encoding="utf-8"))
    assert sample["items"], "样例剧本不能为空"
    for item in sample["items"]:
        assert item.get("subScenes"), f"样例条目 {item.get('id')} 缺 subScenes"


def test_daily_chain_shell_resolves_locally(tmp_path: Path) -> None:
    mod = _load_module("ai_news_daily_chain_under_test", PKG / "daily_chain.py")
    assert mod.KIT == PKG
    assert mod.CHAIN == PKG / "chain" / "kit_daily_chain.py"
    assert mod.CHAIN.is_file()
    assert mod.RUN_PY.exists() or str(mod.RUN_PY) == sys.executable
    assert mod.DEFAULT_STATE_DIR == PKG / ".state"

    args = mod.build_parser().parse_args(
        ["--input", "kit/data/sample-news-ai.json", "--mmdd", "1125", "--date", "2026.11.25", "--title", "t"]
    )
    cmd = mod.build_chain_cmd(args)
    assert str(mod.CHAIN) in cmd
    assert "--force" not in cmd and "--state-dir" not in cmd

    with mod.acquire_daily_lock("1125", state_dir=tmp_path):
        pass
    marker = mod.write_done_marker("1125", args, state_dir=tmp_path)
    done = mod.read_done_marker("1125", state_dir=tmp_path)
    assert marker.is_file() and done is not None and done["mmdd"] == "1125"


def test_fetch_defaults_are_local() -> None:
    mod = _load_module("ai_news_fetch_under_test", PKG / "fetch_aihot_candidates.py")
    assert mod.ROOT == PKG
    assert mod.DEFAULT_API_BASE == "http://localhost:3000"
