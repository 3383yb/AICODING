#!/usr/bin/env python3
"""Automated multi-dimensional QC script for video-producer v2.0.

Performs:
  1. Technical specs check via ffprobe (1080x1920, 29/30fps, h264/yuv420p, aac/44100/2ch, duration)
  2. Audio loudness & silence check via ffmpeg (volumedetect + silencedetect)
  3. Typography, missing glyphs, orphan lines, punctuation & bottom safe-zone (y < 1475) audit
  4. Keyframe extraction + labeled qc_contact_sheet.jpg for mandatory read_file visual inspection
  5. Optional Jianying draft JSON & media path integrity check (--check-jianying)

Writes qc_report.json to --out-dir and exits 0 if zero FAILs, else 1.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from video_common import (
    BENCHMARK_EYEBROW_TEXT,
    BENCHMARK_WATERMARK_LINE1,
    BENCHMARK_WATERMARK_LINE2,
    CARD_CANVAS_Y,
    CARD_DEFAULT_ALIGN,
    CARD_FONT_NAME,
    CARD_FONT_RESOURCE_ID,
    CARD_FONT_SIZE_JY,
    CARD_FONT_SIZE_PX,
    CARD_MAX_CHARS_PER_LINE,
    CARD_SAFE_BOTTOM_Y,
    PROJECT_ROOT,
    _visible_char_count,
    check_font_glyphs,
    find_media_tool,
    layout_card_text,
    normalize_job_v2,
    probe_media,
    resolve_card_font,
    resolve_chashan_font_path,
    resolve_project_path,
)


def add_check(checks: list[dict[str, Any]], name: str, status: str, detail: str) -> None:
    checks.append({"check": name, "status": status, "detail": detail})
    tag = {"PASS": "[PASS]", "WARN": "[WARN]", "FAIL": "[FAIL]"}[status]
    print(f"  {tag} {name}: {detail}")


def run_audio_analysis(video_path: Path, ffmpeg: str) -> dict[str, Any]:
    cmd = [
        ffmpeg, "-hide_banner", "-i", str(video_path),
        "-af", "volumedetect,silencedetect=noise=-45dB:d=0.6",
        "-f", "null", "-",
    ]
    res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace")
    log = res.stderr
    mean_m = re.search(r"mean_volume:\s*([-\d.]+)\s*dB", log)
    max_m = re.search(r"max_volume:\s*([-\d.]+)\s*dB", log)
    sil_starts = [float(x) for x in re.findall(r"silence_start:\s*([\d.]+)", log)]
    sil_ends = [float(x) for x in re.findall(r"silence_end:\s*([\d.]+)", log)]
    silences = []
    for i, s in enumerate(sil_starts):
        e = sil_ends[i] if i < len(sil_ends) else None
        silences.append({"start": round(s, 3), "end": round(e, 3) if e is not None else None})
    return {
        "mean_volume_db": float(mean_m.group(1)) if mean_m else None,
        "max_volume_db": float(max_m.group(1)) if max_m else None,
        "silences": silences,
    }


def extract_frame(video_path: Path, ts: float, out_jpg: Path, ffmpeg: str) -> bool:
    cmd = [
        ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
        "-ss", f"{max(0.0, ts):.3f}", "-i", str(video_path),
        "-frames:v", "1", "-q:v", "2", str(out_jpg),
    ]
    res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace")
    return res.returncode == 0 and out_jpg.is_file()


def build_contact_sheet(frames: list[tuple[str, float, Path]], out_path: Path) -> None:
    if not frames:
        return
    thumb_w, thumb_h = 360, 640
    cols = min(4, len(frames))
    rows = (len(frames) + cols - 1) // cols
    pad = 14
    label_h = 32
    cw = cols * thumb_w + (cols + 1) * pad
    ch = rows * (thumb_h + label_h) + (rows + 1) * pad + 20

    sheet = Image.new("RGB", (cw, ch), (20, 22, 26))
    draw = ImageDraw.Draw(sheet)

    for idx, (label, ts, img_path) in enumerate(frames):
        r = idx // cols
        c = idx % cols
        x = pad + c * (thumb_w + pad)
        y = 14 + pad + r * (thumb_h + label_h + pad)
        im = Image.open(img_path).convert("RGB").resize((thumb_w, thumb_h), Image.Resampling.LANCZOS)
        sheet.paste(im, (x, y))
        draw.rectangle([x, y, x + thumb_w - 1, y + thumb_h - 1], outline=(72, 78, 88), width=1)
        draw.text((x + 4, y + thumb_h + 6), f"{label} ({ts:.2f}s)", fill=(235, 240, 245))

    sheet.save(out_path, quality=92)


def check_jianying_draft(
    draft_dir: Path,
    expected_dur: float,
    checks: list[dict[str, Any]],
    blur_regions: list[dict[str, Any]] | None = None,
) -> None:
    dc_path = draft_dir / "draft_content.json"
    if not dc_path.is_file():
        add_check(checks, "jianying_draft_exists", "FAIL", f"Missing {dc_path}")
        return
    try:
        dc = json.loads(dc_path.read_text(encoding="utf-8"))
    except Exception as e:
        add_check(checks, "jianying_draft_json", "FAIL", f"Invalid JSON: {e}")
        return

    tracks = dc.get("tracks", [])
    v_tracks = [t for t in tracks if t.get("type") == "video"]
    t_tracks = [t for t in tracks if t.get("type") == "text"]
    add_check(
        checks,
        "jianying_tracks",
        "PASS" if (v_tracks and t_tracks) else "FAIL",
        f"total={len(tracks)} (video={len(v_tracks)}, text={len(t_tracks)})",
    )

    draft_dur = float(dc.get("duration", 0)) / 1_000_000.0
    diff = abs(draft_dur - expected_dur)
    add_check(
        checks,
        "jianying_duration",
        "PASS" if diff <= 1.2 else "WARN",
        f"draft={draft_dur:.2f}s vs expected={expected_dur:.2f}s (diff={diff:.2f}s)",
    )

    missing_paths: list[str] = []
    mats = dc.get("materials", {})
    for v in mats.get("videos", []):
        p = v.get("path", "")
        if p and not Path(p).is_file():
            missing_paths.append(p)
    add_check(
        checks,
        "jianying_media_paths",
        "PASS" if not missing_paths else "FAIL",
        "all referenced media files exist" if not missing_paths else f"missing: {missing_paths}",
    )

    if blur_regions:
        video_paths = [v.get("path", "") for v in mats.get("videos", [])]
        masked = [p for p in video_paths if "_blur" in Path(p).stem]
        add_check(
            checks,
            "jianying_source_blur_masks",
            "PASS" if masked else "FAIL",
            f"{len(blur_regions)} blur region(s); draft source={masked[0] if masked else 'none'}",
        )

    # Commentary card style: 剪映茶山 9号 / left / no hard returns
    card_track = next((t for t in tracks if t.get("name") == "text_cards"), None)
    style_errors: list[str] = []
    if card_track:
        mat_ids = {seg.get("material_id") for seg in card_track.get("segments", [])}
        texts_by_id = {m.get("id"): m for m in mats.get("texts", [])}
        for mid in mat_ids:
            m = texts_by_id.get(mid)
            if not m:
                style_errors.append(f"missing text material {mid}")
                continue
            try:
                content = json.loads(m.get("content", "{}"))
            except Exception:
                style_errors.append(f"invalid content JSON {mid}")
                continue
            st = (content.get("styles") or [{}])[0]
            font_id = (st.get("font") or {}).get("id")
            if str(font_id) != CARD_FONT_RESOURCE_ID:
                style_errors.append(f"font id {font_id} != {CARD_FONT_RESOURCE_ID}")
            if abs(float(st.get("size", 0)) - CARD_FONT_SIZE_JY) > 0.01:
                style_errors.append(f"size {st.get('size')} != {CARD_FONT_SIZE_JY}")
            if int(m.get("alignment", -1)) != 0:
                style_errors.append(f"alignment {m.get('alignment')} != 0 (left)")
            if "\n" in content.get("text", "") or "\r" in content.get("text", ""):
                style_errors.append("hard return found in Jianying card text")
    else:
        style_errors.append("text_cards track missing")
    add_check(
        checks,
        "jianying_card_style",
        "PASS" if not style_errors else "FAIL",
        f"{CARD_FONT_NAME} {CARD_FONT_SIZE_JY}号 left-aligned no hard returns"
        if not style_errors else "; ".join(style_errors[:6]),
    )

    # Explicit font path: without it Jianying falls back to SystemFont/zh-hans.ttf (plain
    # sans) while the attribute panel still shows 剪映茶山 — the glyphs silently go wrong.
    chashan_ttf = resolve_chashan_font_path()
    font_path_errors: list[str] = []
    if card_track:
        mat_ids = {seg.get("material_id") for seg in card_track.get("segments", [])}
        for m in mats.get("texts", []):
            if m.get("id") not in mat_ids:
                continue
            try:
                content = json.loads(m.get("content", "{}"))
            except Exception:
                continue
            fpath = ((content.get("styles") or [{}])[0].get("font") or {}).get("path", "")
            mat_fp = m.get("font_path", "") or fpath
            if not mat_fp or not Path(mat_fp).is_file():
                font_path_errors.append(f"missing font_path for material {m.get('id')}")
            elif chashan_ttf and Path(mat_fp).resolve() != Path(chashan_ttf).resolve():
                font_path_errors.append(f"font_path {mat_fp} != {chashan_ttf}")
    else:
        font_path_errors.append("text_cards track missing")
    add_check(
        checks,
        "jianying_card_font_path",
        "PASS" if not font_path_errors else "FAIL",
        "card font_path pinned to local 剪映茶山 TTF"
        if not font_path_errors else "; ".join(font_path_errors[:4]),
    )


def run_qc(
    job_path: Path,
    video_override: Path | None = None,
    out_dir: Path | None = None,
    check_jy: bool = False,
    jy_draft_dir: Path | None = None,
) -> dict[str, Any]:
    job_path = resolve_project_path(job_path)
    raw_job = json.loads(job_path.read_text(encoding="utf-8"))
    spec_path = resolve_project_path(raw_job["style_spec"])
    spec = json.loads(spec_path.read_text(encoding="utf-8"))
    norm = normalize_job_v2(raw_job, spec)

    video_path = resolve_project_path(video_override) if video_override else norm["output_video"]
    verify_dir = resolve_project_path(out_dir) if out_dir else (PROJECT_ROOT / "production" / "work" / f"{norm['job_name']}_verify")
    verify_dir.mkdir(parents=True, exist_ok=True)
    ffmpeg = find_media_tool("ffmpeg")

    checks: list[dict[str, Any]] = []
    print(f"[qc] Job: {norm['job_name']} | Video: {video_path}")

    # 1. Technical specs
    if not video_path.is_file():
        add_check(checks, "video_exists", "FAIL", f"Missing output video: {video_path}")
        report = {"job_name": norm["job_name"], "status": "FAIL", "checks": checks}
        (verify_dir / "qc_report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        return report

    meta = probe_media(video_path)
    canvas_w, canvas_h = int(spec["canvas"]["width"]), int(spec["canvas"]["height"])
    add_check(
        checks, "resolution",
        "PASS" if (meta["width"], meta["height"]) == (canvas_w, canvas_h) else "FAIL",
        f"{meta['width']}x{meta['height']} (expected {canvas_w}x{canvas_h})",
    )
    add_check(
        checks, "fps",
        "PASS" if 28.5 <= meta["fps"] <= 30.5 else "FAIL",
        f"{meta['fps']} fps (expected 29-30 fps)",
    )
    add_check(
        checks, "video_codec",
        "PASS" if meta["video_codec"] == "h264" and meta["pix_fmt"] == "yuv420p" else "FAIL",
        f"{meta['video_codec']} / {meta['pix_fmt']}",
    )
    add_check(
        checks, "audio_stream",
        "PASS" if meta["audio_codec"] == "aac" and meta["sample_rate"] == 44100 and meta["channels"] == 2 else "FAIL",
        f"{meta['audio_codec']} / {meta['sample_rate']} Hz / {meta['channels']}ch",
    )
    dur_diff = abs(meta["duration"] - norm["duration"])
    add_check(
        checks, "duration_match",
        "PASS" if dur_diff <= 0.30 else "FAIL",
        f"actual={meta['duration']:.3f}s vs expected={norm['duration']:.3f}s (diff={dur_diff:.3f}s)",
    )

    # 2. Audio loudness & silence
    audio_info = run_audio_analysis(video_path, ffmpeg)
    mean_db = audio_info["mean_volume_db"]
    max_db = audio_info["max_volume_db"]
    if mean_db is None:
        add_check(checks, "loudness_mean", "WARN", "Could not parse mean_volume")
    elif -17.2 <= mean_db <= -15.5:
        add_check(checks, "loudness_mean", "PASS", f"{mean_db:.1f} dB (ideal -17.2..-15.5 dB)")
    elif -18.5 <= mean_db <= -14.8:
        add_check(checks, "loudness_mean", "WARN", f"{mean_db:.1f} dB (within range but slightly off median -16.2 dB)")
    else:
        add_check(checks, "loudness_mean", "FAIL", f"{mean_db:.1f} dB (out of acceptable range)")

    if max_db is None:
        add_check(checks, "loudness_peak", "WARN", "Could not parse max_volume")
    elif max_db <= -0.2:
        add_check(checks, "loudness_peak", "PASS", f"{max_db:.1f} dB (no clipping)")
    elif max_db < 0.0:
        add_check(checks, "loudness_peak", "WARN", f"{max_db:.1f} dB (very close to 0.0 dB)")
    else:
        add_check(checks, "loudness_peak", "FAIL", f"{max_db:.1f} dB (clipping >= 0.0 dB)")

    sil_summary = ", ".join(f"{s['start']}->{s['end']}" for s in audio_info["silences"]) or "none"
    add_check(checks, "silences", "PASS", f"{len(audio_info['silences'])} segment(s): {sil_summary}")

    # 3. Typography, brand consistency & safe-zone audit
    hdr = norm["header"]
    wm = norm["watermark"]
    if hdr["eyebrow"].strip() == BENCHMARK_EYEBROW_TEXT:
        add_check(
            checks, "brand_eyebrow_mode",
            "PASS" if hdr["eyebrow_mode"] == "asset" else "WARN",
            f"eyebrow_mode={hdr['eyebrow_mode']}",
        )
    if wm["enabled"] and wm["line_1"].strip() == BENCHMARK_WATERMARK_LINE1 and wm["line_2"].strip() == BENCHMARK_WATERMARK_LINE2:
        add_check(
            checks, "brand_watermark_mode",
            "PASS" if wm["mode"] == "asset" else "WARN",
            f"watermark_mode={wm['mode']}",
        )

    card_texts = [c["text"] for c in norm["cards"]]
    card_font_path, font_notes = resolve_card_font(norm["fonts"], card_texts)
    missing_glyphs = check_font_glyphs(card_font_path, card_texts)
    add_check(
        checks, "card_font_glyphs",
        "PASS" if not missing_glyphs else "FAIL",
        f"font={card_font_path}, missing={missing_glyphs}" + (f" ({'; '.join(font_notes)})" if font_notes else ""),
    )
    chashan_path = resolve_chashan_font_path()
    add_check(
        checks, "card_font_chashan",
        "PASS" if (chashan_path and Path(card_font_path).resolve() == Path(chashan_path).resolve()) else "FAIL",
        f"expected {CARD_FONT_NAME} ({chashan_path}), got {card_font_path}",
    )
    hard_returns = [c["index"] + 1 for c in norm["cards"] if "\n" in c["text"] or "\r" in c["text"]]
    add_check(
        checks, "card_no_hard_returns",
        "PASS" if not hard_returns else "FAIL",
        "no hard returns in card texts" if not hard_returns else f"hard returns in cards {hard_returns}",
    )
    non_left = [c["index"] + 1 for c in norm["cards"] if c["align"] != CARD_DEFAULT_ALIGN]
    add_check(
        checks, "card_align_left",
        "PASS" if not non_left else "FAIL",
        "all cards left-aligned" if not non_left else f"non-left cards {non_left}",
    )

    typo_warnings: list[str] = []
    max_bot_y = 0
    max_line_chars = 0
    long_lines: list[str] = []
    wrong_px_sizes: list[str] = []
    for c in norm["cards"]:
        font_obj, lines, _, _, warns, bot_y = layout_card_text(c["text"], card_font_path, canvas_w=canvas_w, card_y=CARD_CANVAS_Y)
        if getattr(font_obj, "size", None) != CARD_FONT_SIZE_PX:
            wrong_px_sizes.append(f"Card {c['index']+1:02d}: {getattr(font_obj, 'size', None)}px")
        max_bot_y = max(max_bot_y, bot_y)
        for ln in lines:
            n = _visible_char_count(ln)
            max_line_chars = max(max_line_chars, n)
            if n > CARD_MAX_CHARS_PER_LINE:
                long_lines.append(f"Card {c['index']+1:02d}: {n} chars '{ln}'")
        for w in warns:
            typo_warnings.append(f"Card {c['index']+1:02d}: {w}")
    add_check(
        checks, "card_font_size_px",
        "PASS" if not wrong_px_sizes else "FAIL",
        f"fixed {CARD_FONT_SIZE_PX}px PNG size (equivalent to {CARD_FONT_NAME} {CARD_FONT_SIZE_JY}号)"
        + (f"; mismatch: {'; '.join(wrong_px_sizes)}" if wrong_px_sizes else ""),
    )
    add_check(
        checks, "card_max_chars_per_line",
        "PASS" if not long_lines else "FAIL",
        f"max {max_line_chars} visible chars/line (limit <= {CARD_MAX_CHARS_PER_LINE})"
        + (f"; {'; '.join(long_lines)}" if long_lines else ""),
    )
    add_check(
        checks, "card_safe_zone",
        "PASS" if max_bot_y <= CARD_SAFE_BOTTOM_Y else "FAIL",
        f"max bottom y={max_bot_y} (safe limit <= {CARD_SAFE_BOTTOM_Y})",
    )
    add_check(
        checks, "card_typography",
        "PASS" if not typo_warnings else "WARN",
        "clean (no orphan / forbidden punct / <=3 lines)" if not typo_warnings else "; ".join(typo_warnings),
    )

    # 4. Keyframe extraction + contact sheet
    dur = meta["duration"]
    frame_plan: list[tuple[str, float, str]] = []
    hook = norm["hook_overlay"]
    if hook["enabled"]:
        frame_plan.append(("hook_in", min(1.5, max(0.2, dur * 0.12)), "01_hook_in.jpg"))
        if hook["end_sec"] is not None and hook["end_sec"] < dur - 0.5:
            he = float(hook["end_sec"])
            frame_plan.append(("hook_pre_exit", max(0.2, he - max(0.15, hook["fade_out_sec"] * 0.5)), "02_hook_exit_mid.jpg"))
            frame_plan.append(("hook_post_exit", min(dur - 0.2, he + 0.35), "03_hook_after.jpg"))

    if norm["cards"]:
        longest = max(norm["cards"], key=lambda c: len(c["text"]))
        c_mid = 0.5 * (longest["start_sec"] + longest["end_sec"])
        frame_plan.append((f"card{longest['index']+1}_longest", c_mid, "04_card_longest.jpg"))
        # Wipe mid frame on first card that has wipe_in_sec > 0
        wipe_card = next((c for c in norm["cards"] if c["wipe_in_sec"] > 0), None)
        if wipe_card:
            wm_t = wipe_card["start_sec"] + wipe_card["wipe_in_sec"] * 0.45
            frame_plan.append((f"card{wipe_card['index']+1}_wipe", wm_t, "05_card_wipe_mid.jpg"))

    if norm["in_window_labels"]:
        lbl = norm["in_window_labels"][0]
        frame_plan.append(("form_label", 0.5 * (lbl["start_sec"] + lbl["end_sec"]), "06_form_label.jpg"))
    if norm["lyrics"]:
        lyr = norm["lyrics"][0]
        frame_plan.append(("lyrics", 0.5 * (lyr["start_sec"] + lyr["end_sec"]), "06b_lyrics.jpg"))

    if norm["fade_out_sec"] > 0:
        outro_t = max(0.0, dur - min(0.5, norm["fade_out_sec"] * 0.35))
        frame_plan.append(("outro_fade", outro_t, "07_outro_fade.jpg"))
    else:
        frame_plan.append(("outro_end", max(0.0, dur - 0.25), "07_outro_end.jpg"))

    extracted: list[tuple[str, float, Path]] = []
    for label, ts, fname in frame_plan:
        out_p = verify_dir / fname
        if extract_frame(video_path, ts, out_p, ffmpeg):
            extracted.append((label, ts, out_p))

    contact_sheet = verify_dir / "qc_contact_sheet.jpg"
    build_contact_sheet(extracted, contact_sheet)
    add_check(
        checks, "keyframes_extracted",
        "PASS" if len(extracted) == len(frame_plan) else "WARN",
        f"{len(extracted)}/{len(frame_plan)} frames -> {contact_sheet}",
    )

    # 5. Optional Jianying draft check
    if check_jy or jy_draft_dir is not None:
        dd = resolve_project_path(jy_draft_dir) if jy_draft_dir else (PROJECT_ROOT / "production" / "jianying_drafts" / norm["job_name"])
        check_jianying_draft(dd, norm["duration"], checks, norm.get("source_blur_regions") or [])

    has_fail = any(c["status"] == "FAIL" for c in checks)
    has_warn = any(c["status"] == "WARN" for c in checks)
    overall = "FAIL" if has_fail else ("WARN" if has_warn else "PASS")

    report = {
        "job_name": norm["job_name"],
        "video": str(video_path),
        "file_size_mb": round(video_path.stat().st_size / (1024 * 1024), 2),
        "duration_sec": round(meta["duration"], 3),
        "audio": audio_info,
        "status": overall,
        "contact_sheet": str(contact_sheet),
        "frames": [{"label": lbl, "ts": round(ts, 3), "path": str(p)} for lbl, ts, p in extracted],
        "checks": checks,
    }
    report_path = verify_dir / "qc_report.json"
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[qc] Overall: {overall} | Report: {report_path}")
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description="Automated QC for rendered music card videos v2.0.")
    parser.add_argument("--job", type=Path, required=True, help="Path to job JSON config")
    parser.add_argument("--video", type=Path, default=None, help="Override output video path")
    parser.add_argument("--out-dir", type=Path, default=None, help="Verification output directory")
    parser.add_argument("--check-jianying", action="store_true", help="Validate Jianying draft structure & paths")
    parser.add_argument("--jianying-dir", type=Path, default=None, help="Override Jianying draft directory to validate")
    args = parser.parse_args()

    report = run_qc(
        args.job,
        video_override=args.video,
        out_dir=args.out_dir,
        check_jy=args.check_jianying,
        jy_draft_dir=args.jianying_dir,
    )
    return 1 if report["status"] == "FAIL" else 0


if __name__ == "__main__":
    raise SystemExit(main())
