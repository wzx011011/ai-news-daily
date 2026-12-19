#!/usr/bin/env python3
"""Dynamic TV-to-Fullscreen Perspective Zoom Intro Generator (intro_zoom.py).

Takes the clean studio presenter plate (`intro_host_raw_plate.mp4`) + crisp 6-logo
AI forecast overlay (`intro_weather_board.png`) + target frame 0 of the episode's
`video_only.mp4` (`00_cover`), and renders a 4.40s seamless broadcast intro:
  - 0.00s -> 1.90s: Host greets viewer beside the 6-logo AI Forecast TV board.
  - 1.90s -> 2.38s: Crisp editorial screen slide inside the TV reveals today's 00_cover.
  - 2.38s -> 3.60s: Today's front page sits crisp inside the studio TV while greeting finishes.
  - 3.60s -> 4.40s: True 3D homography camera push-in expands the TV straight into Frame 0
                    of the main video with zero pixel/exposure discontinuity.
"""

import argparse
import os
import subprocess
import sys
import tempfile
from pathlib import Path

import cv2
import numpy as np

if "/opt/homebrew/bin" not in os.environ.get("PATH", ""):
    os.environ["PATH"] = f"/opt/homebrew/bin:/usr/local/bin:{os.environ.get('PATH', '')}"

W, H = 1920, 1080
FPS = 30.0
TOTAL_DUR = 4.40
TOTAL_FRAMES = int(round(TOTAL_DUR * FPS))  # 132 frames

# Inner TV screen bezel quad measured on 1376x768, scaled cleanly to 1920x1080
SX, SY = W / 1376.0, H / 768.0
QUAD_TV = np.array([
    [186.0 * SX, 149.0 * SY],
    [871.0 * SX, 200.0 * SY],
    [871.0 * SX, 631.0 * SY],
    [186.0 * SX, 664.0 * SY],
], dtype=np.float32)
FULL_QUAD = np.array([[0.0, 0.0], [float(W), 0.0], [float(W), float(H)], [0.0, float(H)]], dtype=np.float32)


def ease_out_cubic(t: float) -> float:
    t = min(1.0, max(0.0, t))
    return 1.0 - (1.0 - t) ** 3


def ease_in_out_cubic(t: float) -> float:
    t = min(1.0, max(0.0, t))
    if t < 0.5:
        return 4.0 * t * t * t
    return 1.0 - ((-2.0 * t + 2.0) ** 3) / 2.0


def extract_target_frame(target_path: Path | None, fallback_bgr: np.ndarray) -> np.ndarray:
    if not target_path or not target_path.exists():
        return fallback_bgr.copy()
    if target_path.suffix.lower() in (".png", ".jpg", ".jpeg", ".webp"):
        im = cv2.imread(str(target_path))
        if im is not None:
            return cv2.resize(im, (W, H), interpolation=cv2.INTER_LANCZOS4)
    cap = cv2.VideoCapture(str(target_path))
    ok, frame = cap.read()
    cap.release()
    if ok and frame is not None:
        return cv2.resize(frame, (W, H), interpolation=cv2.INTER_LANCZOS4)
    return fallback_bgr.copy()


def build_weather_1080(clean_studio_path: Path, weather_png_path: Path) -> np.ndarray:
    studio_clean = cv2.resize(cv2.imread(str(clean_studio_path)), (W, H), interpolation=cv2.INTER_LANCZOS4)
    M_inv = cv2.getPerspectiveTransform(QUAD_TV, FULL_QUAD)
    ocean_flat = cv2.warpPerspective(studio_clean, M_inv, (W, H), flags=cv2.INTER_CUBIC)
    ov = cv2.imread(str(weather_png_path), cv2.IMREAD_UNCHANGED)
    if ov is None:
        return ocean_flat
    ov_rs = cv2.resize(ov, (W, H), interpolation=cv2.INTER_AREA)
    alpha = (ov_rs[:, :, 3:4].astype(np.float32) / 255.0)
    blended = ov_rs[:, :, :3].astype(np.float32) * alpha + ocean_flat.astype(np.float32) * (1.0 - alpha)
    return np.clip(blended, 0, 255).astype(np.uint8)


