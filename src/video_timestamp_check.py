# -*- coding: utf-8 -*-
"""MP4 音视频时间戳连续性与容器封装校验（B 站上传前轻量门禁）。

校验项：
1. 容器与流基础：有效视频流（及可选音频流）、合法 time_base/fps/采样率、start_time 非负且不过大、音画时长差在阈值内；
2. 全包扫描：无 N/A 时间戳、无负时间戳（可选仅放行首包标准 AAC priming）、DTS/PTS 严格单调递增；
3. 连续性/防跳变：视频每帧 DTS 与显示序 PTS 间隔恒定（无丢帧/跳变），音频非末包 DTS/PTS 步进与 packet duration（对应 MP4 stts）恒定；
4. MP4 Faststart：顶层 moov 位于 mdat 之前，避免服务端读取尾部索引异常。

用法:
  python3 src/video_timestamp_check.py <video.mp4> [--json] [--no-faststart] [--allow-aac-priming-negative]
退出码: 0=PASS  1=FAIL
"""
from __future__ import annotations

import argparse
from collections import Counter
import json
import struct
import subprocess
import sys
from pathlib import Path
from typing import Any


def _parse_fraction(raw: Any) -> float:
    """Parse FFmpeg fraction strings like '30/1' or '1/15360' into float."""
    if raw is None:
        return 0.0
    s = str(raw).strip()
    if not s or s == "N/A":
        return 0.0
    if "/" in s:
        num_s, _, den_s = s.partition("/")
        try:
            num = float(num_s)
            den = float(den_s)
            return num / den if den != 0.0 else 0.0
        except ValueError:
            return 0.0
    try:
        return float(s)
    except ValueError:
        return 0.0


def _to_float(raw: Any, default: float | None = None) -> float | None:
    if raw is None:
        return default
    s = str(raw).strip()
    if not s or s == "N/A":
        return default
    try:
        return float(s)
    except ValueError:
        return default


def _to_int(raw: Any, default: int | None = None) -> int | None:
    if raw is None:
        return default
    s = str(raw).strip()
    if not s or s == "N/A":
        return default
    try:
        return int(s)
    except ValueError:
        return default


def check_moov_faststart(video_path: Path) -> tuple[bool, str]:
    """Verify MP4/MOV top-level 'moov' box appears before 'mdat'."""
    try:
        size = video_path.stat().st_size
    except OSError as exc:
        return False, f"无法读取文件大小: {exc}"
    if size < 8:
        return False, "文件过小，非有效 MP4/MOV 容器"

    moov_off: int | None = None
    mdat_off: int | None = None
    seen: list[str] = []

    try:
        with video_path.open("rb") as fh:
            pos = 0
            while pos + 8 <= size:
                fh.seek(pos)
                hdr = fh.read(8)
                if len(hdr) < 8:
                    break
                box_sz, box_type_b = struct.unpack(">I4s", hdr)
                box_type = box_type_b.decode("latin1", errors="replace")
                if box_sz == 1:
                    ext = fh.read(8)
                    if len(ext) < 8:
                        return False, f"box '{box_type}'@{pos} 64-bit 扩展长度截断"
                    box_sz = struct.unpack(">Q", ext)[0]
                    min_hdr = 16
                elif box_sz == 0:
                    box_sz = size - pos
                    min_hdr = 8
                else:
                    min_hdr = 8

                if box_sz < min_hdr:
                    return False, f"box '{box_type}'@{pos} 非法长度 {box_sz}"

                seen.append(f"{box_type}@{pos}")
                if box_type == "moov" and moov_off is None:
                    moov_off = pos
                elif box_type == "mdat" and mdat_off is None:
                    mdat_off = pos

                pos += box_sz
    except OSError as exc:
        return False, f"读取 MP4 box 失败: {exc}"

    if moov_off is None:
        return False, f"缺少 moov box (boxes={seen[:8]})"
    if mdat_off is None:
        return False, f"缺少 mdat box (boxes={seen[:8]})"
    if moov_off >= mdat_off:
        return False, f"未启用 +faststart: moov@{moov_off} 位于 mdat@{mdat_off} 之后"
    return True, f"moov@{moov_off} < mdat@{mdat_off}"


def _parse_compact_packets(stdout: str) -> dict[int, list[dict[str, str]]]:
    by_stream: dict[int, list[dict[str, str]]] = {}
    for line in stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        kv: dict[str, str] = {}
        for tok in line.split("|"):
            if "=" in tok:
                k, v = tok.split("=", 1)
                kv[k] = v
        sidx = _to_int(kv.get("stream_index"))
        if sidx is not None:
            by_stream.setdefault(sidx, []).append(kv)
    return by_stream


