"""Offline operations in OBJ export space. Preserve vertex and polygon order."""

import hashlib
import itertools
import json
from pathlib import Path

import numpy as np
import trimesh
from scipy.sparse import coo_matrix
from scipy.sparse.csgraph import dijkstra
from scipy.spatial import cKDTree
from scipy.spatial.transform import Rotation


def path_for(name, extension=".obj"):
    path = Path(name)
    if (
        not path.is_absolute()
        or path.suffix.lower() != extension
        or path.drive.startswith("\\\\")
    ):
        raise ValueError(f"Expected absolute local {extension} path")
    return path


def vec(x):
    v = np.asarray(x, dtype=float)
    if v.shape != (3,) or not np.isfinite(v).all():
        raise ValueError("Expected three finite coordinates")
    return v


def unit(x):
    v = vec(x)
    n = np.linalg.norm(v)
    if not n:
        raise ValueError("Zero direction")
    return v / n


def write_obj(output, vertices, faces):
    if not np.isfinite(vertices).all():
        raise ValueError("Nonfinite output")
    with path_for(output).open("x", encoding="ascii") as f:
        np.savetxt(f, vertices, fmt="v %.17g %.17g %.17g")
        for face in faces:
            f.write("f " + " ".join(str(int(i) + 1) for i in face) + "\n")
    return {"filepath": output, "vertices": len(vertices), "faces": len(faces)}


