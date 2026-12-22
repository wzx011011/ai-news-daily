#!/usr/bin/env python3
"""AI 快讯 · kit 报刊版每日链(2026-11-24 起委托 kit 包自带 v3 链)。

职责收缩为本壳脚本:
  1. 当日进程级排他锁(fcntl LOCK_EX | LOCK_NB)与原子完成标记(--force 可人工重跑)
  2. 代理预检(7897 不通自动拉起 Clash Verge)——证据抓取依赖
  3. 内存纪律(ollama stop,MLX TTS 需要)
  4. 委托 <kit>/chain/kit_daily_chain.py 完成全流程:
     0a 剧本预检 → 0b 证据抓取(相关性门禁) → 1 整段 TTS+whisper 对齐
     → 1.5 音频 QC 门禁(坏段自动重录) → 2 逐帧渲染 → 3 混流(BGM/SFX)
     → 4 封面 → 5 B 站、小红书、抖音发布 → 6 NAS 归档(md5 强校验)

用法:
  work/.venv-mac/bin/python work/kit_daily_chain.py \
      --input <kit>/data/ai-news-1125-example.json \
      --mmdd 1125 --date 2026.11.25 \
      --title "AI快讯·11月25日:..." --tags "AI快讯,人工智能"

前提:data/ai-news-<mmdd>-*.json 剧本已由会话采集/写稿生成(MyHOT get_daily
素材池 → 定向核日期 → llm-script-prompt.md 结构)。QC FAIL 不发布不归档。
kit 根目录 = work/ai-daily-video-kit-v2pro(config.json 配置驱动)。
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
from datetime import datetime
import errno
import fcntl
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import sys
import tempfile
import time
from typing import Any, Callable, Iterator, Sequence

KIT = Path(__file__).resolve().parent / "ai-daily-video-kit-v2pro"
CHAIN = KIT / "chain/kit_daily_chain.py"
def production_python():
    config = KIT / "config.json"
    if config.is_file():
        value = json.loads(config.read_text())["paths"]["ttsPython"]
        return (KIT / Path(value).expanduser()).resolve()
    return Path(sys.executable)


RUN_PY = production_python()
DEFAULT_STATE_DIR = Path(__file__).resolve().parent / "studio"

EXIT_OK = 0
EXIT_LOCKED = 2


class DailyLockError(RuntimeError):
    """同一 --mmdd 已有实例持有进程排他锁时抛出。"""

    def __init__(
        self,
        mmdd: str,
        lock_path: Path,
        holder_info: dict[str, Any] | str | None,
        message: str,
    ) -> None:
        super().__init__(message)
        self.mmdd = mmdd
        self.lock_path = lock_path
        self.holder_info = holder_info


def sanitize_mmdd(mmdd: str) -> str:
    """规范化 --mmdd，避免路径分隔符或空白污染状态文件名。"""
    cleaned = str(mmdd).strip()
    if not cleaned:
        raise ValueError("--mmdd 不能为空")
    return re.sub(r"[^0-9A-Za-z._-]", "_", cleaned)


def resolve_state_dir(state_dir: str | Path | None = None) -> Path:
    """解析锁文件与完成标记目录：显式参数 > 环境变量 > 默认 work/studio。"""
    if state_dir is not None and str(state_dir).strip():
        return Path(state_dir).expanduser().resolve()
    env_dir = os.environ.get("KIT_DAILY_STATE_DIR", "").strip()
    if env_dir:
        return Path(env_dir).expanduser().resolve()
    return DEFAULT_STATE_DIR


def get_lock_path(mmdd: str, state_dir: str | Path | None = None) -> Path:
    return resolve_state_dir(state_dir) / f".kit-daily-{sanitize_mmdd(mmdd)}.lock"


def get_done_marker_path(mmdd: str, state_dir: str | Path | None = None) -> Path:
    return resolve_state_dir(state_dir) / f"kit-daily-{sanitize_mmdd(mmdd)}.done.json"


def _read_lock_holder(fh: Any) -> dict[str, Any] | str | None:
    try:
        fh.seek(0)
        raw = fh.read().strip()
    except OSError:
        return None
    if not raw:
        return None
    try:
        data = json.loads(raw)
        if isinstance(data, dict):
            return data
    except json.JSONDecodeError:
        pass
    return raw


@contextmanager
def acquire_daily_lock(mmdd: str, state_dir: str | Path | None = None) -> Iterator[Path]:
    """获取按 --mmdd 隔离的非阻塞 fcntl 排他锁，退出上下文时自动释放。"""
    lock_path = get_lock_path(mmdd, state_dir=state_dir)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    # 必须以读写模式打开而不能截断("w")，否则竞争方会清空持锁者的元数据
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o644)
    try:
        fh = os.fdopen(fd, "r+", encoding="utf-8")
    except Exception:
        os.close(fd)
        raise

    locked = False
    try:
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            locked = True
        except OSError as exc:
            if isinstance(exc, BlockingIOError) or exc.errno in (errno.EACCES, errno.EAGAIN):
                holder = _read_lock_holder(fh)
                holder_desc = ""
                if isinstance(holder, dict):
                    pid = holder.get("pid")
                    started = holder.get("started_at")
                    parts = []
                    if pid is not None:
                        parts.append(f"PID={pid}")
                    if started:
                        parts.append(f"启动于 {started}")
                    if parts:
                        holder_desc = f"（当前持锁者：{', '.join(parts)}）"
                elif isinstance(holder, str) and holder:
                    holder_desc = f"（锁内容：{holder}）"
                msg = (
                    f"[chain] 拦截并发执行：日期 {mmdd} 已有另一个 kit_daily_chain 实例正在运行"
                    f"{holder_desc}，锁文件：{lock_path}"
                )
                raise DailyLockError(mmdd, lock_path, holder, msg) from exc
            raise

        meta = {
            "mmdd": str(mmdd),
            "pid": os.getpid(),
            "started_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        }
        fh.seek(0)
        fh.truncate(0)
        fh.write(json.dumps(meta, ensure_ascii=False) + "\n")
        fh.flush()
        yield lock_path
    finally:
        if locked:
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
        fh.close()


def read_done_marker(mmdd: str, state_dir: str | Path | None = None) -> dict[str, Any] | None:
    """读取当日完成标记；文件损坏时返回故障安全占位字典以防误重发。"""
    done_path = get_done_marker_path(mmdd, state_dir=state_dir)
    if not done_path.exists():
        return None
    raw = done_path.read_text(encoding="utf-8", errors="replace")
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return {"corrupted": True, "raw": raw[:200]}
    if isinstance(data, dict):
        return data
    return {"corrupted": True, "raw": raw[:200]}


def build_artifacts_summary(
    args: argparse.Namespace,
    kit_root: str | Path | None = None,
) -> dict[str, Any]:
    """构建与 kit/chain/kit_daily_chain.py 一致的关键产物路径与存在性摘要。"""
    root_path = Path(kit_root).resolve() if kit_root is not None else KIT
    kit_dir = root_path / "kit"
    out_dir = kit_dir / "output"
    build_dir = Path(args.build_dir).resolve() if getattr(args, "build_dir", "") else (kit_dir / "build")
    final_mp4 = (
        Path(args.output).resolve()
        if getattr(args, "output", "")
        else (out_dir / f"ai_daily_{args.mmdd}_qwen.mp4")
    )
    cover_jpg = out_dir / "cover.jpg"
    subtitles_srt = build_dir / "subtitles.srt"
    desc_txt = build_dir / "desc.txt"
    video_exists = final_mp4.is_file()
    return {
        "video": str(final_mp4),
        "video_exists": video_exists,
        "video_size_bytes": final_mp4.stat().st_size if video_exists else None,
        "cover": str(cover_jpg),
        "cover_exists": cover_jpg.is_file(),
        "subtitles": str(subtitles_srt),
        "subtitles_exists": subtitles_srt.is_file(),
        "desc": str(desc_txt),
        "desc_exists": desc_txt.is_file(),
        "build_dir": str(build_dir),
        "input": getattr(args, "input", ""),
        "raw_topics": getattr(args, "raw_topics", ""),
    }


def write_done_marker(
    mmdd: str,
    args: argparse.Namespace,
    state_dir: str | Path | None = None,
    kit_root: str | Path | None = None,
) -> Path:
    """在整条链成功结束后原子写入当日完成标记。"""
    done_path = get_done_marker_path(mmdd, state_dir=state_dir)
    done_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "schema_version": 1,
        "mmdd": str(mmdd),
        "date": getattr(args, "date", ""),
        "title": getattr(args, "title", ""),
        "tags": getattr(args, "tags", ""),
        "completed_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "completed_ts": time.time(),
        "pid": os.getpid(),
        "forced": bool(getattr(args, "force", False)),
        "flags": {
            "no_publish": bool(getattr(args, "no_publish", False)),
            "no_xhs": bool(getattr(args, "no_xhs", False)),
            "skip_nas": bool(getattr(args, "skip_nas", False)),
            "no_intro": bool(getattr(args, "no_intro", False)),
            "skip_evidence": bool(getattr(args, "skip_evidence", False)),
            "skip_qc": bool(getattr(args, "skip_qc", False)),
            "no_bgm": bool(getattr(args, "no_bgm", False)),
        },
        "artifacts": build_artifacts_summary(args, kit_root=kit_root),
    }
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=done_path.parent,
            prefix=f".{done_path.name}.",
            suffix=".tmp",
            delete=False,
        ) as tmp:
            tmp_path = Path(tmp.name)
            json.dump(payload, tmp, ensure_ascii=False, indent=2)
            tmp.write("\n")
            tmp.flush()
            os.fsync(tmp.fileno())
        os.replace(tmp_path, done_path)
    except Exception:
        if tmp_path is not None and tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
        raise
    return done_path


def proxy_ok() -> bool:
    s = socket.socket()
    s.settimeout(2)
    try:
        s.connect(("127.0.0.1", 7897))
        s.close()
        return True
    except OSError:
        return False


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser()
    ap.add_argument("--input", default="")
    ap.add_argument("--raw-topics", default="")
    ap.add_argument("--draft-file", default="")
    ap.add_argument("--mmdd", required=True)
    ap.add_argument("--date", required=True)
    ap.add_argument("--title", required=True)
    ap.add_argument("--tags", default="AI快讯,人工智能")
    ap.add_argument("--fps", type=int, default=0)
    ap.add_argument("--pill", default="")
    ap.add_argument("--llm-provider", default="")
    ap.add_argument("--llm-base-url", default="")
    ap.add_argument("--llm-model", default="")
    ap.add_argument("--llm-api-key-env", default="")
    ap.add_argument("--preview-out", default="")
    ap.add_argument("--output", default="")
    ap.add_argument("--build-dir", default="")
    ap.add_argument("--preview-only", action="store_true")
    ap.add_argument("--no-intro", action="store_true")
    ap.add_argument("--no-publish", action="store_true")
    ap.add_argument("--no-xhs", action="store_true")
    ap.add_argument("--xhs-publish", action="store_true", help="小红书直接发布，省略时按 kit 配置执行")
    ap.add_argument("--skip-nas", action="store_true")
    ap.add_argument("--skip-evidence", action="store_true")
    ap.add_argument("--skip-qc", action="store_true")
    ap.add_argument("--no-bgm", action="store_true")
    ap.add_argument(
        "--force",
        action="store_true",
        help="人工确认后绕过当日已完成标记强制重跑（仍受并发锁保护）",
    )
    ap.add_argument(
        "--state-dir",
        default="",
        help="可选：覆盖锁文件与完成标记目录（默认 work/studio）",
    )
    return ap


def build_chain_cmd(a: argparse.Namespace) -> list[str]:
    """构建传递给内层 kit/chain/kit_daily_chain.py 的参数（绝不透传 --force/--state-dir）。"""
    cmd = [
        str(RUN_PY),
        str(CHAIN),
        "--mmdd",
        a.mmdd,
        "--date",
        a.date,
        "--title",
        a.title,
        "--tags",
        a.tags,
    ]
    for opt, val in (
        ("--input", a.input),
        ("--raw-topics", a.raw_topics),
        ("--draft-file", a.draft_file),
        ("--pill", a.pill),
        ("--llm-provider", a.llm_provider),
        ("--llm-base-url", a.llm_base_url),
        ("--llm-model", a.llm_model),
        ("--llm-api-key-env", a.llm_api_key_env),
        ("--preview-out", a.preview_out),
        ("--output", a.output),
        ("--build-dir", a.build_dir),
    ):
        if val:
            cmd += [opt, val]
    if a.fps:
        cmd += ["--fps", str(a.fps)]
    for flag in (
        "--preview-only",
        "--no-intro",
        "--no-publish",
        "--no-xhs",
        "--xhs-publish",
        "--skip-nas",
        "--skip-evidence",
        "--skip-qc",
        "--no-bgm",
    ):
        if getattr(a, flag.lstrip("-").replace("-", "_")):
            cmd.append(flag)
    return cmd


def _format_done_skip_message(mmdd: str, done: dict[str, Any], done_path: Path) -> str:
    if done.get("corrupted"):
        return (
            f"[chain] 检测到日期 {mmdd} 存在已完成标记但内容损坏（{done_path}），"
            f"为防止重复配音、渲染或投稿已拦截执行。如需人工确认后强制重跑，请显式传入 --force。"
        )
    completed_at = done.get("completed_at") or "未知时间"
    title = done.get("title") or ""
    artifacts = done.get("artifacts") if isinstance(done.get("artifacts"), dict) else {}
    video_path = artifacts.get("video") or ""
    details = [f"完成于 {completed_at}"]
    if title:
        details.append(f"标题「{title}」")
    if video_path:
        details.append(f"成片 {video_path}")
    return (
        f"[chain] 日期 {mmdd} 当日链已完成（{'，'.join(details)}），"
        f"跳过重复配音、渲染与投稿（标记：{done_path}）。"
        f"如需人工确认后强制重跑，请显式传入 --force。"
    )


def run_chain(
    argv: Sequence[str] | None = None,
    *,
    proxy_checker: Callable[[], bool] | None = None,
    runner: Callable[..., Any] | None = None,
    popen: Callable[..., Any] | None = None,
    sleep_fn: Callable[[float], None] | None = None,
    kit_root: str | Path | None = None,
) -> int:
    ap = build_parser()
    a = ap.parse_args(list(argv) if argv is not None else None)

    if a.xhs_publish and (a.no_xhs or a.no_publish or a.preview_only):
        ap.error("--xhs-publish 与跳过发布或预览选项冲突")
    if not a.input and not a.raw_topics:
        ap.error("请至少提供 --input 或 --raw-topics")

    state_dir = resolve_state_dir(a.state_dir or None)
    check_proxy = proxy_checker or proxy_ok
    run_cmd = runner or subprocess.run
    spawn_proc = popen or subprocess.Popen
    do_sleep = sleep_fn or time.sleep

    try:
        # The kit shares build, cover, and browser state across issue dates.
        shared_state = (DEFAULT_STATE_DIR if runner is None else state_dir) / ".kit-production"
        with (
            acquire_daily_lock(a.mmdd, state_dir=state_dir),
            acquire_daily_lock("shared", state_dir=shared_state),
        ):
            if not a.preview_only:
                done_path = get_done_marker_path(a.mmdd, state_dir=state_dir)
                done = read_done_marker(a.mmdd, state_dir=state_dir)
                if done is not None:
                    if not a.force:
                        print(_format_done_skip_message(a.mmdd, done, done_path), flush=True)
                        return EXIT_OK
                    completed_at = done.get("completed_at") or "历史记录"
                    print(
                        f"[chain] 已传入 --force，将绕过日期 {a.mmdd} 的已完成标记"
                        f"（原记录：{completed_at}）强制重跑；新运行成功前保留原标记。",
                        flush=True,
                    )

            if runner is None and (KIT.parent / ".media-kit/pending-install.json").exists():
                print("[chain] 公共组件安装未完成，请先恢复本地安装", file=sys.stderr, flush=True)
                return 1

            # 1) 代理预检 (支持 TUN 模式与 7897 代理)
            if not check_proxy():
                print(
                    "[chain] 7897 端口未开（若已开 TUN 可忽略；否则按需拉起 Clash Verge）...",
                    flush=True,
                )
                spawn_proc(["open", "-a", "Clash Verge"])
                for _ in range(8):
                    do_sleep(1.5)
                    if check_proxy():
                        break
                if not check_proxy():
                    print("[chain] 7897 未通，将走直连/TUN 模式", flush=True)
            else:
                print("[chain] 代理 7897 正常", flush=True)

            # 2) 内存纪律 (仅在非预览模式释放 ollama 内存)
            if not a.preview_only:
                run_cmd(["ollama", "stop", "qwen3:14b"], capture_output=True)

            # 3) 委托 kit 链
            cmd = build_chain_cmd(a)
            print("+", " ".join(cmd), flush=True)
            if runner is None:
                sys.path.insert(0, str(KIT.parents[1] / "src"))
                from ego_daily import run_chain
                res = run_chain(cmd, CHAIN, a.date)
            else:
                res = run_cmd(cmd)
            rc = int(getattr(res, "returncode", res))

            if rc == EXIT_OK and not a.preview_only:
                written = write_done_marker(
                    a.mmdd,
                    a,
                    state_dir=state_dir,
                    kit_root=kit_root,
                )
                print(f"[chain] 已记录当日完成标记：{written}", flush=True)

            return rc
    except DailyLockError as exc:
        print(str(exc), file=sys.stderr, flush=True)
        return EXIT_LOCKED
    except ValueError as exc:
        print(f"[chain] 参数错误：{exc}", file=sys.stderr, flush=True)
        return 1


def main() -> None:
    sys.exit(run_chain())


if __name__ == "__main__":
    main()
