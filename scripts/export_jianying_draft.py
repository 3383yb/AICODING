#!/usr/bin/env python3
"""Generate an editable JianyingPro 11.2-compatible draft from jobs/*.json.

Track architecture (bottom-to-top z-order):
  1. video_main       - Source performance video segment(s), scaled & horizontally framed
                        per crop_x_ratio (with 叠化 transitions & outro fade)
  2. video_matte      - 1080x1920 RGBA top/bottom dark bars with transparent center window
                        so user can freely drag/reframe video_main horizontally inside Jianying
  3. video_eyebrow    - Pixel-exact brand_eyebrow.png layer (or text_eyebrow for custom brand)
  4. video_watermark  - Pixel-exact brand_watermark.png layer (synced fade-out with outro)
  5. text_header      - Native editable title_line_1 / title_line_2
  6. text_hook        - Native editable opening hook overlay with shadow & exit animation
  7. text_cards       - Native editable bottom commentary cards (剪映茶山 9号, left-aligned,
                        no hard returns, auto soft-wrap <=15 chars/line, per-card color)
  8. text_labels      - Native editable in-window musical form labels (optional)
  9. text_lyrics      - Native editable sung lyrics inside center window (optional)

Self-contained assets are kept in production/jianying_drafts/<draft_name>/assets/ so
both the workspace archive and the synced JianyingPro draft copy resolve all media paths cleanly.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from pyJianYingDraft.metadata.effect_meta import EffectMeta

from video_common import (
    CARD_CANVAS_Y,
    CARD_DEFAULT_ALIGN,
    CARD_FONT_NAME,
    CARD_FONT_RESOURCE_ID,
    CARD_FONT_SIZE_JY,
    CARD_MAX_CHARS_PER_LINE,
    PROJECT_ROOT,
    build_eyebrow_layer_png,
    build_matte_frame_png,
    build_watermark_overlay_png,
    find_media_tool,
    hex_to_rgb,
    hex_to_rgb_norm,
    layout_card_text,
    normalize_job_v2,
    probe_media,
    resolve_card_font,
    resolve_chashan_font_path,
    resolve_project_path,
    window_to_source_blur_region,
)

DEFAULT_OUT_ROOT = PROJECT_ROOT / "production" / "jianying_drafts"
DEFAULT_SYNC_DIR = Path(os.environ.get("LOCALAPPDATA", "")) / "JianyingPro" / "User Data" / "Projects" / "com.lveditor.draft"


def _prepare_draft_dir_in_place(draft_dir: Path, canvas_w: int, canvas_h: int, fps: int):
    """Create or reuse the draft folder in place, avoiding destructive rmtree/rename."""
    import pyJianYingDraft as draft

    draft_dir.mkdir(parents=True, exist_ok=True)
    meta_path = draft_dir / "draft_meta_info.json"
    if not meta_path.is_file():
        shutil.copy(draft.assets.get_asset_path("DRAFT_META_TEMPLATE"), meta_path)
    script = draft.ScriptFile(canvas_w, canvas_h, fps, maintrack_adsorb=False)
    script.save_path = str(draft_dir / "draft_content.json")
    return script


def _patch_card_font_paths(draft_json_path: Path) -> int:
    """Pin card text materials to the local 剪映茶山 TTF so Jianying actually renders it.

    Jianying resolves fonts by resource id; when the online resource cannot be fetched it
    silently falls back to SystemFont/zh-hans.ttf (plain sans) even though the UI still
    shows the proper font name. Writing an explicit `font_path` (and the per-style font
    path) to the cached TTF keeps the editable draft glyph-faithful.
    """
    font_file = resolve_chashan_font_path()
    if not font_file:
        print("[warn] 剪映茶山 TTF not found; card font_path left unset (Jianying may fall back to system font).")
        return 0
    if not draft_json_path.is_file():
        return 0
    font_posix = str(Path(font_file)).replace("\\", "/")
    raw = draft_json_path.read_bytes().decode("utf-8")
    data = json.loads(raw)
    patched = 0
    for mat in data.get("materials", {}).get("texts", []):
        try:
            content = json.loads(mat.get("content", "{}"))
        except Exception:
            continue
        hit = False
        for st in content.get("styles", []):
            f = st.get("font")
            if isinstance(f, dict) and str(f.get("id")) == str(CARD_FONT_RESOURCE_ID):
                f["path"] = font_posix
                hit = True
        if hit:
            mat["content"] = json.dumps(content, ensure_ascii=False)
            mat["font_path"] = font_posix
            mat["font_name"] = CARD_FONT_NAME
            patched += 1
    if patched:
        # Keep the pretty-printed layout and line endings pyJianYingDraft wrote (readable diffs)
        pretty = "\n" in raw.strip()
        dump = json.dumps(data, ensure_ascii=False, indent=4) if pretty else json.dumps(data, ensure_ascii=False)
        if "\r\n" in raw:
            dump = dump.replace("\n", "\r\n")
        draft_json_path.write_bytes(dump.encode("utf-8"))
    return patched


def px_to_jy_y(center_y: float, canvas_h: int = 1920) -> float:
    return round((canvas_h / 2.0 - center_y) / (canvas_h / 2.0), 4)


def px_to_jy_x(center_x: float, canvas_w: int = 1080) -> float:
    return round((center_x - canvas_w / 2.0) / (canvas_w / 2.0), 4)


def compute_video_clip_settings(
    src_w: int,
    src_h: int,
    canvas_w: int,
    canvas_h: int,
    win_y_start: int,
    win_y_end: int,
    crop_x_ratio: float,
    crop_y_ratio: float = 0.5,
) -> tuple[float, float, float]:
    """Return (scale, transform_x, transform_y) to cover center window and apply crop ratios."""
    win_h = win_y_end - win_y_start + 1
    if src_w <= 0 or src_h <= 0:
        return 1.0, 0.0, px_to_jy_y((win_y_start + win_y_end) / 2.0, canvas_h)

    fit_scale = min(canvas_w / src_w, canvas_h / src_h)
    target_scale = max(win_h / (src_h * fit_scale), canvas_w / (src_w * fit_scale))
    rendered_w = src_w * fit_scale * target_scale
    rendered_h = src_h * fit_scale * target_scale
    overflow_w = max(0.0, rendered_w - canvas_w)
    overflow_h = max(0.0, rendered_h - win_h)
    shift_x = (0.5 - crop_x_ratio) * overflow_w
    shift_y = (0.5 - crop_y_ratio) * overflow_h
    tx = round(shift_x / (canvas_w / 2.0), 4)
    ty = px_to_jy_y((win_y_start + win_y_end) / 2.0 + shift_y, canvas_h)
    return round(target_scale, 4), tx, ty


def us(sec: float) -> int:
    return max(0, int(round(sec * 1_000_000)))


def build_blurred_source_video(
    src_path: Path,
    out_path: Path,
    regions: list[dict],
    src_w: int,
    src_h: int,
    win_w: int,
    win_h: int,
    crop_x_ratio: float,
    source_time_shift: float = 0.0,
) -> Path:
    """Create a same-size, same-timeline source copy with local Gaussian blur masks.

    This keeps the Jianying draft visually identical to the rendered video when
    source watermarks / captions are masked, while preserving all editable tracks.
    """
    ffmpeg_bin = find_media_tool("ffmpeg")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    mapped: list[dict] = []
    for reg in regions:
        r = window_to_source_blur_region(reg, src_w, src_h, win_w, win_h, crop_x_ratio)
        r["w"] = min(r["w"], src_w - r["x"])
        r["h"] = min(r["h"], src_h - r["y"])
        if r.get("start_sec") is not None:
            r["start_sec"] = r["start_sec"] + source_time_shift
        if r.get("end_sec") is not None:
            r["end_sec"] = r["end_sec"] + source_time_shift
        mapped.append(r)

    n = len(mapped)
    parts = [f"[0:v]split={n + 1}" + "".join(f"[a{i}]" for i in range(n + 1))]
    for i, r in enumerate(mapped):
        parts.append(
            f"[a{i + 1}]crop={r['w']}:{r['h']}:{r['x']}:{r['y']},"
            f"gblur=sigma={float(r['sigma']):.1f}[p{i}]"
        )
    cur = "a0"
    for i, r in enumerate(mapped):
        en = ""
        if r.get("start_sec") is not None or r.get("end_sec") is not None:
            lo = r["start_sec"] if r.get("start_sec") is not None else 0.0
            hi = r["end_sec"] if r.get("end_sec") is not None else 1_000_000.0
            en = f":enable='between(t\\,{lo:.3f}\\,{hi:.3f})'"
        parts.append(f"[{cur}][p{i}]overlay={r['x']}:{r['y']}:format=auto{en}[b{i}]")
        cur = f"b{i}"
    cmd = [
        ffmpeg_bin, "-y", "-hide_banner", "-loglevel", "error",
        "-i", str(src_path), "-filter_complex", ";".join(parts),
        "-map", f"[{cur}]", "-map", "0:a?",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "18",
        "-pix_fmt", "yuv420p", "-c:a", "copy", str(out_path),
    ]
    subprocess.run(cmd, check=True)
    return out_path


def export_draft(
    job_path: Path,
    draft_name: str | None = None,
    out_root: Path | None = None,
    sync_dir: Path | None = None,
    sync: bool = True,
    overwrite: bool = True,
) -> dict[str, Any]:
    import pyJianYingDraft as draft
    from pyJianYingDraft import (
        ClipSettings,
        FontType,
        KeyframeProperty,
        OutroType,
        TextBorder,
        TextIntro,
        TextOutro,
        TextSegment,
        TextShadow,
        TextStyle,
        Timerange,
        TrackSpec,
        TrackType,
        TransitionType,
        VideoMaterial,
        VideoSegment,
    )

    job_path = resolve_project_path(job_path)
    raw_job = json.loads(job_path.read_text(encoding="utf-8"))
    spec_path = resolve_project_path(raw_job["style_spec"])
    spec = json.loads(spec_path.read_text(encoding="utf-8"))
    norm = normalize_job_v2(raw_job, spec)

    name = draft_name or norm["job_name"]
    out_root_path = resolve_project_path(out_root) if out_root else DEFAULT_OUT_ROOT
    out_root_path.mkdir(parents=True, exist_ok=True)
    draft_dir = out_root_path / name

    canvas_w = int(spec["canvas"]["width"])
    canvas_h = int(spec["canvas"]["height"])
    fps = int(norm["fps"])
    win_cfg = spec["canvas"]["layout_regions"]["center_video_window"]
    win_y_start = int(win_cfg["y_start"])
    win_y_end = int(win_cfg["y_end"])
    win_w = int(win_cfg["width_px"])
    win_h = win_y_end - win_y_start + 1
    top_rgb = hex_to_rgb(spec["canvas"]["background_colors"]["top_bar_hex"])
    bot_rgb = hex_to_rgb(spec["canvas"]["background_colors"]["bottom_bar_hex"])

    duration = float(norm["duration"])
    fade_out_sec = float(norm["fade_out_sec"])
    fade_start = max(0.0, duration - fade_out_sec) if fade_out_sec > 0 else duration

    # Prepare draft folder & ScriptFile in place (overwrites JSON files, no rmtree/rename)
    script = _prepare_draft_dir_in_place(draft_dir, canvas_w, canvas_h, fps)

    # Prepare persistent self-contained PNG assets inside draft_dir/assets/
    assets_dir = draft_dir / "assets"
    assets_dir.mkdir(parents=True, exist_ok=True)

    matte_png = assets_dir / "top_bottom_matte.png"
    build_matte_frame_png(matte_png, canvas_w, canvas_h, win_y_start, win_y_end, top_rgb, bot_rgb)

    eyebrow_is_asset = norm["header"]["eyebrow_mode"] == "asset" and norm["header"]["eyebrow_asset"].is_file()
    eyebrow_layer_png = assets_dir / "eyebrow_layer.png"
    if eyebrow_is_asset:
        build_eyebrow_layer_png(eyebrow_layer_png, spec, norm)

    wm_enabled = norm["watermark"]["enabled"]
    wm_is_asset = wm_enabled and norm["watermark"]["mode"] == "asset" and norm["watermark"]["asset"].is_file()
    wm_layer_png = assets_dir / "watermark_layer.png"
    if wm_is_asset:
        build_watermark_overlay_png(wm_layer_png, spec, norm)

    # Build tracks bottom-to-top
    track_specs: list[TrackSpec] = [
        TrackSpec(TrackType.video, "video_main"),
        TrackSpec(TrackType.video, "video_matte"),
        TrackSpec(TrackType.video if eyebrow_is_asset else TrackType.text, "brand_eyebrow"),
    ]
    if wm_enabled:
        track_specs.append(TrackSpec(TrackType.video if wm_is_asset else TrackType.text, "brand_watermark"))
    track_specs.extend([
        TrackSpec(TrackType.text, "text_header_1"),
    ])
    if norm["header"]["title_line_2"]:
        track_specs.append(TrackSpec(TrackType.text, "text_header_2"))
    if norm["hook_overlay"]["enabled"]:
        track_specs.append(TrackSpec(TrackType.text, "text_hook"))
    if norm["cards"]:
        track_specs.append(TrackSpec(TrackType.text, "text_cards"))
    if norm["in_window_labels"]:
        # Split form markers by vertical position into separate tracks so simultaneous
        # persistent section bars (bottom_center) and cue banners (top_center) can coexist.
        track_specs.append(TrackSpec(TrackType.text, "text_labels"))
        if any(lbl["position"] == "top_center" for lbl in norm["in_window_labels"]):
            track_specs.append(TrackSpec(TrackType.text, "text_form_cues"))
    if norm["lyrics"]:
        track_specs.append(TrackSpec(TrackType.text, "text_lyrics"))

    script.append_tracks(track_specs)

    # 1. Track: video_main (segments with hard cut / dissolve overlap)
    # Note: In JianyingPro, video segments on the main track cannot overlap in target_timerange;
    # transitions sit on the preceding segment and consume overlap internally during playback.
    segs = norm["segments"]
    blur_regions = norm.get("source_blur_regions") or []
    material_cache: dict[str, tuple[VideoMaterial, dict[str, Any]]] = {}
    video_segments: list[VideoSegment] = []
    running_start_us = 0
    for i, seg in enumerate(segs):
        src_str = str(seg["input_video"])
        if blur_regions:
            src_path = Path(src_str)
            orig_meta = probe_media(src_path)
            blurred_path = norm["work_dir"] / "blurred_sources" / f"{src_path.stem}_blur.mp4"
            if not blurred_path.is_file():
                print(f"[blur] Generating masked source for draft: {blurred_path.name}")
                build_blurred_source_video(
                    src_path, blurred_path, blur_regions,
                    orig_meta["width"], orig_meta["height"],
                    win_w, win_h, seg["crop_x_ratio"], seg.get("crop_y_ratio", 0.5),
                    source_time_shift=seg["start_sec"],
                )
            src_str = str(blurred_path)
        if src_str not in material_cache:
            meta = probe_media(src_str)
            material_cache[src_str] = (VideoMaterial(src_str), meta)
        mat, meta = material_cache[src_str]

        scale, tx, ty = compute_video_clip_settings(
            meta["width"], meta["height"], canvas_w, canvas_h, win_y_start, win_y_end,
            seg["crop_x_ratio"], seg.get("crop_y_ratio", 0.5),
        )
        seg_dur_us = us(seg["duration"])
        src_start_us = us(seg["start_sec"])

        vseg = VideoSegment(
            mat,
            Timerange(running_start_us, seg_dur_us),
            source_timerange=Timerange(src_start_us, seg_dur_us),
            clip_settings=ClipSettings(scale_x=scale, scale_y=scale, transform_x=tx, transform_y=ty),
        )
        video_segments.append(vseg)
        running_start_us += seg_dur_us

    # Attach transitions onto preceding segment (pyJianYingDraft convention)
    for i in range(1, len(segs)):
        if segs[i]["transition_in"] == "dissolve" and segs[i]["transition_sec"] > 0:
            video_segments[i - 1].add_transition(TransitionType.叠化, duration=us(segs[i]["transition_sec"]))

    # Outro fade-out on final video segment
    if fade_out_sec > 0 and video_segments:
        last_v = video_segments[-1]
        last_dur_us = last_v.target_timerange.duration
        fd_us = min(us(fade_out_sec), last_dur_us)
        last_v.add_keyframe(KeyframeProperty.alpha, max(0, last_dur_us - fd_us), 1.0)
        last_v.add_keyframe(KeyframeProperty.alpha, last_dur_us, 0.0)

    for vseg in video_segments:
        script.add_segment(vseg, "video_main")

    # Timeline duration matching video_main span (note: Jianying non-overlapping sum vs rendered duration)
    full_dur_us = max(us(duration), running_start_us)
    render_dur_us = us(duration)

    # 2. Track: video_matte (keeps top/bottom bars solid while user reframes Track 1!)
    matte_seg = VideoSegment(
        VideoMaterial(str(matte_png)),
        Timerange(0, full_dur_us),
        clip_settings=ClipSettings(scale_x=1.0, scale_y=1.0, transform_x=0.0, transform_y=0.0),
    )
    script.add_segment(matte_seg, "video_matte")

    # 3. Track: brand_eyebrow
    if eyebrow_is_asset:
        eye_seg = VideoSegment(
            VideoMaterial(str(eyebrow_layer_png)),
            Timerange(0, full_dur_us),
            clip_settings=ClipSettings(scale_x=1.0, scale_y=1.0, transform_x=0.0, transform_y=0.0),
        )
        script.add_segment(eye_seg, "brand_eyebrow")
    else:
        eye_color = hex_to_rgb_norm(spec["typography_and_layout"]["eyebrow_label"]["color_hex"])
        eye_seg = TextSegment(
            norm["header"]["eyebrow"],
            Timerange(0, full_dur_us),
            font=FontType.三极行楷简体_粗,
            style=TextStyle(size=6.0, color=eye_color, align=0),
            clip_settings=ClipSettings(transform_x=-0.38, transform_y=px_to_jy_y(231, canvas_h)),
        )
        script.add_segment(eye_seg, "brand_eyebrow")

    # 4. Track: brand_watermark (synced fade-out with outro!)
    if wm_enabled:
        if wm_is_asset:
            wm_seg = VideoSegment(
                VideoMaterial(str(wm_layer_png)),
                Timerange(0, full_dur_us),
                clip_settings=ClipSettings(scale_x=1.0, scale_y=1.0, transform_x=0.0, transform_y=0.0),
            )
            if norm["watermark"]["fade_with_outro"] and fade_out_sec > 0:
                fd_us = min(us(fade_out_sec), full_dur_us)
                wm_seg.add_keyframe(KeyframeProperty.alpha, max(0, full_dur_us - fd_us), 1.0)
                wm_seg.add_keyframe(KeyframeProperty.alpha, full_dur_us, 0.0)
            script.add_segment(wm_seg, "brand_watermark")
        else:
            wm_text = f"{norm['watermark']['at_symbol']}{norm['watermark']['line_1']}\n{' '.join(norm['watermark']['line_2'])}"
            wm_seg = TextSegment(
                wm_text,
                Timerange(0, full_dur_us),
                font=FontType.三极行楷简体_粗,
                style=TextStyle(size=4.5, color=(1.0, 1.0, 1.0), align=0),
                border=TextBorder(color=(0.0, 0.0, 0.0), width=25.0),
                clip_settings=ClipSettings(transform_x=-0.62, transform_y=px_to_jy_y(win_y_start + 74, canvas_h)),
            )
            if norm["watermark"]["fade_with_outro"] and fade_out_sec > 0:
                wm_seg.add_animation(TextOutro.渐隐, duration=us(fade_out_sec))
            script.add_segment(wm_seg, "brand_watermark")

    # 5. Track: text_header_1 / text_header_2 (clean sans-serif matching reference!)
    title_color = hex_to_rgb_norm(spec["typography_and_layout"]["main_title_line_1"]["color_hex"])
    t1_text = norm["header"]["title_line_1"]
    t2_text = norm["header"]["title_line_2"]

    if t2_text:
        t1_seg = TextSegment(
            t1_text,
            Timerange(0, full_dur_us),
            font=FontType.经典雅黑,
            style=TextStyle(size=9.2, color=title_color, align=1, bold=False),
            clip_settings=ClipSettings(transform_x=0.0, transform_y=px_to_jy_y(319, canvas_h)),
        )
        script.add_segment(t1_seg, "text_header_1")
        t2_seg = TextSegment(
            t2_text,
            Timerange(0, full_dur_us),
            font=FontType.经典雅黑,
            style=TextStyle(size=7.8, color=title_color, align=1, bold=False),
            clip_settings=ClipSettings(transform_x=0.0, transform_y=px_to_jy_y(420, canvas_h)),
        )
        script.add_segment(t2_seg, "text_header_2")
    else:
        t1_seg = TextSegment(
            t1_text,
            Timerange(0, full_dur_us),
            font=FontType.经典雅黑,
            style=TextStyle(size=9.5, color=title_color, align=1, bold=False),
            clip_settings=ClipSettings(transform_x=0.0, transform_y=px_to_jy_y(366, canvas_h)),
        )
        script.add_segment(t1_seg, "text_header_1")

    # 6. Track: text_hook (native editable with subtle shadow + exit animation)
    hook = norm["hook_overlay"]
    if hook["enabled"]:
        hs = us(hook["start_sec"])
        he = full_dur_us if hook["end_sec"] is None else min(full_dur_us, us(hook["end_sec"]))
        hd = max(100_000, he - hs)
        hook_seg = TextSegment(
            hook["text"],
            Timerange(hs, hd),
            font=FontType.经典雅黑,
            style=TextStyle(size=8.6, color=(1.0, 1.0, 1.0), align=1, bold=False),
            shadow=TextShadow(alpha=0.82, color=(0.0, 0.0, 0.0), diffuse=18.0, distance=4.0),
            clip_settings=ClipSettings(transform_x=0.0, transform_y=px_to_jy_y(668, canvas_h)),
        )
        if hook["end_sec"] is None:
            if fade_out_sec > 0:
                hook_seg.add_animation(TextOutro.渐隐, duration=min(hd, us(fade_out_sec)))
        elif hook["fade_out_sec"] > 0:
            anim = TextOutro.羽化向左擦除 if hook["exit_style"] == "wipe" else TextOutro.渐隐
            hook_seg.add_animation(anim, duration=min(hd, us(hook["fade_out_sec"])))
        script.add_segment(hook_seg, "text_hook")

    # 7. Track: text_cards (剪映茶山 9号, left-aligned, no hard returns, <=25 chars/line)
    card_font_meta = (
        getattr(FontType, CARD_FONT_NAME).value
        if hasattr(FontType, CARD_FONT_NAME)
        else EffectMeta(CARD_FONT_NAME, False, CARD_FONT_RESOURCE_ID, "", "", [])
    )
    card_texts = [c["text"] for c in norm["cards"]]
    card_font_path, _ = resolve_card_font(norm["fonts"], card_texts)
    for c in norm["cards"]:
        _, lines, pitch, y_off, _, _ = layout_card_text(
            c["text"], card_font_path, canvas_w=canvas_w, card_y=CARD_CANVAS_Y
        )
        # No hard returns in the editable text content; Jianying soft-wraps at max_line_width
        clean_text = c["text"]
        n_lines = max(1, len(lines))
        # Align text block center nicely inside y=1318..1468
        block_cy = CARD_CANVAS_Y + y_off + (n_lines - 1) * (pitch / 2.0) + 35.5
        cs = us(c["start_sec"])
        ce = min(full_dur_us, us(c["end_sec"]))
        cd = max(100_000, ce - cs)
        jy_align = 0 if c["align"] == CARD_DEFAULT_ALIGN else (1 if c["align"] == "center" else 2)
        jy_tx = -0.02 if c["align"] == CARD_DEFAULT_ALIGN else 0.0

        c_seg = TextSegment(
            clean_text,
            Timerange(cs, cd),
            style=TextStyle(
                size=CARD_FONT_SIZE_JY,
                color=hex_to_rgb_norm(c["color_hex"]),
                align=jy_align,
                line_spacing=0,
                auto_wrapping=True,
                max_line_width=0.82,
            ),
            clip_settings=ClipSettings(transform_x=jy_tx, transform_y=px_to_jy_y(block_cy, canvas_h)),
        )
        c_seg.font = card_font_meta
        if c["wipe_in_sec"] > 0:
            c_seg.add_animation(TextIntro.羽化向右擦开, duration=min(cd // 3, us(c["wipe_in_sec"])))
        if c["wipe_out_sec"] > 0:
            c_seg.add_animation(TextOutro.羽化向左擦除, duration=min(cd // 3, us(c["wipe_out_sec"])))
        script.add_segment(c_seg, "text_cards")

    # 8. Track: text_labels (musical form markers inside center window)
    for lbl in norm["in_window_labels"]:
        ls, le = us(lbl["start_sec"]), min(full_dur_us, us(lbl["end_sec"]))
        ld = max(100_000, le - ls)
        ly = 1232 if lbl["position"] == "bottom_center" else (win_y_start + 76)
        l_seg = TextSegment(
            lbl["text"],
            Timerange(ls, ld),
            font=FontType.经典雅黑,
            style=TextStyle(size=5.4, color=hex_to_rgb_norm(lbl["color_hex"]), align=1),
            border=TextBorder(color=(0.0, 0.0, 0.0), width=35.0),
            clip_settings=ClipSettings(transform_x=0.0, transform_y=px_to_jy_y(ly, canvas_h)),
        )
        if lbl["fade_sec"] > 0:
            fd = min(ld // 3, us(lbl["fade_sec"]))
            l_seg.add_animation(TextIntro.渐显, duration=fd)
            l_seg.add_animation(TextOutro.渐隐, duration=fd)
        script.add_segment(l_seg, "text_form_cues" if lbl["position"] == "top_center" else "text_labels")

    # 9. Track: text_lyrics (sung lyrics inside lower center window)
    for lyr in norm["lyrics"]:
        ls, le = us(lyr["start_sec"]), min(full_dur_us, us(lyr["end_sec"]))
        ld = max(100_000, le - ls)
        lyr_text = f"{lyr['text']}\n{lyr['subtext']}" if lyr["subtext"] else lyr["text"]
        ly = 1195 if lyr["subtext"] else 1215
        y_seg = TextSegment(
            lyr_text,
            Timerange(ls, ld),
            font=FontType.经典雅黑,
            style=TextStyle(size=5.4, color=hex_to_rgb_norm(lyr["color_hex"]), align=1, line_spacing=2),
            border=TextBorder(color=(0.0, 0.0, 0.0), width=38.0),
            clip_settings=ClipSettings(transform_x=0.0, transform_y=px_to_jy_y(ly, canvas_h)),
        )
        if lyr["fade_sec"] > 0:
            fd = min(ld // 3, us(lyr["fade_sec"]))
            y_seg.add_animation(TextIntro.渐显, duration=fd)
            y_seg.add_animation(TextOutro.渐隐, duration=fd)
        script.add_segment(y_seg, "text_lyrics")

    # Save draft inside project archive
    script.save()

    # Pin card fonts to the local 剪映茶山 TTF (cannot rely on online resource lookup)
    n_patched = _patch_card_font_paths(draft_dir / "draft_content.json")
    if n_patched:
        print(f"[font] Patched card font_path -> 剪映茶山 TTF on {n_patched} text materials")

    # Patch draft_meta_info.json draft_name cleanly
    meta_path = draft_dir / "draft_meta_info.json"
    if meta_path.is_file():
        try:
            meta_json = json.loads(meta_path.read_text(encoding="utf-8"))
            meta_json["draft_name"] = name
            meta_json["draft_fold_path"] = str(draft_dir).replace("\\", "/")
            meta_json["tm_duration"] = full_dur_us
            meta_path.write_text(json.dumps(meta_json, ensure_ascii=False), encoding="utf-8")
        except Exception as e:
            print(f"[warn] Could not update draft_meta_info.json: {e}")

    # Sync copy to local JianyingPro draft folder (keeps assets in workspace so absolute paths always resolve!)
    synced_path: Path | None = None
    target_sync_root = Path(sync_dir) if sync_dir else DEFAULT_SYNC_DIR
    if sync and target_sync_root.is_dir():
        synced_path = target_sync_root / name
        synced_path.mkdir(parents=True, exist_ok=True)
        for fname in ("draft_content.json", "draft_meta_info.json"):
            src = draft_dir / fname
            if src.is_file():
                shutil.copy2(src, synced_path / fname)
        # Keep self-contained assets alongside the synced draft so relative paths never dangle
        src_assets = draft_dir / "assets"
        if src_assets.is_dir():
            dst_assets = synced_path / "assets"
            dst_assets.mkdir(parents=True, exist_ok=True)
            for af in src_assets.iterdir():
                if af.is_file():
                    shutil.copy2(af, dst_assets / af.name)
        # Update synced meta fold path (do NOT touch root_meta_info.json to prevent corruption)
        s_meta = synced_path / "draft_meta_info.json"
        if s_meta.is_file():
            try:
                mj = json.loads(s_meta.read_text(encoding="utf-8"))
                mj["draft_fold_path"] = str(synced_path).replace("\\", "/")
                s_meta.write_text(json.dumps(mj, ensure_ascii=False), encoding="utf-8")
            except Exception:
                pass
        print(f"[sync] Copied draft to JianyingPro folder: {synced_path}")
        print("[note] If JianyingPro 11.2 is already open, restart/refresh it to see the new draft.")
    elif sync:
        print(f"[warn] JianyingPro draft folder not found ({target_sync_root}); skipped sync.")

    info = {
        "draft_name": name,
        "draft_dir": str(draft_dir),
        "synced_dir": str(synced_path) if synced_path else None,
        "duration_sec": round(full_dur_us / 1_000_000.0, 3),
        "render_duration_sec": round(render_dur_us / 1_000_000.0, 3),
        "tracks": [ts.name for ts in track_specs],
        "eyebrow_mode": "asset" if eyebrow_is_asset else "text",
        "watermark_mode": "asset" if wm_is_asset else ("text" if wm_enabled else "disabled"),
    }
    print(f"[done] Jianying draft generated: {draft_dir}")
    print(f"       Tracks ({len(info['tracks'])}): {', '.join(info['tracks'])}")
    return info


def main() -> int:
    parser = argparse.ArgumentParser(description="Export editable JianyingPro 11.2 draft from job JSON.")
    parser.add_argument("--job", type=Path, required=True, help="Path to job JSON config")
    parser.add_argument("--draft-name", type=str, default=None, help="Override draft folder name")
    parser.add_argument("--out-root", type=Path, default=None, help="Archive root (default: production/jianying_drafts)")
    parser.add_argument("--sync-dir", type=Path, default=None, help="Override JianyingPro local draft directory")
    parser.add_argument("--no-sync", action="store_true", help="Do not copy draft into local JianyingPro directory")
    parser.add_argument("--no-overwrite", action="store_true", help="Fail if draft folder already exists")
    args = parser.parse_args()

    export_draft(
        args.job,
        draft_name=args.draft_name,
        out_root=args.out_root,
        sync_dir=args.sync_dir,
        sync=(not args.no_sync),
        overwrite=(not args.no_overwrite),
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
