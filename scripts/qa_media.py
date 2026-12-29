"""
Google Flow Story Studio — Deterministic Image, Audio & Video Media QA (Pre-Flight + Gate 3)
Runs fast, zero-AI signal & structural checks on downloaded scene images, generated TTS audio,
and rendered MP4/SRT exports, and records SHA-256 content-hash pass/fail stamps in gate_status.json:

  - Image Pre-Check (--mode images):
      1. Decode integrity, minimum resolution, and 16:9 (or story_config) aspect ratio
      2. Blank / solid-color / severe black-or-white clipping check
      3. Exact SHA-256 duplicate download detection across scenes (Blocking Error)
      4. 64-bit DCT perceptual hash (pHash) near-duplicate warning across scenes
  - Audio QA (--mode audio):
      1. DSP sanity check per scene: digital silence, peak clipping, speaking-rate anomalies
      2. Default-ON local faster-whisper ASR round-trip check (small.en int8 on CPU; --no-whisper
         to skip): compares against speechText (falling back to text), passes a natural-sentence
         proper-noun initial_prompt from story_config.json, normalizes contractions & numbers,
         flags literal spoken emotion tags ([ASR-TAG-SPOKEN]), multi-word n-gram loops ([ASR-LOOP]),
         length-ratio blowups, and high WER
      3. Auto-generates episodes/epXX/audio/_qa_preview.mp3 (stitched full episode with 80ms 880Hz
         scene-boundary chimes + silence) and _qa_preview_map.json so media-qa-reviewer (Mode A)
         can audit 100% of episode audio in 1 single read_file call
  - Video QA (--mode video):
      1. ffprobe spec check (1920x1080, 30fps, yuv420p, bt709, 48kHz stereo AAC)
      2. EBU R128 loudnorm check (-14 LUFS target, <= -0.2 dBTP)
      3. blackdetect check (unexpected black dropouts > 1.5s)
      4. vidstabdetect motion-vector jitter check (flags zoompan-style oscillation)
      5. .srt subtitle integrity check (overlaps, leaked <tags>, >46 char lines)

Usage:
    python qa_media.py <project_dir> ep01 --mode images
    python qa_media.py <project_dir> ep01 --mode audio
    python qa_media.py <project_dir> ep01 --mode audio --no-whisper
    python qa_media.py <project_dir> ep01 --mode video
    python qa_media.py <project_dir> ep01 --mode all
"""

from __future__ import annotations

from _venv_bootstrap import ensure_plugin_venv

ensure_plugin_venv()

import argparse
import hashlib
import json
import math
import re
import subprocess
import sys
import tempfile
from pathlib import Path

from gate_ledger import find_export_mp4, record_gate

EMOTION_TAGS = ("gasp", "sigh", "chuckle", "laugh", "groan", "sniffle", "cough", "yawn")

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
    """Decodes any audio file to 16kHz mono float32 NumPy array via FFmpeg (bypasses PyAV API churn)."""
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
    # Collapse remaining intra-word apostrophes (e.g. possessives: "steve's" -> "steves")
    # so missing apostrophes in Whisper transcripts don't double-count as split tokens.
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
    """Detects 1-, 2-, 3-, or 4-word phrases repeated min_repeats+ times consecutively."""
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
    # Strip trailing version suffixes like _v2 and convert snake_case to Title Case
    cleaned = re.sub(r"_v\d+$", "", raw.strip(), flags=re.IGNORECASE)
    cleaned = cleaned.replace("_", " ").strip()
    if cleaned.islower():
        cleaned = cleaned.title()
    return cleaned


