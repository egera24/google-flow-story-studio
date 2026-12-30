"""
Google Flow Story Studio — Story-Agnostic 3D Architectural Blockout Renderer
Renders deterministic, color-coded, shaded 16:9 3D layout ("Spatial Cage") PNGs
from a declarative JSON room/set definition (`set_3d.json`).

Use the rendered 3D blockout alongside a Master Painted Plate in Google Flow
(Nano Banana 3) to lock exact camera elevation, perspective, architectural
module/door counts, color zones, and relative character scale across any angle.

Usage:
    python render_blockout.py <set_3d.json> --camera <cam_name> --out <out.png>
    python render_blockout.py <set_3d.json> --all --out-dir <dir>
"""

from __future__ import annotations

import argparse
import json
import math
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image, ImageDraw


def parse_hex_color(value: str | list[int] | tuple[int, int, int]) -> tuple[int, int, int]:
    if isinstance(value, (list, tuple)) and len(value) >= 3:
        return int(value[0]), int(value[1]), int(value[2])
    s = str(value).strip().lstrip("#")
    if len(s) == 3:
        s = "".join(c * 2 for c in s)
    if len(s) != 6:
        return (180, 180, 180)
    return int(s[0:2], 16), int(s[2:4], 16), int(s[4:6], 16)


def normalize(v: np.ndarray) -> np.ndarray:
    n = float(np.linalg.norm(v))
    return v / n if n > 1e-9 else v


def build_camera_basis(pos: np.ndarray, look_at: np.ndarray, up_hint: np.ndarray | None = None):
    """Returns (forward, right, up) unit vectors in world space (+Z up)."""
    forward = normalize(look_at - pos)
    up_ref = np.array([0.0, 0.0, 1.0], dtype=np.float64) if up_hint is None else normalize(up_hint)
    if abs(float(np.dot(forward, up_ref))) > 0.999:
        up_ref = np.array([0.0, 1.0, 0.0], dtype=np.float64)
    right = normalize(np.cross(forward, up_ref))
    up = normalize(np.cross(right, forward))
    return forward, right, up


def clip_polygon_near(pts_cam: list[np.ndarray], z_near: float = 0.05) -> list[np.ndarray]:
    """Sutherland-Hodgman clip against z_cam >= z_near."""
    if not pts_cam:
        return []
    out: list[np.ndarray] = []
    n = len(pts_cam)
    for i in range(n):
        a = pts_cam[i]
        b = pts_cam[(i + 1) % n]
        a_in = a[2] >= z_near
        b_in = b[2] >= z_near
        if a_in and b_in:
            out.append(b)
        elif a_in and not b_in:
            t = (z_near - a[2]) / (b[2] - a[2])
            out.append(a + t * (b - a))
        elif not a_in and b_in:
            t = (z_near - a[2]) / (b[2] - a[2])
            out.append(a + t * (b - a))
            out.append(b)
    return out


def box_faces(min_pt: list[float], size: list[float], color: tuple[int, int, int], face_colors: dict[str, Any] | None = None):
    """Yields (verts_world[4], normal_world, rgb) for the 6 faces of an axis-aligned box."""
    x0, y0, z0 = [float(v) for v in min_pt]
    dx, dy, dz = [float(v) for v in size]
    x1, y1, z1 = x0 + dx, y0 + dy, z0 + dz
    fc = face_colors or {}

    def col(name: str) -> tuple[int, int, int]:
        return parse_hex_color(fc[name]) if name in fc else color

    # Outward normals (+X East, +Y North, +Z Up)
    faces = [
        ("south", [[x0, y0, z0], [x1, y0, z0], [x1, y0, z1], [x0, y0, z1]], [0, -1, 0]),
        ("north", [[x1, y1, z0], [x0, y1, z0], [x0, y1, z1], [x1, y1, z1]], [0, 1, 0]),
        ("west",  [[x0, y1, z0], [x0, y0, z0], [x0, y0, z1], [x0, y1, z1]], [-1, 0, 0]),
        ("east",  [[x1, y0, z0], [x1, y1, z0], [x1, y1, z1], [x1, y0, z1]], [1, 0, 0]),
        ("top",   [[x0, y0, z1], [x1, y0, z1], [x1, y1, z1], [x0, y1, z1]], [0, 0, 1]),
        ("bottom",[[x0, y1, z0], [x1, y1, z0], [x1, y0, z0], [x0, y0, z0]], [0, 0, -1]),
    ]
    for name, verts, norm in faces:
        if fc.get(name) is None and name in fc:
            continue  # explicitly hidden face
        yield np.array(verts, dtype=np.float64), np.array(norm, dtype=np.float64), col(name)


