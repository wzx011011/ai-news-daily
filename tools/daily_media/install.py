#!/usr/bin/env python3
"""Install or restore the audited Step 3 adapter in a local production kit."""
import argparse
import base64
from contextlib import contextmanager
from dataclasses import dataclass
import fcntl
import hashlib
import json
import os
from pathlib import Path
import stat
import subprocess
import tempfile

TOOL = Path(__file__).resolve().parent
KIT = Path("work/ai-daily-video-kit-v2pro")
PRIVATE = Path("work/.media-kit")
JOURNAL = PRIVATE / "pending-install.json"
HELPER = KIT / "kit/pipeline/daily_media.py"
CONFIG = KIT / "config.json"
LOCK = Path("work/studio/.kit-production/.kit-daily-shared.lock")


@dataclass(frozen=True)
class File:
    data: bytes
    mode: int

    def encode(self):
        return [base64.b64encode(self.data).decode("ascii"), self.mode]


@dataclass(frozen=True)
class Edit:
    path: Path
    before: File | None
    after: File | None

    def encode(self):
        return [str(self.path), *(side.encode() if side else None for side in (self.before, self.after))]


def safe_path(root, relative):
    path = root / relative
    if path.resolve() != path:
        raise ValueError(f"symlink or unsafe path: {relative}")
    return path


def read(path):
    if not path.exists():
        return None
    return File(path.read_bytes(), stat.S_IMODE(path.stat().st_mode))


def write(path, entry):
    if entry is None:
        path.unlink(missing_ok=True)
        return
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=f".{path.name}.", delete=False) as out:
        temp = Path(out.name)
        try:
            out.write(entry.data)
            out.flush()
            os.fchmod(out.fileno(), entry.mode)
            os.fsync(out.fileno())
            os.replace(temp, path)
        finally:
            temp.unlink(missing_ok=True)


def sha(entry):
    return hashlib.sha256(entry.data).hexdigest() if entry else None


@contextmanager
def production_lock(root):
    path = safe_path(root, LOCK)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as handle:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError("production or another installer holds the shared lock") from None
        yield


def patched_sources(root, lock, installing):
    desired = "installed" if installing else "original"
    other = "original" if installing else "installed"
    files = {Path(name): read(safe_path(root, KIT / name)) for name in lock["files"]}
    for rel, entry in files.items():
        if sha(entry) not in lock["files"][str(rel)].values():
            raise ValueError(f"unsupported kit baseline: {rel}")

    # Each input is an exact, reviewed file. Apply a hunk only to files that need it.
    with tempfile.TemporaryDirectory() as name:
        staging = Path(name)
        for relative, entry in files.items():
            versions = lock["files"][str(relative)]
            if sha(entry) == versions[desired]:
                continue
            target = staging / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            write(target, entry)
            cmd = ["git", "apply", "--unidiff-zero", f"--include={relative}"]
            if desired == "original":
                cmd.append("--reverse")
            env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
            subprocess.run([*cmd, str(TOOL / "kit.patch")], cwd=staging, env=env, check=True)
            result = read(target)
            if sha(result) != versions[desired] or sha(entry) != versions[other]:
                raise ValueError(f"patched output hash mismatch: {relative}")
            yield Edit(KIT / relative, entry, File(result.data, entry.mode))


def plan(root, lock, installing, wheel_dir):
    sources = list(patched_sources(root, lock, installing))
    assets = []
    artifacts = [(HELPER, lock["helper"], TOOL / "daily_media.py", 0o644)]
    artifacts += [(PRIVATE / name, digest, wheel_dir / name if wheel_dir else None, 0o600)
                  for name, digest in lock["wheels"].items()]
    for relative, digest, candidate, mode in artifacts:
        before = read(safe_path(root, relative))
        if before is not None and sha(before) != digest:
            raise ValueError(f"existing file differs from lock: {relative}")
        if installing and before is None:
            after = read(candidate) if candidate else None
            if sha(after) != digest:
                raise ValueError(f"missing or invalid locked artifact: {relative.name}")
            assets.append(Edit(relative, None, File(after.data, mode)))
        elif not installing and before is not None:
            assets.append(Edit(relative, before, None))
    return assets + sources if installing else sources + assets