def _append_capped(errors: list[str], bucket: list[str], msg: str, limit: int = 8) -> None:
    if len(bucket) < limit:
        bucket.append(msg)
        errors.append(msg)


def _check_video_packets(
    pkts: list[dict[str, str]],
    v_stream: dict[str, Any],
    r_fps: float,
    max_video_gap_factor: float,
    errors: list[str],
) -> dict[str, Any]:
    summary: dict[str, Any] = {
        "packets": len(pkts),
        "neg_pts": 0,
        "neg_dts": 0,
        "nonmono_dts": 0,
        "dts_gaps": 0,
        "pts_gaps": 0,
    }
    if not pkts:
        errors.append("video stream 没有数据包")
        return summary

    has_b_frames = (_to_int(v_stream.get("has_b_frames"), 0) or 0) > 0
    expected_dt = 1.0 / r_fps
    min_dt = expected_dt * max(0.1, 2.0 - max_video_gap_factor)
    max_dt = expected_dt * max_video_gap_factor

    na_bucket: list[str] = []
    neg_bucket: list[str] = []
    mono_bucket: list[str] = []
    gap_bucket: list[str] = []

    parsed: list[tuple[int, int, float, float, int]] = []
    for idx, p in enumerate(pkts):
        pts = _to_int(p.get("pts"))
        dts = _to_int(p.get("dts"))
        pts_t = _to_float(p.get("pts_time"))
        dts_t = _to_float(p.get("dts_time"))
        if pts is None or dts is None or pts_t is None or dts_t is None:
            _append_capped(errors, na_bucket, f"video pkt #{idx} 存在缺失时间戳 (pts={p.get('pts')}, dts={p.get('dts')})")
            continue
        if pts < 0:
            summary["neg_pts"] += 1
            _append_capped(errors, neg_bucket, f"video pkt #{idx} 存在负 PTS: pts={pts} ({pts_t:.6f}s)")
        if dts < 0:
            summary["neg_dts"] += 1
            _append_capped(errors, neg_bucket, f"video pkt #{idx} 存在负 DTS: dts={dts} ({dts_t:.6f}s)")
        parsed.append((pts, dts, pts_t, dts_t, idx))

    for k in range(1, len(parsed)):
        prev_pts, prev_dts, _, prev_dts_t, _ = parsed[k - 1]
        pts, dts, _, dts_t, idx = parsed[k]
        if dts <= prev_dts:
            summary["nonmono_dts"] += 1
            _append_capped(
                errors,
                mono_bucket,
                f"video pkt #{idx} DTS 非严格单调递增: prev={prev_dts} ({prev_dts_t:.6f}s) -> curr={dts} ({dts_t:.6f}s)",
            )
        elif not has_b_frames and pts <= prev_pts:
            _append_capped(
                errors,
                mono_bucket,
                f"video pkt #{idx} PTS 非严格单调递增 (has_b_frames=0): prev={prev_pts} -> curr={pts}",
            )

        ddt = dts_t - prev_dts_t
        if ddt < min_dt - 1e-4 or ddt > max_dt + 1e-4:
            summary["dts_gaps"] += 1
            _append_capped(
                errors,
                gap_bucket,
                f"video pkt #{idx} DTS 间隔异常 (t={dts_t:.6f}s): delta={ddt*1000:.2f}ms, expected={expected_dt*1000:.2f}ms",
            )

    sorted_pts = sorted((pts, pts_t, idx) for pts, _, pts_t, _, idx in parsed)
    for k in range(1, len(sorted_pts)):
        prev_pts, prev_pts_t, prev_idx = sorted_pts[k - 1]
        pts, pts_t, idx = sorted_pts[k]
        if pts <= prev_pts:
            _append_capped(
                errors,
                mono_bucket,
                f"video 显示序 PTS 重复/倒退: pkt #{prev_idx}({prev_pts}) -> pkt #{idx}({pts})",
            )
            continue
        dpt = pts_t - prev_pts_t
        if dpt < min_dt - 1e-4 or dpt > max_dt + 1e-4:
            summary["pts_gaps"] += 1
            _append_capped(
                errors,
                gap_bucket,
                f"video 显示序 PTS 跳变 (pkt #{idx}, t={pts_t:.6f}s): delta={dpt*1000:.2f}ms, expected={expected_dt*1000:.2f}ms",
            )

    return summary