def compute_fg_mask(frame: np.ndarray) -> np.ndarray:
    """Detect foreground presenter hand/sleeve, Claude hair, and GPT claw over screen border."""
    fg = np.zeros((H, W), dtype=np.uint8)
    y_max = int(666 * SY)
    x_max = int(874 * SX)

    # A) Presenter hand & cream sleeve entering from right bezel
    zh_y0, zh_y1 = int(340 * SY), y_max
    zh_x0, zh_x1 = int(660 * SX), x_max
    roi_h = frame[zh_y0:zh_y1, zh_x0:zh_x1]
    b, g, r = roi_h[:, :, 0].astype(np.int32), roi_h[:, :, 1].astype(np.int32), roi_h[:, :, 2].astype(np.int32)
    lum = 0.299 * r + 0.587 * g + 0.114 * b
    cand_h = ((lum > 88) & (r >= b - 8)).astype(np.uint8)
    _, lab_h, _, _ = cv2.connectedComponentsWithStats(cand_h)
    keep_h = np.zeros_like(cand_h)
    for lbl in (set(np.unique(lab_h[:, -12:])) - {0}):
        keep_h[lab_h == lbl] = 255
    fg[zh_y0:zh_y1, zh_x0:zh_x1] = cv2.dilate(keep_h, np.ones((7, 7), np.uint8))

    # B) Claude bottom-left hair peeking over bottom bezel
    zc_y0, zc_y1 = int(570 * SY), y_max
    zc_x0, zc_x1 = int(182 * SX), int(420 * SX)
    roi_c = frame[zc_y0:zc_y1, zc_x0:zc_x1]
    bc, gc, rc = roi_c[:, :, 0].astype(np.int32), roi_c[:, :, 1].astype(np.int32), roi_c[:, :, 2].astype(np.int32)
    lum_c = 0.299 * rc + 0.587 * gc + 0.114 * bc
    cand_c = ((lum_c > 70) | (rc > bc + 24)).astype(np.uint8)
    _, lab_c, _, _ = cv2.connectedComponentsWithStats(cand_c)
    keep_c = np.zeros_like(cand_c)
    for lbl in (set(np.unique(lab_c[-10:, :])) - {0}):
        keep_c[lab_c == lbl] = 255
    fg[zc_y0:zc_y1, zc_x0:zc_x1] = np.maximum(
        fg[zc_y0:zc_y1, zc_x0:zc_x1],
        cv2.dilate(keep_c, np.ones((7, 7), np.uint8)),
    )

    # C) GPT dragon girl claw along left bezel
    zd_y0, zd_y1 = int(340 * SY), int(445 * SY)
    zd_x0, zd_x1 = int(182 * SX), int(215 * SX)
    roi_d = frame[zd_y0:zd_y1, zd_x0:zd_x1]
    bd, gd, rd = roi_d[:, :, 0].astype(np.int32), roi_d[:, :, 1].astype(np.int32), roi_d[:, :, 2].astype(np.int32)
    lum_d = 0.299 * rd + 0.587 * gd + 0.114 * bd
    cand_d = (lum_d > 58).astype(np.uint8)
    _, lab_d, _, _ = cv2.connectedComponentsWithStats(cand_d)
    keep_d = np.zeros_like(cand_d)
    for lbl in (set(np.unique(lab_d[:, :8])) - {0}):
        keep_d[lab_d == lbl] = 255
    fg[zd_y0:zd_y1, zd_x0:zd_x1] = np.maximum(
        fg[zd_y0:zd_y1, zd_x0:zd_x1],
        cv2.dilate(keep_d, np.ones((5, 5), np.uint8)),
    )

    return cv2.GaussianBlur(fg.astype(np.float32) / 255.0, (7, 7), 0)


def build_panel_for_frame(wx_1080: np.ndarray, target_1080: np.ndarray, t: float) -> np.ndarray:
    """0.00-1.90s: AI weather board; 1.90-2.38s: wipe slide; 2.38s+: target frame 0."""
    if t < 1.90:
        return wx_1080
    if t >= 2.38:
        return target_1080
    wp = ease_out_cubic((t - 1.90) / 0.48)
    shift = int(round(wp * W))
    shift = max(1, min(W - 1, shift))
    canvas = np.empty((H, W, 3), dtype=np.uint8)
    # Left side slides old board out cleanly, right side slides new front page in
    canvas[:, : W - shift] = wx_1080[:, shift:]
    canvas[:, W - shift :] = target_1080[:, :shift]
    # Crisp crimson editorial divider stripe along wipe front
    b0 = max(0, W - shift - 3)
    b1 = min(W, W - shift + 3)
    canvas[:, b0:b1] = (39, 50, 184)  # #B83227 in BGR
    return canvas


