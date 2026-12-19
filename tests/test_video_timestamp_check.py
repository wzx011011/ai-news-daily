# -*- coding: utf-8 -*-
"""video_timestamp_check 单元测试与真实 ffmpeg/ffprobe 集成测试。

同时兼容 `python3 -m unittest` 与 `pytest`。
"""
from __future__ import annotations

import json
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

try:
    import requests  # noqa: F401
except ModuleNotFoundError:  # pragma: no cover - 裸 python3 无 requests 时兜底测试导入
    sys.modules["requests"] = SimpleNamespace(Session=object)

SRC = Path(__file__).resolve().parents[1] / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

import publish_ai_news  # noqa: E402
import publish_module as pm  # noqa: E402
import video_timestamp_check as vtc  # noqa: E402


def _make_fake_mp4_boxes(path: Path, order: tuple[str, ...]) -> None:
    """Write minimal valid MP4 top-level boxes in the given order."""
    chunks: list[bytes] = []
    for name in order:
        payload = b"\x00" * 16
        chunks.append(struct.pack(">I4s", 8 + len(payload), name.encode("ascii")) + payload)
    path.write_bytes(b"".join(chunks))


def _build_ffprobe_meta(
    *,
    v_dur: float = 2.0,
    a_dur: float = 2.0,
    v_start: float = 0.0,
    a_start: float = 0.0,
    r_fps: str = "30/1",
    avg_fps: str = "30/1",
    sample_rate: int = 48000,
    has_b_frames: int = 0,
) -> str:
    return json.dumps({
        "format": {"duration": f"{max(v_dur, a_dur):.6f}"},
        "streams": [
            {
                "index": 0,
                "codec_type": "video",
                "codec_name": "h264",
                "pix_fmt": "yuv420p",
                "time_base": "1/15360",
                "r_frame_rate": r_fps,
                "avg_frame_rate": avg_fps,
                "start_time": f"{v_start:.6f}",
                "duration": f"{v_dur:.6f}",
                "has_b_frames": has_b_frames,
            },
            {
                "index": 1,
                "codec_type": "audio",
                "codec_name": "aac",
                "sample_rate": str(sample_rate),
                "channels": 2,
                "time_base": f"1/{sample_rate}",
                "start_time": f"{a_start:.6f}",
                "duration": f"{a_dur:.6f}",
            },
        ],
    })


def _make_video_pkts(count: int = 10, step: int = 512, tb: int = 15360) -> list[dict]:
    pkts = []
    for i in range(count):
        ts = i * step
        pkts.append({
            "stream_index": 0,
            "codec_type": "video",
            "pts": ts,
            "dts": ts,
            "duration": step,
            "flags": "K__" if i == 0 else "___",
            "tb": tb,
        })
    return pkts


def _make_audio_pkts(count: int = 15, step: int = 1024, tb: int = 48000) -> list[dict]:
    pkts = []
    for i in range(count):
        ts = i * step
        pkts.append({
            "stream_index": 1,
            "codec_type": "audio",
            "pts": ts,
            "dts": ts,
            "duration": step,
            "flags": "K__",
            "tb": tb,
        })
    return pkts


def _encode_compact_pkts(pkts: list[dict]) -> str:
    lines = []
    for p in pkts:
        tb = p["tb"]
        pts = p["pts"]
        dts = p["dts"]
        dur = p["duration"]
        pts_t = "N/A" if pts == "N/A" else f"{pts / tb:.6f}"
        dts_t = "N/A" if dts == "N/A" else f"{dts / tb:.6f}"
        dur_t = "N/A" if dur == "N/A" else f"{dur / tb:.6f}"
        lines.append(
            f"codec_type={p['codec_type']}|stream_index={p['stream_index']}|"
            f"pts={pts}|pts_time={pts_t}|dts={dts}|dts_time={dts_t}|"
            f"duration={dur}|duration_time={dur_t}|flags={p['flags']}"
        )
    return "\n".join(lines)


class VideoTimestampCheckUnitTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._td.name)
        self.mp4 = self.tmp_dir / "sample.mp4"
        _make_fake_mp4_boxes(self.mp4, ("ftyp", "moov", "mdat"))

    def tearDown(self) -> None:
        self._td.cleanup()

    def _run_mocked_check(self, meta_json: str, pkts: list[dict], **kwargs) -> dict:
        pkt_txt = _encode_compact_pkts(pkts)

        def fake_run(cmd, capture_output=True, text=True, check=False):
            if "-show_packets" in cmd:
                return SimpleNamespace(returncode=0, stdout=pkt_txt, stderr="")
            return SimpleNamespace(returncode=0, stdout=meta_json, stderr="")

        with patch.object(vtc.subprocess, "run", side_effect=fake_run):
            return vtc.check_video_timestamps(self.mp4, **kwargs)

    def test_valid_stream_passes(self) -> None:
        res = self._run_mocked_check(_build_ffprobe_meta(), _make_video_pkts() + _make_audio_pkts())
        self.assertTrue(res["ok"], res["errors"])
        self.assertTrue(res["faststart"])
        self.assertEqual(res["streams"]["video"]["packets"], 10)
        self.assertEqual(res["streams"]["audio"]["packets"], 15)

    def test_detects_1206_style_audio_stts_jump(self) -> None:
        v_pkts = _make_video_pkts(10)
        a_pkts = _make_audio_pkts(12)
        # 复现 1206: pkt #8 duration=1504, pkt #9..#11 整体后移 +480 samples (+10ms)
        a_pkts[8]["duration"] = 1504
        for idx in range(9, len(a_pkts)):
            a_pkts[idx]["pts"] += 480
            a_pkts[idx]["dts"] += 480

        res = self._run_mocked_check(_build_ffprobe_meta(), v_pkts + a_pkts)
        self.assertFalse(res["ok"])
        joined = "\n".join(res["errors"])
        self.assertIn("#8", joined)
        self.assertIn("1504", joined)
        self.assertIn("10.000ms", joined)

    def test_detects_non_monotonic_dts(self) -> None:
        v_pkts = _make_video_pkts(8)
        v_pkts[4]["dts"] = v_pkts[3]["dts"]  # duplicate DTS
        res = self._run_mocked_check(_build_ffprobe_meta(), v_pkts + _make_audio_pkts())
        self.assertFalse(res["ok"])
        self.assertTrue(any("非严格单调递增" in e for e in res["errors"]), res["errors"])

    def test_negative_timestamps_policy(self) -> None:
        v_pkts = _make_video_pkts(8)
        a_pkts = _make_audio_pkts(10)
        # 模拟标准 AAC priming 包 #0 (-1024, flags=KD_)
        a_pkts.insert(0, {
            "stream_index": 1, "codec_type": "audio",
            "pts": -1024, "dts": -1024, "duration": 1024, "flags": "KD_", "tb": 48000,
        })

        res_strict = self._run_mocked_check(_build_ffprobe_meta(), v_pkts + a_pkts, allow_aac_priming_negative=False)
        self.assertFalse(res_strict["ok"])
        self.assertTrue(any("负 PTS" in e for e in res_strict["errors"]))

        res_allow_priming = self._run_mocked_check(_build_ffprobe_meta(), v_pkts + a_pkts, allow_aac_priming_negative=True)
        self.assertTrue(res_allow_priming["ok"], res_allow_priming["errors"])

        # 即使开启 allow_aac_priming_negative，视频负 DTS 仍必须报错
        v_pkts[0]["dts"] = -512
        res_vneg = self._run_mocked_check(_build_ffprobe_meta(), v_pkts + a_pkts, allow_aac_priming_negative=True)
        self.assertFalse(res_vneg["ok"])
        self.assertTrue(any("video pkt #0 存在负 DTS" in e for e in res_vneg["errors"]))

        # 非首包音频负时间戳也必须报错
        v_pkts[0]["dts"] = 0
        a_pkts[2]["pts"] = -10
        res_aneg = self._run_mocked_check(_build_ffprobe_meta(), v_pkts + a_pkts, allow_aac_priming_negative=True)
        self.assertFalse(res_aneg["ok"])

    def test_detects_video_interval_jump(self) -> None:
        v_pkts = _make_video_pkts(10)
        for idx in range(5, len(v_pkts)):
            v_pkts[idx]["pts"] += 512
            v_pkts[idx]["dts"] += 512
        res = self._run_mocked_check(_build_ffprobe_meta(), v_pkts + _make_audio_pkts())
        self.assertFalse(res["ok"])
        self.assertTrue(any("DTS 间隔异常" in e for e in res["errors"]), res["errors"])

    def test_detects_abnormal_audio_sample_rate(self) -> None:
        meta = _build_ffprobe_meta(sample_rate=96000)
        res = self._run_mocked_check(meta, _make_video_pkts() + _make_audio_pkts(tb=96000))
        self.assertFalse(res["ok"])
        self.assertTrue(any("96000Hz" in e for e in res["errors"]), res["errors"])

    def test_detects_av_duration_mismatch(self) -> None:
        meta = _build_ffprobe_meta(v_dur=10.0, a_dur=10.8)
        res = self._run_mocked_check(meta, _make_video_pkts() + _make_audio_pkts())
        self.assertFalse(res["ok"])
        self.assertTrue(any("音画时长不一致" in e for e in res["errors"]), res["errors"])

    def test_detects_missing_faststart(self) -> None:
        bad_mp4 = self.tmp_dir / "no_faststart.mp4"
        _make_fake_mp4_boxes(bad_mp4, ("ftyp", "mdat", "moov"))
        ok, detail = vtc.check_moov_faststart(bad_mp4)
        self.assertFalse(ok)
        self.assertIn("+faststart", detail)


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "需要系统 ffmpeg/ffprobe")
class VideoTimestampIntegrationTests(unittest.TestCase):
    def test_real_ffmpeg_loudnorm_jump_vs_fixed_pipeline(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tdir = Path(td)
            # 3.49s 非 0.1s 整数倍，可稳定复现 loudnorm 末尾 flush 帧 PTS 跳变
            broken_mp4 = tdir / "broken_loudnorm.mp4"
            subprocess.run([
                "ffmpeg", "-y", "-v", "error",
                "-f", "lavfi", "-i", "testsrc2=s=320x180:r=30:d=3.49",
                "-f", "lavfi", "-i", "sine=f=440:r=48000:d=3.49",
                "-filter_complex", "[1:a]loudnorm=I=-16:TP=-1.5:LRA=11[aout]",
                "-map", "0:v:0", "-map", "[aout]",
                "-c:v", "libx264", "-preset", "ultrafast", "-bf", "0", "-pix_fmt", "yuv420p",
                "-c:a", "aac", "-b:a", "128k",
                "-movflags", "+faststart",
                str(broken_mp4),
            ], check=True)

            rep_broken = vtc.check_video_timestamps(broken_mp4, allowed_audio_sample_rates=(44100, 48000, 192000))
            self.assertFalse(rep_broken["ok"])
            self.assertTrue(
                any("跳变" in e or "stts" in e or "负" in e for e in rep_broken["errors"]),
                rep_broken["errors"],
            )

            fixed_mp4 = tdir / "fixed_loudnorm.mp4"
            subprocess.run([
                "ffmpeg", "-y", "-v", "error",
                "-f", "lavfi", "-i", "testsrc2=s=320x180:r=30:d=3.49",
                "-f", "lavfi", "-i", "sine=f=440:r=48000:d=3.49",
                "-filter_complex",
                "[0:v]fps=30,format=yuv420p,setsar=1,settb=1/15360,setpts=N/(30*TB)[vout];"
                "[1:a]loudnorm=I=-16:TP=-1.5:LRA=11,asetpts=N/SR/TB,"
                "aresample=48000,aformat=sample_rates=48000:channel_layouts=stereo,"
                "apad=whole_dur=3.500000,atrim=0:3.500000,asettb=1/48000,asetpts=N[aout]",
                "-map", "[vout]", "-map", "[aout]",
                "-c:v", "libx264", "-preset", "ultrafast", "-bf", "0", "-pix_fmt", "yuv420p",
                "-fps_mode", "cfr", "-r", "30", "-video_track_timescale", "15360",
                "-c:a", "aac", "-ar", "48000", "-ac", "2", "-b:a", "128k",
                "-use_editlist", "0", "-avoid_negative_ts", "make_non_negative",
                "-movflags", "+faststart",
                str(fixed_mp4),
            ], check=True)

            rep_fixed = vtc.check_video_timestamps(fixed_mp4)
            self.assertTrue(rep_fixed["ok"], rep_fixed["errors"])
            self.assertEqual(rep_fixed["streams"]["audio"]["sample_rate"], 48000)
            self.assertEqual(rep_fixed["streams"]["audio"]["jumps"], 0)
            self.assertEqual(rep_fixed["streams"]["audio"]["neg_pts"], 0)
            self.assertEqual(rep_fixed["streams"]["video"]["neg_dts"], 0)


class PublishGateBlockingTests(unittest.TestCase):
    def test_publish_ai_news_blocks_upload_on_timestamp_error(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tdir = Path(td)
            vid = tdir / "bad.mp4"
            cov = tdir / "cover.jpg"
            desc = tdir / "desc.txt"
            vid.write_bytes(b"fake")
            cov.write_bytes(b"fake")
            desc.write_text("简介", encoding="utf-8")

            bad_rep = {
                "ok": False,
                "video": str(vid),
                "errors": ["audio pkt #15985 stts/duration 异常"],
                "warnings": [],
                "faststart": True,
                "streams": {},
            }
            argv = [
                "publish_ai_news.py",
                "--video", str(vid),
                "--cover", str(cov),
                "--title", "测试标题",
                "--tags", "AI快讯",
                "--desc-file", str(desc),
            ]
            with (
                patch.object(sys, "argv", argv),
                patch.object(publish_ai_news, "check_video_timestamps", return_value=bad_rep) as chk,
                patch.object(pm, "bili_session", side_effect=AssertionError("绝不应发起 B 站会话")),
            ):
                rc = publish_ai_news.main()
            self.assertEqual(rc, 1)
            chk.assert_called_once()


if __name__ == "__main__":
    unittest.main()