def _check_audio_packets(
    pkts: list[dict[str, str]],
    a_stream: dict[str, Any],
    allow_aac_priming_negative: bool,
    max_audio_gap_sec: float,
    errors: list[str],
) -> dict[str, Any]:
    summary: dict[str, Any] = {
        "packets": len(pkts),
        "neg_pts": 0,
        "neg_dts": 0,
        "nonmono": 0,
        "jumps": 0,
        "nominal_dur_ticks": None,
    }
    if not pkts:
        errors.append("audio stream 没有数据包")
        return summary

    tb = _parse_fraction(a_stream.get("time_base"))
    if tb <= 0.0:
        sr = _to_int(a_stream.get("sample_rate"), 48000) or 48000
        tb = 1.0 / sr

    na_bucket: list[str] = []
    neg_bucket: list[str] = []
    mono_bucket: list[str] = []
    jump_bucket: list[str] = []

    parsed: list[tuple[int, int, float, float, int | None, str, int]] = []
    for idx, p in enumerate(pkts):
        pts = _to_int(p.get("pts"))
        dts = _to_int(p.get("dts"))
        pts_t = _to_float(p.get("pts_time"))
        dts_t = _to_float(p.get("dts_time"))
        dur = _to_int(p.get("duration"))
        flags = p.get("flags", "")
        if pts is None or dts is None or pts_t is None or dts_t is None:
            _append_capped(errors, na_bucket, f"audio pkt #{idx} 存在缺失时间戳 (pts={p.get('pts')}, dts={p.get('dts')})")
            continue
        is_valid_priming = (
            allow_aac_priming_negative
            and idx == 0
            and "D" in flags
            and -2048 <= pts < 0
            and -2048 <= dts < 0
        )
        if pts < 0 and not is_valid_priming:
            summary["neg_pts"] += 1
            _append_capped(errors, neg_bucket, f"audio pkt #{idx} 存在负 PTS: pts={pts} ({pts_t:.6f}s) flags={flags}")
        if dts < 0 and not is_valid_priming:
            summary["neg_dts"] += 1
            _append_capped(errors, neg_bucket, f"audio pkt #{idx} 存在负 DTS: dts={dts} ({dts_t:.6f}s) flags={flags}")
        parsed.append((pts, dts, pts_t, dts_t, dur, flags, idx))

    if len(parsed) < 2:
        return summary

    dur_samples = [d for _, _, _, _, d, _, _ in parsed[:-1] if d is not None and d > 0]
    if not dur_samples:
        dur_samples = [
            parsed[i][1] - parsed[i - 1][1]
            for i in range(1, len(parsed))
            if parsed[i][1] > parsed[i - 1][1]
        ]
    nominal_dur = Counter(dur_samples).most_common(1)[0][0] if dur_samples else 1024
    summary["nominal_dur_ticks"] = nominal_dur
    tol_ticks = max_audio_gap_sec / tb

    for k in range(1, len(parsed)):
        prev_pts, prev_dts, prev_pts_t, prev_dts_t, prev_dur, _, prev_idx = parsed[k - 1]
        pts, dts, pts_t, dts_t, _, _, idx = parsed[k]

        if dts <= prev_dts or pts <= prev_pts:
            summary["nonmono"] += 1
            _append_capped(
                errors,
                mono_bucket,
                f"audio pkt #{idx} 时间戳非严格单调递增: prev=(pts={prev_pts}, dts={prev_dts}, t={prev_dts_t:.6f}s) -> curr=(pts={pts}, dts={dts}, t={dts_t:.6f}s)",
            )
            continue

        dts_diff = dts - prev_dts
        pts_diff = pts - prev_pts
        if abs(dts_diff - nominal_dur) > tol_ticks or abs(pts_diff - nominal_dur) > tol_ticks:
            summary["jumps"] += 1
            _append_capped(
                errors,
                jump_bucket,
                f"audio pkt #{prev_idx}->#{idx} 时间戳跳变 (t={prev_pts_t:.6f}s->{pts_t:.6f}s): "
                f"delta_dts={dts_diff}, delta_pts={pts_diff}, nominal={nominal_dur} (diff={(dts_diff - nominal_dur) * tb * 1000:+.3f}ms)",
            )

        if prev_dur is not None and abs(prev_dur - nominal_dur) > tol_ticks:
            summary["jumps"] += 1
            _append_capped(
                errors,
                jump_bucket,
                f"audio pkt #{prev_idx} stts/duration 异常 (t={prev_pts_t:.6f}s): "
                f"duration={prev_dur}, nominal={nominal_dur} (diff={(prev_dur - nominal_dur) * tb * 1000:+.3f}ms)",
            )

    last_pts, _, last_pts_t, _, last_dur, _, last_idx = parsed[-1]
    if last_dur is not None and (last_dur <= 0 or last_dur > nominal_dur + tol_ticks):
        summary["jumps"] += 1
        _append_capped(
            errors,
            jump_bucket,
            f"audio 末包 #{last_idx} duration 异常 (t={last_pts_t:.6f}s): duration={last_dur}, nominal={nominal_dur}",
        )

    return summary


