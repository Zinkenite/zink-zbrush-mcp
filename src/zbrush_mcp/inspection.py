"""Quality metrics and orthographic previews sharing the same camera as picking."""

import io

import numpy as np
from PIL import Image, ImageDraw
from scipy.ndimage import gaussian_filter
from scipy.spatial.transform import Rotation

from .spatial import path_for, vec


def uv_areas(source):
    uv = []
    areas = []
    with open(source, encoding="utf-8-sig", errors="replace") as stream:
        for line in stream:
            row = line.partition("#")[0].split()
            if row[:1] == ["vt"]:
                uv.append(list(map(float, row[1:3])))
            if row[:1] == ["f"]:
                refs = [s.split("/") for s in row[1:]]
                if any(len(r) < 2 or not r[1] for r in refs):
                    return None
                ids = [int(r[1]) for r in refs]
                if any(i == 0 or abs(i) > len(uv) for i in ids):
                    return None
                poly = np.asarray([uv[i - 1 if i > 0 else i] for i in ids])
                for i in range(1, len(poly) - 1):
                    areas.append(abs(np.linalg.det(poly[[i, i + 1]] - poly[0])) / 2)
    return np.array(areas) if np.isfinite(areas).all() else None


def inspect(s, deep=False):
    m = s.surface
    counts = np.bincount(m.edges_unique_inverse)
    a = m.area_faces
    changed = np.linalg.norm(s.vertices - s.base.v, axis=1)
    dot = np.sum(m.face_normals * s.base.mesh.face_normals, axis=1)
    mirror = s.vertices.copy()
    mirror[:, 0] = m.bounds[:, 0].sum() - mirror[:, 0]
    degenerate = a <= max(np.max(a) * 1e-12, 1e-24)
    report = {
        "boundary_edges": int((counts == 1).sum()),
        "nonmanifold_edges": int((counts > 2).sum()),
        "degenerate_faces": int(degenerate.sum()),
        "normal_reversals": int((dot < 0).sum()),
        "inconsistent_winding": not m.is_winding_consistent,
        "watertight": bool(m.is_watertight),
        "area_variation": float(a.std() / max(a.mean(), 1e-24)),
        "symmetry_x_rms": float(np.mean(s.tree.query(mirror)[0] ** 2) ** 0.5),
        "changed_vertices": int((changed > 1e-9).sum()),
        "peak": float(changed.max()),
        "volume_change_percent": float(100 * (m.volume / s.base.mesh.volume - 1))
        if s.base.mesh.is_volume
        else None,
        "uv_area_variation": None,
        "intersecting_pairs": None,
        "sampled_thickness": None,
    }
    if s.uv is not None:
        ratio = s.uv / np.maximum(a, 1e-24)
        report.update(
            uv_area_variation=float(ratio.std() / max(ratio.mean(), 1e-24)),
            collapsed_uv=int((s.uv == 0).sum()),
        )
    if deep:
        # Count transverse edge/triangle crossings, excluding incident faces.
        pairs = set()
        edges = m.edges_unique
        for start in range(0, len(edges), 512):
            chunk = edges[start : start + 512]
            p, q = m.vertices[chunk].transpose(1, 0, 2)
            loc, rays, faces = m.ray.intersects_location(p, q - p)
            for x, r, f in zip(loc, rays, faces):
                if not set(chunk[r]).intersection(m.faces[f]) and np.linalg.norm(
                    x - p[r]
                ) < np.linalg.norm(q[r] - p[r]):
                    pairs.add((start + int(r), int(f)))
        report["intersecting_pairs"] = len(pairs)
        if m.is_volume:
            ids = np.linspace(0, len(a) - 1, min(len(a), 256), dtype=int)
            offset = m.scale * 1e-6
            center = m.triangles_center[ids]
            inward = -m.face_normals[ids]
            hits, rays, _ = m.ray.intersects_location(
                center + offset * inward, inward, multiple_hits=False
            )
            if len(hits):
                report["sampled_thickness"] = float(
                    np.min(np.linalg.norm(hits - center[rays], axis=1))
                )
    report["blocking"] = any(
        report[k]
        for k in (
            "nonmanifold_edges",
            "degenerate_faces",
            "normal_reversals",
            "intersecting_pairs",
        )
    )
    return report