def cylinder_faces(center: list[float], radius: float, height: float, color: tuple[int, int, int], segments: int = 16):
    cx, cy, z0 = [float(v) for v in center]
    z1 = z0 + float(height)
    r = float(radius)
    angles = [2.0 * math.pi * i / segments for i in range(segments)]
    ring_bot = [[cx + r * math.cos(a), cy + r * math.sin(a), z0] for a in angles]
    ring_top = [[cx + r * math.cos(a), cy + r * math.sin(a), z1] for a in angles]

    for i in range(segments):
        j = (i + 1) % segments
        mid_a = 0.5 * (angles[i] + (angles[j] if j > 0 else 2.0 * math.pi))
        norm = np.array([math.cos(mid_a), math.sin(mid_a), 0.0], dtype=np.float64)
        verts = np.array([ring_bot[i], ring_bot[j], ring_top[j], ring_top[i]], dtype=np.float64)
        yield verts, norm, color

    # Top cap
    yield np.array(ring_top, dtype=np.float64), np.array([0.0, 0.0, 1.0], dtype=np.float64), color


def checkered_floor_faces(
    min_pt: list[float],
    size: list[float],
    tile_size: float,
    color_a: tuple[int, int, int],
    color_b: tuple[int, int, int],
):
    x0, y0, z0 = [float(v) for v in min_pt]
    dx, dy = float(size[0]), float(size[1])
    nx = max(1, int(math.ceil(dx / tile_size)))
    ny = max(1, int(math.ceil(dy / tile_size)))
    norm = np.array([0.0, 0.0, 1.0], dtype=np.float64)
    for ix in range(nx):
        tx0 = x0 + ix * tile_size
        tx1 = min(x0 + dx, tx0 + tile_size)
        for iy in range(ny):
            ty0 = y0 + iy * tile_size
            ty1 = min(y0 + dy, ty0 + tile_size)
            col = color_a if (ix + iy) % 2 == 0 else color_b
            verts = np.array([[tx0, ty0, z0], [tx1, ty0, z0], [tx1, ty1, z0], [tx0, ty1, z0]], dtype=np.float64)
            yield verts, norm, col


def rasterize_triangle_zbuf(
    img_rgb: np.ndarray,
    zbuf: np.ndarray,
    p0: np.ndarray,
    p1: np.ndarray,
    p2: np.ndarray,
    color: tuple[int, int, int],
    z_bias: float = 0.0,
) -> None:
    """Vectorized barycentric triangle rasterizer with perspective-correct depth."""
    h, w, _ = img_rgb.shape
    min_x = max(0, int(math.floor(min(p0[0], p1[0], p2[0]))))
    max_x = min(w - 1, int(math.ceil(max(p0[0], p1[0], p2[0]))))
    min_y = max(0, int(math.floor(min(p0[1], p1[1], p2[1]))))
    max_y = min(h - 1, int(math.ceil(max(p0[1], p1[1], p2[1]))))
    if min_x > max_x or min_y > max_y:
        return

    denom = (p1[1] - p2[1]) * (p0[0] - p2[0]) + (p2[0] - p1[0]) * (p0[1] - p2[1])
    if abs(denom) < 1e-6:
        return

    xs = np.arange(min_x, max_x + 1, dtype=np.float64) + 0.5
    ys = np.arange(min_y, max_y + 1, dtype=np.float64) + 0.5
    gx, gy = np.meshgrid(xs, ys)

    w0 = ((p1[1] - p2[1]) * (gx - p2[0]) + (p2[0] - p1[0]) * (gy - p2[1])) / denom
    w1 = ((p2[1] - p0[1]) * (gx - p2[0]) + (p0[0] - p2[0]) * (gy - p2[1])) / denom
    w2 = 1.0 - w0 - w1

    mask = (w0 >= -1e-4) & (w1 >= -1e-4) & (w2 >= -1e-4)
    if not np.any(mask):
        return

    inv_z = w0 / p0[2] + w1 / p1[2] + w2 / p2[2]
    z = (1.0 / np.maximum(inv_z, 1e-9)) + z_bias

    sub_z = zbuf[min_y : max_y + 1, min_x : max_x + 1]
    vis = mask & (z < sub_z)
    if not np.any(vis):
        return

    sub_z[vis] = z[vis]
    sub_rgb = img_rgb[min_y : max_y + 1, min_x : max_x + 1]
    sub_rgb[vis] = color


