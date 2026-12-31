#!/usr/bin/env python3
"""Shared core utilities for video-producer v2.0 (FFmpeg + Jianying + QC).

Provides:
  - Path resolution, FFmpeg/FFprobe discovery, media probing
  - Brand asset metadata loader (pixel-exact PNG overlays)
  - CJK Typography Engine v2.0 (避头/避尾标点, 防孤字换行, safe-zone audit)
  - Job schema v2.0 normalizer (100% backward compatible with v1.0 jobs)
  - Shared transparent PNG layer builders
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw, ImageFilter, ImageFont

PROJECT_ROOT = Path(__file__).resolve().parent.parent
BRAND_ASSETS_DIR = PROJECT_ROOT / "production" / "assets"
BRAND_META_PATH = BRAND_ASSETS_DIR / "brand_assets_meta.json"

BENCHMARK_EYEBROW_TEXT = "音乐：心灵的避风港"
BENCHMARK_WATERMARK_LINE1 = "我爱肖邦"
BENCHMARK_WATERMARK_LINE2 = "1970"

DEFAULT_FONTS: dict[str, str] = {
    "eyebrow": r"C:\Windows\Fonts\STXINGKA.TTF",
    "title": r"C:\Windows\Fonts\msyh.ttc",
    "hook": r"C:\Windows\Fonts\msyh.ttc",
    "watermark": r"C:\Windows\Fonts\STXINGKA.TTF",
    "watermark_year": r"C:\Windows\Fonts\simkai.ttf",
    "card": str(PROJECT_ROOT / "production" / "assets" / "fonts" / "DunDunTi.ttf"),
    "card_fallback": r"C:\Windows\Fonts\STKAITI.TTF",
    "label": r"C:\Windows\Fonts\msyh.ttc",
    "lyrics": r"C:\Windows\Fonts\msyh.ttc",
}

CARD_COLOR_PRESETS: dict[str, str] = {
    "yellow": "#F6F024",
    "ice_blue": "#CCE3F1",
    "ice_white": "#C8E1F4",
    "white": "#FFFFFF",
}

NO_LINE_START = set("，。！？、；：）》】”’…—,.!?;:)]")
NO_LINE_END = set("（《【“‘([")
ALL_PUNCT = NO_LINE_START | NO_LINE_END | set("·-–—\"'`~")

CARD_CANVAS_Y = 1308
CARD_CANVAS_H = 200
CARD_SAFE_BOTTOM_Y = 1475

# User-mandated bottom commentary subtitle spec (v5, pixel-verified against benchmark 《土耳其进行曲》)
# Font identity correction: the benchmark subtitle glyphs are 汉仪墩墩体 (HelloFont ID DunDunTi),
# NOT the calligraphic JYchashan TTF behind legacy resource id 7525742822708808970 ("剪映茶山").
# DunDunTi at 48px reproduces the benchmark line width (780px vs 786px) and glyph shapes exactly.
CARD_FONT_NAME = "墩墩体"
CARD_FONT_RESOURCE_ID = "7043772438898807304"
CARD_FONT_SIZE_JY = 9.0
CARD_FONT_SIZE_PX = 48  # Benchmark-calibrated: DunDunTi 48px => 15 chars ≈ 73% screen width
CARD_FONT_PITCH_PX = 54  # Tuned to keep 3 lines of ink inside y<=1475 (benchmark pitch ~57px)
CARD_MAX_CHARS_PER_LINE = 15
CARD_DEFAULT_ALIGN = "left"
CARD_FONT_SIZE_CANDIDATES = ((CARD_FONT_SIZE_PX, CARD_FONT_PITCH_PX),)
CARD_FONT_FILE = PROJECT_ROOT / "production" / "assets" / "fonts" / "DunDunTi.ttf"


def resolve_chashan_font_path() -> str | None:
    """Locate the benchmark-verified 墩墩体 TTF (project asset first, JianyingPro cache fallback)."""
    if CARD_FONT_FILE.is_file():
        return str(CARD_FONT_FILE)
    local = os.environ.get("LOCALAPPDATA")
    if not local:
        return None
    jy_root = Path(local) / "JianyingPro" / "User Data"
    for p in sorted((jy_root / "Cache" / "AITextTemplate" / "Resource").rglob("*DunDunTi.ttf")):
        if p.is_file():
            return str(p)
    return None


# Backward-compatible alias for callers using the older name
resolve_card_font_path = resolve_chashan_font_path


def resolve_project_path(raw: str | Path) -> Path:
    """Resolve relative paths against PROJECT_ROOT while preserving absolute paths."""
    p = Path(raw)
    return p if p.is_absolute() else (PROJECT_ROOT / p).resolve()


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


def hex_to_rgb(hex_color: str) -> tuple[int, int, int]:
    h = hex_color.lstrip("#")
    return (int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16))


def hex_to_rgb_norm(hex_color: str) -> tuple[float, float, float]:
    r, g, b = hex_to_rgb(hex_color)
    return (round(r / 255.0, 4), round(g / 255.0, 4), round(b / 255.0, 4))


def probe_media(path: Path) -> dict[str, Any]:
    """Run ffprobe and return parsed JSON metadata plus convenience fields."""
    ffprobe = find_media_tool("ffprobe")
    cmd = [
        ffprobe, "-v", "quiet", "-print_format", "json",
        "-show_format", "-show_streams", str(path),
    ]
    res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace")
    if res.returncode != 0:
        raise RuntimeError(f"ffprobe failed on {path}: {res.stderr}")
    data = json.loads(res.stdout)
    fmt = data.get("format", {})
    streams = data.get("streams", [])
    v_stream = next((s for s in streams if s.get("codec_type") == "video"), None)
    a_stream = next((s for s in streams if s.get("codec_type") == "audio"), None)

    fps = 0.0
    if v_stream:
        r_rate = v_stream.get("r_frame_rate") or v_stream.get("avg_frame_rate") or "0/1"
        if "/" in r_rate:
            num, den = r_rate.split("/", 1)
            fps = float(num) / float(den) if float(den) else 0.0
        else:
            fps = float(r_rate)

    return {
        "raw": data,
        "duration": float(fmt.get("duration", 0.0)),
        "size_bytes": int(fmt.get("size", 0)),
        "bit_rate": int(fmt.get("bit_rate", 0)) if fmt.get("bit_rate") else 0,
        "video": v_stream,
        "audio": a_stream,
        "width": int(v_stream.get("width", 0)) if v_stream else 0,
        "height": int(v_stream.get("height", 0)) if v_stream else 0,
        "fps": round(fps, 3),
        "video_codec": v_stream.get("codec_name", "") if v_stream else "",
        "pix_fmt": v_stream.get("pix_fmt", "") if v_stream else "",
        "audio_codec": a_stream.get("codec_name", "") if a_stream else "",
        "sample_rate": int(a_stream.get("sample_rate", 0)) if a_stream and a_stream.get("sample_rate") else 0,
        "channels": int(a_stream.get("channels", 0)) if a_stream and a_stream.get("channels") else 0,
    }


def load_brand_assets_meta() -> dict[str, Any]:
    if BRAND_META_PATH.is_file():
        return json.loads(BRAND_META_PATH.read_text(encoding="utf-8"))
    return {}


def get_card_color_presets(spec: dict[str, Any]) -> dict[str, str]:
    presets = dict(CARD_COLOR_PRESETS)
    card_spec = spec.get("typography_and_layout", {}).get("bottom_commentary_card", {})
    if card_spec.get("color_hex"):
        presets["yellow"] = card_spec["color_hex"]
    alt = card_spec.get("alternate_colors_observed", {})
    if alt.get("ice_blue_form_theme"):
        presets["ice_blue"] = alt["ice_blue_form_theme"]
    if alt.get("ice_white_contrast"):
        presets["ice_white"] = alt["ice_white_contrast"]
    if alt.get("pure_white_documentary"):
        presets["white"] = alt["pure_white_documentary"]
    return presets


def resolve_card_color(
    idx: int,
    card_dict: dict[str, Any],
    color_mode: str,
    presets: dict[str, str],
) -> str:
    """Resolve card hex color from explicit hex/style or alternating color_mode."""
    if card_dict.get("color_hex"):
        return str(card_dict["color_hex"])
    style = card_dict.get("style")
    if style and style in presets:
        return presets[style]
    if color_mode == "pure_white":
        return presets["white"]
    if color_mode == "alternating_yellow_white":
        return presets["yellow"] if idx % 2 == 0 else presets["white"]
    if color_mode == "alternating_yellow_ice_blue":
        return presets["yellow"] if idx % 2 == 0 else presets["ice_blue"]
    if color_mode == "alternating_yellow_ice_white":
        return presets["yellow"] if idx % 2 == 0 else presets["ice_white"]
    return presets["yellow"]


# ---------------------------------------------------------------------------
# CJK Typography Engine v2.0
# ---------------------------------------------------------------------------

def _tokenize_cjk(text: str) -> list[str]:
    """Split text into single CJK chars/punctuation while keeping ASCII words intact."""
    tokens: list[str] = []
    buf = ""
    for ch in text:
        if ch.isascii() and (ch.isalnum() or ch in "-'"):
            buf += ch
        else:
            if buf:
                tokens.append(buf)
                buf = ""
            tokens.append(ch)
    if buf:
        tokens.append(buf)
    return tokens


def _visible_non_punct_count(line: str) -> int:
    return sum(1 for ch in line if not ch.isspace() and ch not in ALL_PUNCT)


def _measure_text_w(draw: ImageDraw.ImageDraw, text: str, font: ImageFont.FreeTypeFont, stroke_width: int = 0) -> int:
    if not text:
        return 0
    bbox = draw.textbbox((0, 0), text, font=font, stroke_width=stroke_width)
    return int(bbox[2] - bbox[0])


def _visible_char_count(line: str) -> int:
    """Count visible characters (excluding whitespace); used for the <=15 chars/line cap."""
    return sum(1 for ch in line if not ch.isspace())


def strip_hard_returns(text: str) -> str:
    """Remove hard line breaks so all subtitle wrapping is automatic."""
    return text.replace("\r\n", "").replace("\n", "").replace("\r", "").strip()


def normalize_source_blur_regions(job: dict) -> list[dict]:
    """Normalize optional local blur masks defined in center-window coordinates.

    Each item: {"x", "y", "w", "h", "sigma", optional "start_sec", "end_sec"}
    Coordinates refer to the 1080x800 center video window (before overlays).
    Optional start_sec/end_sec are in output-video timeline seconds.
    """
    out: list[dict] = []
    for raw in (job.get("source_blur_regions") or []):
        if not isinstance(raw, dict):
            continue
        try:
            x, y, w, h = (int(raw[k]) for k in ("x", "y", "w", "h"))
        except (KeyError, TypeError, ValueError):
            continue
        if w <= 0 or h <= 0:
            continue
        item = {
            "x": x, "y": y, "w": w, "h": h,
            "sigma": float(raw.get("sigma", 20.0)),
            "start_sec": float(raw["start_sec"]) if raw.get("start_sec") is not None else None,
            "end_sec": float(raw["end_sec"]) if raw.get("end_sec") is not None else None,
        }
        out.append(item)
    return out


def compute_cover_dimensions(
    src_w: int,
    src_h: int,
    win_w: int,
    win_h: int,
) -> tuple[int, int]:
    """Return even scaled dimensions that cover the center window (width/height priority)."""
    if src_w <= 0 or src_h <= 0:
        return win_w, win_h
    scale = max(win_w / float(src_w), win_h / float(src_h))
    sw = max(win_w, int(round(src_w * scale)))
    sh = max(win_h, int(round(src_h * scale)))
    sw += sw % 2
    sh += sh % 2
    return sw, sh


def window_to_source_blur_region(
    region: dict,
    src_w: int,
    src_h: int,
    win_w: int,
    win_h: int,
    crop_x_ratio: float,
    crop_y_ratio: float = 0.5,
) -> dict:
    """Convert a center-window blur region back to source-pixel coordinates."""
    scaled_w, scaled_h = compute_cover_dimensions(src_w, src_h, win_w, win_h)
    scale = scaled_w / float(src_w)
    x_crop = (scaled_w - win_w) * crop_x_ratio
    y_crop = (scaled_h - win_h) * crop_y_ratio
    inv = 1.0 / scale
    sx = max(0, min(src_w - 2, int(round((region["x"] + x_crop) * inv))))
    sy = max(0, min(src_h - 2, int(round((region["y"] + y_crop) * inv))))
    sw = max(2, min(src_w - sx, int(round(region["w"] * inv))))
    sh = max(2, min(src_h - sy, int(round(region["h"] * inv))))
    return {
        "x": sx, "y": sy, "w": sw, "h": sh,
        "sigma": max(1.0, region["sigma"] * inv),
        "start_sec": region.get("start_sec"),
        "end_sec": region.get("end_sec"),
    }


def wrap_cjk_text_v2(
    text: str,
    font: ImageFont.FreeTypeFont,
    max_width: int,
    draw: ImageDraw.ImageDraw,
    stroke_width: int = 0,
    anti_orphan: bool = True,
    max_chars: int | None = CARD_MAX_CHARS_PER_LINE,
) -> tuple[list[str], list[str]]:
    """Soft-wrap CJK + Latin text honoring <=15 chars/line, 避头, 避尾, and anti-orphan.

    Hard returns in the source text are always stripped; line breaks are generated
    automatically by width / character cap.
    """
    warnings: list[str] = []
    clean = strip_hard_returns(text)
    tokens = _tokenize_cjk(clean)
    if not tokens:
        return [], []

    cap = int(max_chars) if max_chars else 10**6

    lines: list[str] = []
    cur = ""
    for tok in tokens:
        cand = cur + tok
        w = _measure_text_w(draw, cand, font, stroke_width)
        fits = (w <= max_width or not cur) and (_visible_char_count(cand) <= cap or not cur)
        if fits:
            cur = cand
            continue
        if tok in NO_LINE_START and _visible_char_count(cand) <= cap:
            # Keep closing/pause punctuation attached to current line
            cur = cand
            lines.append(cur)
            cur = ""
        else:
            # 避尾: avoid leaving opening bracket/quote at end of current line
            carry = ""
            while len(cur) > 1 and cur[-1] in NO_LINE_END:
                carry = cur[-1] + carry
                cur = cur[:-1]
            lines.append(cur)
            cur = carry + tok
    if cur:
        lines.append(cur)

    # Anti-orphan rebalance: pull 1-2 tokens from previous line if last line has <=2 non-punct chars
    if anti_orphan and len(lines) >= 2:
        attempts = 0
        while attempts < 3 and _visible_non_punct_count(lines[-1]) <= 2 and len(lines[-2]) >= 4:
            prev_tokens = _tokenize_cjk(lines[-2])
            if len(prev_tokens) <= 2:
                break
            moved = prev_tokens[-1]
            new_prev = "".join(prev_tokens[:-1])
            new_last = moved + lines[-1]
            # Avoid creating forbidden punctuation at break boundary
            if moved in NO_LINE_START or (new_prev and new_prev[-1] in NO_LINE_END):
                if len(prev_tokens) >= 3:
                    moved = "".join(prev_tokens[-2:])
                    new_prev = "".join(prev_tokens[:-2])
                    new_last = moved + lines[-1]
                else:
                    break
            if new_prev and new_prev[-1] in NO_LINE_END:
                break
            if (
                _measure_text_w(draw, new_last, font, stroke_width) <= max_width
                and _visible_char_count(new_last) <= cap
                and _visible_non_punct_count(new_prev) >= 4
            ):
                lines[-2] = new_prev
                lines[-1] = new_last
                attempts += 1
            else:
                break

    # Audit final lines
    for i, ln in enumerate(lines):
        vcount = _visible_char_count(ln)
        if vcount > cap:
            warnings.append(f"Line {i+1} exceeds {cap} visible chars ({vcount}): {ln}")
        if _measure_text_w(draw, ln, font, stroke_width) > max_width:
            warnings.append(f"Line {i+1} overflows max_width ({max_width}px): {ln}")
        if ln and ln[0] in NO_LINE_START:
            warnings.append(f"Line {i+1} starts with forbidden punctuation '{ln[0]}': {ln}")
        if ln and ln[-1] in NO_LINE_END:
            warnings.append(f"Line {i+1} ends with forbidden punctuation '{ln[-1]}': {ln}")
    if len(lines) >= 2 and _visible_non_punct_count(lines[-1]) <= 2:
        warnings.append(f"Orphan last line (<=2 chars): '{lines[-1]}'")
    if len(lines) > 3:
        warnings.append(f"Card wrapped to {len(lines)} lines (>3 recommended)")

    return lines, warnings


def check_font_glyphs(font_path: str, texts: list[str]) -> list[str]:
    """Return any non-space characters missing from font cmap (requires fontTools)."""
    try:
        from fontTools.ttLib import TTFont

        tt = TTFont(font_path, fontNumber=0) if font_path.lower().endswith(".ttc") else TTFont(font_path)
        cmap = tt.getBestCmap() or {}
        missing = sorted({ch for t in texts for ch in t if not ch.isspace() and ord(ch) not in cmap})
        return missing
    except Exception:
        return []


def resolve_card_font(fonts_cfg: dict[str, str], card_texts: list[str]) -> tuple[str, list[str]]:
    """Select card font with glyph-check fallback."""
    chosen = fonts_cfg.get("card", DEFAULT_FONTS["card"])
    notes: list[str] = []
    missing = check_font_glyphs(chosen, card_texts)
    if missing:
        notes.append(f"Card font {chosen} missing glyphs {missing}; switching to fallback.")
        chosen = fonts_cfg.get("card_fallback", DEFAULT_FONTS["card_fallback"])
        missing_fb = check_font_glyphs(chosen, card_texts)
        if missing_fb:
            notes.append(f"Fallback font {chosen} still missing {missing_fb}; switching to title font.")
            chosen = fonts_cfg.get("title", DEFAULT_FONTS["title"])
    return chosen, notes


# ---------------------------------------------------------------------------
# Job v2.0 Normalizer (backward compatible with v1.0)
# ---------------------------------------------------------------------------

def _normalize_segments(job: dict[str, Any]) -> tuple[list[dict[str, Any]], float]:
    raw_segs = job.get("segments")
    segments: list[dict[str, Any]] = []
    if raw_segs:
        for i, seg in enumerate(raw_segs):
            src_raw = seg.get("input_video") or job.get("input_video")
            if not src_raw:
                raise ValueError(f"Segment {i+1} missing input_video.")
            s = float(seg.get("start_sec", 0.0))
            e = float(seg["end_sec"])
            if e <= s:
                raise ValueError(f"Segment {i+1} invalid range: {s} -> {e}")
            trans_in = str(seg.get("transition_in", "hard")) if i > 0 else "hard"
            if trans_in not in ("hard", "dissolve"):
                raise ValueError(f"Segment {i+1} unsupported transition_in: {trans_in}")
            trans_sec = float(seg.get("transition_sec", 0.8 if trans_in == "dissolve" else 0.0))
            if trans_in == "hard":
                trans_sec = 0.0
            seg_dur = e - s
            if i > 0 and trans_sec >= min(seg_dur, segments[-1]["duration"]):
                raise ValueError(f"Segment {i+1} transition_sec ({trans_sec}) must be shorter than adjacent segments.")
            segments.append({
                "index": i,
                "input_video": resolve_project_path(src_raw),
                "input_video_raw": str(src_raw),
                "start_sec": round(s, 3),
                "end_sec": round(e, 3),
                "duration": round(seg_dur, 3),
                "crop_x_ratio": float(seg.get("crop_x_ratio", job.get("crop_x_ratio", 0.5))),
                "crop_y_ratio": float(seg.get("crop_y_ratio", job.get("crop_y_ratio", 0.5))),
                "transition_in": trans_in,
                "transition_sec": round(trans_sec, 3),
            })
    else:
        src_raw = job["input_video"]
        s = float(job.get("trim_start_sec", 0.0))
        e = float(job["trim_end_sec"])
        if e <= s:
            raise ValueError(f"Invalid trim range: {s} -> {e}")
        segments.append({
            "index": 0,
            "input_video": resolve_project_path(src_raw),
            "input_video_raw": str(src_raw),
            "start_sec": round(s, 3),
            "end_sec": round(e, 3),
            "duration": round(e - s, 3),
            "crop_x_ratio": float(job.get("crop_x_ratio", 0.5)),
            "crop_y_ratio": float(job.get("crop_y_ratio", 0.5)),
            "transition_in": "hard",
            "transition_sec": 0.0,
        })

    total = 0.0
    for i, seg in enumerate(segments):
        seg["timeline_start"] = round(total - seg["transition_sec"], 3) if i > 0 else 0.0
        total = seg["timeline_start"] + seg["duration"]
        seg["timeline_end"] = round(total, 3)

    return segments, round(total, 3)


def compute_card_schedule(
    cards: list[dict[str, Any]],
    timing: dict[str, Any],
    duration: float,
    fade_out_sec: float = 1.8,
) -> list[tuple[float, float]]:
    if not cards:
        return []
    # Single persistent card
    if len(cards) == 1 and cards[0].get("persistent"):
        s = float(cards[0]["start_sec"]) if cards[0].get("start_sec") is not None else float(timing.get("first_card_start_sec", 0.8))
        e_default = max(s + 1.0, duration - max(0.0, fade_out_sec))
        e = float(cards[0]["end_sec"]) if cards[0].get("end_sec") is not None else e_default
        return [(round(max(0.0, s), 3), round(min(duration, e), 3))]

    if all(c["start_sec"] is not None and c["end_sec"] is not None for c in cards):
        explicit: list[tuple[float, float]] = []
        for c in cards:
            s = max(0.0, min(duration, float(c["start_sec"])))
            e = max(s, min(duration, float(c["end_sec"])))
            explicit.append((round(s, 3), round(e, 3)))
        return explicit

    t_start = float(timing.get("first_card_start_sec", 0.8))
    default_end = duration - max(1.5, fade_out_sec) if fade_out_sec > 0 else duration - 0.5
    t_end = min(float(timing.get("last_card_end_sec", default_end)), max(t_start + 1.0, duration - 0.5))
    n = len(cards)
    slot = (t_end - t_start) / n
    return [(round(t_start + i * slot, 3), round(t_start + (i + 1) * slot, 3)) for i in range(n)]


def normalize_job_v2(job: dict[str, Any], spec: dict[str, Any]) -> dict[str, Any]:
    """Normalize v1.0 or v2.0 job JSON into a single deterministic internal schema."""
    brand_meta = load_brand_assets_meta()
    presets = get_card_color_presets(spec)
    segments, duration = _normalize_segments(job)

    # Fonts (preserve explicit job font paths; default to crisp msyh.ttc for title/hook)
    fonts = dict(DEFAULT_FONTS)
    for k, v in (job.get("fonts") or {}).items():
        if v:
            fonts[k] = str(v)
    card_font_path = resolve_chashan_font_path()
    if card_font_path:
        fonts["card"] = card_font_path
    else:
        print(f"[warn] {CARD_FONT_NAME} font not found; card font falls back to configured font.", file=sys.stderr)

    # Header normalization
    raw_hdr = job.get("header", {})
    eyebrow_text = str(raw_hdr.get("eyebrow", BENCHMARK_EYEBROW_TEXT))
    eyebrow_asset_exists = bool(brand_meta.get("eyebrow")) and (BRAND_ASSETS_DIR / "brand_eyebrow.png").is_file()
    if raw_hdr.get("eyebrow_mode"):
        eyebrow_mode = str(raw_hdr["eyebrow_mode"])
    elif raw_hdr.get("eyebrow_asset"):
        eyebrow_mode = "asset"
    elif eyebrow_text.strip() == BENCHMARK_EYEBROW_TEXT and eyebrow_asset_exists:
        eyebrow_mode = "asset"
    else:
        eyebrow_mode = "text"

    eyebrow_asset = (
        resolve_project_path(raw_hdr["eyebrow_asset"])
        if raw_hdr.get("eyebrow_asset")
        else (BRAND_ASSETS_DIR / "brand_eyebrow.png")
    )

    header = {
        "eyebrow": eyebrow_text,
        "eyebrow_mode": eyebrow_mode,
        "eyebrow_asset": eyebrow_asset,
        "title_line_1": str(raw_hdr.get("title_line_1", "")),
        "title_line_2": str(raw_hdr.get("title_line_2") or "").strip(),
    }

    # Watermark normalization
    raw_wm = job.get("watermark", {})
    wm_enabled = bool(raw_wm.get("enabled", True))
    wm_line1 = str(raw_wm.get("line_1", BENCHMARK_WATERMARK_LINE1))
    wm_line2 = str(raw_wm.get("line_2", BENCHMARK_WATERMARK_LINE2))
    wm_asset_exists = bool(brand_meta.get("watermark")) and (BRAND_ASSETS_DIR / "brand_watermark.png").is_file()
    if raw_wm.get("mode"):
        wm_mode = str(raw_wm["mode"])
    elif raw_wm.get("asset"):
        wm_mode = "asset"
    elif wm_line1.strip() == BENCHMARK_WATERMARK_LINE1 and wm_line2.strip() == BENCHMARK_WATERMARK_LINE2 and wm_asset_exists:
        wm_mode = "asset"
    else:
        wm_mode = "text"

    wm_asset = (
        resolve_project_path(raw_wm["asset"])
        if raw_wm.get("asset")
        else (BRAND_ASSETS_DIR / "brand_watermark.png")
    )

    watermark = {
        "enabled": wm_enabled,
        "at_symbol": str(raw_wm.get("at_symbol", "@")),
        "line_1": wm_line1,
        "line_2": wm_line2,
        "mode": wm_mode,
        "asset": wm_asset,
        "fade_with_outro": bool(raw_wm.get("fade_with_outro", True)),
    }

    # Fade / FPS / Audio
    fade_out_sec = float(job.get("fade_out_sec", 1.8))
    fps = int(round(float(job.get("fps", spec["canvas"]["fps"]))))
    raw_loud = job.get("audio_loudnorm", {})
    audio_loudnorm = {
        "enabled": bool(raw_loud.get("enabled", True)),
        "I": float(raw_loud.get("I", spec.get("audio", {}).get("measured_mean_volume_db_median", -16.2))),
        "TP": float(raw_loud.get("TP", spec.get("audio", {}).get("measured_max_volume_db_median", -0.7))),
        "LRA": float(raw_loud.get("LRA", 11.0)),
    }

    # Hook overlay
    raw_hook = job.get("hook_overlay", {})
    hook_text = str(raw_hook.get("text", "")).strip()
    hook_enabled = bool(raw_hook.get("enabled", bool(hook_text)))
    hook_end_raw = raw_hook.get("end_sec", 15.0)
    hook_end = None if hook_end_raw is None else min(duration, float(hook_end_raw))
    hook_overlay = {
        "enabled": hook_enabled and bool(hook_text),
        "text": hook_text,
        "start_sec": max(0.0, float(raw_hook.get("start_sec", 0.0))),
        "end_sec": hook_end,
        "fade_out_sec": float(raw_hook.get("fade_out_sec", 0.5)),
        "exit_style": str(raw_hook.get("exit_style", "fade")),
    }

    # Cards
    cards_timing = job.get("cards_timing", {})
    color_mode = str(cards_timing.get("color_mode", "pure_yellow"))
    default_wipe_in = float(cards_timing.get("wipe_in_sec", 0.55))
    default_wipe_out = float(cards_timing.get("wipe_out_sec", 0.35))

    cards_norm: list[dict[str, Any]] = []
    for i, item in enumerate(job.get("cards", [])):
        if isinstance(item, str):
            c = {"text": item}
        elif isinstance(item, dict) and "text" in item:
            c = dict(item)
        else:
            raise ValueError(f"Unsupported card entry: {item!r}")
        persistent = bool(c.get("persistent", False))
        wipe_in = float(c.get("wipe_in_sec", 0.0 if persistent else default_wipe_in))
        wipe_out = float(c.get("wipe_out_sec", 0.0 if persistent else default_wipe_out))
        cards_norm.append({
            "index": i,
            "text": strip_hard_returns(str(c["text"])),
            "start_sec": float(c["start_sec"]) if c.get("start_sec") is not None else None,
            "end_sec": float(c["end_sec"]) if c.get("end_sec") is not None else None,
            "color_hex": resolve_card_color(i, c, color_mode, presets),
            "style": str(c.get("style", "")),
            "align": CARD_DEFAULT_ALIGN,
            "wipe_in_sec": wipe_in,
            "wipe_out_sec": wipe_out,
            "persistent": persistent,
        })

    schedule = compute_card_schedule(cards_norm, cards_timing, duration, fade_out_sec=fade_out_sec)
    for c, (s, e) in zip(cards_norm, schedule):
        c["start_sec"] = s
        c["end_sec"] = e

    # In-window labels (musical form markers)
    labels_norm: list[dict[str, Any]] = []
    for i, item in enumerate(job.get("in_window_labels", [])):
        s = max(0.0, min(duration, float(item["start_sec"])))
        e = max(s, min(duration, float(item["end_sec"])))
        labels_norm.append({
            "index": i,
            "text": str(item["text"]),
            "start_sec": round(s, 3),
            "end_sec": round(e, 3),
            "position": str(item.get("position", "bottom_center")),
            "color_hex": str(item.get("color_hex", "#FFFFFF")),
            "fade_sec": float(item.get("fade_sec", 0.25)),
        })

    # Lyrics (single or bilingual)
    lyrics_norm: list[dict[str, Any]] = []
    for i, item in enumerate(job.get("lyrics", [])):
        s = max(0.0, min(duration, float(item["start_sec"])))
        e = max(s, min(duration, float(item["end_sec"])))
        lyrics_norm.append({
            "index": i,
            "text": str(item["text"]),
            "subtext": str(item.get("subtext", "") or "").strip(),
            "start_sec": round(s, 3),
            "end_sec": round(e, 3),
            "color_hex": str(item.get("color_hex", "#FFFFFF")),
            "fade_sec": float(item.get("fade_sec", 0.2)),
        })

    return {
        "job_name": str(job.get("job_name", "untitled")),
        "style_spec_path": resolve_project_path(job["style_spec"]),
        "output_video": resolve_project_path(job["output_video"]),
        "work_dir": resolve_project_path(job["work_dir"]),
        "segments": segments,
        "duration": duration,
        "fps": fps,
        "fade_out_sec": fade_out_sec,
        "audio_loudnorm": audio_loudnorm,
        "header": header,
        "watermark": watermark,
        "hook_overlay": hook_overlay,
        "cards": cards_norm,
        "cards_timing": {
            "color_mode": color_mode,
            "wipe_in_sec": default_wipe_in,
            "wipe_out_sec": default_wipe_out,
        },
        "in_window_labels": labels_norm,
        "lyrics": lyrics_norm,
        "fonts": fonts,
        "card_font_spec": {
            "name": CARD_FONT_NAME,
            "resource_id": CARD_FONT_RESOURCE_ID,
            "jianying_size": CARD_FONT_SIZE_JY,
            "max_chars_per_line": CARD_MAX_CHARS_PER_LINE,
            "align": CARD_DEFAULT_ALIGN,
            "hard_returns": False,
        },
        "source_blur_regions": normalize_source_blur_regions(job),
        "brand_meta": brand_meta,
        "director_notes": job.get("director_notes", {}),
        "publish_caption": job.get("publish_caption", ""),
    }


# ---------------------------------------------------------------------------
# Shared PNG Layer Builders
# ---------------------------------------------------------------------------

def build_background_png(
    out_path: Path,
    canvas_w: int,
    canvas_h: int,
    top_bar_h: int,
    top_color: tuple[int, int, int],
    bottom_color: tuple[int, int, int],
) -> None:
    img = Image.new("RGB", (canvas_w, canvas_h), bottom_color)
    draw = ImageDraw.Draw(img)
    draw.rectangle([0, 0, canvas_w - 1, top_bar_h - 1], fill=top_color)
    img.save(out_path)


def build_matte_frame_png(
    out_path: Path,
    canvas_w: int,
    canvas_h: int,
    win_y_start: int,
    win_y_end: int,
    top_color: tuple[int, int, int],
    bottom_color: tuple[int, int, int],
) -> None:
    """Create 1080x1920 RGBA frame with solid top/bottom bars and transparent video window."""
    img = Image.new("RGBA", (canvas_w, canvas_h), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    draw.rectangle([0, 0, canvas_w - 1, win_y_start - 1], fill=top_color + (255,))
    draw.rectangle([0, win_y_end + 1, canvas_w - 1, canvas_h - 1], fill=bottom_color + (255,))
    img.save(out_path)


def build_eyebrow_layer_png(out_path: Path, spec: dict[str, Any], norm_job: dict[str, Any]) -> None:
    canvas_w = spec["canvas"]["width"]
    canvas_h = spec["canvas"]["height"]
    img = Image.new("RGBA", (canvas_w, canvas_h), (0, 0, 0, 0))
    hdr = norm_job["header"]
    brand_meta = norm_job.get("brand_meta", {})

    if hdr["eyebrow_mode"] == "asset" and hdr["eyebrow_asset"].is_file():
        asset = Image.open(hdr["eyebrow_asset"]).convert("RGBA")
        pos = brand_meta.get("eyebrow", {})
        ex = int(pos.get("canvas_x", 76))
        ey = int(pos.get("canvas_y", 207))
        img.alpha_composite(asset, (ex, ey))
    else:
        draw = ImageDraw.Draw(img)
        eyebrow_color = hex_to_rgb(spec["typography_and_layout"]["eyebrow_label"]["color_hex"]) + (255,)
        eye_font = ImageFont.truetype(norm_job["fonts"]["eyebrow"], 44)
        draw.text((79, 206), hdr["eyebrow"], font=eye_font, fill=eyebrow_color)

    img.save(out_path)


def build_header_overlay_png(out_path: Path, spec: dict[str, Any], norm_job: dict[str, Any]) -> None:
    """Build transparent header layer containing eyebrow + single/dual-line title."""
    canvas_w = spec["canvas"]["width"]
    canvas_h = spec["canvas"]["height"]
    img = Image.new("RGBA", (canvas_w, canvas_h), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    hdr = norm_job["header"]
    brand_meta = norm_job.get("brand_meta", {})
    title_color = hex_to_rgb(spec["typography_and_layout"]["main_title_line_1"]["color_hex"]) + (255,)

    # Eyebrow
    if hdr["eyebrow_mode"] == "asset" and hdr["eyebrow_asset"].is_file():
        asset = Image.open(hdr["eyebrow_asset"]).convert("RGBA")
        pos = brand_meta.get("eyebrow", {})
        ex = int(pos.get("canvas_x", 76))
        ey = int(pos.get("canvas_y", 207))
        img.alpha_composite(asset, (ex, ey))
    else:
        eyebrow_color = hex_to_rgb(spec["typography_and_layout"]["eyebrow_label"]["color_hex"]) + (255,)
        eye_font = ImageFont.truetype(norm_job["fonts"]["eyebrow"], 44)
        draw.text((79, 206), hdr["eyebrow"], font=eye_font, fill=eyebrow_color)

    # Main Title (single-line vs dual-line adaptive centering)
    t1_text = hdr["title_line_1"]
    t2_text = hdr["title_line_2"]
    title_font_path = norm_job["fonts"]["title"]

    if t2_text:
        t1_font = ImageFont.truetype(title_font_path, 66)
        t1_box = draw.textbbox((0, 0), t1_text, font=t1_font)
        t1_x = (canvas_w - (t1_box[2] - t1_box[0])) // 2 - t1_box[0]
        draw.text((t1_x, 282), t1_text, font=t1_font, fill=title_color)

        t2_font = ImageFont.truetype(title_font_path, 56)
        t2_box = draw.textbbox((0, 0), t2_text, font=t2_font)
        t2_x = (canvas_w - (t2_box[2] - t2_box[0])) // 2 - t2_box[0]
        draw.text((t2_x, 386), t2_text, font=t2_font, fill=title_color)
    else:
        t1_font = ImageFont.truetype(title_font_path, 68)
        t1_box = draw.textbbox((0, 0), t1_text, font=t1_font)
        t1_x = (canvas_w - (t1_box[2] - t1_box[0])) // 2 - t1_box[0]
        draw.text((t1_x, 330), t1_text, font=t1_font, fill=title_color)

    img.save(out_path)


def build_watermark_overlay_png(out_path: Path, spec: dict[str, Any], norm_job: dict[str, Any]) -> None:
    """Build separate transparent watermark layer so it can fade out with video outro."""
    canvas_w = spec["canvas"]["width"]
    canvas_h = spec["canvas"]["height"]
    img = Image.new("RGBA", (canvas_w, canvas_h), (0, 0, 0, 0))
    wm = norm_job["watermark"]
    if not wm["enabled"]:
        img.save(out_path)
        return

    brand_meta = norm_job.get("brand_meta", {})
    if wm["mode"] == "asset" and wm["asset"].is_file():
        asset = Image.open(wm["asset"]).convert("RGBA")
        pos = brand_meta.get("watermark", {})
        wx = int(pos.get("canvas_x", 78))
        wy = int(pos.get("canvas_y", 536))
        img.alpha_composite(asset, (wx, wy))
    else:
        draw = ImageDraw.Draw(img)
        win_y = spec["canvas"]["layout_regions"]["center_video_window"]["y_start"]
        wx, wy = 78, win_y + 44
        at_font = ImageFont.truetype(norm_job["fonts"]["watermark"], 62)
        l1_font = ImageFont.truetype(norm_job["fonts"]["watermark"], 32)
        l2_font = ImageFont.truetype(norm_job["fonts"].get("watermark_year", norm_job["fonts"]["watermark"]), 26)
        at_text = wm.get("at_symbol", "@")
        draw.text((wx, wy), at_text, font=at_font, fill=(255, 255, 255, 245), stroke_width=3, stroke_fill=(0, 0, 0, 230))
        at_box = draw.textbbox((wx, wy), at_text, font=at_font, stroke_width=3)
        rx = at_box[2] + 4
        draw.text((rx, wy + 2), wm.get("line_1", ""), font=l1_font, fill=(255, 255, 255, 245), stroke_width=2, stroke_fill=(0, 0, 0, 230))
        year_str = " ".join(list(str(wm.get("line_2", ""))))
        draw.text((rx + 6, wy + 36), year_str, font=l2_font, fill=(255, 255, 255, 245), stroke_width=2, stroke_fill=(0, 0, 0, 230))

    img.save(out_path)


def build_hook_overlay_png(out_path: Path, text: str, font_path: str, canvas_w: int = 1080, height: int = 140) -> None:
    base = Image.new("RGBA", (canvas_w, height), (0, 0, 0, 0))
    shadow = Image.new("RGBA", (canvas_w, height), (0, 0, 0, 0))
    # Auto-shrink slightly if long hook exceeds safe width
    max_w = canvas_w - 80
    font = ImageFont.truetype(font_path, 62)
    s_draw = ImageDraw.Draw(shadow)
    for size in (62, 58, 54, 50, 46):
        f = ImageFont.truetype(font_path, size)
        bb = s_draw.textbbox((0, 0), text, font=f)
        if bb[2] - bb[0] <= max_w:
            font = f
            break
        font = f

    bbox = s_draw.textbbox((0, 0), text, font=font)
    tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
    tx = (canvas_w - tw) // 2 - bbox[0]
    ty = (height - th) // 2 - bbox[1]

    s_draw.text((tx + 2, ty + 3), text, font=font, fill=(0, 0, 0, 210), stroke_width=4, stroke_fill=(0, 0, 0, 210))
    shadow = shadow.filter(ImageFilter.GaussianBlur(radius=6))

    fg = Image.new("RGBA", (canvas_w, height), (0, 0, 0, 0))
    f_draw = ImageDraw.Draw(fg)
    f_draw.text((tx, ty), text, font=font, fill=(255, 255, 255, 255))

    out = Image.alpha_composite(base, shadow)
    out = Image.alpha_composite(out, fg)
    out.save(out_path)


def layout_card_text(
    text: str,
    font_path: str,
    canvas_w: int = 1080,
    margin_left: int = 96,
    margin_right: int = 96,
    card_y: int = CARD_CANVAS_Y,
) -> tuple[ImageFont.FreeTypeFont, list[str], int, int, list[str], int]:
    """Compute wrapped lines, font size, pitch, y_start, warnings, and text bottom y."""
    dummy = Image.new("RGBA", (canvas_w, CARD_CANVAS_H), (0, 0, 0, 0))
    draw = ImageDraw.Draw(dummy)
    max_w = canvas_w - margin_left - margin_right

    chosen_font = ImageFont.truetype(font_path, CARD_FONT_SIZE_CANDIDATES[0][0])
    chosen_lines: list[str] = []
    chosen_pitch = CARD_FONT_SIZE_CANDIDATES[0][1]
    warnings: list[str] = []
    for size, pitch in CARD_FONT_SIZE_CANDIDATES:
        f = ImageFont.truetype(font_path, size)
        lines, w_list = wrap_cjk_text_v2(text, f, max_w, draw, max_chars=CARD_MAX_CHARS_PER_LINE)
        chosen_font, chosen_lines, chosen_pitch, warnings = f, lines, pitch, w_list
        if len(lines) <= 3:
            break

    y_offset = 0
    text_bottom_y = card_y + y_offset + max(0, len(chosen_lines) - 1) * chosen_pitch
    if chosen_lines:
        # Use actual ink bottom (exclude font descent padding) to match benchmark safe-zone measurement
        ink = Image.new("L", (canvas_w, 140), 0)
        ImageDraw.Draw(ink).text((0, 0), chosen_lines[-1], font=chosen_font, fill=255)
        ink_bbox = ink.getbbox()
        text_bottom_y += int(ink_bbox[3]) if ink_bbox else 0
    if text_bottom_y > CARD_SAFE_BOTTOM_Y:
        warnings.append(f"Bottom text reaches y={text_bottom_y} (> safe limit {CARD_SAFE_BOTTOM_Y})")

    return chosen_font, chosen_lines, chosen_pitch, y_offset, warnings, text_bottom_y


def build_card_png(
    out_path: Path,
    text: str,
    font_path: str,
    color_hex: str,
    canvas_w: int = 1080,
    card_h: int = CARD_CANVAS_H,
    margin_left: int = 96,
    margin_right: int = 96,
    align: str = "left",
    card_y: int = CARD_CANVAS_Y,
) -> tuple[list[str], list[str], int]:
    img = Image.new("RGBA", (canvas_w, card_h), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    color = hex_to_rgb(color_hex) + (255,)

    font, lines, pitch, y_offset, warnings, bottom_y = layout_card_text(
        text, font_path, canvas_w=canvas_w, margin_left=margin_left, margin_right=margin_right, card_y=card_y
    )

    # Commentary subtitles are always left-aligned per v3 spec
    align = CARD_DEFAULT_ALIGN
    y = y_offset
    for line in lines:
        if align == "center":
            bb = draw.textbbox((0, 0), line, font=font)
            lx = (canvas_w - (bb[2] - bb[0])) // 2 - bb[0]
        else:
            lx = margin_left
        draw.text((lx, y), line, font=font, fill=color)
        y += pitch

    img.save(out_path)
    return lines, warnings, bottom_y


def build_in_window_label_png(
    out_path: Path,
    text: str,
    font_path: str,
    color_hex: str = "#FFFFFF",
    canvas_w: int = 1080,
    height: int = 80,
) -> None:
    """Build crisp centered musical form marker PNG for inside center video window."""
    img = Image.new("RGBA", (canvas_w, height), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    font = ImageFont.truetype(font_path, 38)
    for size in (38, 34, 30):
        f = ImageFont.truetype(font_path, size)
        bb = draw.textbbox((0, 0), text, font=f, stroke_width=2)
        if bb[2] - bb[0] <= canvas_w - 120:
            font = f
            break
        font = f
    bb = draw.textbbox((0, 0), text, font=font, stroke_width=2)
    tw, th = bb[2] - bb[0], bb[3] - bb[1]
    tx = (canvas_w - tw) // 2 - bb[0]
    ty = (height - th) // 2 - bb[1]
    fg = hex_to_rgb(color_hex) + (255,)
    draw.text((tx, ty), text, font=font, fill=fg, stroke_width=3, stroke_fill=(0, 0, 0, 220))
    img.save(out_path)


def build_lyrics_png(
    out_path: Path,
    text: str,
    subtext: str,
    font_path: str,
    color_hex: str = "#FFFFFF",
    canvas_w: int = 1080,
    height: int = 130,
) -> None:
    """Build centered single or bilingual sung lyrics PNG inside lower center window."""
    img = Image.new("RGBA", (canvas_w, height), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    fg = hex_to_rgb(color_hex) + (255,)
    main_font = ImageFont.truetype(font_path, 40 if not subtext else 38)
    for size in ((40, 36, 32) if not subtext else (38, 34, 30)):
        f = ImageFont.truetype(font_path, size)
        bb = draw.textbbox((0, 0), text, font=f, stroke_width=2)
        if bb[2] - bb[0] <= canvas_w - 100:
            main_font = f
            break
        main_font = f

    bb = draw.textbbox((0, 0), text, font=main_font, stroke_width=2)
    tx = (canvas_w - (bb[2] - bb[0])) // 2 - bb[0]
    if subtext:
        draw.text((tx, 18), text, font=main_font, fill=fg, stroke_width=3, stroke_fill=(0, 0, 0, 225))
        sub_font = ImageFont.truetype(font_path, 30)
        sbb = draw.textbbox((0, 0), subtext, font=sub_font, stroke_width=2)
        sx = (canvas_w - (sbb[2] - sbb[0])) // 2 - sbb[0]
        draw.text((sx, 72), subtext, font=sub_font, fill=(240, 240, 240, 245), stroke_width=2, stroke_fill=(0, 0, 0, 220))
    else:
        ty = (height - (bb[3] - bb[1])) // 2 - bb[1]
        draw.text((tx, ty), text, font=main_font, fill=fg, stroke_width=3, stroke_fill=(0, 0, 0, 225))
    img.save(out_path)