class Mesh:
    def __init__(self, source):
        points, faces, triangles, edges = [], [], [], []
        self.groups = {}
        group = "default"
        digest = hashlib.sha256()
        with path_for(source).open(encoding="utf-8-sig", errors="replace") as stream:
            for line in stream:
                row = line.partition("#")[0].split()
                if not row:
                    continue
                if row[0] == "v":
                    points.append(list(map(float, row[1:4])))
                elif row[0] == "g":
                    group = " ".join(row[1:]) or "default"
                elif row[0] == "f":
                    ids = [int(x.split("/")[0]) for x in row[1:]]
                    face = [i - 1 if i >= 0 else len(points) + i for i in ids]
                    if (
                        len(face) not in (3, 4)
                        or min(face) < 0
                        or len(set(face)) != len(face)
                    ):
                        raise ValueError("Invalid triangle or quad")
                    digest.update((" ".join(str(i + 1) for i in face) + "\n").encode())
                    faces.append(face)
                    self.groups.setdefault(group, set()).update(face)
                    edges.extend(zip(face, face[1:] + face[:1]))
                    triangles.append(face[:3])
                    if len(face) == 4:
                        triangles.append([face[0], face[2], face[3]])
        self.v = np.asarray(points, dtype=float)
        self.faces = faces
        if (
            not faces
            or max(map(max, faces)) >= len(points)
            or self.v.shape != (len(points), 3)
            or not np.isfinite(self.v).all()
        ):
            raise ValueError("Empty or invalid mesh")
        digest.update(str(len(points)).encode())
        self.topology = digest.hexdigest()
        self.mesh = trimesh.Trimesh(self.v, triangles, process=False)
        self.edges = np.unique(np.sort(edges, axis=1), axis=0)

    def graph(self, weighted=False):
        a, b = self.edges.T
        w = (
            np.linalg.norm(self.v[a] - self.v[b], axis=1)
            if weighted
            else np.ones(len(a))
        )
        return coo_matrix(
            (np.r_[w, w], (np.r_[a, b], np.r_[b, a])), shape=(len(self.v),) * 2
        ).tocsr()

    def laplace(self):
        graph = self.graph()
        degree = graph.sum(axis=1).A1
        return (graph @ self.v - degree[:, None] * self.v) / np.maximum(
            degree[:, None], 1
        )

    def analyze(self, point, axis):
        m = self.mesh
        tree = cKDTree(self.v)
        dist, i = tree.query(vec(point))
        reflected = self.v.copy()
        reflected[:, axis] = m.bounds[:, axis].sum() - reflected[:, axis]
        deviation = tree.query(reflected)[0]
        return {
            "vertices": len(self.v),
            "faces": len(self.faces),
            "bounds": m.bounds.tolist(),
            "dimensions": m.extents.tolist(),
            "center": m.bounds.mean(axis=0).tolist(),
            "area": float(m.area),
            "watertight": bool(m.is_watertight),
            "volume": float(m.volume) if m.is_volume else None,
            "topology": self.topology,
            "nearest": {
                "index": int(i),
                "distance": float(dist),
                "xyz": self.v[i].tolist(),
                "normal": m.vertex_normals[i].tolist(),
                "laplacian": float(np.linalg.norm(self.laplace()[i])),
            },
            "symmetry_rms": float(np.mean(deviation**2) ** 0.5),
            "groups": list(self.groups)[:100],
        }

    def ray(self, origin, direction):
        o, d = vec(origin), unit(direction)
        a, b, c = self.mesh.triangles.transpose(1, 0, 2)
        e, f = b - a, c - a
        h = np.cross(d, f)
        dot = lambda x, y: np.einsum("ij,ij->i", x, y)
        det = dot(e, h)
        q = np.cross(o - a, e)
        with np.errstate(divide="ignore", invalid="ignore"):
            u, v, t = dot(o - a, h) / det, (q @ d) / det, dot(f, q) / det
        valid = (u >= 0) & (v >= 0) & (u + v <= 1) & (t >= 0) & np.isfinite(t)
        if not valid.any():
            return {"hit": False}
        i = np.argmin(np.where(valid, t, np.inf))
        return {
            "hit": True,
            "distance": float(t[i]),
            "xyz": (o + d * t[i]).tolist(),
            "normal": self.mesh.face_normals[i].tolist(),
            "vertices": self.mesh.faces[i].tolist(),
        }

    def compare(self, other):
        if self.topology != other.topology:
            raise ValueError("Different topology")
        d = np.linalg.norm(self.v - other.v, axis=1)
        return {
            "changed": int((d > 1e-9).sum()),
            "maximum": float(d.max()),
            "rms": float(np.mean(d * d) ** 0.5),
            "peak_vertex": int(d.argmax()),
        }

    def select(self, mode, center, radius, axis, threshold, group, steps, previous):
        delta = self.v - vec(center)
        distances = np.linalg.norm(delta, axis=1)
        if mode in ("geodesic", "island"):
            distances = dijkstra(self.graph(True), indices=distances.argmin())
        w = np.clip(1 - distances / radius, 0, 1)
        if mode == "island":
            w = np.isfinite(distances)
        elif mode == "box":
            w = np.max(abs(delta), axis=1) <= radius
        elif mode == "height":
            w = delta @ unit(axis) >= threshold
        elif mode == "normal":
            w = self.mesh.vertex_normals @ unit(axis) >= threshold
        elif mode == "curvature":
            w = np.linalg.norm(self.laplace(), axis=1) >= threshold
        elif mode == "group":
            w = np.isin(np.arange(len(delta)), list(self.groups[group]))
        if previous:
            w *= self.weights(previous) > 0
        if steps:
            g = self.graph()
            for _ in range(abs(steps)):
                w = (
                    (g @ (w > 0).astype(float) > 0) | (w > 0)
                    if steps > 0
                    else (g @ (w == 0).astype(float) == 0) & (w > 0)
                )
        w = w.astype(float)
        return w * w * (3 - 2 * w)

    def weights(self, selection):
        data = json.loads(path_for(selection, ".json").read_text())
        w = np.asarray(data["weights"], float)
        if (
            data["topology"] != self.topology
            or w.shape != (len(self.v),)
            or not ((w >= 0) & (w <= 1)).all()
        ):
            raise ValueError("Selection incompatible with mesh")
        return w

    def deform(self, operation, selection, strength, vector, center, limit, output):
        w = self.weights(selection)[:, None]
        p = self.v - vec(center)
        if operation == "move":
            delta = vec(vector)
        elif operation == "inflate":
            delta = self.mesh.vertex_normals
        elif operation == "smooth":
            delta = self.laplace()
        else:
            n = unit(vector)
            height = (p @ n)[:, None]
            if operation == "flatten":
                delta = -height * n
            elif operation == "taper":
                delta = height * (p - height * n)
            elif operation == "twist":
                delta = Rotation.from_rotvec(n * height * strength).apply(p) - p
                strength = 1
            elif operation == "symmetrize":
                mirror = p - 2 * height * n
                paired = p[cKDTree(p).query(mirror)[1]]
                delta = (paired - 2 * (paired @ n)[:, None] * n - p) / 2
        offset = delta * w * strength
        maximum = float(np.linalg.norm(offset, axis=1).max())
        if maximum > limit:
            raise ValueError(f"Peak displacement {maximum} exceeds limit")
        return dict(**write_obj(output, self.v + offset, self.faces), maximum=maximum)

    def save(self, weights, output):
        if not weights.any():
            raise ValueError("Empty selection")
        with path_for(output, ".json").open("x") as f:
            json.dump({"topology": self.topology, "weights": weights.tolist()}, f)
        return {
            "filepath": output,
            "selected": int((weights > 0).sum()),
            "topology": self.topology,
        }


def tube(curve, radius, sides=24):
    """Transport a circular frame along a polyline and cap the ends."""
    points = np.array([vec(p) for p in curve])
    directions = np.array([unit(v) for v in np.diff(points, axis=0)])
    tangents = [
        directions[0],
        *(unit(a + b) for a, b in itertools.pairwise(directions)),
        directions[-1],
    ]
    x = np.eye(3)[np.argmin(abs(tangents[0]))]
    angles = np.arange(sides)[:, None] * 2 * np.pi / sides
    vertices, faces = [], []
    for k, (p, t) in enumerate(zip(points, tangents)):
        x = unit(x - t * (t @ x))
        vertices.extend(
            p + radius * (np.cos(angles) * x + np.sin(angles) * np.cross(t, x))
        )
        if k:
            for j in range(sides):
                a, b = (k - 1) * sides + j, (k - 1) * sides + (j + 1) % sides
                faces.extend([[a, b, b + sides], [a, b + sides, a + sides]])
    last = len(vertices) - sides
    for j in range(1, sides - 1):
        faces.extend([[0, j + 1, j], [last, last + j, last + j + 1]])
    return trimesh.Trimesh(vertices, faces, process=False)
