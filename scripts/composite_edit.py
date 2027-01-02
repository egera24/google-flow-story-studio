#!/usr/bin/env python3
"""
Alignment-checked ROI feather-compositor for localized Google Flow edits.

Prevents VAE re-encoding drift on untouched regions of a frame after a
`flow_local_edit` (e.g. fixing one character's face or removing a chest dot
without smearing secondary characters on the opposite side of the image).

How it works:
  1. Estimates sub-pixel global (dx, dy) translation shift between the edited
     image and the original root image using background pixels OUTSIDE the ROI
     (via FFT phase correlation), and shifts the edited image back into exact
     registration.
  2. Fails closed (unless --force) if the global shift exceeds --max-shift-px
     (default 6.0 px), which indicates the edit reframed the scene rather than
     editing in-place.
  3. Matches local border luminance/color gain along a ring around the ROI so
     there is no visible tonal step.
  4. Applies a Gaussian-feathered mask strictly inside the requested ROI box
     and writes the composited image, plus reports border seam delta.

Usage:
  python composite_edit.py <original.jpg> <edited.jpg> <out.jpg> --box 0.04,0.18,0.36,0.62 [--feather 14] [--max-shift-px 6.0]
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

import numpy as np
from PIL import Image, ImageFilter


def _estimate_shift_fft(ref_gray: np.ndarray, mov_gray: np.ndarray, mask_bg: np.ndarray) -> tuple[float, float]:
    """Estimate (dx, dy) shift to align mov -> ref using masked phase correlation."""
    a = (ref_gray - ref_gray[mask_bg].mean()) * mask_bg
    b = (mov_gray - mov_gray[mask_bg].mean()) * mask_bg
    fa = np.fft.fft2(a)
    fb = np.fft.fft2(b)
    cps = fa * np.conj(fb)
    denom = np.abs(cps)
    denom[denom < 1e-8] = 1.0
    corr = np.fft.ifft2(cps / denom).real

    h, w = corr.shape
    iy, ix = np.unravel_index(np.argmax(corr), corr.shape)
    dy = float(iy if iy <= h // 2 else iy - h)
    dx = float(ix if ix <= w // 2 else ix - w)

    # Parabolic sub-pixel refinement around peak
    if 0 < iy < h - 1:
        y_m, y_0, y_p = corr[(iy - 1) % h, ix], corr[iy, ix], corr[(iy + 1) % h, ix]
        d = (y_m - 2 * y_0 + y_p)
        if abs(d) > 1e-8:
            dy += 0.5 * (y_m - y_p) / d
    if 0 < ix < w - 1:
        x_m, x_0, x_p = corr[iy, (ix - 1) % w], corr[iy, ix], corr[iy, (ix + 1) % w]
        d = (x_m - 2 * x_0 + x_p)
        if abs(d) > 1e-8:
            dx += 0.5 * (x_m - x_p) / d
    return dx, dy


def composite_roi(
    orig_path: Path,
    edit_path: Path,
    out_path: Path,
    box: tuple[float, float, float, float],
    feather: int = 12,
    max_shift_px: float = 6.0,
    force: bool = False,
) -> dict:
    orig_im = Image.open(orig_path).convert("RGB")
    edit_im = Image.open(edit_path).convert("RGB")
    w, h = orig_im.size
    if edit_im.size != (w, h):
        edit_im = edit_im.resize((w, h), Image.Resampling.LANCZOS)

    x1n, y1n, x2n, y2n = box
    x1, y1 = max(0, int(round(w * x1n))), max(0, int(round(h * y1n)))
    x2, y2 = min(w, int(round(w * x2n))), min(h, int(round(h * y2n)))
    if x2 <= x1 or y2 <= y1:
        raise ValueError(f"Invalid ROI box: {box}")

    orig_arr = np.asarray(orig_im, dtype=np.float32)
    edit_arr = np.asarray(edit_im, dtype=np.float32)

    # Background mask (exclude ROI + margin)
    bg_mask = np.ones((h, w), dtype=bool)
    pad = max(16, feather * 2)
    bg_mask[max(0, y1 - pad):min(h, y2 + pad), max(0, x1 - pad):min(w, x2 + pad)] = False
    if bg_mask.sum() < (h * w * 0.1):
        bg_mask[:, :] = True

    ref_gray = orig_arr.mean(axis=2)
    mov_gray = edit_arr.mean(axis=2)
    dx, dy = _estimate_shift_fft(ref_gray, mov_gray, bg_mask)
    shift_mag = float(np.hypot(dx, dy))

    if shift_mag > max_shift_px and not force:
        raise RuntimeError(
            f"[COMPOSITE-ABORT] Global shift {shift_mag:.2f}px (dx={dx:.2f}, dy={dy:.2f}) "
            f"exceeds max_shift_px={max_shift_px}. Edit reframed the image; use full edited image or regenerate."
        )

    # Sub-pixel translate edit_im by (dx, dy) to register with orig_im
    aligned_edit = edit_im.transform(
        (w, h),
        Image.Transform.AFFINE,
        (1.0, 0.0, -dx, 0.0, 1.0, -dy),
        resample=Image.Resampling.BICUBIC,
    )
    aligned_arr = np.asarray(aligned_edit, dtype=np.float32)

    # Match per-channel gain/offset on a 12px ring immediately outside the ROI
    ring_pad = 12
    ring = np.zeros((h, w), dtype=bool)
    ring[max(0, y1 - ring_pad):min(h, y2 + ring_pad), max(0, x1 - ring_pad):min(w, x2 + ring_pad)] = True
    ring[y1:y2, x1:x2] = False
    if ring.sum() > 50:
        for c in range(3):
            o_mean = float(orig_arr[:, :, c][ring].mean())
            e_mean = float(aligned_arr[:, :, c][ring].mean())
            delta = np.clip(o_mean - e_mean, -12.0, 12.0)
            aligned_arr[:, :, c] = np.clip(aligned_arr[:, :, c] + delta, 0.0, 255.0)

    # Build feathered alpha mask strictly inside ROI
    mask_im = Image.new("L", (w, h), 0)
    mask_arr = np.zeros((h, w), dtype=np.uint8)
    inset = min(feather, max(1, (x2 - x1) // 6), max(1, (y2 - y1) // 6))
    mask_arr[y1 + inset:y2 - inset, x1 + inset:x2 - inset] = 255
    mask_im = Image.fromarray(mask_arr, mode="L").filter(ImageFilter.GaussianBlur(radius=max(1, feather // 2)))
    alpha = (np.asarray(mask_im, dtype=np.float32) / 255.0)[:, :, None]

    comp = np.clip(orig_arr * (1.0 - alpha) + aligned_arr * alpha, 0.0, 255.0).astype(np.uint8)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    fmt = "PNG" if out_path.suffix.lower() == ".png" else "JPEG"
    save_kwargs = {"quality": 100, "subsampling": 0} if fmt == "JPEG" else {}
    Image.fromarray(comp, mode="RGB").save(out_path, format=fmt, **save_kwargs)

    # Seam diagnostic: mean absolute difference along the ROI ring after alignment
    seam_mad = float(np.abs(orig_arr[ring] - aligned_arr[ring]).mean()) if ring.sum() > 0 else 0.0
    return {"dx": round(dx, 2), "dy": round(dy, 2), "shift_px": round(shift_mag, 2), "seam_mad": round(seam_mad, 2)}


def main() -> int:
    p = argparse.ArgumentParser(description="Alignment-checked ROI feather-compositor for Flow local edits.")
    p.add_argument("original", type=Path)
    p.add_argument("edited", type=Path)
    p.add_argument("output", type=Path)
    p.add_argument("--box", required=True, help="Normalized ROI x1,y1,x2,y2 (e.g. 0.04,0.18,0.36,0.62)")
    p.add_argument("--feather", type=int, default=12)
    p.add_argument("--max-shift-px", type=float, default=6.0)
    p.add_argument("--force", action="store_true")
    args = p.parse_args()

    parts = [float(x.strip()) for x in args.box.split(",")]
    if len(parts) != 4:
        print("ERROR: --box must have 4 comma-separated floats x1,y1,x2,y2", file=sys.stderr)
        return 2

    info = composite_roi(
        args.original,
        args.edited,
        args.output,
        (parts[0], parts[1], parts[2], parts[3]),
        feather=args.feather,
        max_shift_px=args.max_shift_px,
        force=args.force,
    )
    print(f"[COMPOSITE-OK] {args.output} (shift={info['shift_px']}px dx={info['dx']} dy={info['dy']}, seam_mad={info['seam_mad']})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
