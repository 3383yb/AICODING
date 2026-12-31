#!/usr/bin/env python3
"""Reusable vertical classical-music card renderer v2.0 (FFmpeg + Pillow).

Driven by style_spec.json (v2.0) + jobs/<piece>.json (v1.0 or v2.0 schema).
Supports:
  - Multi-segment editing with hard cuts (concat) or cross-dissolves (xfade/acrossfade)
    and per-segment crop_x_ratio framing
  - Pixel-exact brand PNG assets for benchmark eyebrow & watermark (or text mode)
  - Single/dual-line crisp sans-serif title & opening hook (fade or right-to-left wipe)
  - Watermark synced fade-out with outro (respecting fade_out_sec=0.0 natural endings)
  - Bottom commentary cards with per-card colors / alternating modes, CJK 避头尾 &
    anti-orphan wrapping, safe-zone check, and animated left/right wipe mask
  - In-window live musical form markers (in_window_labels) & single/bilingual lyrics
  - Optional --dry-run preflight and --export-jianying dual-track output
"""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

from PIL import Image

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from video_common import (
    CARD_CANVAS_H,
    CARD_CANVAS_Y,
    compute_cover_dimensions,
    build_background_png,
    build_card_png,
    build_header_overlay_png,
    build_hook_overlay_png,
    build_in_window_label_png,
    build_lyrics_png,
    build_watermark_overlay_png,
    find_media_tool,
    hex_to_rgb,
    normalize_job_v2,
    probe_media,
    resolve_card_font,
    resolve_project_path,
)


def validate_inputs(norm_job: dict[str, Any], spec_path: Path) -> list[str]:
    errors: list[str] = []
    if not spec_path.is_file():
        errors.append(f"Missing style_spec: {spec_path}")
    for seg in norm_job["segments"]:
        src = seg["input_video"]
        if not src.is_file():
            errors.append(f"Missing segment {seg['index']+1} input_video: {src}")
            continue
        meta = probe_media(src)
        if seg["end_sec"] > meta["duration"] + 0.05:
            errors.append(
                f"Segment {seg['index']+1} end_sec={seg['end_sec']} exceeds video duration={meta['duration']:.3f}s"
            )
    if norm_job["header"]["eyebrow_mode"] == "asset" and not norm_job["header"]["eyebrow_asset"].is_file():
        errors.append(f"Missing eyebrow asset: {norm_job['header']['eyebrow_asset']}")
    if (
        norm_job["watermark"]["enabled"]
        and norm_job["watermark"]["mode"] == "asset"
        and not norm_job["watermark"]["asset"].is_file()
    ):
        errors.append(f"Missing watermark asset: {norm_job['watermark']['asset']}")
    for k, fp in norm_job["fonts"].items():
        if fp and not Path(fp).is_file():
            errors.append(f"Missing font '{k}': {fp}")
    return errors


def resolve_deliver_copy_dir(raw_job: dict[str, Any]) -> Path | None:
    """成片交付副本目录（默认行为）。

    1) job 显式字段 `deliver_copy_dir`（绝对路径优先）；
    2) 否则若 `input_video` 是项目外的绝对路径（即用户本次指定的素材文件夹），取其所在目录。
    返回 None 表示不复制（素材在项目内 production/raw_footage 的常规情况）。
    """
    project_root = SCRIPT_DIR.parent.resolve()
    explicit = raw_job.get("deliver_copy_dir")
    if explicit:
        p = Path(str(explicit))
        if not p.is_absolute():
            p = (project_root / p).resolve()
        return p
    src = raw_job.get("input_video") or ""
    if not src:
        return None
    src_path = Path(str(src))
    if not src_path.is_absolute():
        return None
    try:
        src_path.resolve().relative_to(project_root)
        return None
    except ValueError:
        return src_path.parent


