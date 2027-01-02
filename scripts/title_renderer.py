"""
Google Flow Story Studio — Story-Dependent Title & End-Card Renderer (0 Video Credits)

Renders cinema-grade, anti-slop intro title overlays, atmospheric micro-sting cards,
and YouTube-safe asymmetric end screens as 2x-supersampled transparent RGBA layers
(Pillow + bundled OFL fonts) for smooth sub-pixel compositing in export_video.py.

Design invariants:
- Zero black outlines (borderw=0); legibility via directional gradient scrims & soft diffuse shadows.
- Zero OS-font roulette (no Impact, no Georgia oldstyle numerals); ships 6 curated OFL presets.
- Story-dependent palette derivation from story_config.json['colorPalettes'] when omitted.
- Respects YouTube 16:9 End Screen safe zones (right_card leaves x:1140..1790, y:320..686 clear).
"""

from __future__ import annotations

import colorsys
import math
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image, ImageDraw, ImageFilter, ImageFont

FONTS_DIR = Path(__file__).resolve().parent.parent / "assets" / "fonts"

# ---------------------------------------------------------------------------
# Curated OFL Archetype Presets (all static TTF with native lining numerals)
# ---------------------------------------------------------------------------
TITLE_PRESETS: dict[str, dict[str, Any]] = {
    "gothic_whimsy": {
        "displayFont": "Fraunces-SemiBold.ttf",
        "metaFont": "PlusJakartaSans-Medium.ttf",
        "case": "title",
        "displayTracking": 0.015,
        "metaTracking": 0.28,
        "bg": "#120F16",
        "ink": "#F4EDE2",
        "mutedInk": "#C2B8AA",
        "accent": "#D49B54",
        "grain": 0.035,
        "ruleStyle": "hairline",
    },
    "prestige_drama": {
        "displayFont": "CormorantGaramond-SemiBold.ttf",
        "metaFont": "Inter-Medium.ttf",
        "case": "title",
        "displayTracking": 0.03,
        "metaTracking": 0.34,
        "bg": "#101113",
        "ink": "#F2F0EC",
        "mutedInk": "#B5B1AA",
        "accent": "#C7B8A1",
        "grain": 0.03,
        "ruleStyle": "hairline",
    },
    "noir_mystery": {
        "displayFont": "Cinzel-SemiBold.ttf",
        "metaFont": "IBMPlexMono-Medium.ttf",
        "case": "upper",
        "displayTracking": 0.12,
        "metaTracking": 0.28,
        "bg": "#0D0D10",
        "ink": "#ECE9E2",
        "mutedInk": "#A9A59D",
        "accent": "#B85A4A",
        "grain": 0.045,
        "ruleStyle": "hairline",
    },
    "scifi_clean": {
        "displayFont": "SpaceGrotesk-SemiBold.ttf",
        "metaFont": "JetBrainsMono-Medium.ttf",
        "case": "upper",
        "displayTracking": 0.08,
        "metaTracking": 0.30,
        "bg": "#0B1016",
        "ink": "#E8F0F4",
        "mutedInk": "#9CB0BC",
        "accent": "#6BC4C0",
        "grain": 0.025,
        "ruleStyle": "tick",
    },
    "cozy_storybook": {
        "displayFont": "Lora-SemiBold.ttf",
        "metaFont": "DMSans-Medium.ttf",
        "case": "title",
        "displayTracking": 0.01,
        "metaTracking": 0.24,
        "bg": "#181310",
        "ink": "#F7F1E5",
        "mutedInk": "#CBBFA9",
        "accent": "#D99F52",
        "grain": 0.025,
        "ruleStyle": "hairline",
    },
    "pulp_adventure": {
        "displayFont": "BebasNeue-Regular.ttf",
        "metaFont": "WorkSans-Medium.ttf",
        "case": "upper",
        "displayTracking": 0.09,
        "metaTracking": 0.26,
        "bg": "#131010",
        "ink": "#F6F2EB",
        "mutedInk": "#C2B9AD",
        "accent": "#E09132",
        "grain": 0.035,
        "ruleStyle": "bar",
    },
}

DEFAULT_PRESET = "prestige_drama"


@dataclass
class ResolvedTitleStyle:
    preset: str
    display_font_path: Path
    meta_font_path: Path
    case: str
    display_tracking: float
    meta_tracking: float
    bg_rgb: tuple[int, int, int]
    ink_rgb: tuple[int, int, int]
    muted_ink_rgb: tuple[int, int, int]
    accent_rgb: tuple[int, int, int]
    grain: float
    rule_style: str


@dataclass
class AnimatedLayer:
    """A pre-rendered 1080p RGBA layer with staggered fade & vertical settle timing."""

    rgba: np.ndarray  # shape (H, W, 4), uint8
    delay_s: float = 0.0
    fade_in_s: float = 0.45
    fade_out_s: float = 0.45
    slide_px: float = 10.0  # settles upward from +slide_px to 0 during fade-in