def recover(root, journal, allowed):
    edits = []
    for name, before, after in json.loads(journal.read_text(encoding="utf-8")):
        relative = Path(name)
        if relative not in allowed:
            raise ValueError(f"unexpected journal path: {relative}")
        decode = lambda side: File(base64.b64decode(side[0], validate=True), side[1]) if side else None
        edit = Edit(relative, decode(before), decode(after))
        if read(safe_path(root, relative)) not in (edit.before, edit.after):
            raise ValueError(f"file changed since interrupted deployment: {relative}")
        edits.append(edit)
    for edit in reversed(edits):
        write(safe_path(root, edit.path), edit.before)
    journal.unlink()


def transact(root, journal, allowed, edits):
    if not edits:
        print("No changes needed.")
        return
    payload = json.dumps([edit.encode() for edit in edits]).encode()
    write(journal, File(payload, 0o600))
    try:
        for edit in edits:
            path = safe_path(root, edit.path)
            if read(path) != edit.before:
                raise ValueError(f"file changed during deployment: {edit.path}")
            write(path, edit.after)
    except BaseException:
        recover(root, journal, allowed)
        raise
    journal.unlink()
    print(f"Updated {len(edits)} files.")


def configure(root, entry, active):
    cfg = json.loads(entry.data)
    audio = cfg.setdefault("audio", {})
    previous = audio.get("mediaKitEnabled")
    if type(previous) is bool and previous == active:
        return
    audio["mediaKitEnabled"] = active
    data = (json.dumps(cfg, ensure_ascii=False, indent=2) + "\n").encode()
    write(safe_path(root, CONFIG), File(data, entry.mode))


def run(root, action, wheel_dir=None):
    if not (root / "work/kit_daily_chain.py").is_file():
        raise ValueError("expected an AI News Daily production checkout")
    config = safe_path(root, CONFIG)
    if not config.is_file():
        raise ValueError("production kit and local config.json must be installed first")
    lock = json.loads((TOOL / "lock.json").read_text())
    allowed = {HELPER, *(KIT / path for path in lock["files"]), *(PRIVATE / name for name in lock["wheels"])}
    with production_lock(root):
        journal = safe_path(root, JOURNAL)
        if journal.exists():
            if action != "recover":
                raise ValueError("interrupted deployment: run recover before proceeding")
            recover(root, journal, allowed)
            print("Recovered the pre-transaction deployment.")
            return
        if action == "recover":
            print("No unfinished transaction.")
            return
        entry = read(config)
        enabled = json.loads(entry.data).get("audio", {}).get("mediaKitEnabled", True)
        if type(enabled) is not bool:
            raise ValueError("audio.mediaKitEnabled must be boolean")
        if action in {"enable", "disable"}:
            if plan(root, lock, True, None):
                raise ValueError("finish installation before changing the switch")
            enabled = action == "enable"
            configure(root, entry, enabled)
        elif action == "status":
            original = []
            for rel, hashes in lock["files"].items():
                current = sha(read(safe_path(root, KIT / rel)))
                original.append(current == hashes["original"])
            installed = all(sha(read(safe_path(root, KIT / rel))) == hashes["installed"]
                            for rel, hashes in lock["files"].items())
            if installed:
                if plan(root, lock, True, None):
                    raise ValueError("installation is incomplete")
                print("State: installed")
            elif all(original):
                print("State: original kit")
            else:
                raise ValueError("unrecognized or partial kit baseline")
        else:
            edits = plan(root, lock, action == "install", wheel_dir)
            journal.parent.mkdir(mode=0o700, exist_ok=True)
            transact(root, journal, allowed, edits)
        print(f"audio.mediaKitEnabled={str(enabled).lower()}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("install", "status", "disable", "enable", "restore", "recover"))
    parser.add_argument("--root", type=Path, default=TOOL.parents[1])
    parser.add_argument("--wheel-dir", type=Path)
    args = parser.parse_args()
    try:
        run(args.root.resolve(), args.action, args.wheel_dir)
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        parser.exit(1, f"{exc}\n")


if __name__ == "__main__":
    main()
