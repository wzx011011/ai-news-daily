"""work/kit_daily_chain.py 当日进程排他锁、原子完成标记与 --force 离线单元测试。"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
WORK_DIR = ROOT / "work"
if str(WORK_DIR) not in sys.path:
    sys.path.insert(0, str(WORK_DIR))

import kit_daily_chain as kdc  # noqa: E402


def _spawn_lock_holder(mmdd: str, state_dir: Path) -> subprocess.Popen[str]:
    """在独立子进程中持有指定 --mmdd 的 fcntl 排他锁，直到 stdin 关闭。"""
    code = "\n".join(
        [
            "import sys",
            f"sys.path.insert(0, {str(WORK_DIR)!r})",
            "import kit_daily_chain as kdc",
            f"with kdc.acquire_daily_lock({mmdd!r}, state_dir={str(state_dir)!r}):",
            "    print('LOCKED', flush=True)",
            "    sys.stdin.read()",
        ]
    )
    proc = subprocess.Popen(
        [sys.executable, "-c", code],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    assert proc.stdout is not None
    ready = proc.stdout.readline().strip()
    if ready != "LOCKED":
        stderr = proc.stderr.read() if proc.stderr else ""
        proc.kill()
        proc.wait(timeout=5)
        raise AssertionError(f"子进程持锁失败: {ready!r} stderr={stderr}")
    return proc


def _release_lock_holder(proc: subprocess.Popen[str]) -> None:
    if proc.stdin and not proc.stdin.closed:
        proc.stdin.close()
    proc.wait(timeout=5)


def _probe_flock_free(lock_path: Path) -> bool:
    """用独立子进程探测 fcntl 锁当前是否已释放（跨进程真实语义）。"""
    code = "\n".join(
        [
            "import errno, fcntl, os, sys",
            f"fd = os.open({str(lock_path)!r}, os.O_CREAT | os.O_RDWR, 0o644)",
            "try:",
            "    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)",
            "    fcntl.flock(fd, fcntl.LOCK_UN)",
            "    sys.exit(0)",
            "except OSError as e:",
            "    sys.exit(2 if (isinstance(e, BlockingIOError) or e.errno in (errno.EACCES, errno.EAGAIN)) else 1)",
            "finally:",
            "    os.close(fd)",
        ]
    )
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    if r.returncode == 0:
        return True
    if r.returncode == 2:
        return False
    raise AssertionError(f"探测锁进程异常退出 rc={r.returncode}: {r.stderr}")


def _base_args(state_dir: Path, mmdd: str = "1206", extra: list[str] | None = None) -> list[str]:
    argv = [
        "--input",
        "dummy-storyboard.json",
        "--mmdd",
        mmdd,
        "--date",
        "2026.12.06",
        "--title",
        "AI快讯·12月6日:测试标题",
        "--state-dir",
        str(state_dir),
    ]
    if extra:
        argv.extend(extra)
    return argv


def test_concurrent_same_mmdd_blocked_across_processes(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    proc = _spawn_lock_holder("1206", tmp_path)
    calls: list[list[str]] = []
    try:
        rc = kdc.run_chain(
            _base_args(tmp_path, "1206"),
            proxy_checker=lambda: True,
            runner=lambda cmd, **kw: calls.append(list(cmd)) or subprocess.CompletedProcess(cmd, 0),
        )
        captured = capsys.readouterr()
        assert rc == kdc.EXIT_LOCKED
        assert calls == []
        assert "1206" in captured.err
        assert "并发" in captured.err
        assert "锁" in captured.err
    finally:
        _release_lock_holder(proc)

    assert _probe_flock_free(kdc.get_lock_path("1206", tmp_path))


def test_concurrent_same_mmdd_force_still_blocked(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    proc = _spawn_lock_holder("1206", tmp_path)
    calls: list[list[str]] = []
    try:
        rc = kdc.run_chain(
            _base_args(tmp_path, "1206", ["--force"]),
            proxy_checker=lambda: True,
            runner=lambda cmd, **kw: calls.append(list(cmd)) or subprocess.CompletedProcess(cmd, 0),
        )
        captured = capsys.readouterr()
        assert rc == kdc.EXIT_LOCKED
        assert calls == []
        assert "1206" in captured.err
    finally:
        _release_lock_holder(proc)


def test_different_mmdd_does_not_conflict(tmp_path: Path) -> None:
    proc = _spawn_lock_holder("1206", tmp_path)
    try:
        with kdc.acquire_daily_lock("1207", state_dir=tmp_path) as lock_path:
            assert lock_path == kdc.get_lock_path("1207", tmp_path)
            assert not _probe_flock_free(lock_path)
    finally:
        _release_lock_holder(proc)


def test_done_marker_written_atomically_and_blocks_repeat_run(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    state_dir = tmp_path / "state"
    kit_root = tmp_path / "fake-kit"
    out_mp4 = tmp_path / "out" / "video.mp4"
    calls: list[list[str]] = []

    def fake_runner(cmd: list[str], **kw) -> subprocess.CompletedProcess[str]:
        calls.append(list(cmd))
        if cmd[0] != "ollama":
            out_mp4.parent.mkdir(parents=True, exist_ok=True)
            out_mp4.write_bytes(b"FAKE_MP4_BYTES")
        return subprocess.CompletedProcess(cmd, 0)

    rc1 = kdc.run_chain(
        _base_args(state_dir, "1206", ["--output", str(out_mp4)]),
        proxy_checker=lambda: True,
        runner=fake_runner,
        kit_root=kit_root,
    )
    assert rc1 == 0
    assert len(calls) == 2  # ollama stop + 委托链

    done_path = kdc.get_done_marker_path("1206", state_dir)
    assert done_path.is_file()
    assert list(state_dir.glob("*.tmp")) == []

    marker = json.loads(done_path.read_text(encoding="utf-8"))
    assert marker["mmdd"] == "1206"
    assert marker["date"] == "2026.12.06"
    assert marker["completed_at"]
    assert isinstance(marker["completed_ts"], float)
    assert marker["forced"] is False
    assert marker["artifacts"]["video"] == str(out_mp4.resolve())
    assert marker["artifacts"]["video_exists"] is True
    assert marker["artifacts"]["video_size_bytes"] == len(b"FAKE_MP4_BYTES")

    capsys.readouterr()

    def forbid(*_a, **_kw):
        raise AssertionError("已完成状态下不应再次调用代理/ollama/下游链")

    rc2 = kdc.run_chain(
        _base_args(state_dir, "1206", ["--output", str(out_mp4)]),
        proxy_checker=forbid,
        runner=forbid,
        popen=forbid,
        kit_root=kit_root,
    )
    out2 = capsys.readouterr().out
    assert rc2 == 0
    assert "已完成" in out2
    assert "--force" in out2


def test_failed_chain_does_not_write_done_marker(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    calls: list[list[str]] = []

    def failing_runner(cmd: list[str], **kw) -> subprocess.CompletedProcess[str]:
        calls.append(list(cmd))
        code = 0 if cmd[0] == "ollama" else 1
        return subprocess.CompletedProcess(cmd, code)

    rc1 = kdc.run_chain(
        _base_args(state_dir, "1206"),
        proxy_checker=lambda: True,
        runner=failing_runner,
    )
    assert rc1 == 1
    done_path = kdc.get_done_marker_path("1206", state_dir)
    assert not done_path.exists()

    # 失败后无需 --force 应可正常继续重试并落盘完成标记
    rc2 = kdc.run_chain(
        _base_args(state_dir, "1206"),
        proxy_checker=lambda: True,
        runner=lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0),
        kit_root=tmp_path / "fake-kit",
    )
    assert rc2 == 0
    assert done_path.is_file()


def test_force_bypasses_done_marker_and_does_not_leak_flags(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    state_dir = tmp_path / "state"
    kit_root = tmp_path / "fake-kit"

    rc1 = kdc.run_chain(
        _base_args(state_dir, "1206"),
        proxy_checker=lambda: True,
        runner=lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0),
        kit_root=kit_root,
    )
    assert rc1 == 0
    done_path = kdc.get_done_marker_path("1206", state_dir)
    first_marker = json.loads(done_path.read_text(encoding="utf-8"))
    time.sleep(0.02)

    delegated_cmds: list[list[str]] = []

    def rerun_runner(cmd: list[str], **kw) -> subprocess.CompletedProcess[str]:
        if cmd[0] != "ollama":
            delegated_cmds.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0)

    rc2 = kdc.run_chain(
        _base_args(state_dir, "1206", ["--force", "--no-publish"]),
        proxy_checker=lambda: True,
        runner=rerun_runner,
        kit_root=kit_root,
    )
    out2 = capsys.readouterr().out
    assert rc2 == 0
    assert "--force" in out2
    assert len(delegated_cmds) == 1
    assert "--force" not in delegated_cmds[0]
    assert "--state-dir" not in delegated_cmds[0]
    assert "--no-publish" in delegated_cmds[0]

    second_marker = json.loads(done_path.read_text(encoding="utf-8"))
    assert second_marker["forced"] is True
    assert second_marker["completed_ts"] >= first_marker["completed_ts"]
    assert second_marker["flags"]["no_publish"] is True


def test_force_failed_rerun_preserves_existing_done_marker(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    kit_root = tmp_path / "fake-kit"

    rc1 = kdc.run_chain(
        _base_args(state_dir, "1206"),
        proxy_checker=lambda: True,
        runner=lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0),
        kit_root=kit_root,
    )
    assert rc1 == 0
    done_path = kdc.get_done_marker_path("1206", state_dir)
    original_text = done_path.read_text(encoding="utf-8")

    rc2 = kdc.run_chain(
        _base_args(state_dir, "1206", ["--force"]),
        proxy_checker=lambda: True,
        runner=lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0 if cmd[0] == "ollama" else 3),
        kit_root=kit_root,
    )
    assert rc2 == 3
    assert done_path.read_text(encoding="utf-8") == original_text


def test_preview_only_skips_done_marker_write(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    calls: list[list[str]] = []

    rc = kdc.run_chain(
        _base_args(state_dir, "1206", ["--preview-only"]),
        proxy_checker=lambda: True,
        runner=lambda cmd, **kw: calls.append(list(cmd)) or subprocess.CompletedProcess(cmd, 0),
    )
    assert rc == 0
    assert len(calls) == 1
    assert "--preview-only" in calls[0]
    assert not kdc.get_done_marker_path("1206", state_dir).exists()


def test_corrupted_done_marker_fails_safe(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    state_dir = tmp_path / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    done_path = kdc.get_done_marker_path("1206", state_dir)
    done_path.write_text("{corrupted-json", encoding="utf-8")

    def forbid(*_a, **_kw):
        raise AssertionError("损坏的完成标记应故障安全拦截执行")

    rc1 = kdc.run_chain(
        _base_args(state_dir, "1206"),
        proxy_checker=forbid,
        runner=forbid,
    )
    out1 = capsys.readouterr().out
    assert rc1 == 0
    assert "损坏" in out1
    assert "--force" in out1

    rc2 = kdc.run_chain(
        _base_args(state_dir, "1206", ["--force"]),
        proxy_checker=lambda: True,
        runner=lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0),
        kit_root=tmp_path / "fake-kit",
    )
    assert rc2 == 0
    repaired = json.loads(done_path.read_text(encoding="utf-8"))
    assert repaired["forced"] is True
    assert repaired["mmdd"] == "1206"


def test_lock_released_on_exception_and_normal_exit(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    lock_path = kdc.get_lock_path("1206", state_dir)

    with pytest.raises(RuntimeError, match="boom"):
        with kdc.acquire_daily_lock("1206", state_dir):
            assert not _probe_flock_free(lock_path)
            raise RuntimeError("boom")

    assert _probe_flock_free(lock_path)

    def crashing_runner(cmd: list[str], **kw) -> subprocess.CompletedProcess[str]:
        if cmd[0] == "ollama":
            return subprocess.CompletedProcess(cmd, 0)
        raise RuntimeError("runner crash")

    with pytest.raises(RuntimeError, match="runner crash"):
        kdc.run_chain(
            _base_args(state_dir, "1206"),
            proxy_checker=lambda: True,
            runner=crashing_runner,
        )

    assert _probe_flock_free(lock_path)
    assert not kdc.get_done_marker_path("1206", state_dir).exists()


def test_cli_subprocess_respects_done_marker(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    done_path = kdc.get_done_marker_path("1206", state_dir)
    done_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "mmdd": "1206",
                "date": "2026.12.06",
                "title": "CLI测试",
                "completed_at": "2026-12-06T08:15:00+08:00",
                "artifacts": {"video": "/tmp/fake.mp4"},
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    env = dict(os.environ)
    env["KIT_DAILY_STATE_DIR"] = str(state_dir)
    res = subprocess.run(
        [
            sys.executable,
            str(WORK_DIR / "kit_daily_chain.py"),
            "--input",
            "dummy.json",
            "--mmdd",
            "1206",
            "--date",
            "2026.12.06",
            "--title",
            "CLI测试",
        ],
        capture_output=True,
        text=True,
        env=env,
        timeout=10,
    )
    assert res.returncode == 0
    assert "已完成" in res.stdout
    assert "--force" in res.stdout


def test_xhs_publish_opt_in():
    args = ['--mmdd','1218','--date','2026.12.18','--title','测试','--input','fixture.json']
    for extra in ([], ['--xhs-publish']):
        cmd = kdc.build_chain_cmd(kdc.build_parser().parse_args(args + extra))
        assert cmd.count('--xhs-publish') == len(extra)
    for skip in ('--no-xhs','--no-publish','--preview-only'):
        with pytest.raises(SystemExit):
            kdc.run_chain(args + ['--xhs-publish', skip])
