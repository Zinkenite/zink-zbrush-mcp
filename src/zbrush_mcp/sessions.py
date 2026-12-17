"""Session tool registration. Numeric dependencies load on first use."""

import asyncio
import os
import tempfile
import threading
from pathlib import Path
from typing import Annotated, Literal
from uuid import uuid4

from mcp.server.fastmcp import Context, Image
from pydantic import BaseModel, Field, FiniteFloat

Point = tuple[FiniteFloat, FiniteFloat, FiniteFloat]
Pixel = tuple[FiniteFloat, FiniteFloat]
Positive = Annotated[FiniteFloat, Field(gt=0)]
Mode = Literal[
    "clay",
    "normals",
    "depth",
    "silhouette",
    "ao",
    "wireframe",
    "difference",
    "curvature",
    "ids",
    "landmarks",
]
Edit = Literal[
    "stroke",
    "move",
    "arap",
    "laplacian",
    "rbf",
    "lattice",
    "project",
    "detail",
    "taubin",
    "bilateral",
]
Region = Literal[
    "sphere",
    "geodesic",
    "landmark",
    "protect",
    "unprotect",
    "mirror",
    "union",
    "subtract",
    "intersection",
    "load",
    "save",
    "transfer",
]


class View(BaseModel):
    size: int = Field(default=512, ge=64, le=1536)
    angles: Point = (0, 0, 0)
    zoom: Positive = 1
    pan: Pixel = (0, 0)