def _build_proper_noun_prompt(project_dir: Path) -> str | None:
    """
    Builds one short natural sentence containing proper character & prop names from story_config.json
    (under 224 Whisper tokens, excluding internal location slugs like 'kitchen_day').
    """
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
    """Pure NumPy + Pillow 64-bit DCT perceptual hash (32x32 grayscale -> top-left 8x8 low-freq DCT)."""
    import numpy as np

    gray = pil_img.convert("L").resize((32, 32))
    arr = np.asarray(gray, dtype=np.float32)
    # Separable 1D Type-II DCT basis matrix (32x32)
    n = 32
    k = np.arange(n, dtype=np.float32)[:, None]
    i = np.arange(n, dtype=np.float32)[None, :]
    basis = np.cos(math.pi * (2.0 * i + 1.0) * k / (2.0 * n))
    dct = basis @ arr @ basis.T
    low = dct[:8, :8].flatten()
    # Exclude DC component [0] when computing median threshold
    med = float(np.median(low[1:]))
    bits = low > med
    val = 0
    for idx, b in enumerate(bits):
        if b:
            val |= 1 << idx
    return val


def _hamming(a: int, b: int) -> int:
    return (a ^ b).bit_count()


def _render_detail_crop_strip(
    items: list[tuple[str, Path]],
    out_path: Path,
    crop_box_norm: tuple[float, float, float, float] = (0.06, 0.14, 0.48, 0.56),
    cols: int = 4,
    tile_w: int = 480,
    tile_h: int = 270,
) -> Path | None:
    """Renders an aspect-preserving high-res cropped detail strip so tiny defects (e.g. 3px mouths) are obvious."""
    if not items:
        return None
    from PIL import Image, ImageDraw

    x1n, y1n, x2n, y2n = crop_box_norm
    if not (0.0 <= x1n < x2n <= 1.0 and 0.0 <= y1n < y2n <= 1.0):
        x1n, y1n, x2n, y2n = (0.06, 0.14, 0.48, 0.56)
    rows = math.ceil(len(items) / cols)
    pad = 8
    sheet = Image.new("RGB", (cols * tile_w + (cols + 1) * pad, rows * tile_h + (rows + 1) * pad), (18, 18, 22))
    draw = ImageDraw.Draw(sheet)

    for idx, (label, p) in enumerate(items):
        r, c = divmod(idx, cols)
        x0 = pad + c * (tile_w + pad)
        y0 = pad + r * (tile_h + pad)
        try:
            with Image.open(p) as im:
                rgb = im.convert("RGB")
                w, h = rgb.size
                cx1, cy1, cx2, cy2 = int(w * x1n), int(h * y1n), max(int(w * x1n) + 1, int(w * x2n)), max(int(h * y1n) + 1, int(h * y2n))
                cropped = rgb.crop((cx1, cy1, cx2, cy2))
                cropped.thumbnail((tile_w, tile_h), Image.Resampling.LANCZOS)
                ox = x0 + (tile_w - cropped.width) // 2
                oy = y0 + (tile_h - cropped.height) // 2
                sheet.paste(cropped, (ox, oy))
        except Exception:
            draw.rectangle([x0, y0, x0 + tile_w, y0 + tile_h], fill=(80, 20, 20))
        badge_w = min(tile_w, max(64, len(label) * 7 + 16))
        draw.rectangle([x0, y0, x0 + badge_w, y0 + 22], fill=(0, 0, 0))
        draw.text((x0 + 6, y0 + 5), label, fill=(130, 245, 220))

    out_path.parent.mkdir(parents=True, exist_ok=True)
    sheet.save(out_path, format="JPEG", quality=90)
    return out_path


def _render_labeled_sheet(items: list[tuple[str, Path]], out_path: Path, cols: int = 4, tile_w: int = 640, tile_h: int = 360) -> Path | None:
    """Renders a labeled contact sheet JPEG from (label, image_path) pairs for fast bird's-eye VLM review."""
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
        # Burn high-contrast label badge in top-left corner
        badge_w = min(tile_w, max(64, len(label) * 7 + 16))
        draw.rectangle([x0, y0, x0 + badge_w, y0 + 22], fill=(0, 0, 0))
        draw.text((x0 + 6, y0 + 5), label, fill=(255, 240, 120))

    out_path.parent.mkdir(parents=True, exist_ok=True)
    sheet.save(out_path, format="JPEG", quality=88)
    return out_path