def check_video_timestamps(
    video_path: Path | str,
    *,
    require_audio: bool = True,
    require_faststart: bool = True,
    allow_aac_priming_negative: bool = False,
    max_av_dur_diff_sec: float = 0.25,
    max_video_gap_factor: float = 1.5,
    max_audio_gap_sec: float = 0.005,
    allowed_audio_sample_rates: tuple[int, ...] = (44100, 48000),
    ffprobe_bin: str = "ffprobe",
) -> dict[str, Any]:
    """Run full container, stream, packet timestamp, and faststart verification."""
    path = Path(video_path)
    errors: list[str] = []
    warnings: list[str] = []
    result: dict[str, Any] = {
        "ok": False,
        "video": str(path),
        "errors": errors,
        "warnings": warnings,
        "faststart": False,
        "faststart_detail": "",
        "streams": {"video": None, "audio": None},
    }

    if not path.exists() or not path.is_file() or path.stat().st_size == 0:
        errors.append(f"视频文件不存在或为空: {path}")
        return result

    if require_faststart and path.suffix.lower() in {".mp4", ".m4v", ".mov"}:
        fs_ok, fs_detail = check_moov_faststart(path)
        result["faststart"] = fs_ok
        result["faststart_detail"] = fs_detail
        if not fs_ok:
            errors.append(fs_detail)
    else:
        result["faststart"] = True
        result["faststart_detail"] = "skipped"

    meta_cmd = [ffprobe_bin, "-v", "error", "-show_format", "-show_streams", "-of", "json", str(path)]
    try:
        meta_proc = subprocess.run(meta_cmd, capture_output=True, text=True, check=False)
    except OSError as exc:
        errors.append(f"无法执行 ffprobe: {exc}")
        return result

    if meta_proc.returncode != 0:
        errors.append(f"ffprobe 元数据解析失败 (exit {meta_proc.returncode}): {meta_proc.stderr.strip()}")
        return result

    try:
        meta = json.loads(meta_proc.stdout or "{}")
    except json.JSONDecodeError as exc:
        errors.append(f"ffprobe JSON 解析失败: {exc}")
        return result

    streams = meta.get("streams") or []
    fmt = meta.get("format") or {}
    v_stream = next((s for s in streams if s.get("codec_type") == "video"), None)
    a_stream = next((s for s in streams if s.get("codec_type") == "audio"), None)

    if not v_stream:
        errors.append("缺少视频流")
        return result
    if require_audio and not a_stream:
        errors.append("缺少音频流")
        return result

    fmt_dur = _to_float(fmt.get("duration"), 0.0) or 0.0
    v_tb = _parse_fraction(v_stream.get("time_base"))
    r_fps = _parse_fraction(v_stream.get("r_frame_rate"))
    avg_fps = _parse_fraction(v_stream.get("avg_frame_rate"))
    v_dur = _to_float(v_stream.get("duration"), fmt_dur) or 0.0
    v_start = _to_float(v_stream.get("start_time"), 0.0)
    if v_tb <= 0.0:
        errors.append(f"video time_base 非法: {v_stream.get('time_base')}")
    if r_fps <= 0.0 or avg_fps <= 0.0:
        errors.append(f"video 帧率非法: r_frame_rate={v_stream.get('r_frame_rate')} avg_frame_rate={v_stream.get('avg_frame_rate')}")
    elif abs(r_fps - avg_fps) / r_fps > 0.02:
        errors.append(
            f"video 帧率不一致 (疑似可变帧率/首帧拉伸): r_frame_rate={v_stream.get('r_frame_rate')} avg_frame_rate={v_stream.get('avg_frame_rate')}"
        )
    if v_dur <= 0.0:
        errors.append(f"video duration 非法: {v_dur}")
    if v_start is None or v_start < -0.001 or v_start > 0.1:
        errors.append(f"video start_time 异常: {v_start}s (要求 [-0.001, 0.1])")

    a_dur = 0.0
    if a_stream:
        a_tb = _parse_fraction(a_stream.get("time_base"))
        a_sr = _to_int(a_stream.get("sample_rate"), 0) or 0
        a_dur = _to_float(a_stream.get("duration"), fmt_dur) or 0.0
        a_start = _to_float(a_stream.get("start_time"), 0.0)
        if a_tb <= 0.0:
            errors.append(f"audio time_base 非法: {a_stream.get('time_base')}")
        if allowed_audio_sample_rates and a_sr not in allowed_audio_sample_rates:
            errors.append(f"audio sample_rate={a_sr}Hz 不在允许列表 {allowed_audio_sample_rates}")
        if a_dur <= 0.0:
            errors.append(f"audio duration 非法: {a_dur}")
        if a_start is None or a_start < -0.001 or a_start > 0.1:
            errors.append(f"audio start_time 异常: {a_start}s (要求 [-0.001, 0.1])")
        if v_dur > 0.0 and a_dur > 0.0 and abs(v_dur - a_dur) > max_av_dur_diff_sec:
            errors.append(f"音画时长不一致: video={v_dur:.3f}s, audio={a_dur:.3f}s, diff={abs(v_dur - a_dur):.3f}s > {max_av_dur_diff_sec:.3f}s")

    pkt_cmd = [
        ffprobe_bin, "-v", "error", "-show_packets",
        "-show_entries", "packet=stream_index,codec_type,pts,pts_time,dts,dts_time,duration,duration_time,flags",
        "-of", "compact=p=0", str(path),
    ]
    pkt_proc = subprocess.run(pkt_cmd, capture_output=True, text=True, check=False)
    if pkt_proc.returncode != 0:
        errors.append(f"ffprobe 全包扫描失败 (exit {pkt_proc.returncode}): {pkt_proc.stderr.strip()}")
        return result

    by_stream = _parse_compact_packets(pkt_proc.stdout)
    v_idx = int(v_stream["index"])
    v_pkt_summary = _check_video_packets(
        by_stream.get(v_idx, []),
        v_stream,
        r_fps if r_fps > 0 else 30.0,
        max_video_gap_factor,
        errors,
    )
    result["streams"]["video"] = {
        "index": v_idx,
        "codec": v_stream.get("codec_name"),
        "pix_fmt": v_stream.get("pix_fmt"),
        "time_base": v_stream.get("time_base"),
        "r_frame_rate": v_stream.get("r_frame_rate"),
        "avg_frame_rate": v_stream.get("avg_frame_rate"),
        "start_time": v_start,
        "duration": v_dur,
        **v_pkt_summary,
    }

    if a_stream:
        a_idx = int(a_stream["index"])
        a_pkt_summary = _check_audio_packets(
            by_stream.get(a_idx, []),
            a_stream,
            allow_aac_priming_negative,
            max_audio_gap_sec,
            errors,
        )
        result["streams"]["audio"] = {
            "index": a_idx,
            "codec": a_stream.get("codec_name"),
            "sample_rate": _to_int(a_stream.get("sample_rate")),
            "channels": _to_int(a_stream.get("channels")),
            "time_base": a_stream.get("time_base"),
            "start_time": _to_float(a_stream.get("start_time"), 0.0),
            "duration": a_dur,
            **a_pkt_summary,
        }

    result["ok"] = len(errors) == 0
    return result


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="检查视频文件是否存在时间戳跳变、负时间戳或缺失 faststart")
    ap.add_argument("video", help="待检测视频路径")
    ap.add_argument("--json", action="store_true", help="输出完整 JSON 报告")
    ap.add_argument("--no-audio", action="store_true", help="允许无音频流")
    ap.add_argument("--no-faststart", action="store_true", help="跳过 moov/mdat 位置检查")
    ap.add_argument("--allow-aac-priming-negative", action="store_true", help="允许音频首包标准 AAC priming 负时间戳")
    ap.add_argument("--max-av-diff", type=float, default=0.25, help="允许的最大音画时长差（秒）")
    args = ap.parse_args(argv)

    rep = check_video_timestamps(
        args.video,
        require_audio=not args.no_audio,
        require_faststart=not args.no_faststart,
        allow_aac_priming_negative=args.allow_aac_priming_negative,
        max_av_dur_diff_sec=args.max_av_diff,
    )
    if args.json:
        print(json.dumps(rep, ensure_ascii=False, indent=2))
    else:
        vs = rep["streams"].get("video") or {}
        aus = rep["streams"].get("audio") or {}
        status = "PASS" if rep["ok"] else "FAIL"
        print(
            f"[ts-check] {status}: {rep['video']} | "
            f"v={vs.get('duration', 0):.3f}s({vs.get('packets', 0)}pkts, tb={vs.get('time_base')}) | "
            f"a={aus.get('duration', 0):.3f}s({aus.get('packets', 0)}pkts, {aus.get('sample_rate')}Hz) | "
            f"faststart={rep['faststart']}",
            flush=True,
        )
        for err in rep["errors"]:
            print(f"  [ERROR] {err}", file=sys.stderr, flush=True)
    return 0 if rep["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