def main() -> None:
    ap = argparse.ArgumentParser(description="生成大屏平滑缩放切入正片的标准化片头 MP4")
    ap.add_argument("--raw-plate", required=True, help="kit/assets/intro_host_raw_plate.mp4")
    ap.add_argument("--clean-studio", required=True, help="kit/assets/intro_clean_studio.jpg")
    ap.add_argument("--weather-overlay", required=True, help="kit/assets/intro_weather_board.png")
    ap.add_argument("--target-frame", default="", help="正片 video_only.mp4 或 Frame 0 图片路径")
    ap.add_argument("--sfx", default="", help="可选翻页音效路径")
    ap.add_argument("--output", required=True, help="输出标准化 1080p MP4")
    args = ap.parse_args()

    raw_plate = Path(args.raw_plate).resolve()
    clean_studio = Path(args.clean_studio).resolve()
    weather_overlay = Path(args.weather_overlay).resolve()
    out_mp4 = Path(args.output).resolve()
    out_mp4.parent.mkdir(parents=True, exist_ok=True)

    wx_1080 = build_weather_1080(clean_studio, weather_overlay)
    target_1080 = extract_target_frame(Path(args.target_frame).resolve() if args.target_frame else None, wx_1080)

    # Read all frames of the 3.85s studio plate (~115 frames)
    cap = cv2.VideoCapture(str(raw_plate))
    studio_frames: list[np.ndarray] = []
    fg_masks: list[np.ndarray] = []
    while True:
        ok, fr = cap.read()
        if not ok:
            break
        if fr.shape[1] != W or fr.shape[0] != H:
            fr = cv2.resize(fr, (W, H), interpolation=cv2.INTER_LANCZOS4)
        studio_frames.append(fr)
        fg_masks.append(compute_fg_mask(fr))
    cap.release()
    if not studio_frames:
        raise RuntimeError(f"无法读取片头底板帧: {raw_plate}")

    # Softly ping-pong tail 4 frames if TOTAL_FRAMES > len(studio_frames) so smile stays warm & blink-free
    n_src = len(studio_frames)
    tail_seq = list(range(max(0, n_src - 5), n_src)) + list(range(n_src - 2, max(0, n_src - 6), -1))

    with tempfile.TemporaryDirectory() as td:
        tdir = Path(td)
        vid_only = tdir / "intro_vid.mp4"
        fourcc = cv2.VideoWriter_fourcc(*"mp4v")
        vw = cv2.VideoWriter(str(vid_only), fourcc, FPS, (W, H))

        t_zoom_start = 3.60
        t_zoom_end = TOTAL_DUR

        for k in range(TOTAL_FRAMES):
            t = k / FPS
            src_idx = k if k < n_src else tail_seq[(k - n_src) % len(tail_seq)]
            fr = studio_frames[src_idx]
            fg = fg_masks[src_idx]

            panel = build_panel_for_frame(wx_1080, target_1080, t)

            if t <= t_zoom_start:
                e = 0.0
                Q_curr = QUAD_TV
                studio_warped = fr
                fg_warped = fg
            else:
                p = (k - int(round(t_zoom_start * FPS))) / max(1, (TOTAL_FRAMES - 1) - int(round(t_zoom_start * FPS)))
                e = ease_in_out_cubic(p)
                Q_curr = (1.0 - e) * QUAD_TV + e * FULL_QUAD
                if e >= 0.999:
                    # Exact bit-for-bit landing on Frame 0 of main video
                    vw.write(target_1080)
                    continue
                H_studio = cv2.getPerspectiveTransform(QUAD_TV, Q_curr)
                studio_warped = cv2.warpPerspective(fr, H_studio, (W, H), flags=cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)
                fg_warped = cv2.warpPerspective(fg, H_studio, (W, H), flags=cv2.INTER_LINEAR)

            # Fade foreground overlaps cleanly out during early zoom so fingertips don't block headline
            fg_weight = max(0.0, 1.0 - e / 0.34)
            fg_eff = np.clip(fg_warped * fg_weight, 0.0, 1.0)

            H_panel = cv2.getPerspectiveTransform(FULL_QUAD, Q_curr)
            panel_warped = cv2.warpPerspective(panel, H_panel, (W, H), flags=cv2.INTER_AREA if e < 0.7 else cv2.INTER_LINEAR)

            # Match natural monitor brightness slightly when small (0.94 -> 1.00 across zoom)
            bright_gain = 0.94 + 0.06 * e
            if bright_gain < 0.999:
                panel_warped = np.clip(panel_warped.astype(np.float32) * bright_gain, 0, 255).astype(np.uint8)

            clip_mask = np.zeros((H, W), dtype=np.float32)
            cv2.fillPoly(clip_mask, [Q_curr.astype(np.int32)], 1.0)
            if e < 0.92:
                clip_mask = cv2.GaussianBlur(clip_mask, (5, 5), 0)

            alpha = np.clip(clip_mask * (1.0 - fg_eff), 0.0, 1.0)[..., None]
            comp = np.clip(panel_warped.astype(np.float32) * alpha + studio_warped.astype(np.float32) * (1.0 - alpha), 0, 255).astype(np.uint8)
            vw.write(comp)

        vw.release()

        # Audio track: normalized anchor speech (0-3.85s) padded to TOTAL_DUR + optional SFX accents
        voice_wav = tdir / "voice_pad.wav"
        subprocess.run([
            "ffmpeg", "-y", "-v", "error", "-i", str(raw_plate),
            "-af", (
                f"apad=whole_dur={TOTAL_DUR:.3f},atrim=0:{TOTAL_DUR:.3f},"
                "aresample=48000:async=1:first_pts=0,"
                "aformat=sample_rates=48000:channel_layouts=stereo,asettb=1/48000,asetpts=N"
            ),
            "-c:a", "pcm_s16le", str(voice_wav),
        ], check=True)

        audio_in = voice_wav
        sfx_path = Path(args.sfx).resolve() if args.sfx else None
        if sfx_path and sfx_path.exists():
            mixed_wav = tdir / "mixed_intro.wav"
            # Subtle flip at screen switch (1.90s) + confident transition flip into zoom (3.62s)
            fc = (
                "[1:a]aresample=48000,aformat=sample_rates=48000:channel_layouts=stereo,volume=0.18,adelay=1900|1900[s1];"
                "[2:a]aresample=48000,aformat=sample_rates=48000:channel_layouts=stereo,volume=0.42,adelay=3620|3620[s2];"
                "[0:a][s1][s2]amix=inputs=3:duration=first:normalize=0,"
                f"atrim=0:{TOTAL_DUR:.3f},aresample=48000,aformat=sample_rates=48000:channel_layouts=stereo,asettb=1/48000,asetpts=N[aout]"
            )
            subprocess.run([
                "ffmpeg", "-y", "-v", "error",
                "-i", str(voice_wav), "-i", str(sfx_path), "-i", str(sfx_path),
                "-filter_complex", fc, "-map", "[aout]",
                "-c:a", "pcm_s16le", str(mixed_wav),
            ], check=True)
            audio_in = mixed_wav

        subprocess.run([
            "ffmpeg", "-y", "-v", "error",
            "-i", str(vid_only), "-i", str(audio_in),
            "-map", "0:v:0", "-map", "1:a:0",
            "-vf", "scale=1920:1080:in_range=auto:out_range=tv:out_color_matrix=bt709,format=yuv420p,setsar=1,settb=1/15360,setpts=N/(30*TB)",
            "-c:v", "h264_videotoolbox", "-b:v", "8M", "-bf", "0",
            "-pix_fmt", "yuv420p", "-color_range", "tv", "-colorspace", "bt709", "-color_primaries", "bt709", "-color_trc", "bt709",
            "-fps_mode", "cfr", "-r", "30", "-video_track_timescale", "15360",
            "-c:a", "aac", "-ar", "48000", "-ac", "2", "-b:a", "192k",
            "-t", f"{TOTAL_DUR:.3f}",
            "-use_editlist", "0", "-avoid_negative_ts", "make_non_negative", "-movflags", "+faststart",
            str(out_mp4),
        ], check=True)


if __name__ == "__main__":
    main()