def draw_zbuf_line(
    img_rgb: np.ndarray,
    zbuf: np.ndarray,
    a: np.ndarray,
    b: np.ndarray,
    color: tuple[int, int, int],
    thickness: int = 2,
    z_eps: float = 0.015,
) -> None:
    """Draws a crisp 3D depth-tested edge outline on top of visible faces."""
    h, w, _ = img_rgb.shape
    dist = max(abs(b[0] - a[0]), abs(b[1] - a[1]))
    steps = max(2, int(math.ceil(dist)))
    if steps > 4000:
        steps = 4000
    t = np.linspace(0.0, 1.0, steps)
    xs = np.round(a[0] + t * (b[0] - a[0])).astype(np.int32)
    ys = np.round(a[1] + t * (b[1] - a[1])).astype(np.int32)
    inv_z = (1.0 - t) / a[2] + t / b[2]
    zs = 1.0 / np.maximum(inv_z, 1e-9)

    in_bounds = (xs >= 0) & (xs < w) & (ys >= 0) & (ys < h)
    xs, ys, zs = xs[in_bounds], ys[in_bounds], zs[in_bounds]
    if xs.size == 0:
        return

    vis = zs <= (zbuf[ys, xs] + z_eps)
    xs, ys = xs[vis], ys[vis]
    if xs.size == 0:
        return

    r = max(0, thickness // 2)
    for dy in range(-r, r + 1):
        for dx in range(-r, r + 1):
            nx = np.clip(xs + dx, 0, w - 1)
            ny = np.clip(ys + dy, 0, h - 1)
            img_rgb[ny, nx] = color


def render_camera(scene: dict[str, Any], camera_name: str, out_path: Path) -> dict[str, Any]:
    cameras = scene.get("cameras") or {}
    if camera_name not in cameras:
        raise KeyError(f"Camera '{camera_name}' not found. Available: {sorted(cameras.keys())}")
    cam = cameras[camera_name]

    out_w = int(cam.get("width", 1280))
    out_h = int(cam.get("height", 720))
    pos = np.array(cam["pos"], dtype=np.float64)
    look_at = np.array(cam["lookAt"], dtype=np.float64)
    vfov = math.radians(float(cam.get("vfovDeg", 46.0)))
    fy = (out_h * 0.5) / math.tan(vfov * 0.5)
    fx = fy
    cx = out_w * 0.5
    cy = out_h * 0.5

    forward, right, up = build_camera_basis(pos, look_at)
    light_dir = normalize(np.array(scene.get("lightDir", [0.45, -0.55, 0.70]), dtype=np.float64))
    ambient = float(scene.get("ambient", 0.52))
    bg_color = parse_hex_color(scene.get("backgroundColor", "#EAE3D2"))
    default_edge = parse_hex_color(scene.get("edgeColor", "#1E1B18"))

    img_rgb = np.zeros((out_h, out_w, 3), dtype=np.uint8)
    img_rgb[:, :] = bg_color
    zbuf = np.full((out_h, out_w), 1e9, dtype=np.float64)

    def world_to_cam(pt: np.ndarray) -> np.ndarray:
        d = pt - pos
        return np.array([float(np.dot(d, right)), float(np.dot(d, up)), float(np.dot(d, forward))], dtype=np.float64)

    def project(pt_cam: np.ndarray) -> np.ndarray:
        sx = cx + (pt_cam[0] * fx) / pt_cam[2]
        sy = cy - (pt_cam[1] * fy) / pt_cam[2]
        return np.array([sx, sy, pt_cam[2]], dtype=np.float64)

    edge_segments: list[tuple[np.ndarray, np.ndarray, tuple[int, int, int], int]] = []
    poly_count = 0

    for elem in scene.get("elements", []):
        etype = str(elem.get("type", "box")).lower()
        col = parse_hex_color(elem.get("color", "#CCCCCC"))
        draw_edges = bool(elem.get("drawEdges", True))
        edge_col = parse_hex_color(elem.get("edgeColor", default_edge))
        edge_w = int(elem.get("edgeWidth", 2))
        z_bias = float(elem.get("zBias", 0.0))
        double_sided = bool(elem.get("doubleSided", False))

        if etype == "box":
            gen = box_faces(elem["min"], elem["size"], col, elem.get("faceColors"))
        elif etype == "cylinder":
            gen = cylinder_faces(
                elem["center"],
                float(elem["radius"]),
                float(elem["height"]),
                col,
                int(elem.get("segments", 16)),
            )
        elif etype == "checkered_floor":
            gen = checkered_floor_faces(
                elem["min"],
                elem["size"],
                float(elem.get("tileSize", 0.45)),
                parse_hex_color(elem.get("colorA", "#E8D8C8")),
                parse_hex_color(elem.get("colorB", "#D17B74")),
            )
            draw_edges = bool(elem.get("drawEdges", False))
        else:
            continue

        for verts_w, norm_w, face_rgb in gen:
            # Backface culling in world space (unless doubleSided)
            view_vec = pos - verts_w[0]
            if not double_sided and float(np.dot(norm_w, view_vec)) <= 0.0:
                continue

            pts_cam = [world_to_cam(v) for v in verts_w]
            clipped = clip_polygon_near(pts_cam, z_near=0.05)
            if len(clipped) < 3:
                continue

            proj = [project(p) for p in clipped]
            lambert = max(0.0, float(np.dot(norm_w, light_dir)))
            shade = min(1.08, ambient + (1.0 - ambient) * lambert)
            shaded_rgb = (
                min(255, int(round(face_rgb[0] * shade))),
                min(255, int(round(face_rgb[1] * shade))),
                min(255, int(round(face_rgb[2] * shade))),
            )

            # Fan triangulation
            for i in range(1, len(proj) - 1):
                rasterize_triangle_zbuf(img_rgb, zbuf, proj[0], proj[i], proj[i + 1], shaded_rgb, z_bias=z_bias)
            poly_count += 1

            if draw_edges:
                for i in range(len(proj)):
                    edge_segments.append((proj[i], proj[(i + 1) % len(proj)], edge_col, edge_w))

    # Draw crisp depth-tested architectural outlines
    for a, b, ecol, ew in edge_segments:
        draw_zbuf_line(img_rgb, zbuf, a, b, ecol, thickness=ew)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    im = Image.fromarray(img_rgb, mode="RGB")
    im.save(out_path, format="PNG")
    return {"camera": camera_name, "out": str(out_path), "size": [out_w, out_h], "polygons": poly_count}


def main() -> None:
    parser = argparse.ArgumentParser(description="Render 3D architectural blockout PNGs from a declarative set_3d.json")
    parser.add_argument("scene_json", help="Path to set_3d.json")
    parser.add_argument("--camera", help="Single camera preset name to render")
    parser.add_argument("--out", help="Output PNG path (when using --camera)")
    parser.add_argument("--all", action="store_true", help="Render all cameras in set_3d.json")
    parser.add_argument("--out-dir", help="Output directory (when using --all)")
    args = parser.parse_args()

    scene_path = Path(args.scene_json).resolve()
    scene = json.loads(scene_path.read_text(encoding="utf-8-sig"))

    if args.all:
        out_dir = Path(args.out_dir or (scene_path.parent / "blockouts")).resolve()
        for cname in scene.get("cameras", {}):
            res = render_camera(scene, cname, out_dir / f"blockout_{cname}.png")
            print(f"[BLOCKOUT-OK] {res['camera']} -> {res['out']} ({res['polygons']} faces)")
    else:
        if not args.camera or not args.out:
            parser.error("Provide --camera and --out (or --all)")
        res = render_camera(scene, args.camera, Path(args.out).resolve())
        print(f"[BLOCKOUT-OK] {res['camera']} -> {res['out']} ({res['polygons']} faces)")


if __name__ == "__main__":
    main()