def register_sessions(register, geometry):
    sessions = {}
    lock = threading.RLock()
    budget = int(os.getenv("ZBRUSH_SESSION_MB", "512")) * 1024**2

    def get(key):
        if key not in sessions:
            raise ValueError("SESSION_MISSING: call zbrush_list_mesh_sessions")
        return sessions[key]

    def usage():
        total = 0
        for s in sessions.values():
            total += len(s.base.v) * 320 + len(s.base.faces) * 640
            total += sum(w.nbytes for w in s.regions.values())
            stacks = [s.layers, *s.undo, *s.redo, *s.snapshots.values()]
            total += sum(
                {
                    id(d): d.nbytes for stack in stacks for d, _ in stack.values()
                }.values()
            )
        return total

    def check(extra):
        if usage() + extra > budget:
            raise ValueError(
                "CACHE_LIMIT: save and discard sessions or increase ZBRUSH_SESSION_MB"
            )

    def run(fn):
        from . import inspection

        with lock:
            return fn(inspection)

    @register
    async def zbrush_open_mesh_session(
        ctx: Context,
        source: str | None = None,
        subtool_index: int | None = None,
        project: str | None = None,
    ) -> dict:
        """Cache an absolute base OBJ, or omit source to read the live base level with guarded commit support. Optional project JSON restores saved layers."""
        from .spatial import path_for
        from .workbench import Session

        with tempfile.TemporaryDirectory() as folder:
            state = None
            if source is None:
                source = str(Path(folder) / "base.obj")
                result = await geometry(
                    ctx, mode="read", filepath=source, subtool_index=subtool_index
                )
                state = result["source_state"]

            def create(_):
                check(path_for(source).stat().st_size * 4)
                s = Session(source, state, subtool_index)
                if project:
                    check(path_for(project, ".json").stat().st_size)
                    s.load(project)
                key = uuid4().hex
                sessions[key] = s
                try:
                    check(0)
                except ValueError:
                    del sessions[key]
                    raise
                return dict(session=key, **s.info())

            return await asyncio.to_thread(run, create)

    @register
    async def zbrush_list_mesh_sessions() -> dict:
        """List open sessions and estimated retained bytes. Working memory can be higher."""
        return await asyncio.to_thread(
            run,
            lambda _: {
                "sessions": {k: v.info() for k, v in sessions.items()},
                "estimated_bytes": usage(),
                "budget": budget,
            },
        )

    @register
    async def zbrush_mesh_session(
        session: str,
        action: Literal[
            "info",
            "discard",
            "export",
            "save",
            "undo",
            "redo",
            "snapshot",
            "restore",
            "weight",
            "remove",
        ] = "info",
        name: str = "",
        weight: Annotated[FiniteFloat, Field(ge=-2, le=2)] = 1,
        output: str = "",
    ) -> dict:
        """Manage layers and snapshots. Save project JSON or export position-only OBJ. Discard drops all unsaved work."""

        def manage(_):
            s = get(session)
            if action == "info":
                return s.info()
            if action == "discard":
                del sessions[session]
                return {"discarded": session}
            if action == "save":
                return s.store(output)
            if action == "export":
                return s.export(output)
            return s.layer(action, name, weight)

        return await asyncio.to_thread(run, manage)

    @register
    async def zbrush_sync_mesh_session(session: str, ctx: Context) -> dict:
        """Compare live source with cached fingerprint without overwriting local edits. Reopen if stale."""
        s = await asyncio.to_thread(run, lambda _: get(session))
        if not s.source_state:
            raise ValueError("Offline session")
        result = await geometry(ctx, mode="groups", subtool_index=s.index)
        return {"in_sync": result["source_state"] == s.source_state}

    @register
    async def zbrush_commit_mesh_session(
        session: str, revision: int, max_displacement: Positive, ctx: Context
    ) -> dict:
        """Commit a specified live revision to a duplicate after deep inspection and source-state verification. Never retry a timeout blindly."""
        with tempfile.TemporaryDirectory() as folder:
            path = str(Path(folder) / "preview.obj")

            def prepare(lib):
                s = get(session)
                if not s.source_state or revision != s.revision:
                    raise ValueError("STALE_REVISION: inspect the live session first")
                report = lib.inspect(s, True)
                if report["blocking"] or not 0 < report["peak"] <= max_displacement:
                    raise ValueError(
                        f"QUALITY_GATE: inspect or undo the edit. {report}"
                    )
                recovery = os.getenv("ZBRUSH_RECOVERY_DIR")
                if recovery:
                    s.store(
                        str(Path(recovery) / f"{session}-{revision}-{uuid4().hex}.json")
                    )
                s.export(path)
                return s

            s = await asyncio.to_thread(run, prepare)
            return await geometry(
                ctx,
                mode="update",
                filepath=path,
                source_state=s.source_state,
                topology=s.base.topology,
                subtool_index=s.index,
                duplicate=True,
            )

    @register
    async def zbrush_region(
        session: str,
        action: Region,
        name: str,
        inputs: list[str] | None = None,
        point: Point = (0, 0, 0),
        radius: Positive = 1,
        axis: Literal["X", "Y", "Z"] = "X",
        path: str = "",
        other_session: str = "",
    ) -> dict:
        """Define a named region or nearest-vertex landmark. Mirror about point, combine inputs, protect future edits or transfer by proximity from another session."""

        def apply(_):
            s = get(session)
            if (
                action in ("mirror", "union", "intersection", "subtract", "transfer")
                and not inputs
            ):
                raise ValueError("Supply input region names")
            if action not in ("landmark", "protect", "unprotect", "save"):
                check(len(s.base.v) * 8)
            return s.region(
                action,
                name,
                inputs or [],
                point,
                radius,
                "XYZ".index(axis),
                path,
                get(other_session) if action == "transfer" else None,
            )

        return await asyncio.to_thread(run, apply)

    @register
    async def zbrush_surface_query(
        session: str,
        points: Annotated[list[Point], Field(min_length=1, max_length=128)],
        path: bool = False,
    ) -> dict:
        """Sample closest surface and local curvature or compute shortest polygon-edge path through OBJ coordinates."""

        def query(_):
            s = get(session)
            if not path:
                return {"samples": [s.sample(p) for p in points]}
            ids = s.path(points)
            return {
                "count": len(ids),
                "vertices": ids[:2048],
                "xyz": s.vertices[ids[:2048]].tolist(),
            }

        return await asyncio.to_thread(run, query)

    @register
    async def zbrush_sculpt_surface(
        session: str,
        operation: Edit,
        name: str,
        max_displacement: Positive,
        strength: FiniteFloat = 1,
        region: str = "",
        points: list[Point] | None = None,
        radius: Positive = 1,
        targets: dict[str, Point] | None = None,
        iterations: Annotated[int, Field(ge=1, le=20)] = 3,
        other_session: str = "",
        preserve_volume: bool = False,
    ) -> dict:
        """Create a reversible layer. Stroke follows shortest surface paths through points. Move uses first vector. Landmark targets are absolute. Project/detail require other_session."""

        def edit(lib):
            s = get(session)
            check(s.base.v.nbytes)
            if operation in ("move", "stroke") and not 1 <= len(points or []) <= 128:
                raise ValueError("Expected 1 to 128 points")
            result = s.edit(
                operation,
                name,
                region,
                strength,
                max_displacement,
                points,
                radius,
                targets or {},
                iterations,
                get(other_session) if operation in ("project", "detail") else None,
                preserve_volume,
            )
            return dict(**result, quality=lib.inspect(s))

        return await asyncio.to_thread(run, edit)

    @register
    async def zbrush_validate_sculpt(session: str, deep: bool = False) -> dict:
        """Inspect winding, boundary and nonmanifold edges, degeneracy, UV area variation, symmetry and displacement. Deep adds crossing and wall samples."""
        return await asyncio.to_thread(run, lambda lib: lib.inspect(get(session), deep))

    @register
    async def zbrush_camera_query(
        session: str, view: View, point: Point | None = None, pixel: Pixel | None = None
    ) -> dict:
        """Project one OBJ point or pick one pixel on our orthographic preview. Pixel origin top left. Angles are XYZ degrees."""

        def query(lib):
            s = get(session)
            camera = lib.Camera(s, **view.model_dump())
            if (point is None) == (pixel is None):
                raise ValueError("Specify either point or pixel")
            return (
                camera.pick(s, pixel)
                if pixel is not None
                else {"xy_depth": camera.project(lib.vec(point)).tolist()}
            )

        return await asyncio.to_thread(run, query)

    @register
    async def zbrush_render_analysis(
        session: str,
        view: View,
        mode: Mode = "clay",
        subtools: list[str] | None = None,
        reference: str | None = None,
        output: str | None = None,
    ) -> Image:
        """Render a CPU preview. IDs encode regions or the primary session then subtools in list order. AO approximates screen occlusion. Optional reference PNG overlay and new PNG output."""

        def render(lib):
            s = get(session)
            camera = lib.Camera(s, **view.model_dump())
            if subtools:
                from types import SimpleNamespace

                import trimesh

                if mode != "ids":
                    raise ValueError("Additional sessions require ids mode")
                members = [s] + [get(k) for k in subtools]
                surface = trimesh.util.concatenate([x.surface for x in members])
                labels = lib.np.repeat(
                    lib.np.arange(len(members)), [len(x.vertices) for x in members]
                )
                s = SimpleNamespace(
                    surface=surface,
                    vertices=surface.vertices,
                    regions={},
                    labels=labels,
                )
            data, _ = camera.render(s, mode, reference)
            if output:
                with lib.path_for(output, ".png").open("xb") as f:
                    f.write(data)
            return Image(data=data, format="png")

        return await asyncio.to_thread(run, render)

    @register
    async def zbrush_match_reference(
        session: str, view: View, reference: str, landmarks: dict[str, Pixel]
    ) -> dict:
        """Fit zoom and pan at fixed angles from named landmarks to square reference PNG pixels. Report silhouette IoU and suggested 3D deltas in image plane."""

        def fit(lib):
            s = get(session)
            camera = lib.Camera(s, **view.model_dump())
            np = lib.np
            x = camera.project(s.vertices[[s.landmarks[k] for k in landmarks]])[:, :2]
            y = np.asarray(list(landmarks.values()))
            centered = x - x.mean(0)
            if len(x) < 2 or not (centered**2).sum():
                raise ValueError("Need distinct projected landmarks")
            factor = float((centered * (y - y.mean(0))).sum() / (centered**2).sum())
            if factor <= 0:
                raise ValueError("Check landmark pairs and camera orientation")
            pan = y.mean(0) - factor * (x.mean(0) - camera.offset) - (view.size - 1) / 2
            adjusted = View(
                size=view.size,
                angles=view.angles,
                zoom=view.zoom * factor,
                pan=tuple(pan),
            )
            camera = lib.Camera(s, **adjusted.model_dump())
            _, score = camera.render(s, "silhouette", reference)
            residual = y - y.mean(0) - factor * centered
            corrections = (residual / [camera.scale, -camera.scale]) @ camera.r[:2]
            return {
                "view": adjusted.model_dump(),
                "iou": score,
                "rms_pixels": float(np.mean((residual**2).sum(1)) ** 0.5),
                "corrections": dict(zip(landmarks, corrections.tolist())),
            }

        return await asyncio.to_thread(run, fit)

    @register
    async def zbrush_run_workflow(
        session: str,
        workflow: Literal[
            "refine", "print_check", "retopology_check", "presentation", "game_asset"
        ],
        output: str = "",
        region: str = "",
        max_displacement: Positive = 0.01,
    ) -> dict:
        """Run local presets. Refine adds a Taubin layer only if checks pass. Presentation writes four views to a new directory. Checks never edit the source."""

        def execute(lib):
            s = get(session)
            if workflow == "presentation":
                folder = Path(output)
                if not folder.is_absolute() or folder.drive.startswith("\\\\"):
                    raise ValueError("Choose a new absolute local directory")
                folder.mkdir()
                paths = []
                for name, yaw in zip(
                    ("front", "side", "back", "three_quarter"), (0, 90, 180, 45)
                ):
                    data, _ = lib.Camera(s, 512, (0, yaw, 0), 1, (0, 0)).render(
                        s, "clay"
                    )
                    path = folder / (name + ".png")
                    with path.open("xb") as f:
                        f.write(data)
                    paths.append(str(path))
                return {"files": paths}
            report = lib.inspect(s, workflow in ("print_check", "game_asset"))
            if workflow == "refine":
                check(s.base.v.nbytes)
                name = "refine-" + uuid4().hex[:8]
                previous = s.layers, s.undo.copy(), s.redo.copy(), s.revision
                try:
                    s.edit(
                        "taubin",
                        name,
                        region,
                        1,
                        max_displacement,
                        [],
                        1,
                        {},
                        2,
                        None,
                        False,
                    )
                    after = lib.inspect(s, True)
                    if after["blocking"]:
                        raise ValueError(f"QUALITY_GATE: {after}")
                except Exception:
                    layers, undo, redo, revision = previous
                    s.replace(layers)
                    s.undo, s.redo, s.revision = undo, redo, revision
                    raise
                return {"layer": name, "before": report, "after": after}
            if workflow == "print_check":
                report["verify_units"] = True
                report["closed_volume"] = bool(s.surface.is_volume)
            if workflow == "game_asset":
                report["uv_available"] = s.uv is not None
            if workflow == "retopology_check":
                report["groups"] = {k: len(v) for k, v in s.base.groups.items()}
                report["quads"] = sum(len(f) == 4 for f in s.base.faces)
            return report

        return await asyncio.to_thread(run, execute)
