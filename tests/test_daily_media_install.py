import importlib.util
import json
from pathlib import Path
import subprocess
import sys

import pytest

TOOL = Path(__file__).resolve().parents[1] / "tools/daily_media"
spec = importlib.util.spec_from_file_location("daily_media_install", TOOL / "install.py")
installer = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = installer
spec.loader.exec_module(installer)


def test_public_lock_matches_runtime():
    spec = importlib.util.spec_from_file_location("daily_media_adapter", TOOL / "daily_media.py")
    adapter = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(adapter)
    lock = json.loads((TOOL / "lock.json").read_text())
    assert installer.sha(installer.read(TOOL / "daily_media.py")) == lock["helper"]
    assert lock["wheels"] == {
        f"{package}-{version}-py3-none-any.whl": digest
        for package, (version, digest) in adapter.WHEELS.items()
    }


def test_transaction_failure_rolls_back(tmp_path, monkeypatch):
    first, second = Path("first"), Path("second")
    before = installer.File(b"original", 0o600)
    after = installer.File(b"changed", 0o600)
    installer.write(tmp_path / first, before)
    normal = installer.write
    edits = [installer.Edit(first, before, after), installer.Edit(second, None, after)]
    journal = tmp_path / "journal"

    def fail_once(path, entry):
        if path == tmp_path / second and entry == after:
            raise OSError("write failure")
        normal(path, entry)

    monkeypatch.setattr(installer, "write", fail_once)
    with pytest.raises(OSError, match="write failure"):
        installer.transact(tmp_path, journal, {first, second}, edits)
    assert installer.read(tmp_path / first) == before
    assert installer.read(tmp_path / second) is None
    assert not journal.exists()


def test_recover_refuses_intervening_edit(tmp_path):
    relative = Path("file")
    save = tmp_path / relative
    before = installer.File(b"before", 0o600)
    after = installer.File(b"after", 0o600)
    journal = tmp_path / "journal"
    journal.write_text(json.dumps([installer.Edit(relative, before, after).encode()]))
    installer.write(save, installer.File(b"someone else's change", 0o600))
    with pytest.raises(ValueError, match="changed since"):
        installer.recover(tmp_path, journal, {relative})
    assert save.read_bytes() == b"someone else's change"
    assert journal.exists()
    installer.write(save, after)
    installer.recover(tmp_path, journal, {relative})
    assert installer.read(save) == before
    assert not journal.exists()


def test_restore_config_switch_preserves_unrelated_values(tmp_path):
    path = tmp_path / installer.CONFIG
    path.parent.mkdir(parents=True)
    entry = installer.File(b'{"audio":{"bgmVolume":0.14},"custom":{"enabled":true}}', 0o600)
    installer.write(path, entry)
    installer.configure(tmp_path, entry, False)
    got = json.loads(path.read_bytes())
    assert got == {"audio": {"bgmVolume": 0.14, "mediaKitEnabled": False}, "custom": {"enabled": True}}
    assert installer.read(path).mode == entry.mode


def test_unknown_kit_is_refused_before_artifact_install(tmp_path):
    entry = tmp_path / "work/kit_daily_chain.py"
    entry.parent.mkdir()
    entry.write_text("")
    conf = tmp_path / installer.CONFIG
    conf.parent.mkdir()
    conf.write_text("{}")
    result = subprocess.run([sys.executable, TOOL / "install.py", "install", "--root", tmp_path], capture_output=True)
    assert result.returncode == 1
    assert b"unsupported kit baseline" in result.stderr
    assert not (tmp_path / installer.PRIVATE).exists()