class Camera:
    def __init__(self, s, size, angles, zoom, pan):
        self.size = size
        self.r = Rotation.from_euler("xyz", vec(angles), degrees=True).as_matrix()
        self.center = s.base.v.min(0) / 2 + s.base.v.max(0) / 2
        self.scale = (
            0.90 * size * zoom / max(np.linalg.norm(np.ptp(s.base.v, axis=0)), 1e-12)
        )
        self.offset = np.array(pan) + (size - 1) / 2

    def project(self, v):
        q = (v - self.center) @ self.r.T
        q[..., :2] = q[..., :2] * [self.scale, -self.scale] + self.offset
        return q

    def pick(self, s, pixel):
        xy = (np.array(pixel) - self.offset) / [self.scale, -self.scale]
        depth = self.project(s.vertices)[:, 2].max() + max(s.surface.scale, 1)
        origin = self.center + np.r_[xy, depth] @ self.r
        hits, _, faces = s.surface.ray.intersects_location(
            [origin], [-self.r[2]], multiple_hits=False
        )
        if not len(hits):
            return {"hit": False}
        return {
            "hit": True,
            "xyz": hits[0].tolist(),
            "normal": s.surface.face_normals[faces[0]].tolist(),
        }

    def render(self, s, mode, reference=None):
        n = self.size
        z = np.full((n, n), -np.inf)
        ids = np.full((n, n), -1, dtype=int)
        wire = np.zeros_like(ids, bool)
        xyz = self.project(s.vertices)
        for i, tri in enumerate(xyz[s.surface.faces]):
            x0, y0 = np.maximum(np.ceil(tri[:, :2].min(0)).astype(int), 0)
            x1, y1 = np.minimum(np.floor(tri[:, :2].max(0)).astype(int), n - 1)
            if x1 < x0 or y1 < y0:
                continue
            a, b, c = tri
            u, v = b - a, c - a
            det = u[0] * v[1] - u[1] * v[0]
            if abs(det) < 1e-10:
                continue
            box = np.s_[y0 : y1 + 1, x0 : x1 + 1]
            y, x = np.ogrid[y0 : y1 + 1, x0 : x1 + 1]
            f = ((x - a[0]) * v[1] - (y - a[1]) * v[0]) / det
            g = ((y - a[1]) * u[0] - (x - a[0]) * u[1]) / det
            depth = a[2] + f * u[2] + g * v[2]
            mask = (f >= 0) & (g >= 0) & (f + g <= 1) & (depth > z[box])
            z[box][mask] = depth[mask]
            ids[box][mask] = i
            wire[box][mask] = np.minimum(np.minimum(f, g), 1 - f - g)[mask] < 0.035
        valid = ids >= 0
        if not valid.any():
            raise ValueError("No visible faces. Check zoom, pan or view.")
        image = np.zeros((n, n, 3), float)
        faces = ids[valid]
        normals = s.surface.face_normals[faces] @ self.r.T
        depth = z[valid]
        normalized = (depth - depth.min()) / max(np.ptp(depth), 1e-12)
        if mode == "normals":
            colors = (normals + 1) / 2
        elif mode == "depth":
            colors = normalized[:, None]
        elif mode == "silhouette":
            colors = 1
        elif mode == "ao":
            field = np.zeros_like(z)
            field[valid] = normalized
            mean = gaussian_filter(field, 5) / np.maximum(
                gaussian_filter(valid.astype(float), 5), 1e-9
            )
            colors = np.clip(1 - 8 * (mean[valid] - normalized), 0, 1)[:, None]
        elif mode in ("difference", "curvature"):
            values = np.linalg.norm(
                s.vertices - s.base.v
                if mode == "difference"
                else (s.l @ s.vertices) / np.maximum(s.g.sum(axis=1).A1[:, None], 1),
                axis=1,
            )
            value = values[s.surface.faces].mean(1)[faces] / max(values.max(), 1e-12)
            colors = np.stack([value, 1 - abs(2 * value - 1), 1 - value], axis=1)
        elif mode == "ids":
            labels = getattr(s, "labels", np.zeros(len(s.vertices), int))
            for i, w in enumerate(s.regions.values(), 1):
                labels[w > 0] = i
            colors = (
                (labels[s.surface.faces[faces, 0], None] + 1)
                * np.array([71, 131, 197])
                % 255
            ) / 255
        else:
            colors = (0.24 + 0.76 * np.clip(normals @ [-0.35, 0.45, 0.82], 0, 1))[
                :, None
            ] * [1, 0.89, 0.77]
        image[valid] = colors
        if mode == "wireframe":
            image[wire] = 0.12
        out = Image.fromarray(np.uint8(255 * np.clip(image, 0, 1)))
        if mode == "landmarks":
            draw = ImageDraw.Draw(out)
            for i, (name, index) in enumerate(s.landmarks.items(), 1):
                x, y = xyz[index, :2]
                draw.ellipse((x - 3, y - 3, x + 3, y + 3), fill="red")
                draw.text((x + 4, y), f"{i} {name}", fill="white")
        score = None
        if reference:
            with Image.open(path_for(reference, ".png")) as im:
                ref = im.convert("RGBA").resize((n, n))
                mask = (
                    np.asarray(ref.getchannel("A")) > 127
                    if ref.getchannel("A").getextrema()[0] < 255
                    else np.asarray(ref.convert("L")) > 127
                )
                score = float((valid & mask).sum() / (valid | mask).sum())
                out = Image.blend(out, ref.convert("RGB"), 0.45)
        buf = io.BytesIO()
        out.save(buf, format="PNG")
        return buf.getvalue(), score
