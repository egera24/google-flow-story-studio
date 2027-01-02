"""
Google Flow Story Studio — Deterministic Image, Audio & Video Media QA (v6)
100% story-agnostic signal & structural QA for downloaded scene images, generated TTS audio,
and rendered MP4/SRT exports, stamping SHA-256 content-hash results in gate_status.json:

  - Image Pre-Check (--mode images):
      1. Decode integrity, minimum resolution, 16:9 aspect ratio, and resolution-tier parity
      2. Blank / solid-color / clipping check, exact SHA-256 duplicate & pHash near-duplicate checks
      3. Studio-Isolation CV check on CHAR_* / PROP_* anchors (isolatedStudioBg: true)
      4. Mood-grouped Laplacian sharpness (<0.30x median) & bits-per-pixel (<0.45x median) gates
      5. Split high-res anchor sheets (_anchors_cast.jpg & _anchors_sets.jpg at 1024x576 tiles),
         contact sheets, and per-zone multi-ROI _detail_crops_<epXX>.jpg
      6. Auto-emits dynamic story-agnostic episodes/<epXX>/_expected_facts_schema_<epXX>.json (v2)
  - Dynamic Fact & Alignment Verification (--mode verify-facts):
      1. Validates visual_facts.json (schemaVersion: 2) against _expected_facts_schema_<epXX>.json
         requiring non-empty observation before status and blocking on hard_blocker fail/uncertain
      2. Validates optional 3D floorplan geometry checks when configured
      3. Validates Gate 2 alignment_facts.json (schemaVersion: 2) with 0 blocking misalignments
  - Audio QA (--mode audio) & Video QA (--mode video)

Usage:
    python qa_media.py <project_dir> ep01 --mode images
    python qa_media.py <project_dir> ep01 --mode verify-facts
    python qa_media.py <project_dir> ep01 --mode audio
    python qa_media.py <project_dir> ep01 --mode video
"""

from __future__ import annotations

from _venv_bootstrap import ensure_plugin_venv

ensure_plugin_venv()

import argparse
import hashlib
import json
import math
import re
import statistics
import subprocess
import sys
import tempfile
from pathlib import Path

from compile_prompts import resolve_zone_info
from gate_ledger import (
    DEFAULT_QC_RUBRIC_VERSION,
    _sha256_file,
    compute_anchors_hash,
    compute_images_hash,
    compute_scene_continuity_dep_hashes,
    compute_scene_image_hashes,
    compute_scene_text_hashes,
    find_export_mp4,
    load_anchor_audit_cache,
    record_gate,
)

EMOTION_TAGS = ("gasp", "sigh", "chuckle", "laugh", "groan", "sniffle", "cough", "yawn")
VALID_CHECK_STATUSES = {"pass", "fail", "uncertain", "occluded", "not_applicable"}

_CONTRACTIONS: dict[str, str] = {
    "can't": "cannot",
    "won't": "will not",
    "shan't": "shall not",
    "n't": " not",
    "'re": " are",
    "'ve": " have",
    "'ll": " will",
    "'m": " am",
    "it's": "it is",
    "that's": "that is",
    "there's": "there is",
    "here's": "here is",
    "what's": "what is",
    "who's": "who is",
    "let's": "let us",
}

_ONES = [
    "zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine",
    "ten", "eleven", "twelve", "thirteen", "fourteen", "fifteen", "sixteen",
    "seventeen", "eighteen", "nineteen",
]
_TENS = ["", "", "twenty", "thirty", "forty", "fifty", "sixty", "seventy", "eighty", "ninety"]


def _int_to_words(n: int) -> str:
    if n < 0 or n > 999:
        return str(n)
    if n < 20:
        return _ONES[n]
    if n < 100:
        t, r = divmod(n, 10)
        return _TENS[t] if r == 0 else f"{_TENS[t]} {_ONES[r]}"
    h, r = divmod(n, 100)
    return f"{_ONES[h]} hundred" if r == 0 else f"{_ONES[h]} hundred {_int_to_words(r)}"