# ---------------------------------------------------------------------------
# Color & Font Utilities
# ---------------------------------------------------------------------------
def _hex_to_rgb(h: str, fallback: tuple[int, int, int]) -> tuple[int, int, int]:
    s = (h or "").strip().lstrip("#")
    if len(s) == 6:
        try:
            return (int(s[0:2], 16), int(s[2:4], 16), int(s[4:6], 16))
        except ValueError:
            pass
    return fallback


def _clamp_accent(rgb: tuple[int, int, int]) -> tuple[int, int, int]:
    """Keep accent refined (moderate saturation <= 0.62, readable lightness 0.56..0.72)."""
    r, g, b = rgb[0] / 255.0, rgb[1] / 255.0, rgb[2] / 255.0
    h, l, s = colorsys.rgb_to_hls(r, g, b)
    s = min(0.62, max(0.28, s))
    l = min(0.72, max(0.56, l))
    nr, ng, nb = colorsys.hls_to_rgb(h, l, s)
    return (int(round(nr * 255)), int(round(ng * 255)), int(round(nb * 255)))


def _darken_bg(rgb: tuple[int, int, int]) -> tuple[int, int, int]:
    """Derive a deep shadow matte (lightness ~7%) tinted by the story's dark palette."""
    r, g, b = rgb[0] / 255.0, rgb[1] / 255.0, rgb[2] / 255.0
    h, l, s = colorsys.rgb_to_hls(r, g, b)
    s = min(0.32, s)
    l = min(0.09, max(0.055, l * 0.55))
    nr, ng, nb = colorsys.hls_to_rgb(h, l, s)
    return (int(round(nr * 255)), int(round(ng * 255)), int(round(nb * 255)))


def _derive_palette_from_config(cfg: dict[str, Any], preset_spec: dict[str, Any]) -> dict[str, tuple[int, int, int]]:
    bg = _hex_to_rgb(preset_spec["bg"], (18, 15, 22))
    ink = _hex_to_rgb(preset_spec["ink"], (244, 237, 226))
    muted = _hex_to_rgb(preset_spec["mutedInk"], (190, 180, 168))
    accent = _hex_to_rgb(preset_spec["accent"], (212, 155, 84))

    palettes = cfg.get("colorPalettes", {})
    if isinstance(palettes, dict) and palettes:
        all_hexes: list[str] = []
        for p in palettes.values():
            if isinstance(p, dict) and isinstance(p.get("hex"), list):
                all_hexes.extend(str(x) for x in p["hex"])
        rgbs = [_hex_to_rgb(h, (-1, -1, -1)) for h in all_hexes]
        rgbs = [c for c in rgbs if c[0] >= 0]
        if rgbs:
            # Darkest palette tone -> tinted bg matte
            darkest = min(rgbs, key=lambda c: 0.2126 * c[0] + 0.7152 * c[1] + 0.0722 * c[2])
            bg = _darken_bg(darkest)
            # Most chromatic mid-bright tone -> restrained accent
            best_acc = max(
                rgbs,
                key=lambda c: colorsys.rgb_to_hls(c[0] / 255.0, c[1] / 255.0, c[2] / 255.0)[2]
                * (0.3 + colorsys.rgb_to_hls(c[0] / 255.0, c[1] / 255.0, c[2] / 255.0)[1]),
            )
            accent = _clamp_accent(best_acc)

    return {"bg": bg, "ink": ink, "mutedInk": muted, "accent": accent}


def _resolve_font_file(name: str, fallback_name: str) -> Path:
    candidates = [
        FONTS_DIR / name,
        FONTS_DIR / f"{name}.ttf",
        FONTS_DIR / fallback_name,
        FONTS_DIR / "Inter-Medium.ttf",
    ]
    for p in candidates:
        if p.exists():
            return p
    # Last-resort system fallback if assets/fonts was stripped
    for sys_p in [
        Path("C:/Windows/Fonts/segoeuib.ttf"),
        Path("/System/Library/Fonts/Helvetica.ttc"),
        Path("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"),
    ]:
        if sys_p.exists():
            return sys_p
    raise FileNotFoundError(f"No font found for {name} in {FONTS_DIR}")


