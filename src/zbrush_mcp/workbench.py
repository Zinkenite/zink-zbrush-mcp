"""Immutable displacement stacks over ordered, triangulated OBJ snapshots."""

import json
from functools import cached_property

import numpy as np
import trimesh
from scipy import sparse
from scipy.interpolate import RBFInterpolator
from scipy.sparse.linalg import factorized
from scipy.spatial import cKDTree

from .spatial import Mesh, path_for, vec, write_obj


class Session:
    def __init__(self, path, source_state=None, index=None):
        from .inspection import uv_areas

        self.base = Mesh(path)
        self.uv = uv_areas(path)
        self.source_state = source_state
        self.index = index
        self.layers = {}
        self.undo = []
        self.redo = []
        self.snapshots = {}
        self.regions = {}
        self.protected = set()
        self.landmarks = {}
        self.g = self.base.graph()
        self.l = sparse.diags(self.g.sum(axis=1).A1) - self.g
        self.revision = 0

    @cached_property
    def vertices(self):
        v = self.base.v.copy()
        for delta, scale in self.layers.values():
            v += delta * scale
        return v

    @cached_property
    def tree(self):
        return cKDTree(self.vertices)

    @cached_property
    def surface(self):
        return trimesh.Trimesh(self.vertices, self.base.mesh.faces, process=False)

    @cached_property
    def graph(self):
        a, b = self.base.edges.T
        w = np.linalg.norm(self.vertices[a] - self.vertices[b], axis=1)
        return sparse.coo_matrix(
            (np.r_[w, w], (np.r_[a, b], np.r_[b, a])), shape=self.g.shape
        ).tocsr()

    def info(self):
        return {
            "vertices": len(self.vertices),
            "faces": len(self.base.faces),
            "topology": self.base.topology,
            "live": self.source_state is not None,
            "revision": self.revision,
            "layers": {k: v[1] for k, v in self.layers.items()},
            "snapshots": list(self.snapshots),
            "undo": len(self.undo),
            "redo": len(self.redo),
            "regions": list(self.regions),
            "protected": sorted(self.protected),
            "landmarks": self.landmarks,
        }

    def replace(self, layers, action="edit"):
        if action != "undo":
            self.undo = (self.undo + [self.layers])[-32:]
        if action == "undo":
            self.redo.append(self.layers)
        elif action != "redo":
            self.redo.clear()
        self.layers = layers
        self.revision += 1
        for key in ("vertices", "tree", "surface", "graph"):
            self.__dict__.pop(key, None)
        return self.info()

    def layer(self, action, name, weight):
        if action == "undo":
            return self.replace(self.undo.pop(), "undo")
        if action == "redo":
            return self.replace(self.redo.pop(), "redo")
        if action == "snapshot":
            if not name or name in self.snapshots:
                raise ValueError("Provide a new snapshot name")
            self.snapshots[name] = self.layers
            return self.info()
        if action == "restore":
            return self.replace(self.snapshots[name])
        layers = self.layers.copy()
        delta, _ = layers.pop(name)
        if action == "weight":
            layers[name] = (delta, weight)
        return self.replace(layers)

    def export(self, output):
        return write_obj(output, self.vertices, self.base.faces)

    def region(self, action, name, inputs, point, radius, axis, path, other):
        if action == "landmark":
            self.landmarks[name] = int(self.tree.query(vec(point))[1])
            return self.info()
        if action == "protect":
            if name not in self.regions:
                raise ValueError("Unknown region")
            self.protected.add(name)
            return self.info()
        if action == "unprotect":
            self.protected.discard(name)
            return self.info()
        if action == "save":
            return self.base.save(self.regions[name], path)
        if action == "load":
            w = self.base.weights(path)
        elif action == "transfer":
            w = other.regions[inputs[0]][other.tree.query(self.vertices)[1]]
        elif action == "mirror":
            reflected = self.vertices.copy()
            reflected[:, axis] = 2 * point[axis] - reflected[:, axis]
            w = self.regions[inputs[0]][self.tree.query(reflected)[1]]
        elif action in ("union", "intersection", "subtract"):
            w = self.regions[inputs[0]].copy()
            for item in inputs[1:]:
                v = self.regions[item]
                w = {
                    "union": np.maximum(w, v),
                    "intersection": np.minimum(w, v),
                    "subtract": w * (1 - v),
                }[action]
        else:
            d = np.linalg.norm(self.vertices - vec(point), axis=1)
            if action == "geodesic":
                d = sparse.csgraph.dijkstra(
                    self.graph, indices=d.argmin(), limit=radius
                )
            w = np.clip(1 - d / radius, 0, 1)
            w = w * w * (3 - 2 * w)
        if not w.any() or name in self.protected:
            raise ValueError("Empty region or protected destination")
        self.regions[name] = w
        return {"name": name, "selected": int((w > 0).sum())}

    def path(self, points):
        ids = self.tree.query(np.array([vec(p) for p in points]))[1]
        route = [int(ids[0])]
        for goal in ids[1:]:
            if goal == route[-1]:
                continue
            _, pred = sparse.csgraph.dijkstra(
                self.graph, indices=route[-1], return_predecessors=True
            )
            segment = []
            i = int(goal)
            while i != route[-1]:
                if i < 0:
                    raise ValueError("Disconnected surface")
                segment.append(i)
                i = int(pred[i])
            route.extend(reversed(segment))
        return route

    def sample(self, point):
        _, i = self.tree.query(vec(point))
        q, dist, face = self.surface.nearest.on_surface([vec(point)])
        return {
            "vertex": int(i),
            "xyz": q[0].tolist(),
            "distance": float(dist[0]),
            "normal": self.surface.face_normals[face[0]].tolist(),
            "curvature": float(
                np.linalg.norm((self.l[i] @ self.vertices)[0]) / max(self.g[i].nnz, 1)
            ),
            "neighbors": self.g[i].indices.tolist(),
        }

    def solve(self, handles, targets, iterations):
        # Local/global ARAP. Fix disconnected components without control points.
        v = self.vertices
        _, labels = sparse.csgraph.connected_components(self.g)
        free = np.isin(labels, labels[handles])
        free[handles] = False
        q = v.copy()
        q[handles] = targets
        if not free.any():
            return q
        solve = factorized(self.l[free][:, free].tocsc())
        fixed = self.l[free][:, ~free] @ q[~free]
        a, b = self.base.edges.T
        e = v[a] - v[b]
        rhs = self.l @ v
        for step in range(iterations + 1):
            if step:
                cov = np.zeros((len(v), 3, 3))
                product = (q[a] - q[b])[:, :, None] * e[:, None, :]
                np.add.at(cov, a, product)
                np.add.at(cov, b, product)
                u, _, vt = np.linalg.svd(cov)
                u[:, :, -1] *= np.linalg.det(u @ vt)[:, None]
                rot = u @ vt
                desired = np.einsum("ijk,ik->ij", (rot[a] + rot[b]) / 2, e)
                rhs = np.zeros_like(v)
                np.add.at(rhs, a, desired)
                np.add.at(rhs, b, -desired)
            q[free] = solve(rhs[free] - fixed)
        return q

    def edit(
        self,
        op,
        name,
        region,
        strength,
        limit,
        points,
        radius,
        targets,
        iterations,
        other,
        preserve,
    ):
        if name in self.layers or not name:
            raise ValueError("Choose a fresh layer name")
        v = self.vertices
        w = self.regions[region].copy() if region else np.ones(len(v))
        for key in self.protected:
            w[self.regions[key] > 0] = 0
        if op == "stroke":
            route = self.path(points)
            d = sparse.csgraph.dijkstra(
                self.graph, indices=route, min_only=True, limit=radius
            )
            falloff = np.clip(1 - d / radius, 0, 1)
            delta = (
                self.surface.vertex_normals * (falloff**2 * (3 - 2 * falloff))[:, None]
            )
        elif op in ("arap", "laplacian", "rbf", "lattice"):
            ids = np.array([self.landmarks[k] for k in targets], dtype=int)
            goal = np.array([vec(x) for x in targets.values()])
            if not len(ids) or len(set(ids)) != len(ids):
                raise ValueError("Supply unique named control points")
            if op == "rbf":
                delta = RBFInterpolator(
                    v[ids], goal - v[ids], kernel="linear", degree=0
                )(v)
            elif op == "lattice":
                # Trilinear free-form deformation. Controls must occupy box corners.
                if len(ids) != 8:
                    raise ValueError("Need eight bounding-box corner landmarks")
                uv = (v - v.min(axis=0)) / np.maximum(np.ptp(v, axis=0), 1e-12)
                if len(np.unique(uv[ids].round(), axis=0)) != 8:
                    raise ValueError("Use one control per octant")
                delta = np.zeros_like(v)
                for i, t in zip(ids, goal):
                    delta += np.prod(np.where(uv[i] > 0.5, uv, 1 - uv), axis=1)[
                        :, None
                    ] * (t - v[i])
            else:
                delta = self.solve(ids, goal, iterations if op == "arap" else 0) - v
        elif op == "project":
            delta = other.surface.nearest.on_surface(v)[0] - v
        elif op == "detail":
            if other.base.topology != self.base.topology:
                raise ValueError("Detail transfer requires corresponding vertices")
            delta = (self.l @ other.vertices) / np.maximum(
                self.g.sum(axis=1).A1[:, None], 1
            )
        elif op == "move":
            delta = vec(points[0])
        else:
            q = v.copy()
            g = self.g
            if op == "bilateral":
                a, b = g.nonzero()
                normals = self.surface.vertex_normals
                g = sparse.csr_matrix(
                    (
                        np.exp(
                            -np.sum((normals[a] - normals[b]) ** 2, axis=1)
                            / (2 * radius**2)
                        ),
                        (a, b),
                    ),
                    shape=g.shape,
                )
            degree = g.sum(axis=1).A1[:, None]
            for _ in range(iterations):
                for rate in [0.5, -0.53] if op == "taubin" else [0.5]:
                    q += rate * (g @ q - degree * q) / np.maximum(degree, 1e-12)
            delta = q - v
        change = w[:, None] * strength * delta
        if preserve:
            if not self.surface.is_volume or not np.all(w == 1):
                raise ValueError(
                    "Volume correction requires a full closed oriented volume"
                )
            q = v + change
            volume = trimesh.Trimesh(q, self.surface.faces, process=False).volume
            if volume <= 0:
                raise ValueError("Inverted volume")
            change = (
                (q - q.mean(0)) * np.cbrt(self.surface.volume / volume) + q.mean(0) - v
            )
        peak = float(np.linalg.norm(change, axis=1).max())
        if not np.isfinite(peak) or peak > limit or peak == 0:
            raise ValueError(f"No valid change within limit. Peak {peak}")
        self.replace({**self.layers, name: (change, 1.0)})
        return {"layer": name, "peak": peak, "revision": self.revision}

    def store(self, output):
        import hashlib

        data = {
            "topology": self.base.topology,
            "positions": hashlib.sha256(self.base.v.tobytes()).hexdigest(),
            "landmarks": self.landmarks,
            "protected": sorted(self.protected),
            "regions": {k: w.tolist() for k, w in self.regions.items()},
            "layers": {k: [d.tolist(), scale] for k, (d, scale) in self.layers.items()},
        }
        with path_for(output, ".json").open("x", encoding="utf8") as f:
            json.dump(data, f, allow_nan=False)
        return {"saved": output}

    def load(self, path):
        import hashlib

        data = json.loads(path_for(path, ".json").read_text(encoding="utf8"))
        if (
            self.base.topology != data["topology"]
            or data["positions"] != hashlib.sha256(self.base.v.tobytes()).hexdigest()
        ):
            raise ValueError("Reopen the original base mesh for this project")
        n = len(self.base.v)
        for k, i in data["landmarks"].items():
            if type(i) != int or not 0 <= i < n:
                raise ValueError("Invalid landmark")
            self.landmarks[k] = i
        for k, a in data["regions"].items():
            w = np.asarray(a, float)
            if w.shape != (n,) or not ((w >= 0) & (w <= 1)).all():
                raise ValueError("Invalid region")
            self.regions[k] = w
        self.protected = set(data["protected"])
        if not self.protected <= self.regions.keys():
            raise ValueError("Unknown protection")
        for k, (a, factor) in data["layers"].items():
            d = np.asarray(a, float)
            if d.shape != (n, 3) or not np.isfinite(d).all() or not -2 <= factor <= 2:
                raise ValueError("Invalid displacement")
            self.layers[k] = (d, factor)
