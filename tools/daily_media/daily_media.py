"""Offline, project-private media-kit adapters and verification receipts."""
from contextlib import redirect_stdout
from fractions import Fraction
from hashlib import file_digest
from importlib import import_module
from importlib.metadata import distributions
from io import StringIO
import json
import os
from pathlib import Path
import sys
import tempfile
import zipimport

WHEELS = {
    "media_kit": ("0.2.0", "367af1a0dfa13253c8b694f2bceb0c152d2137fab6eeee193aab57d0d931afad"),
    "media_kit_batch": ("0.3.0", "7e2b76ce63929f74716512f7ae455917c60fee31f9091aeb8ad4b454f6bf3c9a"),
}
WHEEL_DIR = Path(__file__).resolve().parents[3] / ".media-kit"


class FrameClockRejected(ValueError):
    """The decoder completed and found an invalid source clock."""


def locked_module(package, module):
    version, digest = WHEELS[package]
    wheel = WHEEL_DIR / f"{package}-{version}-py3-none-any.whl"
    with wheel.open("rb") as stream:
        if file_digest(stream, "sha256").hexdigest() != digest:
            raise ValueError("wheel digest mismatch")
    locked = list(distributions(path=[str(wheel)]))
    if len(locked) != 1 or locked[0].version != version or locked[0].metadata["Name"] != package.replace("_", "-"):
        raise ValueError("wheel metadata mismatch")
    if str(wheel) not in sys.path:
        sys.path.insert(0, str(wheel))
    loaded = import_module(f"{package}.{module}")
    loader = loaded.__spec__.loader
    if not isinstance(loader, zipimport.zipimporter) or loader.archive != str(wheel):
        raise ImportError(f"{package}: unexpected module origin")
    return loaded, version


def mix_filter(video, legacy_seconds, source_fps, audit):
    legacy = f"apad=whole_dur={legacy_seconds:.6f},atrim=0:{legacy_seconds:.6f}"
    if not audit["enabled"]:
        audit.update(status="disabled", fallback=False, reason="config_disabled", filter=legacy)
        return legacy
    if source_fps != 30:
        audit.update(status="fallback", fallback=True, reason="configured_fps_not_30", filter=legacy)
        return legacy
    stage = "load_media_kit"
    try:
        _, version = locked_module("media_kit", "cli")
        audit["loaded_media_kit"] = version
        stage = "load_media_kit_batch"
        batch, version = locked_module("media_kit_batch", "frames")
        stage = "inspect_frames"
        audit["version"] = version
        report = batch.inspect(video, 0)
        pts = [Fraction(frame["time_base"]) * frame["pts_tick"] for frame in report["frames"]] if report["ok"] else []
    except Exception as exc:
        reason = failure_reason(stage, exc)
        audit.update(status="fallback", fallback=True, reason=reason, filter=legacy)
        return legacy

    if not report["ok"]:
        audit["issues"] = report["issues"]
        raise FrameClockRejected("media-kit-batch rejected decoded frames")
    cadence = Fraction(1, 30)
    if not pts or pts[0] != 0 or any(b <= a for a, b in zip(pts, pts[1:])):
        raise FrameClockRejected("invalid decoded frame timeline")
    if len(pts) < 2 or any(b - a != cadence for a, b in zip(pts, pts[1:])):
        raise FrameClockRejected("source is not a zero-based CFR 30 timeline")
    duration = pts[-1] + cadence
    if abs(Fraction(str(legacy_seconds)) - duration) > cadence:
        raise FrameClockRejected("container and decoded clocks differ by more than one frame")
    samples = int(duration * 48000)
    selected = f"apad=whole_len={samples},atrim=end_sample={samples}"
    audit.update(status="used", fallback=False, reason=None, frame_count=len(pts),
                 cadence_s=str(cadence), duration_s=str(duration), last_pts_s=str(pts[-1]),
                 legacy_duration_s=legacy_seconds, samples_48000=samples, filter=selected)
    return selected


def failure_reason(stage, exc):
    if isinstance(exc, FileNotFoundError):
        return f"{stage}: wheel_or_executable_missing"
    if isinstance(exc, ValueError) and str(exc) in {"wheel digest mismatch", "wheel metadata mismatch"}:
        return f"{stage}: {exc}"
    return f"{stage}: {type(exc).__name__}"


def supplemental_qc(video, enabled):
    audit = {"status": "disabled", "version": None, "fallback": False}
    if not enabled:
        return audit
    stage = "load_media_kit"
    try:
        cli, audit["version"] = locked_module("media_kit", "cli")
        stage = "inspect_media"
        output = StringIO()
        with redirect_stdout(output):
            rc = cli.main([str(video), "--require-video"])
        report = json.loads(output.getvalue())
        audit.update(status={0: "pass", 1: "fail", 2: "error"}[rc], exit_code=rc, report=report)
    except Exception as exc:
        audit.update(status="error", reason=failure_reason(stage, exc))
    return audit


def write_verify(path, audit):
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                     prefix=f".{path.name}.", delete=False) as handle:
        tmp = Path(handle.name)
        try:
            json.dump(audit, handle, ensure_ascii=False, indent=2, allow_nan=False)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
            os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)