def resolve_title_style(cfg: dict[str, Any], preset_override: str | None = None) -> ResolvedTitleStyle:
    vcfg = cfg.get("video", {}) if isinstance(cfg, dict) else {}
    td = vcfg.get("titleDesign", {}) if isinstance(vcfg.get("titleDesign"), dict) else {}

    preset_name = (preset_override or td.get("preset") or DEFAULT_PRESET).strip().lower()
    if preset_name not in TITLE_PRESETS:
        preset_name = DEFAULT_PRESET
    spec = TITLE_PRESETS[preset_name]

    derived = _derive_palette_from_config(cfg, spec)
    pal_override = td.get("palette", {}) if isinstance(td.get("palette"), dict) else {}

    bg_rgb = _hex_to_rgb(pal_override.get("bg", ""), derived["bg"])
    ink_rgb = _hex_to_rgb(pal_override.get("ink", ""), derived["ink"])
    muted_rgb = _hex_to_rgb(pal_override.get("mutedInk", ""), derived["mutedInk"])
    accent_rgb = _hex_to_rgb(pal_override.get("accent", ""), derived["accent"])

    typo = td.get("typography", {}) if isinstance(td.get("typography"), dict) else {}
    display_font = _resolve_font_file(str(typo.get("displayFont") or spec["displayFont"]), spec["displayFont"])
    meta_font = _resolve_font_file(str(typo.get("metaFont") or spec["metaFont"]), spec["metaFont"])

    return ResolvedTitleStyle(
        preset=preset_name,
        display_font_path=display_font,
        meta_font_path=meta_font,
        case=str(typo.get("case") or spec["case"]).lower(),
        display_tracking=float(typo.get("displayTracking", spec["displayTracking"])),
        meta_tracking=float(typo.get("metaTracking", spec["metaTracking"])),
        bg_rgb=bg_rgb,
        ink_rgb=ink_rgb,
        muted_ink_rgb=muted_rgb,
        accent_rgb=accent_rgb,
        grain=float(td.get("grain", spec["grain"])),
        rule_style=str(td.get("ruleStyle") or spec["ruleStyle"]).lower(),
    )


def _apply_case(text: str, case_mode: str) -> str:
    t = (text or "").strip()
    if case_mode == "upper":
        return t.upper()
    if case_mode == "lower":
        return t.lower()
    return t


# ---------------------------------------------------------------------------
# 2x-Supersampled Tracked Typography & Soft Shadow Primitives
# ---------------------------------------------------------------------------
def _measure_tracked(font: ImageFont.FreeTypeFont, text: str, tracking_px: float) -> float:
    if not text:
        return 0.0
    total = 0.0
    for idx, ch in enumerate(text):
        total += font.getlength(ch)
        if idx < len(text) - 1:
            total += tracking_px
    return total


def _wrap_tracked_lines(
    font: ImageFont.FreeTypeFont,
    text: str,
    tracking_px: float,
    max_width: float,
    max_lines: int = 2,
) -> list[str]:
    text = text.strip()
    if not text:
        return []
    if _measure_tracked(font, text, tracking_px) <= max_width or max_lines <= 1:
        return [text]
    words = text.split()
    if len(words) <= 1:
        return [text]
    # Try balanced 2-line split first for display titles
    best_split: tuple[str, str] | None = None
    best_score = 1e12
    for i in range(1, len(words)):
        l1 = " ".join(words[:i])
        l2 = " ".join(words[i:])
        w1 = _measure_tracked(font, l1, tracking_px)
        w2 = _measure_tracked(font, l2, tracking_px)
        if w1 <= max_width and w2 <= max_width:
            score = abs(w1 - w2) + (0.08 * max_width if w1 < w2 * 0.55 else 0.0)
            if score < best_score:
                best_score = score
                best_split = (l1, l2)
    if best_split:
        return [best_split[0], best_split[1]]

    # Greedy fallback
    lines: list[str] = []
    cur = ""
    for w in words:
        cand = f"{cur} {w}".strip() if cur else w
        if not cur or _measure_tracked(font, cand, tracking_px) <= max_width:
            cur = cand
        else:
            lines.append(cur)
            cur = w
            if len(lines) >= max_lines - 1:
                break
    if cur:
        lines.append(cur)
    return lines[:max_lines]


def _draw_tracked_text(
    img: Image.Image,
    x: float,
    y: float,
    text: str,
    font: ImageFont.FreeTypeFont,
    fill: tuple[int, int, int, int],
    tracking_px: float,
    align: str = "left",
    shadow_alpha: int = 120,
    shadow_radius: int = 14,
    shadow_dy: int = 4,
) -> float:
    """Draws tracked text with a soft diffuse ambient shadow (zero hard outlines)."""
    if not text:
        return 0.0
    total_w = _measure_tracked(font, text, tracking_px)
    start_x = x - total_w / 2.0 if align == "center" else (x - total_w if align == "right" else x)

    if shadow_alpha > 0:
        sh = Image.new("RGBA", img.size, (0, 0, 0, 0))
        sd = ImageDraw.Draw(sh)
        cx = start_x
        for ch in text:
            sd.text((cx, y + shadow_dy), ch, font=font, fill=(0, 0, 0, shadow_alpha))
            cx += font.getlength(ch) + tracking_px
        sh = sh.filter(ImageFilter.GaussianBlur(radius=shadow_radius))
        img.alpha_composite(sh)

    draw = ImageDraw.Draw(img)
    cx = start_x
    for ch in text:
        draw.text((cx, y), ch, font=font, fill=fill)
        cx += font.getlength(ch) + tracking_px
    return total_w


