#!/usr/bin/env python3
"""Extract pixel-exact benchmark brand PNG assets from fade-to-black tail frames.

Extracts:
  - production/assets/brand_eyebrow.png   ("音乐：心灵的避风港")
  - production/assets/brand_watermark.png ("@我爱肖邦 / 1 9 7 0")
  - production/assets/brand_assets_meta.json
  - production/assets/_brand_assets_check.png (visual verification sheet)
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image, ImageDraw, ImageFilter

PROJECT_ROOT = Path(__file__).resolve().parent.parent
ASSETS_DIR = PROJECT_ROOT / "production" / "assets"

REFERENCE_CANDIDATES = [
    PROJECT_ROOT / "research" / "reference_videos" / "《牛忙》.mp4",
    PROJECT_ROOT / "research" / "reference_videos" / "《升c小调夜曲》.mp4",
]

# Approximate search regions on 1080x1920 reference canvas
EYEBROW_BOX = (55, 190, 460, 275)     # (x1, y1, x2, y2)
WATERMARK_BOX = (55, 505, 260, 615)   # (x1, y1, x2, y2)


def find_media_tool(name: str) -> str:
    found = shutil.which(name)
    if found:
        return found
    exe_name = f"{name}.exe" if os.name == "nt" else name
    candidates: list[Path] = [
        Path(sys.executable).resolve().parent / "Library" / "bin" / exe_name,
        Path(sys.executable).resolve().parent / "Scripts" / exe_name,
        Path(sys.executable).resolve().parent / exe_name,
    ]
    local_app_data = os.environ.get("LOCALAPPDATA")
    if local_app_data:
        winget_pkgs = Path(local_app_data) / "Microsoft" / "WinGet" / "Packages"
        if winget_pkgs.exists():
            for pkg_dir in sorted(winget_pkgs.glob("Gyan.FFmpeg*")):
                candidates.extend(sorted(pkg_dir.rglob(exe_name)))
    for cand in candidates:
        if cand.is_file():
            return str(cand)
    raise FileNotFoundError(f"Could not find {name}.")


def get_duration(video_path: Path, ffprobe: str) -> float:
    cmd = [
        ffprobe, "-v", "quiet", "-print_format", "json",
        "-show_format", str(video_path),
    ]
    res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8")
    if res.returncode != 0:
        raise RuntimeError(f"ffprobe failed on {video_path}: {res.stderr}")
    data = json.loads(res.stdout)
    return float(data["format"]["duration"])


def extract_frame_png(video_path: Path, ts: float, out_png: Path, ffmpeg: str) -> None:
    cmd = [
        ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
        "-ss", f"{ts:.3f}", "-i", str(video_path),
        "-frames:v", "1", str(out_png),
    ]
    res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8")
    if res.returncode != 0 or not out_png.is_file():
        raise RuntimeError(f"ffmpeg frame extract failed at {ts:.3f}s: {res.stderr}")


def find_darkest_tail_frame(
    video_path: Path,
    ffmpeg: str,
    ffprobe: str,
    tmp_dir: Path,
) -> tuple[Path, float, float, float]:
    """Scan last 5 seconds at 0.5s steps and return frame with darkest center window
    while verifying watermark & eyebrow remain visible."""
    dur = get_duration(video_path, ffprobe)
    start_scan = max(0.0, dur - 5.0)
    timestamps = []
    t = start_scan
    while t <= dur - 0.15:
        timestamps.append(round(t, 2))
        t += 0.5

    best: tuple[float, float, Path, float, float] | None = None
    for idx, ts in enumerate(timestamps):
        cand = tmp_dir / f"scan_{idx:02d}.png"
        extract_frame_png(video_path, ts, cand, ffmpeg)
        arr = np.asarray(Image.open(cand).convert("RGB"), dtype=np.float32)
        h, w, _ = arr.shape
        if (w, h) != (1080, 1920):
            continue
        # Center window (excluding watermark top-left) should be near pure black
        center = arr[520:1200, 280:880, :]
        center_mean = float(center.mean())
        # Check watermark region still has bright white pixels
        wm_crop = arr[WATERMARK_BOX[1]:WATERMARK_BOX[3], WATERMARK_BOX[0]:WATERMARK_BOX[2], :]
        wm_peak = float(wm_crop.max())
        # Check eyebrow region still has bright yellow pixels
        eye_crop = arr[EYEBROW_BOX[1]:EYEBROW_BOX[3], EYEBROW_BOX[0]:EYEBROW_BOX[2], :]
        eye_peak = float((eye_crop[:, :, 0] + eye_crop[:, :, 1]).max() / 2.0)
        # Prefer dark center, full-opacity eyebrow & watermark (slightly away from end)
        wm_p995 = float(np.percentile(wm_crop.max(axis=2), 99.2))
        eye_p995 = float(np.percentile(((eye_crop[:, :, 0] + eye_crop[:, :, 1]) / 2.0), 99.2))
        if center_mean < 12.0 and wm_peak > 200 and eye_peak > 200 and wm_p995 > 170 and eye_p995 > 170:
            score = center_mean - 0.05 * wm_p995 - 0.05 * eye_p995
            if best is None or score < best[0]:
                best = (score, ts, cand, center_mean, wm_p995)

    if best is None:
        raise RuntimeError(f"No pure-black tail frame with visible brand marks found in {video_path.name}")
    _, best_ts, best_path, best_center_mean, best_wm_p995 = best
    return best_path, best_ts, best_center_mean, best_wm_p995


def measure_border_bg(arr: np.ndarray, border: int = 6) -> np.ndarray:
    top = arr[:border, :, :].reshape(-1, 3)
    bot = arr[-border:, :, :].reshape(-1, 3)
    left = arr[:, :border, :].reshape(-1, 3)
    right = arr[:, -border:, :].reshape(-1, 3)
    samples = np.concatenate([top, bot, left, right], axis=0)
    return np.median(samples, axis=0)


def tight_crop_rgba(rgba: np.ndarray, pad: int = 2, alpha_thresh: int = 6) -> tuple[np.ndarray, tuple[int, int, int, int]]:
    ys, xs = np.where(rgba[:, :, 3] > alpha_thresh)
    if len(xs) == 0 or len(ys) == 0:
        raise RuntimeError("Extracted RGBA mask is empty!")
    h, w, _ = rgba.shape
    x1 = max(0, int(xs.min()) - pad)
    y1 = max(0, int(ys.min()) - pad)
    x2 = min(w, int(xs.max()) + 1 + pad)
    y2 = min(h, int(ys.max()) + 1 + pad)
    return rgba[y1:y2, x1:x2, :].copy(), (x1, y1, x2, y2)


def extract_eyebrow(frame_arr: np.ndarray) -> tuple[Image.Image, dict[str, Any], Image.Image]:
    x1, y1, x2, y2 = EYEBROW_BOX
    crop = frame_arr[y1:y2, x1:x2, :].astype(np.float32)
    orig_img = Image.fromarray(crop.astype(np.uint8), mode="RGB")

    bg = measure_border_bg(crop, border=8)
    # Yellow text has high R & G and low B relative to background
    dr = np.maximum(0.0, crop[:, :, 0] - bg[0])
    dg = np.maximum(0.0, crop[:, :, 1] - bg[1])
    db = np.maximum(0.0, crop[:, :, 2] - bg[2])
    # Measure yellow luminance signal
    y_sig = 0.5 * (dr + dg)
    # Estimate foreground peak color from bright core pixels (99th percentile)
    core_mask = y_sig > 160
    if core_mask.sum() < 20:
        raise RuntimeError("Could not detect bright yellow eyebrow core pixels.")
    fg_rgb = np.median(crop[core_mask], axis=0)
    fg_y = 0.5 * ((fg_rgb[0] - bg[0]) + (fg_rgb[1] - bg[1]))

    # Smooth alpha ramp suppressing H.264 dark-block noise
    alpha_f = (y_sig - 14.0) / max(1.0, (fg_y - 14.0))
    alpha_f = np.clip(alpha_f, 0.0, 1.0)
    # Slightly tighten low noise floor while preserving anti-aliased strokes
    alpha_f = np.where(alpha_f < 0.06, 0.0, alpha_f)
    alpha_u8 = np.round(alpha_f * 255.0).astype(np.uint8)

    # Clean foreground RGB (un-premultiplied yellow from core color, subtly preserving original hue)
    # Use core yellow RGB blended slightly with clamped un-premultiplied color for crisp zero-fringe compositing
    out_rgba = np.zeros((crop.shape[0], crop.shape[1], 4), dtype=np.uint8)
    out_rgba[:, :, 0] = int(np.clip(round(fg_rgb[0]), 0, 255))
    out_rgba[:, :, 1] = int(np.clip(round(fg_rgb[1]), 0, 255))
    out_rgba[:, :, 2] = int(np.clip(round(fg_rgb[2]), 0, 255))
    out_rgba[:, :, 3] = alpha_u8

    # Also keep faint original anti-alias tint on high-alpha pixels where B is slightly elevated
    core_strong = alpha_f > 0.45
    if core_strong.any():
        # Preserve pure uniform brand color on glyph interiors (no compression blotches)
        # Only blend slight blue suppression if needed
        _ = db

    cropped, (cx1, cy1, cx2, cy2) = tight_crop_rgba(out_rgba, pad=2, alpha_thresh=8)
    img = Image.fromarray(cropped, mode="RGBA")
    meta = {
        "canvas_x": x1 + cx1,
        "canvas_y": y1 + cy1,
        "width": cx2 - cx1,
        "height": cy2 - cy1,
        "fg_hex": f"#{int(round(fg_rgb[0])):02X}{int(round(fg_rgb[1])):02X}{int(round(fg_rgb[2])):02X}",
        "bg_measured_rgb": [round(float(v), 1) for v in bg],
    }
    return img, meta, orig_img


def extract_watermark(frame_arr: np.ndarray) -> tuple[Image.Image, dict[str, Any], Image.Image]:
    x1, y1, x2, y2 = WATERMARK_BOX
    crop = frame_arr[y1:y2, x1:x2, :].astype(np.float32)
    orig_img = Image.fromarray(crop.astype(np.uint8), mode="RGB")

    bg = measure_border_bg(crop, border=8)
    diff = crop - bg[None, None, :]
    lum = 0.299 * diff[:, :, 0] + 0.587 * diff[:, :, 1] + 0.114 * diff[:, :, 2]
    core_mask = lum > 170
    if core_mask.sum() < 20:
        raise RuntimeError("Could not detect bright white watermark core pixels.")
    fg_lum = float(np.percentile(lum[core_mask], 90))

    # Smooth alpha suppressing compression noise in pure black background
    alpha_f = (lum - 16.0) / max(1.0, (fg_lum - 16.0))
    alpha_f = np.clip(alpha_f, 0.0, 1.0)
    alpha_f = np.where(alpha_f < 0.07, 0.0, alpha_f)
    # Slight gamma boost so thin calligraphic strokes stay crisp
    alpha_f = np.power(alpha_f, 0.92)
    fg_alpha_u8 = np.round(alpha_f * 255.0).astype(np.uint8)

    # First tight-crop the pure white text with extra padding for shadow/outline
    fg_rgba = np.zeros((crop.shape[0], crop.shape[1], 4), dtype=np.uint8)
    fg_rgba[:, :, 0] = 255
    fg_rgba[:, :, 1] = 255
    fg_rgba[:, :, 2] = 255
    fg_rgba[:, :, 3] = fg_alpha_u8

    fg_tight, (cx1, cy1, cx2, cy2) = tight_crop_rgba(fg_rgba, pad=6, alpha_thresh=10)

    # Build faithful subtle dark outline + soft shadow behind white glyphs so it pops on bright stages
    fg_img = Image.fromarray(fg_tight, mode="RGBA")
    alpha_ch = fg_img.split()[3]
    # Dilate slightly via MaxFilter(size=3) -> ~1px stroke + soft blur
    stroke_alpha = alpha_ch.filter(ImageFilter.MaxFilter(size=3))
    stroke_alpha = stroke_alpha.filter(ImageFilter.GaussianBlur(radius=1.0))
    stroke_np = np.asarray(stroke_alpha, dtype=np.float32)
    stroke_np = np.clip(stroke_np * 1.15, 0.0, 215.0).astype(np.uint8)

    shadow_img = Image.new("RGBA", fg_img.size, (0, 0, 0, 0))
    shadow_arr = np.zeros((fg_img.size[1], fg_img.size[0], 4), dtype=np.uint8)
    shadow_arr[:, :, 3] = stroke_np
    shadow_img = Image.fromarray(shadow_arr, mode="RGBA")

    combined = Image.alpha_composite(shadow_img, fg_img)

    # Also compute exact tight bbox (including shadow)
    comb_np = np.asarray(combined, dtype=np.uint8)
    comb_tight, (sx1, sy1, sx2, sy2) = tight_crop_rgba(comb_np, pad=1, alpha_thresh=4)
    final_img = Image.fromarray(comb_tight, mode="RGBA")

    meta = {
        "canvas_x": x1 + cx1 + sx1,
        "canvas_y": y1 + cy1 + sy1,
        "width": sx2 - sx1,
        "height": sy2 - sy1,
        "bg_measured_rgb": [round(float(v), 1) for v in bg],
        "fg_lum_p90": round(fg_lum, 1),
    }
    return final_img, meta, orig_img


def build_check_sheet(
    out_path: Path,
    eye_orig: Image.Image,
    eye_png: Image.Image,
    wm_orig: Image.Image,
    wm_png: Image.Image,
    source_name: str,
    ts: float,
) -> None:
    """Create side-by-side comparison PNG for visual inspection."""
    scale = 2
    cw = 980
    ch = 620
    sheet = Image.new("RGB", (cw, ch), (28, 30, 34))
    draw = ImageDraw.Draw(sheet)

    def paste_panel(img: Image.Image, bg: tuple[int, int, int], x: int, y: int, pw: int, ph: int, label: str) -> None:
        panel = Image.new("RGBA", (pw, ph), bg + (255,))
        scaled = img.resize((img.width * scale, img.height * scale), Image.Resampling.NEAREST if scale == 1 else Image.Resampling.LANCZOS)
        if scaled.width > pw - 20 or scaled.height > ph - 40:
            ratio = min((pw - 20) / scaled.width, (ph - 40) / scaled.height)
            scaled = scaled.resize((max(1, int(scaled.width * ratio)), max(1, int(scaled.height * ratio))), Image.Resampling.LANCZOS)
        ox = (pw - scaled.width) // 2
        oy = 28 + (ph - 32 - scaled.height) // 2
        if scaled.mode == "RGBA":
            panel.alpha_composite(scaled, (ox, oy))
        else:
            panel.paste(scaled, (ox, oy))
        sheet.paste(panel.convert("RGB"), (x, y))
        draw.rectangle([x, y, x + pw - 1, y + ph - 1], outline=(80, 86, 96), width=1)
        draw.text((x + 8, y + 6), label, fill=(230, 234, 240))

    draw.text((20, 12), f"Brand Assets Verification | Source: {source_name} @ {ts:.2f}s (2x preview)", fill=(255, 245, 160))

    # Row 1: Eyebrow
    paste_panel(eye_orig, (13, 17, 18), 20, 44, 460, 180, "Eyebrow - Original Reference Crop")
    paste_panel(eye_png, (13, 17, 18), 500, 44, 460, 180, "Eyebrow - Extracted PNG on #0D1112")

    # Row 2: Watermark
    paste_panel(wm_orig, (6, 10, 11), 20, 244, 300, 240, "Watermark - Original Crop")
    paste_panel(wm_png, (13, 17, 18), 340, 244, 300, 240, "Watermark - On Dark #0D1112")
    paste_panel(wm_png, (200, 176, 144), 660, 244, 300, 240, "Watermark - On Bright Stage #C8B090")

    # Row 3: Eyebrow on slightly lighter charcoal
    paste_panel(eye_png, (25, 29, 32), 20, 502, 460, 100, "Eyebrow - Extracted PNG on #191D20 (alt bar)")
    paste_panel(wm_png, (40, 40, 45), 500, 502, 460, 100, "Watermark - Extracted PNG on Mid-Dark #28282D")

    sheet.save(out_path)


def main() -> int:
    ASSETS_DIR.mkdir(parents=True, exist_ok=True)
    tmp_dir = ASSETS_DIR / "_extract_tmp"
    tmp_dir.mkdir(parents=True, exist_ok=True)

    ffmpeg = find_media_tool("ffmpeg")
    ffprobe = find_media_tool("ffprobe")

    chosen: tuple[Path, Path, float, float, float] | None = None
    for cand_video in REFERENCE_CANDIDATES:
        if not cand_video.is_file():
            print(f"[skip] Missing candidate: {cand_video}")
            continue
        try:
            frame_path, ts, c_mean, wm_p995 = find_darkest_tail_frame(cand_video, ffmpeg, ffprobe, tmp_dir)
            print(f"[found] {cand_video.name} @ {ts:.2f}s (center_mean={c_mean:.2f}, wm_p992={wm_p995:.1f})")
            chosen = (cand_video, frame_path, ts, c_mean, wm_p995)
            break
        except Exception as e:
            print(f"[warn] {cand_video.name}: {e}")

    if chosen is None:
        raise RuntimeError("Failed to find a suitable pure-black tail frame in any reference video.")

    src_video, frame_path, ts, c_mean, wm_p995 = chosen
    frame_arr = np.asarray(Image.open(frame_path).convert("RGB"))

    eye_png, eye_meta, eye_orig = extract_eyebrow(frame_arr)
    wm_png, wm_meta, wm_orig = extract_watermark(frame_arr)

    eye_out = ASSETS_DIR / "brand_eyebrow.png"
    wm_out = ASSETS_DIR / "brand_watermark.png"
    meta_out = ASSETS_DIR / "brand_assets_meta.json"
    check_out = ASSETS_DIR / "_brand_assets_check.png"

    eye_png.save(eye_out)
    wm_png.save(wm_out)
    build_check_sheet(check_out, eye_orig, eye_png, wm_orig, wm_png, src_video.name, ts)

    meta = {
        "source_video": str(src_video.relative_to(PROJECT_ROOT)).replace("\\", "/"),
        "source_timestamp_sec": ts,
        "center_window_mean_rgb": round(c_mean, 2),
        "watermark_peak_p992": round(wm_p995, 1),
        "canvas": {"width": 1080, "height": 1920},
        "eyebrow": {
            "file": "production/assets/brand_eyebrow.png",
            "text": "音乐：心灵的避风港",
            **eye_meta,
        },
        "watermark": {
            "file": "production/assets/brand_watermark.png",
            "text": "@我爱肖邦 / 1970",
            **wm_meta,
        },
    }
    meta_out.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")

    # Clean up temporary scanned frames
    shutil.rmtree(tmp_dir, ignore_errors=True)

    print(f"[done] Saved {eye_out.name}: {eye_meta['width']}x{eye_meta['height']} at ({eye_meta['canvas_x']}, {eye_meta['canvas_y']}), fg={eye_meta['fg_hex']}")
    print(f"[done] Saved {wm_out.name}: {wm_meta['width']}x{wm_meta['height']} at ({wm_meta['canvas_x']}, {wm_meta['canvas_y']})")
    print(f"[done] Check sheet: {check_out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