def _collect_anchor_files(project_dir: Path) -> list[tuple[str, Path]]:
    cfg_path = project_dir / "story_config.json"
    if not cfg_path.exists():
        return []
    try:
        cfg = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
    except Exception:
        return []
    seen: set[Path] = set()
    out: list[tuple[str, Path]] = []
    for group in ("characters", "props", "locations"):
        for item in cfg.get("anchors", {}).get(group, []):
            rel = item.get("localImage")
            if rel:
                p = (project_dir / rel).resolve()
                if p.exists() and p not in seen:
                    seen.add(p)
                    out.append((f"{group[:4].upper()}:{item.get('id', p.stem)}", p))
    for set_name, set_cfg in (cfg.get("setMaps") or {}).items():
        if isinstance(set_cfg, dict):
            for pk, rel in (set_cfg.get("masterPlates") or {}).items():
                if rel:
                    p = (project_dir / rel).resolve()
                    if p.exists() and p not in seen:
                        seen.add(p)
                        out.append((f"PLATE:{pk}", p))
    return out


def qa_images(project_dir: Path, ep_id: str) -> tuple[list[str], list[str]]:
    """Deterministic zero-AI pre-check on downloaded episode images before Gates 1 & 2."""
    ep_path = project_dir / "episodes" / ep_id / "episode.json"
    if not ep_path.exists():
        return [f"Missing {ep_path}"], []

    ep = json.loads(ep_path.read_text(encoding="utf-8-sig"))
    scenes = ep.get("scenes", [])
    errors: list[str] = []
    warnings: list[str] = []

    expected_aspect = 16.0 / 9.0
    cfg_path = project_dir / "story_config.json"
    if cfg_path.exists():
        try:
            vid = json.loads(cfg_path.read_text(encoding="utf-8-sig")).get("video", {})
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

    # Hash all canonical anchor files to catch accidental episode-to-anchor byte duplicates
    anchor_items = _collect_anchor_files(project_dir)
    anchor_sha_map: dict[str, str] = {}
    for label, ap in anchor_items:
        try:
            anchor_sha_map[hashlib.sha256(ap.read_bytes()).hexdigest()] = f"{label} ({ap.name})"
        except Exception:
            pass

    seen_sha: dict[str, int] = {}
    seen_sha_by_scene: dict[int, str] = {}
    seen_phash: list[tuple[int, int]] = []
    scene_sheet_items: list[tuple[str, Path]] = []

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

        # Exact duplicate check (across scenes and against anchor library)
        digest = hashlib.sha256(raw).hexdigest()
        if digest in anchor_sha_map:
            warnings.append(
                f"Scene {num:02d} [IMG-ANCHOR-DUP]: byte-for-byte identical to anchor {anchor_sha_map[digest]} "
                "(verify an unedited/broken episode frame was not accidentally promoted to assets/style_anchors/)"
            )
        if digest in seen_sha:
            errors.append(
                f"Scene {num:02d} [IMG-DUP-EXACT]: byte-for-byte duplicate of Scene {seen_sha[digest]:02d} "
                f"(likely accidental double-download)"
            )
        else:
            seen_sha[digest] = num
        seen_sha_by_scene[num] = digest
        scene_sheet_items.append((f"S{num:02d}", img_path))

        # Decode, aspect ratio, resolution, blank/clipped check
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

                ph = _compute_phash_64(im)
                for prev_num, prev_ph in seen_phash:
                    dist = _hamming(ph, prev_ph)
                    if dist <= 4 and digest != seen_sha_by_scene.get(prev_num, ""):
                        warnings.append(
                            f"Scene {num:02d} [IMG-DUP-NEAR]: very close visually to Scene {prev_num:02d} "
                            f"(pHash Hamming={dist}; OK if intentional frame-chained dialogue, otherwise verify)"
                        )
                        break
                seen_phash.append((num, ph))
        except Exception as exc:
            errors.append(f"Scene {num:02d} [IMG-CORRUPT]: failed to decode image ({exc})")

    # Auto-render Master Anchor Sheet, High-Res Paginated Contact Sheets (640x360), and Detail Crop Strip
    ep_dir = project_dir / "episodes" / ep_id
    if anchor_items:
        _render_labeled_sheet(anchor_items, ep_dir / "_anchors_sheet.jpg", cols=4, tile_w=512, tile_h=288)
    if scene_sheet_items:
        page_size = 16
        for page_idx in range(0, len(scene_sheet_items), page_size):
            chunk = scene_sheet_items[page_idx : page_idx + page_size]
            p_num = (page_idx // page_size) + 1
            if len(scene_sheet_items) <= page_size:
                _render_labeled_sheet(chunk, ep_dir / f"_contact_sheet_{ep_id}.jpg", cols=4, tile_w=640, tile_h=360)
            else:
                _render_labeled_sheet(chunk, ep_dir / f"_contact_sheet_{ep_id}_p{p_num}.jpg", cols=4, tile_w=640, tile_h=360)
        # Also keep legacy single _contact_sheet_<ep>.jpg at 640x360 for page 1 if paginated
        if len(scene_sheet_items) > page_size:
            _render_labeled_sheet(scene_sheet_items[:page_size], ep_dir / f"_contact_sheet_{ep_id}.jpg", cols=4, tile_w=640, tile_h=360)

        # Render high-res detail crop strip (supports [x1,y1,x2,y2] or [[x1,y1,x2,y2], ...] in story_config)
        crop_box = (0.06, 0.14, 0.48, 0.56)
        if cfg_path.exists():
            try:
                cfg_obj = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
                for set_cfg in (cfg_obj.get("setMaps") or {}).values():
                    regs = (set_cfg or {}).get("detailCropRegions")
                    if isinstance(regs, list) and regs:
                        cand = regs[0] if isinstance(regs[0], list) else regs
                        if isinstance(cand, list) and len(cand) == 4:
                            crop_box = tuple(float(v) for v in cand)
                            break
            except Exception:
                pass
        _render_detail_crop_strip(scene_sheet_items, ep_dir / f"_detail_crops_{ep_id}.jpg", crop_box_norm=crop_box)

    return errors, warnings


def _resolve_scene_invariants(cfg: dict, sc: dict) -> dict:
    """Resolves roomInvariants for the specific setMap matching a scene's cameraZone/anchors (avoiding multi-set clobber)."""
    set_maps = cfg.get("setMaps") or {}
    if not isinstance(set_maps, dict) or not set_maps:
        return {}
    zone = str(sc.get("cameraZone") or "").strip()
    if zone:
        for set_cfg in set_maps.values():
            if not isinstance(set_cfg, dict):
                continue
            zones = set_cfg.get("cameraZones") or {}
            plates = set_cfg.get("masterPlates") or {}
            if (isinstance(zones, dict) and zone in zones) or (isinstance(plates, dict) and zone in plates):
                inv = set_cfg.get("roomInvariants")
                return inv if isinstance(inv, dict) else {}
    # Fallback when project has a single setMap
    if len(set_maps) == 1:
        only_cfg = next(iter(set_maps.values()))
        inv = only_cfg.get("roomInvariants") if isinstance(only_cfg, dict) else None
        return inv if isinstance(inv, dict) else {}
    return {}


def qa_verify_facts(project_dir: Path, ep_id: str) -> tuple[list[str], list[str]]:
    """
    Fail-closed deterministic validator for episodes/<epXX>/visual_facts.json against story_config.json
    roomInvariants and character locks. Catches architectural drift with zero LLM hallucination.
    """
    ep_path = project_dir / "episodes" / ep_id / "episode.json"
    cfg_path = project_dir / "story_config.json"
    facts_path = project_dir / "episodes" / ep_id / "visual_facts.json"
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
    if facts_doc.get("anchor_sheet_passed") is not True:
        errors.append("[FACTS-ANCHORS]: anchor_sheet_passed must be true in visual_facts.json")

    expected_scenes = {int(sc["scene"]) for sc in ep.get("scenes", []) if "scene" in sc}
    scene_meta = {int(sc["scene"]): sc for sc in ep.get("scenes", []) if "scene" in sc}
    scene_facts: dict[int, dict] = {}
    for item in facts_doc.get("scenes", []) if isinstance(facts_doc.get("scenes"), list) else []:
        if isinstance(item, dict) and "scene" in item:
            if not isinstance(item.get("facts"), dict):
                errors.append(f"Scene {int(item['scene']):02d} [FACTS-SCHEMA]: 'facts' must be a JSON object")
            else:
                scene_facts[int(item["scene"])] = item["facts"]

    missing = sorted(expected_scenes - set(scene_facts.keys()))
    if missing:
        errors.append(f"[FACTS-INCOMPLETE]: visual_facts.json omits scenes {missing}")

    # Freshness check against scene images
    max_img_mtime = 0.0
    for sc in ep.get("scenes", []):
        num = int(sc.get("scene", 0))
        ip = project_dir / sc.get("image", f"episodes/{ep_id}/images/scene_{num:02d}.jpg")
        if ip.exists():
            max_img_mtime = max(max_img_mtime, ip.stat().st_mtime)
    if max_img_mtime > 0 and facts_path.stat().st_mtime + 2.0 < max_img_mtime:
        errors.append("[FACTS-STALE]: visual_facts.json is older than the newest scene image; re-run continuity-inspector")

    for num in sorted(expected_scenes & set(scene_facts.keys())):
        f = scene_facts[num]
        sc = scene_meta.get(num, {})
        invariants = _resolve_scene_invariants(cfg, sc)

        # Mandatory core physics/silhouette fields (fail closed if omitted!)
        for req_key in ("grounding_ok", "scale_ok"):
            if req_key not in f or not isinstance(f[req_key], bool):
                errors.append(f"Scene {num:02d} [FACTS-MISSING-FIELD]: mandatory boolean '{req_key}' missing or non-bool")

        if invariants.get("snowExteriorOnly") is True and f.get("snow_on_interior_sill") is True:
            errors.append(f"Scene {num:02d} [FACT-SNOW]: snow_on_interior_sill=true violates snowExteriorOnly")
        if invariants.get("cornerBetweenShelfAndDoor") is False and f.get("corner_between_shelf_and_door") is True:
            errors.append(f"Scene {num:02d} [FACT-CORNER]: corner_between_shelf_and_door=true violates flat continuous wall")
        exp_cal = invariants.get("calendarSide")
        cal_val = f.get("calendar_side")
        if exp_cal and cal_val not in (None, "not_visible", exp_cal):
            errors.append(f"Scene {num:02d} [FACT-CALENDAR]: calendar_side='{cal_val}' violates '{exp_cal}'")
        if invariants.get("upperBookshelfAboveJarShelf") is True and f.get("upper_bookshelf_present") is False:
            errors.append(f"Scene {num:02d} [FACT-BOOKSHELF]: upper_bookshelf_present=false (use 'cropped_above_frame' if framing excludes top wall)")
        max_sinks = invariants.get("sinkCount")
        sink_vis = f.get("sink_count_visible")
        if isinstance(max_sinks, int) and not isinstance(max_sinks, bool) and isinstance(sink_vis, int) and not isinstance(sink_vis, bool) and sink_vis > max_sinks:
            errors.append(f"Scene {num:02d} [FACT-SINKS]: sink_count_visible={sink_vis} exceeds sinkCount={max_sinks}")
        if invariants.get("kitchenTableExists") is False and f.get("kitchen_table_visible") is True:
            errors.append(f"Scene {num:02d} [FACT-TABLE]: kitchen_table_visible=true violates kitchenTableExists=false")
        if f.get("big_jar_contents") in ("empty", "star_cookies", "chocolate_chip", "iced_cookies"):
            errors.append(f"Scene {num:02d} [FACT-BIG-JAR]: big_jar_contents='{f['big_jar_contents']}' violates plain humanoid biscuits lock")
        if f.get("big_jar_crowd_present") is False and f.get("big_jar_contents") != "not_visible":
            errors.append(f"Scene {num:02d} [FACT-CROWD]: big_jar_crowd_present=false (background biscuit crowd vanished)")
        exp_cast = sc.get("expectedContainerCast")
        if isinstance(exp_cast, list) and exp_cast and f.get("big_jar_contents") != "not_visible":
            raw_cast = f.get("big_jar_named_cast_present")
            if not isinstance(raw_cast, list):
                errors.append(f"Scene {num:02d} [FACT-CAST-SCHEMA]: big_jar_named_cast_present must be a list of character IDs")
            else:
                actual_cast = {str(x).lower() for x in raw_cast}
                missing_cast = [c for c in exp_cast if str(c).lower() not in actual_cast]
                if missing_cast:
                    errors.append(f"Scene {num:02d} [FACT-CAST-MISSING]: expected named cast {missing_cast} missing from container")
        if f.get("radio_visible") is False:
            errors.append(f"Scene {num:02d} [FACT-RADIO]: radio_visible=false (use 'cropped_out' if framing excludes right shelf)")
        if f.get("non_verbal_mouth_visible") is True:
            errors.append(f"Scene {num:02d} [FACT-MOUTH]: non_verbal_mouth_visible=true violates nonVerbal character lock")
        if f.get("silhouette_lock_ok") is False:
            errors.append(f"Scene {num:02d} [FACT-SILHOUETTE]: silhouette_lock_ok=false (blocking character anatomy/button/prop violation)")
        if f.get("grounding_ok") is False:
            errors.append(f"Scene {num:02d} [FACT-PHYSICS]: grounding_ok=false (floating object or unbraced character)")
        if f.get("scale_ok") is False or f.get("cat_scale_vs_radio_ok") is False:
            errors.append(f"Scene {num:02d} [FACT-SCALE]: scale_ok or cat_scale_vs_radio_ok is false")
        if f.get("shadow_matches_owner") is False:
            errors.append(f"Scene {num:02d} [FACT-SHADOW]: shadow_matches_owner=false")

    return errors, warnings


def _fmt_mmss(sec: float) -> str:
    m, s = divmod(max(0.0, sec), 60.0)
    return f"{int(m):02d}:{s:05.2f}"


def _build_audio_preview(
    project_dir: Path,
    ep_id: str,
    scene_entries: list[tuple[int, str, Path, float, str]],
) -> tuple[Path | None, Path | None, str | None]:
    """
    Stitches all episode scene clips into episodes/epXX/audio/_qa_preview.mp3 with a
    350ms silence + 80ms soft 880Hz chime + 150ms silence boundary cue between scenes,
    plus _qa_preview_map.json so media-qa-reviewer (Mode A) can audit the full episode
    in a single read_file call without scene-boundary bleed.
    """
    if not scene_entries:
        return None, None, None

    audio_dir = project_dir / "episodes" / ep_id / "audio"
    preview_mp3 = audio_dir / "_qa_preview.mp3"
    preview_map = audio_dir / "_qa_preview_map.json"
    sep_dur = 0.58  # 0.35s silence + 0.08s soft 880Hz chime + 0.15s silence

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

        # Use speechText (what generate_audio.py actually speaks), falling back to text
        raw_spoken = (sc.get("speechText") or sc.get("text", "")).strip()
        ref_words = _normalize_words(raw_spoken)

        # 1. Duration & Speaking Rate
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
                    f"Scene {num:02d} [AUDIO-SLOW/LOOP]: {len(ref_words)} words in {dur:.1f}s ({wps:.2f} w/s; check for trailing silence or TTS loop)"
                )
            elif wps > 5.8:
                warnings.append(
                    f"Scene {num:02d} [AUDIO-FAST/CUTOFF]: {len(ref_words)} words in {dur:.1f}s ({wps:.2f} w/s; check for truncated speech)"
                )

        # 2. Volume / Silence / Clipping via FFmpeg volumedetect
        p_vol = _run(["ffmpeg", "-hide_banner", "-i", str(aud_path), "-af", "volumedetect", "-f", "null", "-"])
        m_mean = re.search(r"mean_volume:\s*(-?\d+(?:\.\d+)?)\s*dB", p_vol.stderr)
        m_max = re.search(r"max_volume:\s*(-?\d+(?:\.\d+)?)\s*dB", p_vol.stderr)
        if m_mean and float(m_mean.group(1)) < -50.0:
            errors.append(f"Scene {num:02d} [AUDIO-SILENT]: mean_volume={m_mean.group(1)} dB")
        if m_max and float(m_max.group(1)) >= -0.05:
            warnings.append(f"Scene {num:02d} [AUDIO-CLIP]: max_volume={m_max.group(1)} dB (possible clipping)")

        # 3. Whisper ASR Round-Trip WER, Literal Emotion-Tag Check, Multi-Word Loop & Length Ratio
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

            # 3a. Literal spoken emotion-tag check (e.g. <gasp> read aloud as "gasp")
            used_tags = set(m.lower() for m in re.findall(r"<([a-zA-Z_]+)>", raw_spoken) if m.lower() in EMOTION_TAGS)
            for tag in used_tags:
                if hyp_words.count(tag) > ref_words.count(tag):
                    errors.append(
                        f"Scene {num:02d} [ASR-TAG-SPOKEN]: emotion tag <{tag}> was spoken literally aloud ('{hyp_text[:70]}')"
                    )

            # 3b. Multi-word n-gram repetition loop check
            loop_phrase = _has_ngram_loop(hyp_words, min_repeats=3)
            if loop_phrase and _has_ngram_loop(ref_words, min_repeats=3) != loop_phrase:
                errors.append(
                    f"Scene {num:02d} [ASR-LOOP]: repeated TTS loop '{loop_phrase}' detected ('{hyp_text[:70]}')"
                )

            # 3c. Length-ratio check (catches runaway hallucination or severe truncation)
            if len(ref_words) >= 5:
                ratio = len(hyp_words) / len(ref_words)
                if ratio > 2.0 or ratio < 0.35:
                    errors.append(
                        f"Scene {num:02d} [ASR-LENGTH]: severe word-count mismatch ({len(hyp_words)} vs {len(ref_words)} ref, ratio={ratio:.2f}; asr='{hyp_text[:60]}')"
                    )
                elif ratio > 1.50 or ratio < 0.60:
                    warnings.append(
                        f"Scene {num:02d} [ASR-LENGTH]: word-count drift ({len(hyp_words)} vs {len(ref_words)} ref, ratio={ratio:.2f}; asr='{hyp_text[:60]}')"
                    )

            # 3d. Normalized Word Error Rate
            wer = _word_error_rate(ref_words, hyp_words)
            if wer > 0.35:
                errors.append(
                    f"Scene {num:02d} [ASR-WER-HIGH]: WER={wer:.0%} (ref='{raw_spoken[:60]}' vs asr='{hyp_text[:60]}')"
                )
            elif wer > 0.18:
                warnings.append(
                    f"Scene {num:02d} [ASR-WER]: WER={wer:.0%} (ref='{raw_spoken[:60]}' vs asr='{hyp_text[:60]}')"
                )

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
                    f"[VIDEO-JITTER]: high-frequency frame-to-frame shake detected on {osc_rate:.1%} of frames "
                    f"({osc_frames}/{valid_frames}) — check for zoompan integer shudder!"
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
    parser.add_argument("--mode", choices=["images", "verify-facts", "audio", "video", "both", "all"], default="both")
    parser.add_argument("--whisper", dest="use_whisper", action="store_true", default=True, help="Enable local faster-whisper ASR check (default: ON)")
    parser.add_argument("--no-whisper", dest="use_whisper", action="store_false", help="Skip faster-whisper ASR check")
    parser.add_argument("--whisper-model", default=None, help="faster-whisper model size (default: small.en for English, small otherwise)")
    parser.add_argument("--no-preview", action="store_true", help="Skip generating concatenated _qa_preview.mp3 for Mode A review")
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