def _draw_accent_rule(
    img: Image.Image,
    x0: float,
    y: float,
    length: float,
    color: tuple[int, int, int],
    rule_style: str,
    align: str = "left",
    scale: int = 2,
) -> None:
    draw = ImageDraw.Draw(img)
    lx0 = x0 - length / 2.0 if align == "center" else x0
    lx1 = lx0 + length
    if rule_style == "bar":
        h = 5 * scale
        draw.rectangle([lx0, y, lx1, y + h], fill=(*color, 215))
    elif rule_style == "tick":
        h = max(2, int(1.5 * scale))
        draw.rectangle([lx0, y, lx1, y + h], fill=(*color, 185))
        # Subtle sci-fi end ticks
        tk = 6 * scale
        draw.rectangle([lx0, y - tk // 2, lx0 + h, y + h + tk // 2], fill=(*color, 215))
        draw.rectangle([lx1 - h, y - tk // 2, lx1, y + h + tk // 2], fill=(*color, 215))
    else:
        # Refined editorial hairline
        h = max(2, int(1.5 * scale))
        draw.rectangle([lx0, y, lx1, y + h], fill=(*color, 175))


def _downsample_rgba(img_2x: Image.Image, width: int, height: int) -> np.ndarray:
    out = img_2x.resize((width, height), Image.Resampling.LANCZOS)
    return np.asarray(out, dtype=np.uint8)


def _fit_display_font(
    font_path: Path,
    text: str,
    base_size_px: int,
    min_size_px: int,
    tracking_em: float,
    max_width: float,
    max_lines: int = 2,
) -> tuple[ImageFont.FreeTypeFont, list[str], float]:
    size = base_size_px
    while size >= min_size_px:
        font = ImageFont.truetype(str(font_path), size=size)
        tracking_px = size * tracking_em
        lines = _wrap_tracked_lines(font, text, tracking_px, max_width, max_lines=max_lines)
        widest = max((_measure_tracked(font, ln, tracking_px) for ln in lines), default=0.0)
        if widest <= max_width or size == min_size_px:
            return font, lines, tracking_px
        size -= 4
    font = ImageFont.truetype(str(font_path), size=min_size_px)
    return font, [text], min_size_px * tracking_em


# ---------------------------------------------------------------------------
# Gradient Scrims & Atmospheric Matte Backgrounds
# ---------------------------------------------------------------------------
def build_corner_scrim_rgba(
    width: int,
    height: int,
    bg_rgb: tuple[int, int, int],
    position: str = "bottom_left",
    peak_alpha: float = 0.68,
) -> np.ndarray:
    """Soft directional scrim behind title_over_scene1 so artwork stays vivid."""
    ys = np.linspace(0.0, 1.0, height, dtype=np.float32)[:, None]
    xs = np.linspace(0.0, 1.0, width, dtype=np.float32)[None, :]

    if position == "top_left":
        # Soft radial-ish corner gradient anchored at upper-left
        d = np.sqrt((xs / 0.72) ** 2 + (ys / 0.48) ** 2)
        a = np.clip(1.0 - d, 0.0, 1.0) ** 1.65 * peak_alpha
    elif position == "center_subtle":
        # Gentle horizontal cinematic band across center
        band = np.clip(1.0 - np.abs(ys - 0.5) / 0.30, 0.0, 1.0) ** 1.5
        a = band * (peak_alpha * 0.78)
    else:
        # bottom_left (prestige TV default): smooth lift from lower-left corner
        d = np.sqrt((xs / 0.76) ** 2 + ((1.0 - ys) / 0.48) ** 2)
        a = np.clip(1.0 - d, 0.0, 1.0) ** 1.60 * peak_alpha

    rgba = np.zeros((height, width, 4), dtype=np.uint8)
    rgba[:, :, 0] = bg_rgb[0]
    rgba[:, :, 1] = bg_rgb[1]
    rgba[:, :, 2] = bg_rgb[2]
    rgba[:, :, 3] = np.clip(np.rint(a * 255.0), 0, 255).astype(np.uint8)
    return rgba


def build_endcard_scrim_rgba(
    width: int,
    height: int,
    bg_rgb: tuple[int, int, int],
    layout: str = "right_card",
) -> np.ndarray:
    """Directional dark scrim for the living end screen (dark on text side, atmospheric on card side)."""
    ys = np.linspace(0.0, 1.0, height, dtype=np.float32)[:, None]
    xs = np.linspace(0.0, 1.0, width, dtype=np.float32)[None, :]

    if layout == "centered_minimal":
        # Slightly darker upper half for centered editorial lockup, clean vignette overall
        v = 0.52 + 0.24 * np.clip(1.0 - ys / 0.65, 0.0, 1.0)
        a = np.broadcast_to(v, (height, width))
    else:
        # right_card: rich 0.80 matte on left 45% tapering smoothly to 0.46 on right
        horiz = 0.80 - 0.34 * np.clip((xs - 0.18) / 0.62, 0.0, 1.0)
        # Subtle edge vignette boost
        edge = 0.10 * ((xs - 0.5) ** 2 + (ys - 0.5) ** 2) * 4.0
        a = np.clip(horiz + edge, 0.0, 0.88)

    rgba = np.zeros((height, width, 4), dtype=np.uint8)
    rgba[:, :, 0] = bg_rgb[0]
    rgba[:, :, 1] = bg_rgb[1]
    rgba[:, :, 2] = bg_rgb[2]
    rgba[:, :, 3] = np.clip(np.rint(a * 255.0), 0, 255).astype(np.uint8)
    return rgba


def prepare_atmospheric_plate_rgb(
    bg_image: Path | None,
    width: int,
    height: int,
    style: ResolvedTitleStyle,
    blur_sigma: float = 5.0,
    brightness: float = 0.72,
    saturation: float = 0.82,
    seed: int = 42,
) -> np.ndarray:
    """
    Prepares a softly graded, subtly blurred & film-grained 1080p RGB plate
    (or a radially-lit dark textured matte if bg_image is None).
    Never produces muddy boxblur=18 smudges or flat #000 voids.
    """
    if bg_image is not None and bg_image.exists():
        im = Image.open(bg_image).convert("RGB")
        # Aspect-fill crop to exact width x height
        src_w, src_h = im.size
        scale = max(width / src_w, height / src_h)
        nw, nh = int(round(src_w * scale)), int(round(src_h * scale))
        im = im.resize((nw, nh), Image.Resampling.LANCZOS)
        left = (nw - width) // 2
        top = (nh - height) // 2
        im = im.crop((left, top, left + width, top + height))
        if blur_sigma > 0.2:
            im = im.filter(ImageFilter.GaussianBlur(radius=blur_sigma))
        arr = np.asarray(im, dtype=np.float32)
        # Gentle desaturation + dimming + subtle tint toward bg_rgb
        luma = arr[:, :, 0:1] * 0.2126 + arr[:, :, 1:2] * 0.7152 + arr[:, :, 2:3] * 0.0722
        arr = luma + (arr - luma) * saturation
        arr = arr * brightness
        bg_vec = np.array(style.bg_rgb, dtype=np.float32).reshape(1, 1, 3)
        arr = arr * 0.85 + bg_vec * 0.15
    else:
        # Subtly lit radial dark matte tinted to story shadow tone
        ys = np.linspace(-1.0, 1.0, height, dtype=np.float32)[:, None]
        xs = np.linspace(-1.0, 1.0, width, dtype=np.float32)[None, :]
        r2 = xs * xs * 0.7 + ys * ys
        glow = np.exp(-r2 * 1.4)[:, :, None]
        bg_vec = np.array(style.bg_rgb, dtype=np.float32).reshape(1, 1, 3)
        acc_vec = np.array(style.accent_rgb, dtype=np.float32).reshape(1, 1, 3)
        arr = bg_vec * (0.75 + 0.55 * glow) + acc_vec * (0.045 * glow)

    # Fine monochromatic organic film grain
    if style.grain > 0.001:
        rng = np.random.default_rng(seed)
        noise = rng.normal(0.0, style.grain * 255.0, size=(height, width, 1)).astype(np.float32)
        arr = arr + noise

    return np.clip(np.rint(arr), 0, 255).astype(np.uint8)


# ---------------------------------------------------------------------------
# Public Layer Generators
# ---------------------------------------------------------------------------
def build_title_overlay_layers(
    series_title: str,
    ep_number: int,
    ep_title: str,
    style: ResolvedTitleStyle,
    width: int = 1920,
    height: int = 1080,
    position: str = "bottom_left",
    is_pilot: bool = False,
) -> list[AnimatedLayer]:
    """
    Generates layers for `title_over_scene1` (default for Ep 02+):
    Layer 0: Soft corner gradient scrim
    Layer 1: Tracked small-caps eyebrow + short accent hairline
    Layer 2: Hero title (Episode title on Ep 02+, Series title on Pilot)
    """
    S = 2
    W2, H2 = width * S, height * S

    eyebrow_text = (
        f"SEASON 01  ·  EPISODE {ep_number:02d}"
        if is_pilot
        else f"{series_title.upper()}  ·  EPISODE {ep_number:02d}"
    )
    hero_raw = series_title if is_pilot else ep_title
    hero_text = _apply_case(hero_raw, style.case)

    scrim = AnimatedLayer(
        rgba=build_corner_scrim_rgba(width, height, style.bg_rgb, position=position),
        delay_s=0.0,
        fade_in_s=0.45,
        fade_out_s=0.55,
        slide_px=0.0,
    )

    meta_size = int(20 * S)
    meta_font = ImageFont.truetype(str(style.meta_font_path), size=meta_size)
    meta_track = meta_size * style.meta_tracking

    align = "center" if position == "center_subtle" else "left"
    max_w = int((width * 0.62 if align == "center" else width * 0.56) * S)
    disp_font, hero_lines, disp_track = _fit_display_font(
        style.display_font_path,
        hero_text,
        base_size_px=int((64 if align == "center" else 54) * S),
        min_size_px=int(34 * S),
        tracking_em=style.display_tracking,
        max_width=max_w,
        max_lines=2,
    )

    line_h = int(disp_font.size * 1.16)
    block_h = meta_size + int(16 * S) + len(hero_lines) * line_h + int(20 * S)

    if position == "top_left":
        anchor_x = int(96 * S)
        top_y = int(86 * S)
    elif position == "center_subtle":
        anchor_x = W2 // 2
        top_y = (H2 - block_h) // 2
    else:
        # bottom_left: sits gracefully above the lower-12% YouTube scrub/caption zone
        anchor_x = int(96 * S)
        top_y = H2 - int(116 * S) - block_h

    # Layer 1: Eyebrow + hairline rule
    l1 = Image.new("RGBA", (W2, H2), (0, 0, 0, 0))
    _draw_tracked_text(
        l1,
        anchor_x,
        top_y,
        eyebrow_text,
        meta_font,
        (*style.muted_ink_rgb, 235),
        meta_track,
        align=align,
        shadow_alpha=115,
        shadow_radius=12,
    )
    rule_y = top_y + meta_size + int(14 * S)
    _draw_accent_rule(
        l1,
        anchor_x,
        rule_y,
        length=int((72 if align == "center" else 56) * S),
        color=style.accent_rgb,
        rule_style=style.rule_style,
        align=align,
        scale=S,
    )

    # Layer 2: Hero title
    l2 = Image.new("RGBA", (W2, H2), (0, 0, 0, 0))
    cur_y = rule_y + int(18 * S)
    for ln in hero_lines:
        _draw_tracked_text(
            l2,
            anchor_x,
            cur_y,
            ln,
            disp_font,
            (*style.ink_rgb, 250),
            disp_track,
            align=align,
            shadow_alpha=135,
            shadow_radius=16,
        )
        cur_y += line_h

    return [
        scrim,
        AnimatedLayer(rgba=_downsample_rgba(l1, width, height), delay_s=0.10, fade_in_s=0.45, fade_out_s=0.50, slide_px=7.0),
        AnimatedLayer(rgba=_downsample_rgba(l2, width, height), delay_s=0.22, fade_in_s=0.50, fade_out_s=0.50, slide_px=10.0),
    ]


def build_micro_sting_layers(
    series_title: str,
    season_num: int,
    ep_number: int,
    ep_title: str,
    style: ResolvedTitleStyle,
    width: int = 1920,
    height: int = 1080,
    is_pilot: bool = False,
) -> list[AnimatedLayer]:
    """
    Generates staggered centered RGBA layers for `micro_sting` (1.8s atmospheric card,
    used for Pilots, Season Finales, Standalones, or explicit --intro-style micro_sting).
    """
    S = 2
    W2, H2 = width * S, height * S
    cx = W2 // 2

    if is_pilot:
        eyebrow = f"SEASON {season_num:02d}  ·  EPISODE {ep_number:02d}"
        hero = _apply_case(series_title, style.case)
        sub = _apply_case(ep_title, style.case)
    else:
        eyebrow = f"{series_title.upper()}  ·  EPISODE {ep_number:02d}"
        hero = _apply_case(ep_title, style.case)
        sub = ""

    meta_size = int(22 * S)
    meta_font = ImageFont.truetype(str(style.meta_font_path), size=meta_size)
    meta_track = meta_size * style.meta_tracking

    disp_font, hero_lines, disp_track = _fit_display_font(
        style.display_font_path,
        hero,
        base_size_px=int((92 if is_pilot else 76) * S),
        min_size_px=int(48 * S),
        tracking_em=style.display_tracking,
        max_width=int(width * 0.78 * S),
        max_lines=2,
    )
    line_h = int(disp_font.size * 1.15)

    sub_size = int(30 * S)
    sub_font = ImageFont.truetype(str(style.display_font_path), size=sub_size)
    sub_track = sub_size * (style.display_tracking + 0.02)

    total_h = meta_size + int(28 * S) + len(hero_lines) * line_h + (int(44 * S) + sub_size if sub else int(24 * S))
    top_y = (H2 - total_h) // 2

    # Layer 1: Eyebrow
    l1 = Image.new("RGBA", (W2, H2), (0, 0, 0, 0))
    _draw_tracked_text(
        l1, cx, top_y, eyebrow, meta_font, (*style.muted_ink_rgb, 230), meta_track,
        align="center", shadow_alpha=90, shadow_radius=10,
    )

    # Layer 2: Hero title
    l2 = Image.new("RGBA", (W2, H2), (0, 0, 0, 0))
    cur_y = top_y + meta_size + int(26 * S)
    for ln in hero_lines:
        _draw_tracked_text(
            l2, cx, cur_y, ln, disp_font, (*style.ink_rgb, 252), disp_track,
            align="center", shadow_alpha=125, shadow_radius=18,
        )
        cur_y += line_h

    # Layer 3: Hairline accent rule (+ optional subtitle on pilot)
    l3 = Image.new("RGBA", (W2, H2), (0, 0, 0, 0))
    rule_y = cur_y + int(16 * S)
    _draw_accent_rule(
        l3, cx, rule_y, length=int(92 * S), color=style.accent_rgb,
        rule_style=style.rule_style, align="center", scale=S,
    )
    if sub:
        _draw_tracked_text(
            l3, cx, rule_y + int(26 * S), sub, sub_font, (*style.muted_ink_rgb, 235), sub_track,
            align="center", shadow_alpha=90, shadow_radius=12,
        )

    return [
        AnimatedLayer(rgba=_downsample_rgba(l1, width, height), delay_s=0.06, fade_in_s=0.36, fade_out_s=0.38, slide_px=6.0),
        AnimatedLayer(rgba=_downsample_rgba(l2, width, height), delay_s=0.14, fade_in_s=0.42, fade_out_s=0.38, slide_px=10.0),
        AnimatedLayer(rgba=_downsample_rgba(l3, width, height), delay_s=0.24, fade_in_s=0.38, fade_out_s=0.38, slide_px=6.0),
    ]


def build_end_card_layers(
    series_title: str,
    season_num: int,
    next_ep_number: int | None,
    next_ep_title: str | None,
    style: ResolvedTitleStyle,
    width: int = 1920,
    height: int = 1080,
    layout: str = "right_card",
    episode_type: str = "standard",
    headline_text: str = "",
    cta_text: str = "",
    show_next_episode: bool = True,
) -> list[AnimatedLayer]:
    """
    Generates staggered RGBA layers for Beat 2 of the Outro (Living YouTube End Screen).
    - layout='right_card': Editorial copy lives in x:110..900, leaving x:1140..1790, y:320..686
      clean for YouTube's native clickable Next Episode / Playlist card & Subscribe badge.
    - Never injects cliché 'TO BE CONTINUED...' or 'SUBSCRIBE FOR...' unless explicitly set.
    """
    S = 2
    W2, H2 = width * S, height * S

    scrim = AnimatedLayer(
        rgba=build_endcard_scrim_rgba(width, height, style.bg_rgb, layout=layout),
        delay_s=0.0,
        fade_in_s=0.45,
        fade_out_s=0.60,
        slide_px=0.0,
    )

    # Determine restrained editorial copy from episode_type + next episode availability
    if episode_type == "season_finale" or (next_ep_number is None and episode_type != "standalone"):
        eyebrow = headline_text.upper() if headline_text else f"END OF SEASON {season_num:02d}"
        hero_raw = series_title
        footer = cta_text or ""
    elif episode_type == "standalone" or not show_next_episode or next_ep_number is None:
        eyebrow = headline_text.upper() if headline_text else series_title.upper()
        hero_raw = cta_text or series_title
        footer = ""
    else:
        eyebrow = headline_text.upper() if headline_text else f"NEXT  ·  EPISODE {next_ep_number:02d}"
        hero_raw = next_ep_title or f"Episode {next_ep_number:02d}"
        footer = cta_text or series_title.upper()

    hero_text = _apply_case(hero_raw, style.case)

    align = "center" if layout == "centered_minimal" else "left"
    anchor_x = W2 // 2 if align == "center" else int(116 * S)
    max_w = int((width * 0.72 if align == "center" else width * 0.42) * S)

    meta_size = int(21 * S)
    meta_font = ImageFont.truetype(str(style.meta_font_path), size=meta_size)
    meta_track = meta_size * style.meta_tracking

    disp_font, hero_lines, disp_track = _fit_display_font(
        style.display_font_path,
        hero_text,
        base_size_px=int((68 if align == "center" else 62) * S),
        min_size_px=int(38 * S),
        tracking_em=style.display_tracking,
        max_width=max_w,
        max_lines=2,
    )
    line_h = int(disp_font.size * 1.15)

    foot_size = int(18 * S)
    foot_font = ImageFont.truetype(str(style.meta_font_path), size=foot_size)
    foot_track = foot_size * (style.meta_tracking * 0.85)

    block_h = meta_size + int(22 * S) + len(hero_lines) * line_h + int(34 * S) + (foot_size if footer else 0)
    top_y = int(190 * S) if align == "center" else (H2 - block_h) // 2 - int(12 * S)

    # Layer 1: Eyebrow
    l1 = Image.new("RGBA", (W2, H2), (0, 0, 0, 0))
    _draw_tracked_text(
        l1, anchor_x, top_y, eyebrow, meta_font, (*style.accent_rgb, 240), meta_track,
        align=align, shadow_alpha=100, shadow_radius=12,
    )

    # Layer 2: Hero next-episode / finale title
    l2 = Image.new("RGBA", (W2, H2), (0, 0, 0, 0))
    cur_y = top_y + meta_size + int(20 * S)
    for ln in hero_lines:
        _draw_tracked_text(
            l2, anchor_x, cur_y, ln, disp_font, (*style.ink_rgb, 250), disp_track,
            align=align, shadow_alpha=125, shadow_radius=16,
        )
        cur_y += line_h

    # Layer 3: Hairline divider + subtle series footer
    l3 = Image.new("RGBA", (W2, H2), (0, 0, 0, 0))
    rule_y = cur_y + int(18 * S)
    _draw_accent_rule(
        l3, anchor_x, rule_y, length=int((88 if align == "center" else 68) * S),
        color=style.accent_rgb, rule_style=style.rule_style, align=align, scale=S,
    )
    if footer:
        _draw_tracked_text(
            l3, anchor_x, rule_y + int(24 * S), footer, foot_font, (*style.muted_ink_rgb, 200), foot_track,
            align=align, shadow_alpha=90, shadow_radius=10,
        )

    return [
        scrim,
        AnimatedLayer(rgba=_downsample_rgba(l1, width, height), delay_s=0.12, fade_in_s=0.45, fade_out_s=0.55, slide_px=6.0),
        AnimatedLayer(rgba=_downsample_rgba(l2, width, height), delay_s=0.22, fade_in_s=0.50, fade_out_s=0.55, slide_px=10.0),
        AnimatedLayer(rgba=_downsample_rgba(l3, width, height), delay_s=0.34, fade_in_s=0.45, fade_out_s=0.55, slide_px=6.0),
    ]


# ---------------------------------------------------------------------------
# Per-Frame Alpha & Vertical-Settle Compositor (0.000 px Jitter)
# ---------------------------------------------------------------------------
def _ease_out_cubic(u: float) -> float:
    u = max(0.0, min(1.0, u))
    return 1.0 - (1.0 - u) ** 3


def composite_animated_layers(
    base_rgb: np.ndarray,
    layers: list[AnimatedLayer],
    t_sec: float,
    window_start_s: float,
    window_dur_s: float,
) -> np.ndarray:
    """
    Composites staggered AnimatedLayer RGBA overlays onto a (H, W, 3) uint8 frame
    at timestamp t_sec within [window_start_s, window_start_s + window_dur_s].
    """
    rel = t_sec - window_start_s
    if rel < 0.0 or rel > window_dur_s or not layers:
        return base_rgb

    out = base_rgb.astype(np.float32)
    h = base_rgb.shape[0]

    for layer in layers:
        t_in = rel - layer.delay_s
        if t_in <= 0.0:
            continue
        rem = window_dur_s - rel
        if rem <= 0.0:
            continue

        a_in = _ease_out_cubic(t_in / layer.fade_in_s) if layer.fade_in_s > 0.01 else 1.0
        a_out = _ease_out_cubic(rem / layer.fade_out_s) if (layer.fade_out_s > 0.01 and rem < layer.fade_out_s) else 1.0
        alpha_mult = a_in * a_out
        if alpha_mult <= 0.002:
            continue

        dy = int(round(layer.slide_px * (1.0 - a_in))) if layer.slide_px > 0.01 else 0
        src = layer.rgba
        if dy != 0 and abs(dy) < h:
            # Shift overlay downward by dy pixels (settling upward toward 0)
            if dy > 0:
                src_slice = src[: h - dy]
                dst_slice = out[dy:]
            else:
                src_slice = src[-dy:]
                dst_slice = out[: h + dy]
            a = (src_slice[:, :, 3:4].astype(np.float32) / 255.0) * alpha_mult
            dst_slice[:] = dst_slice * (1.0 - a) + src_slice[:, :, :3].astype(np.float32) * a
        else:
            a = (src[:, :, 3:4].astype(np.float32) / 255.0) * alpha_mult
            out = out * (1.0 - a) + src[:, :, :3].astype(np.float32) * a

    return np.clip(np.rint(out), 0, 255).astype(np.uint8)
