#!/usr/bin/env python3
"""Shared configuration loader for ai-daily-kit v2.
Resolves relative paths against the repository root (where config.json lives)."""

import json
import sys
from pathlib import Path


def find_repo_root(start: Path | None = None) -> Path:
    cur = (start or Path(__file__).resolve()).parent
    for p in [cur, *cur.parents]:
        if (p / "config.json").exists():
            return p
    return Path(__file__).resolve().parent.parent.parent


def load_config(config_path: str | Path | None = None) -> tuple[dict, Path]:
    if config_path:
        cfg_file = Path(config_path).resolve()
        repo_root = cfg_file.parent
    else:
        repo_root = find_repo_root()
        cfg_file = repo_root / "config.json"

    if cfg_file.exists():
        cfg = json.loads(cfg_file.read_text(encoding="utf-8"))
    else:
        cfg = {}
    return cfg, repo_root


def resolve_path(val: str | None, repo_root: Path, fallback: str | None = None) -> Path:
    raw = val or fallback or ""
    p = Path(raw).expanduser()
    if not p.is_absolute():
        p = (repo_root / p).resolve()
    return p


def pick_python(cfg: dict, repo_root: Path, key: str) -> str:
    paths = cfg.get("paths", {})
    cand = paths.get(key)
    if cand:
        p = resolve_path(cand, repo_root)
        if p.exists():
            return str(p)
    return sys.executable