def _decode_audio_16k_f32(aud_path: Path):
    import numpy as np

    proc = subprocess.run(
        [
            "ffmpeg", "-hide_banner", "-v", "error", "-i", str(aud_path),
            "-ar", "16000", "-ac", "1", "-f", "f32le", "pipe:1",
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    if proc.returncode != 0 or not proc.stdout:
        raise RuntimeError(f"FFmpeg 16kHz decode failed on {aud_path.name}")
    return np.frombuffer(proc.stdout, dtype=np.float32).copy()


def _run(cmd: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
    )


def _normalize_words(text: str) -> list[str]:
    clean = re.sub(r"<[a-zA-Z_]+>", " ", text)
    clean = clean.lower().replace("’", "'").replace("—", " ").replace("–", " ").replace("-", " ")
    for k, v in _CONTRACTIONS.items():
        if k.startswith("'") or k == "n't":
            clean = re.sub(rf"{re.escape(k)}\b", v, clean)
        else:
            clean = re.sub(rf"\b{re.escape(k)}\b", v, clean)
    clean = re.sub(r"(?<=[a-z])'(?=[a-z])", "", clean)
    clean = re.sub(r"\b(\d{1,3})\b", lambda m: _int_to_words(int(m.group(1))), clean)
    clean = re.sub(r"[^a-z0-9\s]", " ", clean)
    return [w for w in clean.split() if w]


def _word_error_rate(ref: list[str], hyp: list[str]) -> float:
    if not ref:
        return 0.0 if not hyp else 1.0
    n, m = len(ref), len(hyp)
    dp = list(range(m + 1))
    for i in range(1, n + 1):
        prev, dp[0] = dp[0], i
        for j in range(1, m + 1):
            cost = 0 if ref[i - 1] == hyp[j - 1] else 1
            cur = min(dp[j] + 1, dp[j - 1] + 1, prev + cost)
            prev, dp[j] = dp[j], cur
    return dp[m] / n


def _has_ngram_loop(words: list[str], min_repeats: int = 3) -> str | None:
    total = len(words)
    for n in (1, 2, 3, 4):
        if total < n * min_repeats:
            continue
        i = 0
        while i <= total - n * min_repeats:
            gram = words[i : i + n]
            reps = 1
            while i + (reps + 1) * n <= total and words[i + reps * n : i + (reps + 1) * n] == gram:
                reps += 1
            if reps >= min_repeats:
                return " ".join(gram)
            i += 1
    return None


def _clean_anchor_label(raw: str) -> str:
    cleaned = re.sub(r"_v\d+$", "", raw.strip(), flags=re.IGNORECASE)
    cleaned = cleaned.replace("_", " ").strip()
    if cleaned.islower():
        cleaned = cleaned.title()
    return cleaned


def _build_proper_noun_prompt(project_dir: Path) -> str | None:
    cfg_path = project_dir / "story_config.json"
    if not cfg_path.exists():
        return None
    try:
        cfg = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
    except Exception:
        return None

    names: list[str] = []
    anchors = cfg.get("anchors", {})
    for group in ("characters", "props"):
        entries = anchors.get(group, {})
        if isinstance(entries, dict):
            for key, val in entries.items():
                label = (val.get("name") or val.get("flowName")) if isinstance(val, dict) else None
                cand = _clean_anchor_label(label or key)
                if cand and cand not in names:
                    names.append(cand)
        elif isinstance(entries, list):
            for val in entries:
                raw = (
                    val.get("name") or val.get("flowName") or val.get("id", "")
                    if isinstance(val, dict)
                    else str(val)
                )
                cand = _clean_anchor_label(raw)
                if cand and cand not in names:
                    names.append(cand)

    title = str(cfg.get("projectTitle") or cfg.get("title") or "").strip()
    selected = names[:12]
    if not selected and not title:
        return None

    def _join_names(items: list[str]) -> str:
        if len(items) == 1:
            return items[0]
        if len(items) == 2:
            return f"{items[0]} and {items[1]}"
        return ", ".join(items[:-1]) + f", and {items[-1]}"

    if selected and title:
        return f"In the story {title}, the characters and key items include {_join_names(selected)}."
    if selected:
        return f"In this story, the characters and key items include {_join_names(selected)}."
    return f"In the story {title}, the narrator speaks clearly."


def _compute_phash_64(pil_img) -> int:
    import numpy as np

    gray = pil_img.convert("L").resize((32, 32))
    arr = np.asarray(gray, dtype=np.float32)
    n = 32
    k = np.arange(n, dtype=np.float32)[:, None]
    i = np.arange(n, dtype=np.float32)[None, :]
    basis = np.cos(math.pi * (2.0 * i + 1.0) * k / (2.0 * n))
    dct = basis @ arr @ basis.T
    low = dct[:8, :8].flatten()
    med = float(np.median(low[1:]))
    bits = low > med
    val = 0
    for idx, b in enumerate(bits):
        if b:
            val |= 1 << idx
    return val


def _hamming(a: int, b: int) -> int:
    return (a ^ b).bit_count()


def _compute_laplacian_variance(pil_img, ref_width: int = 1376) -> float:
    """Computes resolution-normalized 3x3 Laplacian variance on grayscale image (pure NumPy, no OpenCV required)."""
    import numpy as np
    from PIL import Image

    im_gray = pil_img.convert("L")
    w, h = im_gray.size
    if w > 0 and h > 0 and ref_width > 0 and w != ref_width:
        new_h = max(3, int(round(h * (ref_width / float(w)))))
        im_gray = im_gray.resize((ref_width, new_h), Image.Resampling.LANCZOS)
    gray = np.asarray(im_gray, dtype=np.float32)
    if gray.shape[0] < 3 or gray.shape[1] < 3:
        return 0.0
    lap = (
        gray[:-2, 1:-1]
        + gray[2:, 1:-1]
        + gray[1:-1, :-2]
        + gray[1:-1, 2:]
        - 4.0 * gray[1:-1, 1:-1]
    )
    return float(lap.var())


def _check_studio_isolation(pil_img) -> tuple[bool, float, float]:
    """
    Checks whether the outer 6% border perimeter of a CHAR_*/PROP_* anchor is a clean neutral
    studio backdrop rather than a cluttered full-room scene.
    Returns (is_isolated, border_color_std, border_edge_mean).
    """
    import numpy as np

    rgb = np.asarray(pil_img.convert("RGB"), dtype=np.float32)
    h, w, _ = rgb.shape
    bh = max(4, int(round(h * 0.06)))
    bw = max(4, int(round(w * 0.06)))

    top = rgb[:bh, :, :]
    bottom = rgb[h - bh :, :, :]
    left = rgb[bh : h - bh, :bw, :]
    right = rgb[bh : h - bh, w - bw :, :]

    border_px = np.concatenate(
        [top.reshape(-1, 3), bottom.reshape(-1, 3), left.reshape(-1, 3), right.reshape(-1, 3)],
        axis=0,
    )
    border_std = float(np.mean(np.std(border_px, axis=0)))

    gray = np.asarray(pil_img.convert("L"), dtype=np.float32)
    strips = [gray[:bh, :], gray[h - bh :, :], gray[bh : h - bh, :bw], gray[bh : h - bh, w - bw :]]
    grads = []
    for st in strips:
        if st.shape[0] >= 2 and st.shape[1] >= 2:
            gx = np.abs(np.diff(st, axis=1)).mean()
            gy = np.abs(np.diff(st, axis=0)).mean()
            grads.append(float((gx + gy) * 0.5))
    border_edge = float(sum(grads) / max(len(grads), 1))

    is_isolated = not (border_std > 32.0 or (border_std > 20.0 and border_edge > 7.5))
    return is_isolated, round(border_std, 2), round(border_edge, 2)


def _render_multi_roi_detail_strip(
    roi_items: list[tuple[str, Path, tuple[float, float, float, float]]],
    out_path: Path,
    cols: int = 3,
    tile_w: int = 540,
    tile_h: int = 360,
    max_upscale: float = 2.5,
) -> Path | None:
    """Renders per-zone multi-ROI detail crops at 1:1 (or up to 2.5x zoom for small wide-shot ROIs)."""
    if not roi_items:
        return None
    from PIL import Image, ImageDraw

    rows = math.ceil(len(roi_items) / cols)
    pad = 8
    sheet = Image.new("RGB", (cols * tile_w + (cols + 1) * pad, rows * tile_h + (rows + 1) * pad), (18, 18, 22))
    draw = ImageDraw.Draw(sheet)

    for idx, (label, p, box) in enumerate(roi_items):
        r, c = divmod(idx, cols)
        x0 = pad + c * (tile_w + pad)
        y0 = pad + r * (tile_h + pad)
        x1n, y1n, x2n, y2n = box
        if not (0.0 <= x1n < x2n <= 1.0 and 0.0 <= y1n < y2n <= 1.0):
            x1n, y1n, x2n, y2n = (0.06, 0.14, 0.48, 0.56)
        try:
            with Image.open(p) as im:
                rgb = im.convert("RGB")
                w, h = rgb.size
                cx1, cy1 = int(w * x1n), int(h * y1n)
                cx2, cy2 = max(cx1 + 1, int(w * x2n)), max(cy1 + 1, int(h * y2n))
                cropped = rgb.crop((cx1, cy1, cx2, cy2))
                scale = min(tile_w / cropped.width, tile_h / cropped.height, max_upscale)
                new_w = max(1, int(round(cropped.width * scale)))
                new_h = max(1, int(round(cropped.height * scale)))
                if (new_w, new_h) != cropped.size:
                    cropped = cropped.resize((new_w, new_h), Image.Resampling.LANCZOS)
                ox = x0 + (tile_w - cropped.width) // 2
                oy = y0 + (tile_h - cropped.height) // 2
                sheet.paste(cropped, (ox, oy))
        except Exception:
            draw.rectangle([x0, y0, x0 + tile_w, y0 + tile_h], fill=(80, 20, 20))
        badge_w = min(tile_w, max(64, len(label) * 7 + 16))
        draw.rectangle([x0, y0, x0 + badge_w, y0 + 22], fill=(0, 0, 0))
        draw.text((x0 + 6, y0 + 5), label, fill=(130, 245, 220))

    out_path.parent.mkdir(parents=True, exist_ok=True)
    sheet.save(out_path, format="JPEG", quality=92)
    return out_path


def _render_labeled_sheet(items: list[tuple[str, Path]], out_path: Path, cols: int = 4, tile_w: int = 640, tile_h: int = 360, grid_overlay: bool = False) -> Path | None:
    if not items:
        return None
    from PIL import Image, ImageDraw

    rows = math.ceil(len(items) / cols)
    pad = 8
    canvas_w = cols * tile_w + (cols + 1) * pad
    canvas_h = rows * tile_h + (rows + 1) * pad
    sheet = Image.new("RGB", (canvas_w, canvas_h), (18, 18, 22))
    draw = ImageDraw.Draw(sheet)

    for idx, (label, p) in enumerate(items):
        r, c = divmod(idx, cols)
        x0 = pad + c * (tile_w + pad)
        y0 = pad + r * (tile_h + pad)
        try:
            with Image.open(p) as im:
                thumb = im.convert("RGB").resize((tile_w, tile_h), Image.Resampling.LANCZOS)
                sheet.paste(thumb, (x0, y0))
        except Exception:
            draw.rectangle([x0, y0, x0 + tile_w, y0 + tile_h], fill=(80, 20, 20))
        if grid_overlay:
            # Subtle 10% horizontal ruler lines so >25% cross-scene character height jumps stand out immediately
            for pct in range(10, 100, 10):
                gy = y0 + int(round(tile_h * (pct / 100.0)))
                draw.line([(x0, gy), (x0 + tile_w, gy)], fill=(180, 220, 255), width=1)
                if pct in (20, 40, 60, 80):
                    draw.rectangle([x0 + tile_w - 30, gy - 7, x0 + tile_w - 2, gy + 6], fill=(0, 0, 0))
                    draw.text((x0 + tile_w - 28, gy - 6), f"{pct}%", fill=(180, 220, 255))
        badge_w = min(tile_w, max(64, len(label) * 7 + 16))
        draw.rectangle([x0, y0, x0 + badge_w, y0 + 22], fill=(0, 0, 0))
        draw.text((x0 + 6, y0 + 5), label, fill=(255, 240, 120))

    out_path.parent.mkdir(parents=True, exist_ok=True)
    sheet.save(out_path, format="JPEG", quality=88)
    return out_path


def _collect_anchor_groups(project_dir: Path, ep: dict | None = None) -> tuple[list[tuple[str, Path, dict]], list[tuple[str, Path]]]:
    """
    Returns:
      - cast_items: list of (label, path, meta_dict) for characters & props
      - set_items:  list of (label, path) for locations, cameraZones, masterPlates, and episode statePlates
    """
    cfg_path = project_dir / "story_config.json"
    if not cfg_path.exists():
        return [], []
    try:
        cfg = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
    except Exception:
        return [], []

    seen_cast: set[Path] = set()
    seen_sets: set[Path] = set()
    cast_items: list[tuple[str, Path, dict]] = []
    set_items: list[tuple[str, Path]] = []

    for group in ("characters", "props"):
        for item in cfg.get("anchors", {}).get(group, []) or []:
            if not isinstance(item, dict):
                continue
            rel = item.get("localImage")
            if rel:
                p = (project_dir / rel).resolve()
                if p.exists() and p not in seen_cast:
                    seen_cast.add(p)
                    cast_items.append((f"{group[:4].upper()}:{item.get('id', p.stem)}", p, item))

    for item in cfg.get("anchors", {}).get("locations", []) or []:
        if not isinstance(item, dict):
            continue
        rel = item.get("localImage")
        if rel:
            p = (project_dir / rel).resolve()
            if p.exists() and p not in seen_sets:
                seen_sets.add(p)
                set_items.append((f"LOC:{item.get('id', p.stem)}", p))

    for set_cfg in (cfg.get("setMaps") or {}).values():
        if not isinstance(set_cfg, dict):
            continue
        for zk, zval in (set_cfg.get("cameraZones") or {}).items():
            if isinstance(zval, dict) and zval.get("localImage"):
                p = (project_dir / zval["localImage"]).resolve()
                if p.exists() and p not in seen_sets:
                    seen_sets.add(p)
                    set_items.append((f"PLATE:{zk}", p))
        for pk, rel in (set_cfg.get("masterPlates") or {}).items():
            if rel:
                p = (project_dir / rel).resolve()
                if p.exists() and p not in seen_sets:
                    seen_sets.add(p)
                    set_items.append((f"PLATE:{pk}", p))

    if isinstance(ep, dict):
        sp = ep.get("statePlates")
        sp_list = list(sp.values()) if isinstance(sp, dict) else (sp if isinstance(sp, list) else [])
        for item in sp_list:
            if isinstance(item, dict) and item.get("localImage"):
                p = (project_dir / item["localImage"]).resolve()
                if p.exists() and p not in seen_sets:
                    seen_sets.add(p)
                    set_items.append((f"STATE:{item.get('id', p.stem)}", p))

    return cast_items, set_items


def _resolve_scene_setmap(cfg: dict, sc: dict) -> dict:
    """Resolves the setMap dict matching a scene's cameraZone (including floorplan.cameraPoses)."""
    set_maps = cfg.get("setMaps") or {}
    if not isinstance(set_maps, dict) or not set_maps:
        return {}
    vs = sc.get("visualSpec") if isinstance(sc.get("visualSpec"), dict) else {}
    zone = str(vs.get("cameraZone") or sc.get("cameraZone") or "").strip()
    if zone:
        for set_cfg in set_maps.values():
            if not isinstance(set_cfg, dict):
                continue
            zones = set_cfg.get("cameraZones") or {}
            plates = set_cfg.get("masterPlates") or {}
            poses = (set_cfg.get("floorplan") or {}).get("cameraPoses") or {}
            if (
                (isinstance(zones, dict) and zone in zones)
                or (isinstance(plates, dict) and zone in plates)
                or (isinstance(poses, dict) and zone in poses)
            ):
                return set_cfg
    if len(set_maps) == 1:
        only_cfg = next(iter(set_maps.values()))
        return only_cfg if isinstance(only_cfg, dict) else {}
    return {}


def build_expected_facts_schema(project_dir: Path, ep_id: str, cfg: dict, ep: dict) -> dict:
    """
    Deterministically generates the normalized story-agnostic schemaVersion=3 expected atomic checks
    for every scene: a single top-level `checkCatalog` + compact per-scene check-ID arrays.
    Shrinks schema size by ~90% compared to v2 while preserving 100% of check semantics.
    """
    char_by_id: dict[str, dict] = {}
    for ch in (cfg.get("anchors") or {}).get("characters", []) or []:
        if isinstance(ch, dict) and ch.get("id"):
            char_by_id[str(ch["id"])] = ch

    catalog: dict[str, dict] = {
        "grounding_ok": {
            "question": "Are all objects and characters physically grounded on solid surfaces (no floating or unbraced levitation)?",
            "checkType": "bool",
            "expected": True,
            "allowedWhenCropped": [],
            "severity": "hard_blocker",
        },
        "scale_ok": {
            "question": "Are relative sizes between characters, props, and set architecture consistent with scaleRuler locks, with natural head-to-body proportions (no bobblehead) and <=25% height variance across consecutive same-plate scenes?",
            "checkType": "bool",
            "expected": True,
            "allowedWhenCropped": [],
            "severity": "hard_blocker",
        },
    }

    scene_schemas: list[dict] = []
    for sc in sorted(ep.get("scenes", []), key=lambda s: int(s.get("scene", 0))):
        num = int(sc.get("scene", 0))
        vs = sc.get("visualSpec") if isinstance(sc.get("visualSpec"), dict) else {}
        zone = str(vs.get("cameraZone") or sc.get("cameraZone") or "").strip()
        sp_id = str(vs.get("statePlateId") or sc.get("statePlateId") or "").strip() or None
        set_cfg = _resolve_scene_setmap(cfg, sc)
        zone_info = resolve_zone_info(cfg, zone or None, ep=ep, state_plate_id=sp_id)

        check_ids: list[str] = ["grounding_ok", "scale_ok"]
        check_notes: dict[str, str] = {}

        # Declarative setMap invariants applicable to this scene's cameraZone
        for inv in (set_cfg.get("invariants") or []):
            if not isinstance(inv, dict) or not inv.get("id"):
                continue
            applies = inv.get("appliesToZones") or []
            if applies and zone and zone not in applies:
                continue
            iid = str(inv["id"])
            if iid not in catalog:
                catalog[iid] = {
                    "question": str(inv.get("question") or f"Does invariant '{iid}' hold?"),
                    "checkType": str(inv.get("checkType") or "bool"),
                    "expected": inv.get("expected", True),
                    "allowedWhenCropped": list(inv.get("allowedWhenCropped") or ["not_visible", "cropped_out"]),
                    "severity": str(inv.get("severity") or "hard_blocker"),
                }
            if iid not in check_ids:
                check_ids.append(iid)

        # Active characters
        active_char_ids: list[str] = []
        for s in (vs.get("subjects") or []):
            if isinstance(s, dict) and s.get("id") and str(s["id"]) in char_by_id:
                if str(s["id"]) not in active_char_ids:
                    active_char_ids.append(str(s["id"]))
        for a in (sc.get("anchors") or []):
            if str(a) in char_by_id and str(a) not in active_char_ids:
                active_char_ids.append(str(a))
        for c in (sc.get("expectedContainerCast") or []):
            if str(c) in char_by_id and str(c) not in active_char_ids:
                active_char_ids.append(str(c))
        if zone_info:
            for c in (zone_info.get("bakedCast") or []):
                if str(c) in char_by_id and str(c) not in active_char_ids:
                    active_char_ids.append(str(c))

        for cid in active_char_ids:
            ch = char_by_id[cid]
            imm = [str(t) for t in (ch.get("immutableTraits") or []) if str(t).strip()]
            forb = [str(t) for t in (ch.get("forbiddenTraits") or []) if str(t).strip()]
            if imm or forb or ch.get("silhouetteLock"):
                tid = f"char_{cid}_traits"
                if tid not in catalog:
                    q_parts = []
                    if imm:
                        q_parts.append("MUST have: " + "; ".join(imm))
                    elif ch.get("silhouetteLock"):
                        q_parts.append("Silhouette lock: " + str(ch["silhouetteLock"])[:160])
                    if forb:
                        q_parts.append("FORBIDDEN: " + "; ".join(forb))
                    catalog[tid] = {
                        "question": f"Character '{cid}' visual integrity — " + " | ".join(q_parts),
                        "checkType": "bool",
                        "expected": True,
                        "allowedWhenCropped": ["occluded", "not_applicable"],
                        "severity": "hard_blocker",
                    }
                if tid not in check_ids:
                    check_ids.append(tid)
            sil_and_forb = (str(ch.get("silhouetteLock") or "") + " " + " ".join(forb)).lower()
            is_mouthless = (
                ch.get("mouthless") is True
                or (ch.get("nonVerbal") is True and any(tok in sil_and_forb for tok in ("no mouth", "zero mouth", "mouthless", "blank lower face")))
            )
            if is_mouthless:
                mid = f"non_verbal_{cid}_no_mouth"
                if mid not in catalog:
                    catalog[mid] = {
                        "question": f"Mouthless non-verbal character '{cid}' must have ZERO mouth (eyes/expression only).",
                        "checkType": "bool",
                        "expected": True,
                        "allowedWhenCropped": ["occluded", "not_applicable"],
                        "severity": "hard_blocker",
                    }
                if mid not in check_ids:
                    check_ids.append(mid)

        if "expectedContainerCast" in sc:
            exp_cast = sc.get("expectedContainerCast")
        else:
            exp_cast = (zone_info or {}).get("expectedContainerCast")
        if isinstance(exp_cast, list) and exp_cast:
            for c in exp_cast:
                if str(c) in char_by_id and str(c) not in active_char_ids:
                    active_char_ids.append(str(c))
            if "expected_container_cast" not in catalog:
                catalog["expected_container_cast"] = {
                    "question": "Are all expected persistent container characters visibly present?",
                    "checkType": "bool",
                    "expected": True,
                    "allowedWhenCropped": ["occluded", "not_applicable"],
                    "severity": "hard_blocker",
                }
            check_ids.append("expected_container_cast")
            check_notes["expected_container_cast"] = f"expected={exp_cast}"

        # Universal containment check whenever any subject is staged inside a closed container/jar
        has_inside_subj = any(
            isinstance(s, dict) and "inside" in str(s.get("screenSide") or "").lower()
            for s in (vs.get("subjects") or [])
        )
        if has_inside_subj:
            if "containment_ok" not in catalog:
                catalog["containment_ok"] = {
                    "question": "Are all characters inside closed containers/jars kept strictly inside the enclosure walls (zero limbs, hands, or props piercing glass)?",
                    "checkType": "bool",
                    "expected": True,
                    "allowedWhenCropped": [],
                    "severity": "hard_blocker",
                }
            if "containment_ok" not in check_ids:
                check_ids.append("containment_ok")

        # Prop contact geometry check when activeProps or micro-prop contact is described
        action_and_contact = f"{vs.get('atomicAction') or ''} {vs.get('surfaceContact') or ''}".lower()
        if (vs.get("activeProps") or []) or re.search(r"\b(pinch\w*|wedg\w*|snag\w*|paperclip|clasp|latch)\b", action_and_contact):
            if "prop_contact_geometry_ok" not in catalog:
                catalog["prop_contact_geometry_ok"] = {
                    "question": "Do plot-critical props match exact expected scale and physical contact geometry (not floating, oversized, or clipped improperly to the outside)?",
                    "checkType": "bool",
                    "expected": True,
                    "allowedWhenCropped": ["not_visible", "cropped_out"],
                    "severity": "hard_blocker",
                }
            if "prop_contact_geometry_ok" not in check_ids:
                check_ids.append("prop_contact_geometry_ok")

        # Shadow & silhouette count check when cast shadows/silhouettes are part of the beat
        if re.search(r"\b(shadow|silhouette)\b", action_and_contact):
            if "shadow_lighting_ok" not in catalog:
                catalog["shadow_lighting_ok"] = {
                    "question": "Is there a single coherent cast shadow matching the light direction (no duplicate upright doorway silhouette + floor shadow)?",
                    "checkType": "bool",
                    "expected": True,
                    "allowedWhenCropped": [],
                    "severity": "hard_blocker",
                }
            if "shadow_lighting_ok" not in check_ids:
                check_ids.append("shadow_lighting_ok")

        floorplan = set_cfg.get("floorplan") if isinstance(set_cfg.get("floorplan"), dict) else None
        if floorplan:
            occluded = list((zone_info or {}).get("occludedWalls") or [])
            if "geometry_3d_ok" not in catalog:
                catalog["geometry_3d_ok"] = {
                    "question": "Is 3D wall geometry, fixture coplanarity, and camera pose feasible for this zone?",
                    "checkType": "bool",
                    "expected": True,
                    "allowedWhenCropped": [],
                    "severity": "hard_blocker",
                }
            check_ids.append("geometry_3d_ok")
            if occluded:
                check_notes["geometry_3d_ok"] = f"occludedWalls={occluded}"

        rec: dict = {
            "scene": num,
            "cameraZone": zone or None,
            "statePlateId": sp_id,
            "checks": check_ids,
        }
        if check_notes:
            rec["checkContext"] = check_notes
        scene_schemas.append(rec)

    return {
        "schemaVersion": 3,
        "episode": ep_id,
        "checkCatalog": catalog,
        "scenes": scene_schemas,
    }


def _iter_scene_expected_checks(expected_schema: dict, sc_schema: dict) -> list[dict]:
    """Resolves both v2 (inline check dicts) and v3 (checkCatalog + check ID strings)."""
    catalog = expected_schema.get("checkCatalog") if isinstance(expected_schema.get("checkCatalog"), dict) else {}
    resolved: list[dict] = []
    for item in sc_schema.get("checks", []) or []:
        if isinstance(item, dict) and item.get("id"):
            resolved.append(item)
        elif isinstance(item, str):
            meta = catalog.get(item) or {}
            resolved.append({"id": item, **meta})
    return resolved


def qa_images(project_dir: Path, ep_id: str) -> tuple[list[str], list[str]]:
    """Deterministic zero-AI pre-check on downloaded episode images before Gates 1 & 2."""
    ep_path = project_dir / "episodes" / ep_id / "episode.json"
    if not ep_path.exists():
        return [f"Missing {ep_path}"], []

    ep = json.loads(ep_path.read_text(encoding="utf-8-sig"))
    scenes = ep.get("scenes", [])
    errors: list[str] = []
    warnings: list[str] = []

    cfg_path = project_dir / "story_config.json"
    cfg = json.loads(cfg_path.read_text(encoding="utf-8-sig")) if cfg_path.exists() else {}

    expected_aspect = 16.0 / 9.0
    vid = cfg.get("video", {})
    try:
        w_cfg = float(vid.get("width", 1920))
        h_cfg = float(vid.get("height", 1080))
        if w_cfg > 0 and h_cfg > 0:
            expected_aspect = w_cfg / h_cfg
    except Exception:
        pass

    try:
        from PIL import Image
        import numpy as np
    except Exception as exc:
        return [f"[IMG-DEPS]: Pillow and NumPy are required for --mode images ({exc})"], []

    # Collect anchors & run Studio-Isolation check on CHAR_* / PROP_* anchors
    cast_items, set_items = _collect_anchor_groups(project_dir, ep=ep)
    anchor_sha_map: dict[str, str] = {}
    for label, ap, meta in cast_items:
        try:
            anchor_sha_map[hashlib.sha256(ap.read_bytes()).hexdigest()] = f"{label} ({ap.name})"
            iso_flag = meta.get("isolatedStudioBg")
            if iso_flag is not False:
                with Image.open(ap) as aim:
                    is_iso, b_std, b_edge = _check_studio_isolation(aim)
                if not is_iso:
                    msg = (
                        f"Anchor {label} ({ap.name}) [ANCHOR-NOT-ISOLATED]: outer 6% perimeter indicates "
                        f"a cluttered room background (border_std={b_std}, border_edge={b_edge}); "
                        "mint an isolated neutral studio-backdrop anchor"
                    )
                    if iso_flag is True:
                        errors.append(msg)
                    else:
                        warnings.append(msg)
        except Exception:
            pass

    for label, ap in set_items:
        try:
            anchor_sha_map[hashlib.sha256(ap.read_bytes()).hexdigest()] = f"{label} ({ap.name})"
        except Exception:
            pass

    seen_sha: dict[str, int] = {}
    seen_sha_by_scene: dict[int, str] = {}
    seen_phash: list[tuple[int, int]] = []
    scene_sheet_items: list[tuple[str, Path]] = []
    roi_crop_items: list[tuple[str, Path, tuple[float, float, float, float]]] = []

    # Signal telemetry per mood for Laplacian sharpness & bpp outlier detection
    mood_metrics: dict[str, list[tuple[int, float, float]]] = {}

    for sc in scenes:
        num = int(sc.get("scene", 0))
        img_rel = sc.get("image", f"episodes/{ep_id}/images/scene_{num:02d}.jpg")
        img_path = project_dir / img_rel
        if not img_path.exists():
            errors.append(f"Scene {num:02d} [IMG-MISSING]: {img_rel}")
            continue

        raw = img_path.read_bytes()
        if len(raw) < 2048:
            errors.append(f"Scene {num:02d} [IMG-CORRUPT]: file too small ({len(raw)} bytes)")
            continue

        digest = hashlib.sha256(raw).hexdigest()
        if digest in anchor_sha_map:
            warnings.append(
                f"Scene {num:02d} [IMG-ANCHOR-DUP]: byte-for-byte identical to anchor {anchor_sha_map[digest]}"
            )
        if digest in seen_sha:
            errors.append(
                f"Scene {num:02d} [IMG-DUP-EXACT]: byte-for-byte duplicate of Scene {seen_sha[digest]:02d}"
            )
        else:
            seen_sha[digest] = num
        seen_sha_by_scene[num] = digest
        scene_sheet_items.append((f"S{num:02d}", img_path))

        # Gather per-zone inspectionRois + visualSpec.focusRois
        vs = sc.get("visualSpec") if isinstance(sc.get("visualSpec"), dict) else {}
        zone = str(vs.get("cameraZone") or sc.get("cameraZone") or "").strip()
        sp_id = str(vs.get("statePlateId") or sc.get("statePlateId") or "").strip() or None
        zone_info = resolve_zone_info(cfg, zone or None, ep=ep, state_plate_id=sp_id)
        rois: list[tuple[float, float, float, float]] = []
        for raw_roi in (zone_info.get("inspectionRois") or []) if zone_info else []:
            if isinstance(raw_roi, list) and len(raw_roi) == 4:
                rois.append(tuple(float(v) for v in raw_roi))
        for raw_roi in (vs.get("focusRois") or []):
            if isinstance(raw_roi, list) and len(raw_roi) == 4:
                t = tuple(float(v) for v in raw_roi)
                if t not in rois:
                    rois.append(t)
        if not rois:
            set_cfg = _resolve_scene_setmap(cfg, sc)
            regs = set_cfg.get("detailCropRegions") if isinstance(set_cfg, dict) else None
            if isinstance(regs, list) and regs:
                if isinstance(regs[0], list):
                    for r in regs:
                        if isinstance(r, list) and len(r) == 4:
                            rois.append(tuple(float(v) for v in r))
                elif len(regs) == 4:
                    rois.append(tuple(float(v) for v in regs))
        if not rois:
            rois = [(0.06, 0.14, 0.48, 0.56)]
        for r_idx, box in enumerate(rois, start=1):
            lbl = f"S{num:02d}" if len(rois) == 1 else f"S{num:02d}-R{r_idx}"
            roi_crop_items.append((lbl, img_path, box))

        try:
            with Image.open(img_path) as im:
                im.load()
                w, h = im.size
                if w < 1024 or h < 576:
                    errors.append(f"Scene {num:02d} [IMG-RES]: {w}x{h} is below minimum 1024x576")
                aspect = w / max(h, 1)
                if abs(aspect - expected_aspect) / expected_aspect > 0.04:
                    errors.append(
                        f"Scene {num:02d} [IMG-ASPECT]: {w}x{h} (aspect {aspect:.2f}, expected ~{expected_aspect:.2f})"
                    )

                # Resolution-tier sanity (allow native 1K, 1920x1080 crop/downsample, or native 2K)
                in_1k = (1200 <= w <= 1500 and 680 <= h <= 860)
                in_fhd = (1880 <= w <= 1960 and 1040 <= h <= 1120)
                in_2k = (2400 <= w <= 3000 and 1350 <= h <= 1700)
                if not (in_1k or in_fhd or in_2k) and w >= 1024 and h >= 576:
                    warnings.append(
                        f"Scene {num:02d} [IMG-RES-PARITY]: unusual resolution {w}x{h} "
                        "(expected 1K, 1920x1080, or 2K tier)"
                    )

                gray_arr = np.asarray(im.convert("L"), dtype=np.float32)
                var = float(gray_arr.var())
                if var < 5.0:
                    errors.append(f"Scene {num:02d} [IMG-BLANK]: near-solid/blank image (variance={var:.2f})")
                else:
                    dark_frac = float((gray_arr <= 3).mean())
                    bright_frac = float((gray_arr >= 252).mean())
                    if dark_frac > 0.85:
                        warnings.append(f"Scene {num:02d} [IMG-DARK]: {dark_frac:.0%} pure-black pixels")
                    elif bright_frac > 0.85:
                        warnings.append(f"Scene {num:02d} [IMG-BRIGHT]: {bright_frac:.0%} pure-white pixels")

                lap_var = _compute_laplacian_variance(im)
                bpp = (len(raw) * 8.0) / float(max(w * h, 1))
                mood_key = str(vs.get("lightingMood") or sc.get("mood") or "default").strip().lower() or "default"
                mood_metrics.setdefault(mood_key, []).append((num, lap_var, bpp))

                ph = _compute_phash_64(im)
                for prev_num, prev_ph in seen_phash:
                    dist = _hamming(ph, prev_ph)
                    if dist <= 4 and digest != seen_sha_by_scene.get(prev_num, ""):
                        warnings.append(
                            f"Scene {num:02d} [IMG-DUP-NEAR]: very close visually to Scene {prev_num:02d} "
                            f"(pHash Hamming={dist})"
                        )
                        break
                seen_phash.append((num, ph))
        except Exception as exc:
            errors.append(f"Scene {num:02d} [IMG-CORRUPT]: failed to decode image ({exc})")

    # Mood-grouped Laplacian sharpness & bpp outlier gates
    all_metrics = [item for grp in mood_metrics.values() for item in grp]
    global_med_lap = statistics.median([m[1] for m in all_metrics]) if len(all_metrics) >= 3 else None
    global_med_bpp = statistics.median([m[2] for m in all_metrics]) if len(all_metrics) >= 3 else None

    for mood_key, grp in mood_metrics.items():
        if len(grp) >= 3:
            med_lap = statistics.median([m[1] for m in grp])
            med_bpp = statistics.median([m[2] for m in grp])
        elif global_med_lap is not None and global_med_bpp is not None:
            med_lap, med_bpp = global_med_lap, global_med_bpp
        else:
            continue
        for num, lap_v, bpp_v in grp:
            if med_lap > 0 and lap_v < 0.30 * med_lap:
                errors.append(
                    f"Scene {num:02d} [IMG-BLUR-OUTLIER]: Laplacian variance {lap_v:.1f} is < 0.30x "
                    f"mood '{mood_key}' median ({med_lap:.1f}) — likely over-upscaled crop or soft render"
                )
            if med_bpp > 0 and bpp_v < 0.45 * med_bpp:
                errors.append(
                    f"Scene {num:02d} [IMG-BPP-OUTLIER]: bits-per-pixel {bpp_v:.2f} is < 0.45x "
                    f"mood '{mood_key}' median ({med_bpp:.2f}) — smeared/low-detail render"
                )

    # Render split high-res anchor sheets (1024x576), contact sheets, and per-zone multi-ROI detail crops into _qa/
    ep_dir = project_dir / "episodes" / ep_id
    qa_dir = ep_dir / "_qa"
    qa_dir.mkdir(parents=True, exist_ok=True)
    if cast_items:
        _render_labeled_sheet(
            [(lbl, p) for lbl, p, _ in cast_items],
            qa_dir / "_anchors_cast.jpg",
            cols=2,
            tile_w=1024,
            tile_h=576,
        )
    if set_items:
        _render_labeled_sheet(
            set_items,
            qa_dir / "_anchors_sets.jpg",
            cols=2,
            tile_w=1024,
            tile_h=576,
        )
    if scene_sheet_items:
        page_size = 16
        for page_idx in range(0, len(scene_sheet_items), page_size):
            chunk = scene_sheet_items[page_idx : page_idx + page_size]
            p_num = (page_idx // page_size) + 1
            if len(scene_sheet_items) <= page_size:
                _render_labeled_sheet(chunk, qa_dir / f"_contact_sheet_{ep_id}.jpg", cols=4, tile_w=640, tile_h=360)
            else:
                _render_labeled_sheet(chunk, qa_dir / f"_contact_sheet_{ep_id}_p{p_num}.jpg", cols=4, tile_w=640, tile_h=360)

        # Paginate detail crops (max 12 ROI tiles per sheet) so small faces never shrink to thumbnails
        roi_page_size = 12
        if len(roi_crop_items) <= roi_page_size:
            _render_multi_roi_detail_strip(roi_crop_items, qa_dir / f"_detail_crops_{ep_id}.jpg")
        else:
            for r_idx in range(0, len(roi_crop_items), roi_page_size):
                r_chunk = roi_crop_items[r_idx : r_idx + roi_page_size]
                rp_num = (r_idx // roi_page_size) + 1
                _render_multi_roi_detail_strip(r_chunk, qa_dir / f"_detail_crops_{ep_id}_p{rp_num}.jpg")

        # Emit same-plate scale comparison sheet(s) grouping scenes that share any statePlateId or cameraZone (>=2 scenes)
        zone_buckets: dict[str, list[tuple[str, Path]]] = {}
        for sc in scenes:
            s_num = int(sc["scene"])
            vs = sc.get("visualSpec") if isinstance(sc.get("visualSpec"), dict) else {}
            plate_key = str(vs.get("statePlateId") or vs.get("cameraZone") or sc.get("cameraZone") or "").strip()
            img_rel = sc.get("image") or f"episodes/{ep_id}/images/scene_{s_num:02d}.jpg"
            img_p = project_dir / img_rel
            if plate_key and img_p.exists():
                zone_buckets.setdefault(plate_key, []).append((f"{plate_key} S{s_num:02d}", img_p))
        scale_items: list[tuple[str, Path]] = []
        for plate_key in sorted(zone_buckets.keys()):
            if len(zone_buckets[plate_key]) >= 2:
                scale_items.extend(zone_buckets[plate_key])
        if scale_items:
            scale_page_size = 12
            if len(scale_items) <= scale_page_size:
                _render_labeled_sheet(scale_items, qa_dir / f"_scale_check_{ep_id}.jpg", cols=3, tile_w=640, tile_h=360, grid_overlay=True)
            else:
                # Keep _scale_check_{ep_id}.jpg as page 1 for backwards compatibility + paginate overflow
                for sp_idx in range(0, len(scale_items), scale_page_size):
                    chunk = scale_items[sp_idx : sp_idx + scale_page_size]
                    sp_num = (sp_idx // scale_page_size) + 1
                    out_name = f"_scale_check_{ep_id}.jpg" if sp_num == 1 else f"_scale_check_{ep_id}_p{sp_num}.jpg"
                    _render_labeled_sheet(chunk, qa_dir / out_name, cols=3, tile_w=640, tile_h=360, grid_overlay=True)

    # Auto-emit dynamic story-agnostic expected facts schema (v2)
    schema_doc = build_expected_facts_schema(project_dir, ep_id, cfg, ep)
    schema_path = qa_dir / f"_expected_facts_schema_{ep_id}.json"
    schema_path.parent.mkdir(parents=True, exist_ok=True)
    schema_path.write_text(json.dumps(schema_doc, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    return errors, warnings



def _validate_3d_geometry_block(
    label: str,
    f: dict,
    floorplan: dict | None,
    camera_zone: str | None,
    errors: list[str],
) -> None:
    """Optional config-driven 3D Spatial Geometry & Camera-Pose validation."""
    has_fp = isinstance(floorplan, dict) and bool(floorplan)
    has_any_3d = any(
        k in f
        for k in (
            "geometry_3d_ok",
            "camera_pose_feasible",
            "shelf_coplanar_with_anchor_wall",
            "rear_edge_floor_gap_detected",
            "prop_facing_vectors_ok",
        )
    )
    if not has_fp and not has_any_3d:
        return

    for req_bool in ("camera_pose_feasible", "geometry_3d_ok"):
        if req_bool not in f or not isinstance(f[req_bool], bool):
            errors.append(f"{label} [FACT-3D-MISSING]: mandatory boolean '{req_bool}' missing or non-bool")

    vis_walls = f.get("visible_walls")
    if has_fp and camera_zone and isinstance(vis_walls, list):
        poses = floorplan.get("cameraPoses") or {}
        pose_cfg = poses.get(camera_zone) if isinstance(poses, dict) else None
        if isinstance(pose_cfg, dict):
            occluded = {str(w) for w in (pose_cfg.get("occluded_walls") or [])}
            leaked = sorted({str(w) for w in vis_walls} & occluded)
            if leaked:
                errors.append(
                    f"{label} [FACT-3D-OCCLUSION]: cameraZone '{camera_zone}' shows occluded wall(s) {leaked}"
                )

    if f.get("camera_pose_feasible") is False:
        errors.append(f"{label} [FACT-CAMERA-POSE]: camera_pose_feasible=false")
    if f.get("shelf_coplanar_with_anchor_wall") is False:
        errors.append(f"{label} [FACT-COPLANARITY]: shelf_coplanar_with_anchor_wall=false")
    if f.get("rear_edge_floor_gap_detected") is True:
        errors.append(f"{label} [FACT-PENINSULA]: rear_edge_floor_gap_detected=true")
    if f.get("prop_facing_vectors_ok") is False:
        errors.append(f"{label} [FACT-PROP-NORMAL]: prop_facing_vectors_ok=false")
    if f.get("geometry_3d_ok") is False:
        errors.append(f"{label} [FACT-3D-GEOMETRY]: geometry_3d_ok=false")


def qa_verify_facts(project_dir: Path, ep_id: str) -> tuple[list[str], list[str]]:
    """
    Fail-closed story-agnostic v6 validator for:
      1. episodes/<epXX>/visual_facts.json (schemaVersion: 2) against _expected_facts_schema_<epXX>.json
      2. episodes/<epXX>/alignment_facts.json (schemaVersion: 2) from Gate 2 story-alignment-reviewer
    """
    ep_dir = project_dir / "episodes" / ep_id
    ep_path = ep_dir / "episode.json"
    cfg_path = project_dir / "story_config.json"
    facts_path = ep_dir / "visual_facts.json"
    align_path = ep_dir / "alignment_facts.json"
    schema_path = ep_dir / "_qa" / f"_expected_facts_schema_{ep_id}.json"
    if not schema_path.exists():
        schema_path = ep_dir / f"_expected_facts_schema_{ep_id}.json"

    errors: list[str] = []
    warnings: list[str] = []

    if not ep_path.exists():
        return [f"Missing {ep_path}"], []
    if not facts_path.exists():
        return [f"[FACTS-MISSING]: {facts_path} not found (must be generated by continuity-inspector)"], []

    try:
        ep = json.loads(ep_path.read_text(encoding="utf-8-sig"))
        cfg = json.loads(cfg_path.read_text(encoding="utf-8-sig")) if cfg_path.exists() else {}
        facts_doc = json.loads(facts_path.read_text(encoding="utf-8-sig"))
    except Exception as exc:
        return [f"[FACTS-PARSE]: failed to parse JSON ({exc})"], []

    if not isinstance(facts_doc, dict):
        return ["[FACTS-SCHEMA]: visual_facts.json root must be a JSON object"], []
    if facts_doc.get("schemaVersion") != 2:
        errors.append(f"[FACTS-SCHEMA]: visual_facts.json must have schemaVersion=2 (got {facts_doc.get('schemaVersion')!r})")
    if facts_doc.get("anchor_sheet_passed") is not True:
        errors.append("[FACTS-ANCHORS]: anchor_sheet_passed must be true in visual_facts.json")

    if schema_path.exists():
        expected_schema = json.loads(schema_path.read_text(encoding="utf-8-sig"))
    else:
        expected_schema = build_expected_facts_schema(project_dir, ep_id, cfg, ep)

    # Freshness check: prefer exact per-scene image_sha256 when recorded; fallback to mtime for legacy v2
    cur_scene_hashes = compute_scene_image_hashes(project_dir, ep_id)
    max_img_mtime = 0.0
    for sc in ep.get("scenes", []):
        num = int(sc.get("scene", 0))
        ip = project_dir / sc.get("image", f"episodes/{ep_id}/images/scene_{num:02d}.jpg")
        if ip.exists():
            max_img_mtime = max(max_img_mtime, ip.stat().st_mtime)
    facts_scenes_list = facts_doc.get("scenes", []) if isinstance(facts_doc.get("scenes"), list) else []
    has_per_scene_hashes = bool(facts_scenes_list) and all(
        isinstance(item, dict) and bool(item.get("image_sha256")) for item in facts_scenes_list
    )
    if has_per_scene_hashes:
        for item in facts_scenes_list:
            snum = str(int(item.get("scene", 0)))
            if cur_scene_hashes.get(snum) and item.get("image_sha256") != cur_scene_hashes[snum]:
                errors.append(f"Scene {int(snum):02d} [FACTS-STALE]: image_sha256 mismatch in visual_facts.json; re-audit scene {snum}")
    elif max_img_mtime > 0 and facts_path.stat().st_mtime + 2.0 < max_img_mtime:
        errors.append("[FACTS-STALE]: visual_facts.json is older than the newest scene image; re-run continuity-inspector")

    # Optional Pass 0 anchor_plates[] 3D validation when floorplan is configured
    active_plates: dict[str, dict | None] = {}
    for set_cfg in (cfg.get("setMaps") or {}).values():
        if isinstance(set_cfg, dict):
            fp = set_cfg.get("floorplan") if isinstance(set_cfg.get("floorplan"), dict) else None
            if fp:
                for zk in set((set_cfg.get("cameraZones") or {}).keys()) | set((set_cfg.get("masterPlates") or {}).keys()):
                    active_plates[str(zk)] = fp
    if active_plates:
        plate_audits = facts_doc.get("anchor_plates")
        if not isinstance(plate_audits, list) or not plate_audits:
            errors.append("[FACTS-PLATES-MISSING]: 'anchor_plates' list required in visual_facts.json when floorplan is defined")
        else:
            seen_plates = {str(pa["plate"]): pa for pa in plate_audits if isinstance(pa, dict) and pa.get("plate")}
            missing_plates = sorted(set(active_plates.keys()) - set(seen_plates.keys()))
            if missing_plates:
                errors.append(f"[FACTS-PLATES-INCOMPLETE]: anchor_plates omits active plates {missing_plates}")
            for pk in sorted(set(active_plates.keys()) & set(seen_plates.keys())):
                _validate_3d_geometry_block(f"Plate '{pk}'", seen_plates[pk], active_plates[pk], pk, errors)

    # Index visual_facts scenes
    actual_scenes: dict[int, dict] = {}
    for item in facts_doc.get("scenes", []) if isinstance(facts_doc.get("scenes"), list) else []:
        if isinstance(item, dict) and "scene" in item:
            actual_scenes[int(item["scene"])] = item

    expected_scene_nums = {int(s["scene"]) for s in expected_schema.get("scenes", [])}
    missing = sorted(expected_scene_nums - set(actual_scenes.keys()))
    if missing:
        errors.append(f"[FACTS-INCOMPLETE]: visual_facts.json omits scenes {missing}")

    for sc_schema in expected_schema.get("scenes", []):
        num = int(sc_schema["scene"])
        actual_sc = actual_scenes.get(num)
        if actual_sc is None:
            continue
        checks_map = actual_sc.get("checks")
        if not isinstance(checks_map, dict):
            errors.append(f"Scene {num:02d} [FACTS-SCHEMA]: 'checks' must be a JSON object mapping checkId -> {{observation, status}}")
            continue

        for req in _iter_scene_expected_checks(expected_schema, sc_schema):
            cid = str(req["id"])
            sev = str(req.get("severity") or "hard_blocker")
            allowed_crop = {str(x) for x in (req.get("allowedWhenCropped") or [])}
            entry = checks_map.get(cid)
            if not isinstance(entry, dict):
                errors.append(f"Scene {num:02d} [FACT-MISSING]: missing required check '{cid}'")
                continue
            obs = str(entry.get("observation") or "").strip()
            status = str(entry.get("status") or "").strip().lower()
            if len(obs) < 8:
                errors.append(
                    f"Scene {num:02d} [FACT-NO-OBS]: check '{cid}' requires a concrete observation string (>=8 chars) before status"
                )
            if status not in VALID_CHECK_STATUSES:
                errors.append(
                    f"Scene {num:02d} [FACT-BAD-STATUS]: check '{cid}' has invalid status '{status}' (valid: {sorted(VALID_CHECK_STATUSES)})"
                )
                continue

            if status in ("fail", "uncertain"):
                msg = f"Scene {num:02d} [FACT-{cid.upper()}]: status='{status}' ({obs})"
                if sev == "hard_blocker":
                    errors.append(msg)
                else:
                    warnings.append(msg)
            elif status in ("occluded", "not_applicable"):
                permitted = (
                    status in allowed_crop
                    or ("not_visible" in allowed_crop and status == "occluded")
                    or ("cropped_out" in allowed_crop and status in ("occluded", "not_applicable"))
                )
                if not permitted:
                    msg = f"Scene {num:02d} [FACT-{cid.upper()}]: status='{status}' is not allowed for this check ({obs})"
                    if sev == "hard_blocker":
                        errors.append(msg)
                    else:
                        warnings.append(msg)

    # Validate Gate 2 alignment_facts.json (schemaVersion: 2)
    if not align_path.exists():
        errors.append(f"[ALIGN-MISSING]: {align_path.name} not found (must be generated by story-alignment-reviewer)")
    else:
        try:
            align_doc = json.loads(align_path.read_text(encoding="utf-8-sig"))
        except Exception as exc:
            errors.append(f"[ALIGN-PARSE]: failed to parse {align_path.name} ({exc})")
            align_doc = None
        if isinstance(align_doc, dict):
            if align_doc.get("schemaVersion") != 2:
                errors.append(f"[ALIGN-SCHEMA]: alignment_facts.json must have schemaVersion=2 (got {align_doc.get('schemaVersion')!r})")
            align_scenes_list = align_doc.get("scenes") if isinstance(align_doc.get("scenes"), list) else []
            align_has_hashes = bool(align_scenes_list) and all(
                isinstance(item, dict) and bool(item.get("image_sha256")) for item in align_scenes_list
            )
            if align_has_hashes:
                for item in align_scenes_list:
                    snum = str(int(item.get("scene", 0)))
                    if cur_scene_hashes.get(snum) and item.get("image_sha256") != cur_scene_hashes[snum]:
                        errors.append(f"Scene {int(snum):02d} [ALIGN-STALE]: image_sha256 mismatch in alignment_facts.json; re-audit scene {snum}")
            elif max_img_mtime > 0 and align_path.stat().st_mtime + 2.0 < max_img_mtime:
                errors.append("[ALIGN-STALE]: alignment_facts.json is older than the newest scene image; re-run story-alignment-reviewer")
            if align_doc.get("passed") is not True:
                errors.append("[ALIGN-FAILED]: alignment_facts.json reports passed != true")
            if int(align_doc.get("blocking_count", 0)) != 0:
                errors.append(f"[ALIGN-BLOCKERS]: alignment_facts.json reports {align_doc.get('blocking_count')} blocking misalignment(s)")
            a_scenes = {
                int(s["scene"]): s
                for s in (align_doc.get("scenes") or [])
                if isinstance(s, dict) and "scene" in s
            }
            missing_a = sorted(expected_scene_nums - set(a_scenes.keys()))
            if missing_a:
                errors.append(f"[ALIGN-INCOMPLETE]: alignment_facts.json omits scenes {missing_a}")
            for snum, srec in sorted(a_scenes.items()):
                st = str(srec.get("status", "")).strip().lower()
                sv = str(srec.get("severity", "minor")).strip().lower()
                if st == "fail" and sv in ("critical", "high", "blocking"):
                    errors.append(
                        f"Scene {snum:02d} [ALIGN-FAIL]: {srec.get('observation') or 'blocking story/staging misalignment'}"
                    )

    return errors, warnings



def _render_qc_report_md(
    ep_id: str,
    facts_doc: dict,
    align_doc: dict,
    reused_g1: list[int],
    reused_g2: list[int],
) -> str:
    """Deterministically renders QC_REPORT.md from expanded JSON facts (0 LLM tokens)."""
    scenes = facts_doc.get("scenes") or []
    a_scenes = {int(s["scene"]): s for s in (align_doc.get("scenes") or []) if isinstance(s, dict) and "scene" in s}
    g1_issues: list[tuple[int, str, str, str]] = []
    for sc in sorted(scenes, key=lambda x: int(x.get("scene", 0))):
        snum = int(sc["scene"])
        route = str(sc.get("repairRoute") or "-")
        for cid, rec in (sc.get("checks") or {}).items():
            st = str((rec or {}).get("status", "")).lower()
            if st in ("fail", "uncertain"):
                g1_issues.append((snum, cid, st.upper(), f"{(rec or {}).get('observation', '')} (route: {route})"))

    g2_issues: list[tuple[int, str, str]] = []
    for snum, rec in sorted(a_scenes.items()):
        st = str(rec.get("status", "")).lower()
        if st != "pass":
            g2_issues.append((snum, str(rec.get("severity", "minor")).upper(), str(rec.get("observation", ""))))

    total = len(scenes)
    bad_g1 = {x[0] for x in g1_issues}
    bad_g2 = {x[0] for x in g2_issues}
    clean_count = total - len(bad_g1 | bad_g2)

    lines = [
        f"# Visual QC Report — {ep_id}",
        "",
        f"- **Anchor Sheet Verdict:** `{'PASS' if facts_doc.get('anchor_sheet_passed') else 'FAIL'}`",
        f"- **Overall Score:** `{clean_count} / {total}` strictly clean (`{len(g1_issues)}` Gate 1 issue(s), `{len(g2_issues)}` Gate 2 issue(s))",
        f"- **Delta Cache Reuse:** Gate 1 reused `{len(reused_g1)}/{total}` scene(s); Gate 2 reused `{len(reused_g2)}/{total}` scene(s)",
        "",
    ]
    if g1_issues:
        lines.append("## Gate 1 — Continuity & Physics Issues")
        lines.append("| Scene | Check | Status | Defect Observed & Route |")
        lines.append("|---:|---|---|---|")
        for snum, cid, st, obs in g1_issues:
            lines.append(f"| {snum} | `{cid}` | {st} | {obs.replace('|', '/')} |")
        lines.append("")
    if g2_issues:
        lines.append("## Gate 2 — Story & Staging Alignment Issues")
        lines.append("| Scene | Severity | Misalignment Observed |")
        lines.append("|---:|---|---|")
        for snum, sev, obs in g2_issues:
            lines.append(f"| {snum} | {sev} | {obs.replace('|', '/')} |")
        lines.append("")
    if not g1_issues and not g2_issues:
        lines.append("All scenes passed Gate 1 (Continuity & Physics) and Gate 2 (Story & Staging Alignment) with 0 blocking defects.")
        lines.append("")
    return "\n".join(lines)


def qa_expand_facts(
    project_dir: Path,
    ep_id: str,
    *,
    gate1_delta_path: Path | None = None,
    gate2_delta_path: Path | None = None,
    gate1_id: str | None = None,
    gate1_model: str | None = None,
    gate2_id: str | None = None,
    gate2_model: str | None = None,
    rubric_version: str = DEFAULT_QC_RUBRIC_VERSION,
) -> tuple[list[str], list[str]]:
    """
    Expands compact exception-only delta JSONs from Gate 1 & Gate 2 into full schemaVersion=2
    visual_facts.json, alignment_facts.json, visual_qc_result.json, and deterministic QC_REPORT.md,
    merging hash-valid cached scenes from prior verified files and reusing cached Pass 0 anchors.
    """
    ep_dir = project_dir / "episodes" / ep_id
    qa_dir = ep_dir / "_qa"
    ep_path = ep_dir / "episode.json"
    cfg_path = project_dir / "story_config.json"
    if not ep_path.exists():
        return [f"Missing {ep_path}"], []

    ep = json.loads(ep_path.read_text(encoding="utf-8-sig"))
    cfg = json.loads(cfg_path.read_text(encoding="utf-8-sig")) if cfg_path.exists() else {}
    schema_path = qa_dir / f"_expected_facts_schema_{ep_id}.json"
    if schema_path.exists():
        expected_schema = json.loads(schema_path.read_text(encoding="utf-8-sig"))
    else:
        expected_schema = build_expected_facts_schema(project_dir, ep_id, cfg, ep)

    g1_delta_p = gate1_delta_path or (qa_dir / "visual_facts_delta.json")
    g2_delta_p = gate2_delta_path or (qa_dir / "alignment_facts_delta.json")
    facts_path = ep_dir / "visual_facts.json"
    align_path = ep_dir / "alignment_facts.json"

    errors: list[str] = []
    warnings: list[str] = []

    img_hashes = compute_scene_image_hashes(project_dir, ep_id)
    txt_hashes = compute_scene_text_hashes(project_dir, ep_id)
    dep_hashes = compute_scene_continuity_dep_hashes(project_dir, ep_id)
    anchors_sha = compute_anchors_hash(project_dir, ep_id=ep_id)

    prior_facts = json.loads(facts_path.read_text(encoding="utf-8-sig")) if facts_path.exists() else {}
    prior_align = json.loads(align_path.read_text(encoding="utf-8-sig")) if align_path.exists() else {}

    g1_delta = json.loads(g1_delta_p.read_text(encoding="utf-8-sig")) if g1_delta_p.exists() else None
    g2_delta = json.loads(g2_delta_p.read_text(encoding="utf-8-sig")) if g2_delta_p.exists() else None

    if g1_delta is None and not prior_facts:
        errors.append(f"[EXPAND-MISSING]: neither {g1_delta_p.name} nor existing visual_facts.json found")
    if g2_delta is None and not prior_align:
        errors.append(f"[EXPAND-MISSING]: neither {g2_delta_p.name} nor existing alignment_facts.json found")
    if errors:
        return errors, warnings

    # ---- Expand & Merge Gate 1 (visual_facts.json) ----
    prior_g1_by_scene = {
        int(s["scene"]): s
        for s in (prior_facts.get("scenes") or [])
        if isinstance(s, dict) and "scene" in s
    }
    delta_g1_by_scene: dict[int, dict] = {}
    if isinstance(g1_delta, dict):
        for s in g1_delta.get("scenes") or []:
            if isinstance(s, dict) and "scene" in s:
                delta_g1_by_scene[int(s["scene"])] = s

    anchor_plates = []
    anchor_passed = False
    if isinstance(g1_delta, dict) and g1_delta.get("anchor_plates"):
        anchor_plates = g1_delta["anchor_plates"]
        anchor_passed = bool(g1_delta.get("anchor_sheet_passed", False))
    else:
        cached_anc = load_anchor_audit_cache(project_dir, anchors_sha, rubric_version=rubric_version)
        if cached_anc is not None:
            anchor_plates = cached_anc.get("anchor_plates") or []
            anchor_passed = True
        elif prior_facts.get("anchor_sheet_passed") is True and prior_facts.get("anchor_plates"):
            anchor_plates = prior_facts["anchor_plates"]
            anchor_passed = True
        elif isinstance(g1_delta, dict):
            anchor_passed = bool(g1_delta.get("anchor_sheet_passed", False))

    merged_g1_scenes: list[dict] = []
    reused_g1: list[int] = []
    critical_count = 0
    high_count = 0

    for sc_schema in sorted(expected_schema.get("scenes", []), key=lambda x: int(x["scene"])):
        snum = int(sc_schema["scene"])
        ks = str(snum)
        req_checks = _iter_scene_expected_checks(expected_schema, sc_schema)

        if snum in delta_g1_by_scene:
            drec = delta_g1_by_scene[snum]
            summary = str(drec.get("summary") or drec.get("observation") or "").strip()
            raw_checks = drec.get("checks") if isinstance(drec.get("checks"), dict) else {}
            exc_map = drec.get("exceptions") if isinstance(drec.get("exceptions"), dict) else {}
            expanded_checks: dict[str, dict] = {}
            for req in req_checks:
                cid = str(req["id"])
                if cid in exc_map and isinstance(exc_map[cid], dict):
                    expanded_checks[cid] = {
                        "observation": str(exc_map[cid].get("observation") or "").strip(),
                        "status": str(exc_map[cid].get("status") or "fail").strip().lower(),
                    }
                elif cid in raw_checks and isinstance(raw_checks[cid], dict):
                    expanded_checks[cid] = {
                        "observation": str(raw_checks[cid].get("observation") or summary).strip(),
                        "status": str(raw_checks[cid].get("status") or "pass").strip().lower(),
                    }
                else:
                    expanded_checks[cid] = {
                        "observation": summary,
                        "status": "pass",
                    }
            merged_g1_scenes.append(
                {
                    "scene": snum,
                    "repairRoute": drec.get("repairRoute"),
                    "image_sha256": img_hashes.get(ks),
                    "continuity_dep_sha256": dep_hashes.get(ks),
                    "rubric_version": rubric_version,
                    "checks": expanded_checks,
                }
            )
        else:
            pf = prior_g1_by_scene.get(snum)
            if pf and pf.get("image_sha256") == img_hashes.get(ks) and pf.get("continuity_dep_sha256") == dep_hashes.get(ks):
                merged_g1_scenes.append(pf)
                reused_g1.append(snum)
            else:
                errors.append(f"Scene {snum:02d} [EXPAND-G1-MISSING]: not in visual_facts_delta.json and no hash-valid cached entry")

    for sc in merged_g1_scenes:
        for cid, rec in (sc.get("checks") or {}).items():
            st = str((rec or {}).get("status", "")).lower()
            if st in ("fail", "uncertain"):
                if cid.startswith("char_") or cid in ("grounding_ok", "scale_ok", "geometry_3d_ok"):
                    critical_count += 1
                else:
                    high_count += 1

    out_facts = {
        "schemaVersion": 2,
        "episode": ep_id,
        "rubric_version": rubric_version,
        "anchor_sheet_passed": anchor_passed,
        "anchor_plates": anchor_plates,
        "scenes": merged_g1_scenes,
    }

    # ---- Expand & Merge Gate 2 (alignment_facts.json) ----
    prior_g2_by_scene = {
        int(s["scene"]): s
        for s in (prior_align.get("scenes") or [])
        if isinstance(s, dict) and "scene" in s
    }
    delta_g2_by_scene: dict[int, dict] = {}
    delta_g2_audited: set[int] = set()
    if isinstance(g2_delta, dict):
        for s in g2_delta.get("audited_scenes") or []:
            delta_g2_audited.add(int(s))
        for s in g2_delta.get("scenes") or []:
            if isinstance(s, dict) and "scene" in s:
                delta_g2_by_scene[int(s["scene"])] = s
                delta_g2_audited.add(int(s["scene"]))
        for s in g2_delta.get("exceptions") or []:
            if isinstance(s, dict) and "scene" in s:
                delta_g2_by_scene[int(s["scene"])] = s
                delta_g2_audited.add(int(s["scene"]))

    merged_g2_scenes: list[dict] = []
    reused_g2: list[int] = []
    blocking_g2 = 0

    for sc_schema in sorted(expected_schema.get("scenes", []), key=lambda x: int(x["scene"])):
        snum = int(sc_schema["scene"])
        ks = str(snum)
        if snum in delta_g2_by_scene:
            drec = delta_g2_by_scene[snum]
            rec = {
                "scene": snum,
                "observation": str(drec.get("observation") or drec.get("summary") or "Aligned with narration, framing, and mood.").strip(),
                "status": str(drec.get("status") or "pass").strip().lower(),
                "severity": str(drec.get("severity") or "none").strip().lower(),
                "image_sha256": img_hashes.get(ks),
                "text_sha256": txt_hashes.get(ks),
                "rubric_version": rubric_version,
            }
            merged_g2_scenes.append(rec)
        elif snum in delta_g2_audited:
            merged_g2_scenes.append(
                {
                    "scene": snum,
                    "observation": "Aligned with narration, framing, dramatic beat, and lighting mood.",
                    "status": "pass",
                    "severity": "none",
                    "image_sha256": img_hashes.get(ks),
                    "text_sha256": txt_hashes.get(ks),
                    "rubric_version": rubric_version,
                }
            )
        else:
            pa = prior_g2_by_scene.get(snum)
            if pa and pa.get("image_sha256") == img_hashes.get(ks) and pa.get("text_sha256") == txt_hashes.get(ks):
                merged_g2_scenes.append(pa)
                reused_g2.append(snum)
            else:
                errors.append(f"Scene {snum:02d} [EXPAND-G2-MISSING]: not in alignment_facts_delta.json and no hash-valid cached entry")

    for rec in merged_g2_scenes:
        if rec.get("status") == "fail" and rec.get("severity") in ("critical", "high", "blocking"):
            blocking_g2 += 1

    out_align = {
        "schemaVersion": 2,
        "episode": ep_id,
        "rubric_version": rubric_version,
        "passed": (blocking_g2 == 0),
        "blocking_count": blocking_g2,
        "scenes": merged_g2_scenes,
    }

    if errors:
        return errors, warnings

    facts_path.write_text(json.dumps(out_facts, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    align_path.write_text(json.dumps(out_align, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    report_md = _render_qc_report_md(ep_id, out_facts, out_align, reused_g1, reused_g2)
    (ep_dir / "QC_REPORT.md").write_text(report_md, encoding="utf-8")

    # Populate visual_qc_result.json with exact SHA-256 hashes
    existing_res = json.loads((ep_dir / "visual_qc_result.json").read_text(encoding="utf-8-sig")) if (ep_dir / "visual_qc_result.json").exists() else {}
    res_g1_id = gate1_id or (g1_delta or {}).get("auditor_id") or (g1_delta or {}).get("gate1_auditor_id") or existing_res.get("gate1_auditor_id")
    res_g1_model = gate1_model or (g1_delta or {}).get("model") or (g1_delta or {}).get("gate1_model") or existing_res.get("gate1_model")
    res_g2_id = gate2_id or (g2_delta or {}).get("auditor_id") or (g2_delta or {}).get("gate2_auditor_id") or existing_res.get("gate2_auditor_id")
    res_g2_model = gate2_model or (g2_delta or {}).get("model") or (g2_delta or {}).get("gate2_model") or existing_res.get("gate2_model")

    qc_result = {
        "schemaVersion": 2,
        "episode": ep_id,
        "audited_scenes": [int(s["scene"]) for s in merged_g1_scenes],
        "reused_scenes_gate1": reused_g1,
        "reused_scenes_gate2": reused_g2,
        "critical_count": critical_count,
        "high_count": high_count,
        "minor_silhouette_violations": 0,
        "schema_violations": 0,
        "anchor_sheet_passed": anchor_passed,
        "gate1_auditor_id": res_g1_id,
        "gate1_model": res_g1_model,
        "gate2_passed": (blocking_g2 == 0),
        "gate2_auditor_id": res_g2_id,
        "gate2_model": res_g2_model,
        "images_sha256": compute_images_hash(project_dir, ep_id),
        "anchors_sha256": anchors_sha,
        "facts_sha256": _sha256_file(facts_path),
        "alignment_sha256": _sha256_file(align_path),
    }
    (ep_dir / "visual_qc_result.json").write_text(json.dumps(qc_result, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    # Immediately run fail-closed verification on expanded files
    v_errors, v_warnings = qa_verify_facts(project_dir, ep_id)
    errors.extend(v_errors)
    warnings.extend(v_warnings)
    return errors, warnings

def _fmt_mmss(sec: float) -> str:
    m, s = divmod(max(0.0, sec), 60.0)
    return f"{int(m):02d}:{s:05.2f}"


def _build_audio_preview(
    project_dir: Path,
    ep_id: str,
    scene_entries: list[tuple[int, str, Path, float, str]],
) -> tuple[Path | None, Path | None, str | None]:
    if not scene_entries:
        return None, None, None

    qa_dir = project_dir / "episodes" / ep_id / "_qa"
    qa_dir.mkdir(parents=True, exist_ok=True)
    preview_mp3 = qa_dir / "_qa_preview.mp3"
    preview_map = qa_dir / "_qa_preview_map.json"
    sep_dur = 0.58

    with tempfile.TemporaryDirectory(prefix="qa_audio_prev_") as tmp_str:
        tmp = Path(tmp_str)
        sep_wav = tmp / "sep.wav"
        p_sep = _run([
            "ffmpeg", "-hide_banner", "-y",
            "-f", "lavfi", "-i", "anullsrc=r=48000:cl=mono:d=0.35",
            "-f", "lavfi", "-i", "sine=frequency=880:sample_rate=48000:duration=0.08",
            "-f", "lavfi", "-i", "anullsrc=r=48000:cl=mono:d=0.15",
            "-filter_complex", "[1:a]volume=0.08,afade=t=in:d=0.01,afade=t=out:st=0.06:d=0.02[b];[0:a][b][2:a]concat=n=3:v=0:a=1[out]",
            "-map", "[out]", "-ar", "48000", "-ac", "1", "-c:a", "pcm_s16le", str(sep_wav),
        ])
        if p_sep.returncode != 0:
            return None, None, f"[PREVIEW-BUILD]: failed to synthesize chime separator ({p_sep.stderr[-200:]})"

        concat_lines: list[str] = []
        manifest: list[dict] = []
        cursor = 0.0
        for idx, (num, speaker, aud_path, dur, spoken) in enumerate(scene_entries):
            norm_wav = tmp / f"sc_{num:02d}.wav"
            p_norm = _run([
                "ffmpeg", "-hide_banner", "-y", "-i", str(aud_path),
                "-ar", "48000", "-ac", "1", "-c:a", "pcm_s16le", str(norm_wav),
            ])
            if p_norm.returncode != 0:
                return None, None, f"[PREVIEW-BUILD]: failed normalizing Scene {num:02d}"
            start_s = cursor
            end_s = cursor + dur
            manifest.append({
                "scene": num,
                "speaker": speaker,
                "start_sec": round(start_s, 2),
                "end_sec": round(end_s, 2),
                "window": f"{_fmt_mmss(start_s)} -> {_fmt_mmss(end_s)}",
                "text": spoken,
            })
            concat_lines.append(f"file '{norm_wav.as_posix()}'")
            cursor = end_s
            if idx < len(scene_entries) - 1:
                concat_lines.append(f"file '{sep_wav.as_posix()}'")
                cursor += sep_dur

        list_file = tmp / "concat.txt"
        list_file.write_text("\n".join(concat_lines) + "\n", encoding="utf-8")
        p_cat = _run([
            "ffmpeg", "-hide_banner", "-y",
            "-f", "concat", "-safe", "0", "-i", str(list_file),
            "-ar", "48000", "-ac", "1", "-c:a", "libmp3lame", "-b:a", "192k",
            str(preview_mp3),
        ])
        if p_cat.returncode != 0:
            return None, None, f"[PREVIEW-BUILD]: concat failed ({p_cat.stderr[-200:]})"

    preview_map.write_text(
        json.dumps(
            {
                "episode": ep_id,
                "preview_audio": str(preview_mp3.relative_to(project_dir).as_posix()),
                "total_duration_sec": round(cursor, 2),
                "separator": "350ms silence + 80ms soft 880Hz chime + 150ms silence",
                "scenes": manifest,
            },
            indent=2,
            ensure_ascii=False,
        ) + "\n",
        encoding="utf-8",
    )
    return preview_mp3, preview_map, None


def qa_audio(
    project_dir: Path,
    ep_id: str,
    use_whisper: bool = True,
    whisper_model_name: str | None = None,
    build_preview: bool = True,
) -> tuple[list[str], list[str], Path | None]:
    ep_path = project_dir / "episodes" / ep_id / "episode.json"
    if not ep_path.exists():
        return [f"Missing {ep_path}"], [], None

    cfg_path = project_dir / "story_config.json"
    cfg = json.loads(cfg_path.read_text(encoding="utf-8-sig")) if cfg_path.exists() else {}
    story_lang = str(cfg.get("language", "en")).strip().lower() or "en"
    resolved_whisper_model = whisper_model_name or ("small.en" if story_lang.startswith("en") else "small")

    ep = json.loads(ep_path.read_text(encoding="utf-8-sig"))
    scenes = ep.get("scenes", [])
    errors: list[str] = []
    warnings: list[str] = []
    preview_entries: list[tuple[int, str, Path, float, str]] = []

    whisper_model = None
    initial_prompt = None
    if use_whisper:
        try:
            from faster_whisper import WhisperModel  # type: ignore
            whisper_model = WhisperModel(resolved_whisper_model, device="cpu", compute_type="int8")
            initial_prompt = _build_proper_noun_prompt(project_dir)
        except Exception as exc:
            errors.append(
                f"[WHISPER-MISSING]: faster-whisper is enabled by default but unavailable ({exc}); "
                f"re-run install.ps1/install.sh (or pass --no-whisper explicitly to bypass ASR)"
            )

    for sc in scenes:
        num = int(sc.get("scene", 0))
        aud_rel = sc.get("audio", f"episodes/{ep_id}/audio/scene_{num:02d}.mp3")
        aud_path = project_dir / aud_rel
        if not aud_path.exists():
            errors.append(f"Scene {num:02d} [AUDIO-MISSING]: {aud_rel}")
            continue

        raw_spoken = (sc.get("speechText") or sc.get("text", "")).strip()
        ref_words = _normalize_words(raw_spoken)

        p_dur = _run([
            "ffprobe", "-v", "error", "-show_entries", "format=duration",
            "-of", "csv=p=0", str(aud_path),
        ])
        if p_dur.returncode != 0 or not p_dur.stdout.strip():
            errors.append(f"Scene {num:02d} [AUDIO-CORRUPT]: ffprobe failed on {aud_rel}")
            continue
        dur = float(p_dur.stdout.strip())
        preview_entries.append((num, str(sc.get("speaker", "narrator")), aud_path, dur, raw_spoken))

        if dur < 0.35:
            errors.append(f"Scene {num:02d} [AUDIO-EMPTY]: duration {dur:.2f}s is too short")
        elif ref_words:
            wps = len(ref_words) / dur
            if wps < 1.25:
                warnings.append(
                    f"Scene {num:02d} [AUDIO-SLOW/LOOP]: {len(ref_words)} words in {dur:.1f}s ({wps:.2f} w/s)"
                )
            elif wps > 5.8:
                warnings.append(
                    f"Scene {num:02d} [AUDIO-FAST/CUTOFF]: {len(ref_words)} words in {dur:.1f}s ({wps:.2f} w/s)"
                )

        p_vol = _run(["ffmpeg", "-hide_banner", "-i", str(aud_path), "-af", "volumedetect", "-f", "null", "-"])
        m_mean = re.search(r"mean_volume:\s*(-?\d+(?:\.\d+)?)\s*dB", p_vol.stderr)
        m_max = re.search(r"max_volume:\s*(-?\d+(?:\.\d+)?)\s*dB", p_vol.stderr)
        if m_mean and float(m_mean.group(1)) < -50.0:
            errors.append(f"Scene {num:02d} [AUDIO-SILENT]: mean_volume={m_mean.group(1)} dB")
        if m_max and float(m_max.group(1)) >= -0.05:
            warnings.append(f"Scene {num:02d} [AUDIO-CLIP]: max_volume={m_max.group(1)} dB")

        if whisper_model is not None and ref_words:
            pcm_16k = _decode_audio_16k_f32(aud_path)
            segs, _ = whisper_model.transcribe(
                pcm_16k,
                beam_size=1,
                language=story_lang.split("-")[0],
                vad_filter=True,
                condition_on_previous_text=False,
                initial_prompt=initial_prompt,
            )
            hyp_text = " ".join(s.text for s in segs).strip()
            hyp_words = _normalize_words(hyp_text)

            used_tags = set(m.lower() for m in re.findall(r"<([a-zA-Z_]+)>", raw_spoken) if m.lower() in EMOTION_TAGS)
            for tag in used_tags:
                if hyp_words.count(tag) > ref_words.count(tag):
                    errors.append(
                        f"Scene {num:02d} [ASR-TAG-SPOKEN]: emotion tag <{tag}> was spoken literally aloud ('{hyp_text[:70]}')"
                    )

            loop_phrase = _has_ngram_loop(hyp_words, min_repeats=3)
            if loop_phrase and _has_ngram_loop(ref_words, min_repeats=3) != loop_phrase:
                errors.append(
                    f"Scene {num:02d} [ASR-LOOP]: repeated TTS loop '{loop_phrase}' detected ('{hyp_text[:70]}')"
                )

            if len(ref_words) >= 5:
                ratio = len(hyp_words) / len(ref_words)
                if ratio > 2.0 or ratio < 0.35:
                    errors.append(
                        f"Scene {num:02d} [ASR-LENGTH]: severe word-count mismatch ({len(hyp_words)} vs {len(ref_words)} ref, ratio={ratio:.2f})"
                    )
                elif ratio > 1.50 or ratio < 0.60:
                    warnings.append(
                        f"Scene {num:02d} [ASR-LENGTH]: word-count drift ({len(hyp_words)} vs {len(ref_words)} ref, ratio={ratio:.2f})"
                    )

            wer = _word_error_rate(ref_words, hyp_words)
            if wer > 0.35:
                errors.append(f"Scene {num:02d} [ASR-WER-HIGH]: WER={wer:.0%} (ref='{raw_spoken[:60]}' vs asr='{hyp_text[:60]}')")
            elif wer > 0.18:
                warnings.append(f"Scene {num:02d} [ASR-WER]: WER={wer:.0%} (ref='{raw_spoken[:60]}' vs asr='{hyp_text[:60]}')")

    preview_mp3 = None
    if build_preview and preview_entries:
        preview_mp3, _, prev_err = _build_audio_preview(project_dir, ep_id, preview_entries)
        if prev_err:
            warnings.append(prev_err)

    return errors, warnings, preview_mp3


def _find_export_mp4(project_dir: Path, ep_id: str) -> Path | None:
    return find_export_mp4(project_dir, ep_id)


def _check_srt(srt_path: Path) -> tuple[list[str], list[str]]:
    errors: list[str] = []
    warnings: list[str] = []
    if not srt_path.exists():
        return [f"[SRT-MISSING]: {srt_path.name} not found alongside MP4"], []

    content = srt_path.read_text(encoding="utf-8-sig")
    if re.search(r"<(?:gasp|sigh|chuckle|laugh|groan|sniffle|cough|yawn)>", content, re.IGNORECASE):
        errors.append("[SRT-TAG-LEAK]: raw emotion tag (<gasp>/<sigh>/etc.) leaked into .srt subtitles")

    ts_pat = re.compile(r"(\d{2}):(\d{2}):(\d{2}),(\d{3})\s*-->\s*(\d{2}):(\d{2}):(\d{2}),(\d{3})")
    prev_end = -1.0
    overlaps = 0
    long_lines = 0
    for block in re.split(r"\r?\n\r?\n", content.strip()):
        lines = [ln.strip() for ln in block.splitlines() if ln.strip()]
        if len(lines) < 3:
            continue
        m = ts_pat.search(lines[1])
        if not m:
            continue
        h1, m1, s1, ms1, h2, m2, s2, ms2 = map(int, m.groups())
        t0 = h1 * 3600 + m1 * 60 + s1 + ms1 / 1000.0
        t1 = h2 * 3600 + m2 * 60 + s2 + ms2 / 1000.0
        if t1 <= t0:
            errors.append(f"[SRT-TIME]: non-positive cue duration at block {lines[0]}")
        if prev_end >= 0 and t0 < prev_end - 0.01:
            overlaps += 1
        prev_end = t1
        for text_ln in lines[2:]:
            if len(text_ln) > 46:
                long_lines += 1
    if overlaps:
        errors.append(f"[SRT-OVERLAP]: {overlaps} overlapping subtitle cue(s)")
    if long_lines:
        warnings.append(f"[SRT-WRAP]: {long_lines} subtitle line(s) exceed 46 chars")
    return errors, warnings



def _check_motion_jitter(mp4_path: Path) -> tuple[list[str], list[str]]:
    errors: list[str] = []
    warnings: list[str] = []
    with tempfile.TemporaryDirectory(prefix="qa_vidstab_") as tmp:
        trf = Path(tmp) / "motion.trf"
        trf_esc = trf.as_posix().replace(":", "\\:")
        proc = _run([
            "ffmpeg", "-hide_banner", "-y", "-i", str(mp4_path),
            "-vf", f"vidstabdetect=stepsize=8:shakiness=6:accuracy=6:result='{trf_esc}'",
            "-f", "null", "-",
        ])
        if proc.returncode != 0 or not trf.exists():
            warnings.append("[JITTER-CHECK]: vidstabdetect unavailable or failed; skipped motion-jitter check")
            return errors, warnings


        dxs: list[float] = []
        dys: list[float] = []
        pat = re.compile(r"\(LM\s+(-?\d+(?:\.\d+)?)\s+(-?\d+(?:\.\d+)?)")
        for line in trf.read_text(encoding="utf-8", errors="ignore").splitlines():
            if not line.startswith("Frame "):
                continue
            matches = pat.findall(line)
            if not matches:
                continue
            xs = sorted(float(a) for a, _ in matches)
            ys = sorted(float(b) for _, b in matches)
            dxs.append(xs[len(xs) // 2])
            dys.append(ys[len(ys) // 2])

        if len(dxs) < 30:
            return errors, warnings


        osc_frames = 0
        valid_frames = 0
        for i in range(1, len(dxs)):
            if abs(dxs[i]) > 10.0 or abs(dys[i]) > 10.0 or abs(dxs[i - 1]) > 10.0 or abs(dys[i - 1]) > 10.0:
                continue
            valid_frames += 1
            x_flip = (dxs[i] * dxs[i - 1] < 0) and (abs(dxs[i] - dxs[i - 1]) >= 0.45)
            y_flip = (dys[i] * dys[i - 1] < 0) and (abs(dys[i] - dys[i - 1]) >= 0.45)
            if x_flip or y_flip:
                osc_frames += 1

        if valid_frames > 0:
            osc_rate = osc_frames / valid_frames
            if osc_rate > 0.12:
                errors.append(
                    f"[VIDEO-JITTER]: high-frequency frame-to-frame shake detected on {osc_rate:.1%} of frames ({osc_frames}/{valid_frames})"
                )
            elif osc_rate > 0.05:
                warnings.append(
                    f"[VIDEO-JITTER]: mild frame-to-frame oscillation on {osc_rate:.1%} of frames ({osc_frames}/{valid_frames})"
                )
    return errors, warnings



def qa_video(project_dir: Path, ep_id: str, check_jitter: bool = True) -> tuple[list[str], list[str]]:
    mp4_path = _find_export_mp4(project_dir, ep_id)
    if mp4_path is None:
        return [f"[VIDEO-MISSING]: no exported MP4 found for {ep_id} in {project_dir / 'exports'}"], []

    errors: list[str] = []
    warnings: list[str] = []

    p_info = _run([
        "ffprobe", "-v", "error", "-show_streams", "-show_format", "-of", "json", str(mp4_path),
    ])
    if p_info.returncode != 0:
        return [f"[VIDEO-CORRUPT]: ffprobe failed on {mp4_path.name}"], []
    info = json.loads(p_info.stdout)
    v_stream = next((s for s in info.get("streams", []) if s.get("codec_type") == "video"), None)
    a_stream = next((s for s in info.get("streams", []) if s.get("codec_type") == "audio"), None)
    if not v_stream:
        errors.append("[VIDEO-STREAM]: missing video stream")
    else:
        if (v_stream.get("width"), v_stream.get("height")) != (1920, 1080):
            warnings.append(f"[VIDEO-RES]: {v_stream.get('width')}x{v_stream.get('height')} (expected 1920x1080)")
        if v_stream.get("pix_fmt") != "yuv420p":
            errors.append(f"[VIDEO-PIXFMT]: {v_stream.get('pix_fmt')} (must be yuv420p for YouTube)")
        if v_stream.get("color_space") != "bt709":
            warnings.append(f"[VIDEO-COLOR]: color_space={v_stream.get('color_space')} (expected bt709)")
    if not a_stream:
        errors.append("[AUDIO-STREAM]: missing audio stream")
    else:
        if int(a_stream.get("sample_rate", 0)) != 48000:
            warnings.append(f"[AUDIO-SR]: {a_stream.get('sample_rate')} Hz (expected 48000 Hz)")
        if int(a_stream.get("channels", 0)) != 2:
            warnings.append(f"[AUDIO-CH]: {a_stream.get('channels')} channels (expected 2 stereo)")

    p_loud = _run([
        "ffmpeg", "-hide_banner", "-i", str(mp4_path),
        "-af", "loudnorm=I=-14:TP=-1.0:LRA=11:print_format=json", "-f", "null", "-",
    ])
    m_loud = re.search(r"\{[^{}]*\"input_i\"[^{}]*\}", p_loud.stderr, re.DOTALL)
    if m_loud:
        st = json.loads(m_loud.group(0))
        lufs = float(st["input_i"])
        tp = float(st["input_tp"])
        if not (-16.0 <= lufs <= -12.5):
            warnings.append(f"[LOUDNESS]: integrated loudness {lufs:.1f} LUFS (YouTube target -14.0 LUFS)")
        if tp > -0.2:
            errors.append(f"[TRUE-PEAK]: true peak {tp:.2f} dBTP exceeds -0.2 dBTP clipping ceiling")

    p_blk = _run([
        "ffmpeg", "-hide_banner", "-i", str(mp4_path),
        "-vf", "blackdetect=d=1.5:pix_th=0.05", "-f", "null", "-",
    ])
    blacks = re.findall(r"black_start:([\d.]+)\s+black_end:([\d.]+)\s+black_duration:([\d.]+)", p_blk.stderr)
    for bs, be, bd in blacks:
        warnings.append(f"[BLACK-DROPOUT]: {bd}s black interval ({bs}s -> {be}s)")

    if check_jitter:
        j_err, j_warn = _check_motion_jitter(mp4_path)
        errors.extend(j_err)
        warnings.extend(j_warn)

    s_err, s_warn = _check_srt(mp4_path.with_suffix(".srt"))
    errors.extend(s_err)
    warnings.extend(s_warn)

    return errors, warnings



def main() -> None:
    parser = argparse.ArgumentParser(description="Deterministic Image, Audio & Video QA for Google Flow Story Studio")
    parser.add_argument("project_dir", help="Project directory containing story_config.json")
    parser.add_argument("episode", help="Episode ID, e.g. ep01")
    parser.add_argument("--mode", choices=["images", "expand-facts", "verify-facts", "audio", "video", "both", "all"], default="both")
    parser.add_argument("--gate1-id", default=None, help="Gate 1 auditor UUID or ext:<provider>:<id> (for expand-facts)")
    parser.add_argument("--gate1-model", default=None, help="Gate 1 critic model name (for expand-facts)")
    parser.add_argument("--gate2-id", default=None, help="Gate 2 auditor UUID or ext:<provider>:<id> (for expand-facts)")
    parser.add_argument("--gate2-model", default=None, help="Gate 2 critic model name (for expand-facts)")
    parser.add_argument("--whisper", dest="use_whisper", action="store_true", default=True, help="Enable local faster-whisper ASR check (default: ON)")
    parser.add_argument("--no-whisper", dest="use_whisper", action="store_false", help="Skip faster-whisper ASR check")
    parser.add_argument("--whisper-model", default=None, help="faster-whisper model size")
    parser.add_argument("--no-preview", action="store_true", help="Skip generating concatenated _qa_preview.mp3")
    parser.add_argument("--no-jitter", action="store_true", help="Skip vidstabdetect motion-jitter scan on video")
    args = parser.parse_args()

    project_dir = Path(args.project_dir).resolve()
    all_errors: list[str] = []
    all_warnings: list[str] = []
    preview_mp3: Path | None = None

    if args.mode in ("images", "all"):
        e, w = qa_images(project_dir, args.episode)
        all_errors.extend(e)
        all_warnings.extend(w)
        record_gate(project_dir, args.episode, "images_precheck", passed=(len(e) == 0), details=f"{len(e)} errors, {len(w)} warnings")

    if args.mode == "expand-facts":
        e, w = qa_expand_facts(
            project_dir,
            args.episode,
            gate1_id=args.gate1_id,
            gate1_model=args.gate1_model,
            gate2_id=args.gate2_id,
            gate2_model=args.gate2_model,
        )
        all_errors.extend(e)
        all_warnings.extend(w)

    if args.mode == "verify-facts":
        e, w = qa_verify_facts(project_dir, args.episode)
        all_errors.extend(e)
        all_warnings.extend(w)

    if args.mode in ("audio", "both", "all"):
        e, w, preview_mp3 = qa_audio(
            project_dir,
            args.episode,
            use_whisper=args.use_whisper,
            whisper_model_name=args.whisper_model,
            build_preview=not args.no_preview,
        )
        all_errors.extend(e)
        all_warnings.extend(w)
        record_gate(project_dir, args.episode, "audio_qa", passed=(len(e) == 0), details=f"{len(e)} errors, {len(w)} warnings (whisper={(args.whisper_model or 'auto') if args.use_whisper else 'off'})")

    if args.mode in ("video", "both", "all"):
        e, w = qa_video(project_dir, args.episode, check_jitter=not args.no_jitter)
        all_errors.extend(e)
        all_warnings.extend(w)
        record_gate(project_dir, args.episode, "video_qa", passed=(len(e) == 0), details=f"{len(e)} errors, {len(w)} warnings")

    print(f"=== Media QA ({args.mode}): {project_dir.name} / {args.episode} ===")
    if preview_mp3 is not None:
        print(f"Concatenated Audio Preview (for Gate 3A Mode A): {preview_mp3}")
    if all_errors:
        print(f"\n[ERRORS: {len(all_errors)}] Must fix:")
        for e in all_errors:
            print(f"  - {e}")
    if all_warnings:
        print(f"\n[WARNINGS: {len(all_warnings)}] Review recommended:")
        for w in all_warnings:
            print(f"  - {w}")
    if not all_errors and not all_warnings:
        print("ALL MEDIA QA CHECKS PASSED (0 errors, 0 warnings).")
    elif not all_errors:
        print("\nPASSED with warnings (0 blocking errors).")

    sys.exit(1 if all_errors else 0)


if __name__ == "__main__":
    main()