def render_job(
    job_path: Path,
    dry_run: bool = False,
    export_jianying: bool = False,
    no_sync: bool = False,
) -> dict[str, Any]:
    job_path = resolve_project_path(job_path)
    raw_job = json.loads(job_path.read_text(encoding="utf-8"))
    spec_path = resolve_project_path(raw_job["style_spec"])
    spec = json.loads(spec_path.read_text(encoding="utf-8"))

    norm = normalize_job_v2(raw_job, spec)
    errors = validate_inputs(norm, spec_path)
    if errors:
        for err in errors:
            print(f"[error] {err}", file=sys.stderr)
        raise RuntimeError(f"Pre-flight validation failed with {len(errors)} error(s).")

    work_dir: Path = norm["work_dir"]
    work_dir.mkdir(parents=True, exist_ok=True)
    output_video: Path = norm["output_video"]
    output_video.parent.mkdir(parents=True, exist_ok=True)

    canvas_w = int(spec["canvas"]["width"])
    canvas_h = int(spec["canvas"]["height"])
    fps = int(norm["fps"])
    top_bar_h = int(spec["canvas"]["layout_regions"]["top_header_bar"]["height_px"])
    win_cfg = spec["canvas"]["layout_regions"]["center_video_window"]
    win_w, win_h, win_y = int(win_cfg["width_px"]), int(win_cfg["height_px"]), int(win_cfg["y_start"])
    top_rgb = hex_to_rgb(spec["canvas"]["background_colors"]["top_bar_hex"])
    bot_rgb = hex_to_rgb(spec["canvas"]["background_colors"]["bottom_bar_hex"])
    bot_hex = spec["canvas"]["background_colors"]["bottom_bar_hex"]

    duration = float(norm["duration"])
    fade_out_sec = float(norm["fade_out_sec"])
    fade_start = max(0.0, duration - fade_out_sec) if fade_out_sec > 0 else duration

    # Resolve card font with glyph check
    card_texts = [c["text"] for c in norm["cards"]]
    card_font_path, font_notes = resolve_card_font(norm["fonts"], card_texts)
    for note in font_notes:
        print(f"[warn] {note}")
    print(f"[fonts] title={norm['fonts']['title']} | hook={norm['fonts']['hook']} | card={card_font_path}")
    print(
        f"[brand] eyebrow_mode={norm['header']['eyebrow_mode']} | "
        f"watermark_enabled={norm['watermark']['enabled']} ({norm['watermark']['mode']}, "
        f"fade_with_outro={norm['watermark']['fade_with_outro']})"
    )

    # 1. Generate PNG assets
    bg_png = work_dir / "bg_canvas.png"
    header_png = work_dir / "header_overlay.png"
    wm_png = work_dir / "watermark_overlay.png"
    mask_png = work_dir / "wipe_mask.png"

    build_background_png(bg_png, canvas_w, canvas_h, top_bar_h, top_rgb, bot_rgb)
    build_header_overlay_png(header_png, spec, norm)
    build_watermark_overlay_png(wm_png, spec, norm)
    Image.new("RGB", (canvas_w, CARD_CANVAS_H), bot_rgb).save(mask_png)

    hook = norm["hook_overlay"]
    hook_png = work_dir / "hook_overlay.png"
    hook_mask_png = work_dir / "hook_wipe_mask.png"
    if hook["enabled"]:
        build_hook_overlay_png(hook_png, hook["text"], norm["fonts"]["hook"], canvas_w=canvas_w, height=140)
        if hook["exit_style"] == "wipe":
            Image.new("L", (canvas_w, 140), 0).save(hook_mask_png)

    all_warnings: list[str] = list(font_notes)
    card_records: list[dict[str, Any]] = []
    card_pngs: list[Path] = []
    for c in norm["cards"]:
        idx = c["index"] + 1
        p = work_dir / f"card_{idx:02d}.png"
        lines, warnings, bottom_y = build_card_png(
            p,
            c["text"],
            card_font_path,
            c["color_hex"],
            canvas_w=canvas_w,
            card_h=CARD_CANVAS_H,
            align=c["align"],
            card_y=CARD_CANVAS_Y,
        )
        card_pngs.append(p)
        print(
            f"  - Card {idx:02d} [{c['start_sec']:.2f}s-{c['end_sec']:.2f}s] "
            f"({c['color_hex']}, {len(lines)} lines, y_bot={bottom_y}): {' / '.join(lines)}"
        )
        for w in warnings:
            msg = f"Card {idx:02d}: {w}"
            print(f"    [warn] {msg}")
            all_warnings.append(msg)
        card_records.append({
            "index": idx,
            "start_sec": c["start_sec"],
            "end_sec": c["end_sec"],
            "color_hex": c["color_hex"],
            "lines": lines,
            "line_count": len(lines),
            "bottom_y": bottom_y,
            "warnings": warnings,
        })

    label_pngs: list[Path] = []
    for lbl in norm["in_window_labels"]:
        p = work_dir / f"label_{lbl['index']+1:02d}.png"
        build_in_window_label_png(p, lbl["text"], norm["fonts"]["label"], lbl["color_hex"], canvas_w=canvas_w, height=80)
        label_pngs.append(p)

    lyric_pngs: list[Path] = []
    for lyr in norm["lyrics"]:
        p = work_dir / f"lyric_{lyr['index']+1:02d}.png"
        build_lyrics_png(p, lyr["text"], lyr["subtext"], norm["fonts"]["lyrics"], lyr["color_hex"], canvas_w=canvas_w, height=130)
        lyric_pngs.append(p)

    # 2. Build FFmpeg command & filter_complex
    inputs: list[str] = []
    idx_cursor = 0

    seg_input_indices: list[int] = []
    for seg in norm["segments"]:
        inputs.extend([
            "-ss", f"{seg['start_sec']:.3f}",
            "-t", f"{seg['duration']:.3f}",
            "-i", str(seg["input_video"]),
        ])
        seg_input_indices.append(idx_cursor)
        idx_cursor += 1

    bg_idx = idx_cursor
    inputs.extend(["-loop", "1", "-framerate", str(fps), "-t", f"{duration:.3f}", "-i", str(bg_png)])
    idx_cursor += 1

    hdr_idx = idx_cursor
    inputs.extend(["-loop", "1", "-framerate", str(fps), "-t", f"{duration:.3f}", "-i", str(header_png)])
    idx_cursor += 1

    wm_idx: int | None = None
    if norm["watermark"]["enabled"]:
        wm_idx = idx_cursor
        inputs.extend(["-loop", "1", "-framerate", str(fps), "-t", f"{duration:.3f}", "-i", str(wm_png)])
        idx_cursor += 1

    hook_idx: int | None = None
    hook_mask_idx: int | None = None
    hook_end = duration if hook["end_sec"] is None else min(duration, float(hook["end_sec"]))
    hook_dur = max(0.05, hook_end - hook["start_sec"])
    if hook["enabled"]:
        hook_idx = idx_cursor
        inputs.extend(["-loop", "1", "-framerate", str(fps), "-t", f"{hook_dur + 0.1:.3f}", "-i", str(hook_png)])
        idx_cursor += 1
        if hook["exit_style"] == "wipe":
            hook_mask_idx = idx_cursor
            inputs.extend(["-loop", "1", "-framerate", str(fps), "-t", f"{hook_dur + 0.1:.3f}", "-i", str(hook_mask_png)])
            idx_cursor += 1

    label_indices: list[int] = []
    for lbl, lp in zip(norm["in_window_labels"], label_pngs):
        ldur = max(0.05, lbl["end_sec"] - lbl["start_sec"])
        inputs.extend(["-loop", "1", "-framerate", str(fps), "-t", f"{ldur + 0.1:.3f}", "-i", str(lp)])
        label_indices.append(idx_cursor)
        idx_cursor += 1

    lyric_indices: list[int] = []
    for lyr, lp in zip(norm["lyrics"], lyric_pngs):
        ldur = max(0.05, lyr["end_sec"] - lyr["start_sec"])
        inputs.extend(["-loop", "1", "-framerate", str(fps), "-t", f"{ldur + 0.1:.3f}", "-i", str(lp)])
        lyric_indices.append(idx_cursor)
        idx_cursor += 1

    card_indices: list[int] = []
    for cp in card_pngs:
        inputs.extend(["-i", str(cp)])
        card_indices.append(idx_cursor)
        idx_cursor += 1

    wipe_needed = any(c["wipe_in_sec"] > 0 or c["wipe_out_sec"] > 0 for c in norm["cards"])
    mask_idx: int | None = None
    if wipe_needed:
        mask_idx = idx_cursor
        inputs.extend(["-loop", "1", "-framerate", str(fps), "-t", f"{duration:.3f}", "-i", str(mask_png)])
        idx_cursor += 1

    fc: list[str] = []

    # Video & audio per-segment prep + concat/xfade
    seg_offset = 0.0
    blur_regions = norm.get("source_blur_regions") or []
    for seg, in_i in zip(norm["segments"], seg_input_indices):
        crop_r = seg["crop_x_ratio"]
        crop_y_r = seg.get("crop_y_ratio", 0.5)
        meta = probe_media(seg["input_video"])
        scaled_w, scaled_h = compute_cover_dimensions(meta["width"], meta["height"], win_w, win_h)
        over_w = scaled_w - win_w
        over_h = scaled_h - win_h
        x_expr = f"max(0\\,min({over_w}\\,round({over_w}*{crop_r:.3f})))" if over_w > 0 else "0"
        y_expr = f"max(0\\,min({over_h}\\,round({over_h}*{crop_y_r:.3f})))" if over_h > 0 else "0"
        fc.append(
            f"[{in_i}:v]fps={fps},scale={scaled_w}:{scaled_h}:flags=lanczos,"
            f"crop={win_w}:{win_h}:{x_expr}:{y_expr},"
            f"setsar=1,format=yuv420p,setpts=PTS-STARTPTS[segv_{seg['index']}]"
        )
        fc.append(
            f"[{in_i}:a]aresample=44100,aformat=channel_layouts=stereo,asetpts=PTS-STARTPTS[sega_{seg['index']}]"
        )

        # Local blur masks (center-window coordinates) to obscure source watermarks / captions
        cur_v = f"segv_{seg['index']}"
        for ri, reg in enumerate(blur_regions):
            bx, by = int(reg["x"]), int(reg["y"])
            bw = min(int(reg["w"]), win_w - bx)
            bh = min(int(reg["h"]), win_h - by)
            if bw <= 0 or bh <= 0:
                continue
            rs = reg.get("start_sec")
            re = reg.get("end_sec")
            local_s = None if rs is None else rs - seg_offset
            local_e = None if re is None else re - seg_offset
            seg_dur = float(seg["duration"])
            if local_e is not None and local_e <= 0:
                continue
            if local_s is not None and local_s >= seg_dur:
                continue
            enable = ""
            if local_s is not None or local_e is not None:
                lo = max(0.0, local_s or 0.0)
                hi = min(seg_dur, local_e if local_e is not None else seg_dur)
                enable = f":enable='between(t\\,{lo:.3f}\\,{hi:.3f})'"
            tag = f"segv_{seg['index']}_b{ri}"
            split_tag = f"segv_{seg['index']}_s{ri}"
            patch_tag = f"segv_{seg['index']}_p{ri}"
            fc.append(f"[{cur_v}]split=2[{split_tag}a][{split_tag}b]")
            fc.append(
                f"[{split_tag}b]crop={bw}:{bh}:{bx}:{by},gblur=sigma={float(reg['sigma']):.1f}[{patch_tag}]"
            )
            fc.append(
                f"[{split_tag}a][{patch_tag}]overlay={bx}:{by}:format=auto{enable}[{tag}]"
            )
            cur_v = tag
        if cur_v != f"segv_{seg['index']}":
            fc.append(f"[{cur_v}]null[segv_{seg['index']}]")
        seg_offset += float(seg["duration"])

    if len(norm["segments"]) == 1:
        cur_v = "segv_0"
        cur_a = "sega_0"
    else:
        cur_v = "segv_0"
        cur_a = "sega_0"
        running_dur = float(norm["segments"][0]["duration"])
        for seg in norm["segments"][1:]:
            i = seg["index"]
            out_v = f"mv_{i}"
            out_a = f"ma_{i}"
            if seg["transition_in"] == "dissolve" and seg["transition_sec"] > 0:
                td = float(seg["transition_sec"])
                offset = max(0.0, running_dur - td)
                fc.append(f"[{cur_v}][segv_{i}]xfade=transition=fade:duration={td:.3f}:offset={offset:.3f}[{out_v}]")
                fc.append(f"[{cur_a}][sega_{i}]acrossfade=d={td:.3f}:c1=tri:c2=tri[{out_a}]")
                running_dur = offset + float(seg["duration"])
            else:
                fc.append(f"[{cur_v}][segv_{i}]concat=n=2:v=1:a=0[{out_v}]")
                fc.append(f"[{cur_a}][sega_{i}]concat=n=2:v=0:a=1[{out_a}]")
                running_dur += float(seg["duration"])
            cur_v = out_v
            cur_a = out_a

    # Outro fade-to-black on center video window
    if fade_out_sec > 0:
        fc.append(f"[{cur_v}]fade=t=out:st={fade_start:.3f}:d={fade_out_sec:.3f}:color={bot_hex}[mid]")
    else:
        fc.append(f"[{cur_v}]null[mid]")

    # Base canvas + center video + header overlay
    fc.append(f"[{bg_idx}:v][mid]overlay=0:{win_y}:format=auto[v_bg]")
    fc.append(f"[v_bg][{hdr_idx}:v]overlay=0:0:format=auto[v_hdr]")
    cur_label = "v_hdr"

    # Watermark overlay (synced fade-out with outro!)
    if wm_idx is not None:
        if norm["watermark"]["fade_with_outro"] and fade_out_sec > 0:
            fc.append(f"[{wm_idx}:v]format=rgba,fade=t=out:st={fade_start:.3f}:d={fade_out_sec:.3f}:alpha=1[wm_v]")
        else:
            fc.append(f"[{wm_idx}:v]format=rgba[wm_v]")
        fc.append(f"[{cur_label}][wm_v]overlay=0:0:format=auto[v_wm]")
        cur_label = "v_wm"

    # Hook overlay (persistent or timed fade / right-to-left wipe)
    if hook_idx is not None:
        hs = float(hook["start_sec"])
        hf = float(hook["fade_out_sec"]) if hook["fade_out_sec"] > 0 else 0.0
        if hook["end_sec"] is None:
            # Persistent mode: stay for full video, fade with outro if enabled
            if fade_out_sec > 0:
                h_fade_st = max(0.0, hook_dur - fade_out_sec)
                fc.append(f"[{hook_idx}:v]format=rgba,fade=t=out:st={h_fade_st:.3f}:d={fade_out_sec:.3f}:alpha=1,setpts=PTS+{hs:.3f}/TB[hook]")
            else:
                fc.append(f"[{hook_idx}:v]format=rgba,setpts=PTS+{hs:.3f}/TB[hook]")
        elif hook["exit_style"] == "wipe" and hook_mask_idx is not None and hf > 0:
            wipe_st = max(0.0, hook_dur - hf)
            wx_expr = f"if(lt(t\\,{wipe_st:.3f})\\,{canvas_w}\\,max(0\\,round({canvas_w}*({hook_dur:.3f}-t)/{hf:.3f})))"
            fc.append(f"[{hook_idx}:v]format=rgba,split[hook_rgb][hook_asrc]")
            fc.append("[hook_asrc]alphaextract[hook_a]")
            fc.append(f"[{hook_mask_idx}:v]format=gray[hook_m]")
            fc.append(f"[hook_a][hook_m]overlay=x='{wx_expr}':y=0:eval=frame[hook_aw]")
            fc.append(f"[hook_rgb][hook_aw]alphamerge,setpts=PTS+{hs:.3f}/TB[hook]")
        elif hf > 0:
            h_fade_st = max(0.0, hook_dur - hf)
            fc.append(f"[{hook_idx}:v]format=rgba,fade=t=out:st={h_fade_st:.3f}:d={hf:.3f}:alpha=1,setpts=PTS+{hs:.3f}/TB[hook]")
        else:
            fc.append(f"[{hook_idx}:v]format=rgba,setpts=PTS+{hs:.3f}/TB[hook]")

        fc.append(f"[{cur_label}][hook]overlay=0:598:enable='between(t,{hs:.3f},{hook_end:.3f})':eof_action=pass[v_hook]")
        cur_label = "v_hook"

    # In-window musical form labels
    for lbl, li in zip(norm["in_window_labels"], label_indices):
        ls, le = float(lbl["start_sec"]), float(lbl["end_sec"])
        ldur = max(0.05, le - ls)
        fd = min(float(lbl["fade_sec"]), ldur / 2.2)
        ly = 1192 if lbl["position"] == "bottom_center" else (win_y + 36)
        next_lbl = f"v_lbl_{lbl['index']}"
        if fd > 0.02:
            fc.append(
                f"[{li}:v]format=rgba,fade=t=in:st=0:d={fd:.3f}:alpha=1,"
                f"fade=t=out:st={max(0.0, ldur-fd):.3f}:d={fd:.3f}:alpha=1,setpts=PTS+{ls:.3f}/TB[lbl_{lbl['index']}]"
            )
        else:
            fc.append(f"[{li}:v]format=rgba,setpts=PTS+{ls:.3f}/TB[lbl_{lbl['index']}]")
        fc.append(f"[{cur_label}][lbl_{lbl['index']}]overlay=0:{ly}:enable='between(t,{ls:.3f},{le:.3f})':eof_action=pass[{next_lbl}]")
        cur_label = next_lbl

    # Lyrics layer inside lower center window
    for lyr, li in zip(norm["lyrics"], lyric_indices):
        ls, le = float(lyr["start_sec"]), float(lyr["end_sec"])
        ldur = max(0.05, le - ls)
        fd = min(float(lyr["fade_sec"]), ldur / 2.2)
        ly = 1138 if lyr["subtext"] else 1152
        next_lbl = f"v_lyr_{lyr['index']}"
        if fd > 0.02:
            fc.append(
                f"[{li}:v]format=rgba,fade=t=in:st=0:d={fd:.3f}:alpha=1,"
                f"fade=t=out:st={max(0.0, ldur-fd):.3f}:d={fd:.3f}:alpha=1,setpts=PTS+{ls:.3f}/TB[lyr_{lyr['index']}]"
            )
        else:
            fc.append(f"[{li}:v]format=rgba,setpts=PTS+{ls:.3f}/TB[lyr_{lyr['index']}]")
        fc.append(f"[{cur_label}][lyr_{lyr['index']}]overlay=0:{ly}:enable='between(t,{ls:.3f},{le:.3f})':eof_action=pass[{next_lbl}]")
        cur_label = next_lbl

    # Bottom commentary cards
    for c, ci in zip(norm["cards"], card_indices):
        s, e = float(c["start_sec"]), float(c["end_sec"])
        next_lbl = f"v_card_{c['index']}"
        fc.append(f"[{cur_label}][{ci}:v]overlay=0:{CARD_CANVAS_Y}:enable='between(t,{s:.3f},{e:.3f})'[{next_lbl}]")
        cur_label = next_lbl

    # Animated bottom-bar wipe mask for cards that specify wipe_in/wipe_out > 0
    if mask_idx is not None:
        wipe_cards = [c for c in norm["cards"] if c["wipe_in_sec"] > 0 or c["wipe_out_sec"] > 0]
        enable_terms: list[str] = []
        x_expr_wipe = str(canvas_w)
        for c in reversed(wipe_cards):
            s, e = float(c["start_sec"]), float(c["end_sec"])
            wi, wo = float(c["wipe_in_sec"]), float(c["wipe_out_sec"])
            branch = x_expr_wipe
            if wo > 0:
                out_st = max(s, e - wo)
                expr_out = f"min({canvas_w}\\,max(0\\,round({canvas_w}*({e:.3f}-t)/{wo:.3f})))"
                branch = f"if(between(t\\,{out_st:.3f}\\,{e:.3f})\\,{expr_out}\\,{branch})"
                enable_terms.append(f"between(t,{out_st:.3f},{e:.3f})")
            if wi > 0:
                in_end = min(e, s + wi)
                expr_in = f"min({canvas_w}\\,max(0\\,round({canvas_w}*(t-{s:.3f})/{wi:.3f})))"
                branch = f"if(between(t\\,{s:.3f}\\,{in_end:.3f})\\,{expr_in}\\,{branch})"
                enable_terms.append(f"between(t,{s:.3f},{in_end:.3f})")
            x_expr_wipe = branch
        if enable_terms:
            enable_expr = "+".join(enable_terms)
            fc.append(f"[{mask_idx}:v]format=rgb24[mask_v]")
            fc.append(f"[{cur_label}][mask_v]overlay=x='{x_expr_wipe}':y={CARD_CANVAS_Y}:eval=frame:enable='{enable_expr}'[v_final]")
        else:
            fc.append(f"[{cur_label}]null[v_final]")
    else:
        fc.append(f"[{cur_label}]null[v_final]")

    # Audio chain
    loud = norm["audio_loudnorm"]
    audio_filters: list[str] = []
    if loud["enabled"]:
        audio_filters.append(f"loudnorm=I={loud['I']:.1f}:TP={loud['TP']:.1f}:LRA={loud['LRA']:.1f}")
    if fade_out_sec > 0:
        audio_filters.append(f"afade=t=out:st={fade_start:.3f}:d={fade_out_sec:.3f}")
    if audio_filters:
        fc.append(f"[{cur_a}]{','.join(audio_filters)}[a_final]")
    else:
        fc.append(f"[{cur_a}]anull[a_final]")

    filter_complex = ";".join(fc)
    (work_dir / "filter_complex.txt").write_text(filter_complex, encoding="utf-8")

    manifest = {
        "job_name": norm["job_name"],
        "job_path": str(job_path),
        "output_video": str(output_video),
        "duration_sec": duration,
        "fps": fps,
        "fade_out_sec": fade_out_sec,
        "segment_count": len(norm["segments"]),
        "header": {
            "eyebrow": norm["header"]["eyebrow"],
            "eyebrow_mode": norm["header"]["eyebrow_mode"],
            "title_line_1": norm["header"]["title_line_1"],
            "title_line_2": norm["header"]["title_line_2"],
        },
        "watermark": {
            "enabled": norm["watermark"]["enabled"],
            "mode": norm["watermark"]["mode"],
            "fade_with_outro": norm["watermark"]["fade_with_outro"],
        },
        "hook_overlay": norm["hook_overlay"],
        "cards": card_records,
        "in_window_labels": norm["in_window_labels"],
        "lyrics": norm["lyrics"],
        "warnings": all_warnings,
    }
    (work_dir / "render_manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")

    if dry_run:
        print(f"[dry-run] Validated {len(norm['segments'])} segment(s), duration={duration:.2f}s, fps={fps}")
        print(f"[dry-run] PNG assets & render_manifest.json written to: {work_dir}")
        print(f"[dry-run] Warnings: {len(all_warnings)}")
        return manifest

    ffmpeg = find_media_tool("ffmpeg")
    cmd = [
        ffmpeg, "-y", "-hide_banner",
        *inputs,
        "-filter_complex", filter_complex,
        "-map", "[v_final]",
        "-map", "[a_final]",
        "-t", f"{duration:.3f}",
        "-r", str(fps),
        "-c:v", "libx264",
        "-preset", "medium",
        "-crf", "18",
        "-pix_fmt", "yuv420p",
        "-c:a", "aac",
        "-b:a", "192k",
        "-ar", "44100",
        "-ac", "2",
        "-movflags", "+faststart",
        str(output_video),
    ]

    print(f"[render] Segments: {len(norm['segments'])}, Duration: {duration:.2f}s, fps={fps}")
    print(f"[render] Output: {output_video}")
    proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace")
    if proc.returncode != 0:
        print(proc.stderr[-3000:], file=sys.stderr)
        raise RuntimeError(f"FFmpeg render failed with exit code {proc.returncode}")

    size_mb = output_video.stat().st_size / (1024 * 1024)
    print(f"[done] Rendered {output_video} ({size_mb:.2f} MB)")

    deliver_dir = resolve_deliver_copy_dir(raw_job)
    if deliver_dir is not None:
        try:
            deliver_dir.mkdir(parents=True, exist_ok=True)
            dest = deliver_dir / output_video.name
            if dest.resolve() != output_video.resolve():
                shutil.copy2(output_video, dest)
                print(f"[deliver] Copied to {dest}")
        except OSError as exc:
            print(f"[warn] Deliver copy failed ({deliver_dir}): {exc}")

    if export_jianying:
        from export_jianying_draft import export_draft
        export_draft(job_path, sync=(not no_sync))

    return manifest


def main() -> int:
    parser = argparse.ArgumentParser(description="Render vertical classical music card video v2.0.")
    parser.add_argument("--job", type=Path, required=True, help="Path to job JSON config")
    parser.add_argument("--dry-run", action="store_true", help="Validate, build PNG layers & manifest without encoding")
    parser.add_argument("--export-jianying", action="store_true", help="Also generate editable JianyingPro draft")
    parser.add_argument("--no-sync", action="store_true", help="Skip syncing Jianying draft to local JianyingPro folder")
    args = parser.parse_args()

    render_job(args.job, dry_run=args.dry_run, export_jianying=args.export_jianying, no_sync=args.no_sync)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
