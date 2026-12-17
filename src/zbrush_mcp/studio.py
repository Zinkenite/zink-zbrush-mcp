"""MCP tools operating on immutable base-mesh snapshots."""

import asyncio
import io
import json
import tempfile
from pathlib import Path
from typing import Annotated, Literal

from mcp.server.fastmcp import Context, Image
from PIL import Image as PIL
from PIL import ImageDraw
from pydantic import Field

from . import __version__

Point = tuple[float, float, float]
Positive = Annotated[float, Field(gt=0, allow_inf_nan=False)]
Axis = Literal["X", "Y", "Z"]
Mode = Literal[
    "sphere", "geodesic", "island", "box", "height", "normal", "curvature", "group"
]
Operation = Literal[
    "move", "smooth", "inflate", "flatten", "twist", "taper", "symmetrize"
]
Shape = Literal[
    "box", "sphere", "ellipsoid", "capsule", "cone", "cylinder", "torus", "tube"
]


def offline(task):
    from . import spatial

    return task(spatial)


def sheet(files):
    canvas = PIL.new("RGB", (1024, 408 * ((len(files) + 1) // 2)), "#161921")
    draw = ImageDraw.Draw(canvas)
    for i, filename in enumerate(files):
        x, y = i % 2 * 512, i // 2 * 408
        with PIL.open(filename) as im:
            im.thumbnail((504, 376))
            canvas.paste(im, (x + (512 - im.width) // 2, y + 26))
        draw.text((x + 10, y + 5), Path(filename).stem, fill="white")
    buf = io.BytesIO()
    canvas.save(buf, "PNG")
    return Image(data=buf.getvalue(), format="png")


def register_studio(register, geometry, info):
    @register
    async def zbrush_get_capabilities(ctx: Context) -> dict:
        """Check server and live bridge versions before editing."""
        status = await info(ctx)
        version = status.get("bridge_version")
        return {
            "server": __version__,
            "bridge": status,
            "matched": version == __version__,
            "guarded_edits": version == __version__,
            "offline_geometry": True,
        }

    @register
    async def zbrush_analyze_mesh(
        source: str, point: Point = (0, 0, 0), symmetry_axis: Axis = "X"
    ) -> dict:
        """Analyze base OBJ bounds, area, volume, symmetry and nearest vertex normal in export space."""
        return await asyncio.to_thread(
            offline, lambda s: s.Mesh(source).analyze(point, "XYZ".index(symmetry_axis))
        )

    @register
    async def zbrush_raycast(source: str, origin: Point, direction: Point) -> dict:
        """First two-sided surface hit in OBJ coordinates. Inputs are 3D, not screen pixels."""
        return await asyncio.to_thread(
            offline, lambda s: s.Mesh(source).ray(origin, direction)
        )

    @register
    async def zbrush_compare_geometry(source: str, edited: str) -> dict:
        """Measure RMS and peak displacement between matching ordered OBJ meshes."""
        return await asyncio.to_thread(
            offline, lambda s: s.Mesh(source).compare(s.Mesh(edited))
        )

    @register
    async def zbrush_save_selection(
        source: str,
        output: str,
        mode: Mode,
        center: Point = (0, 0, 0),
        radius: Positive = 1,
        axis: Point = (0, 1, 0),
        threshold: float = 0,
        group: str = "",
        steps: Annotated[int, Field(ge=-32, le=32)] = 0,
        previous: str = "",
    ) -> dict:
        """Write new JSON weights for an OBJ. Sphere and edge geodesic use smooth falloff. Box radius is half width. Positive steps grow, negative shrink. Previous JSON intersects."""

        def run(s):
            mesh = s.Mesh(source)
            return mesh.save(
                mesh.select(
                    mode, center, radius, axis, threshold, group, steps, previous
                ),
                output,
            )

        return await asyncio.to_thread(offline, run)

    @register
    async def zbrush_restore_selection(
        source: str,
        selection: str,
        source_state: str,
        ctx: Context,
        subtool_index: int | None = None,
        cutoff: Annotated[float, Field(gt=0, le=1)] = 0.5,
    ) -> dict:
        """Apply thresholded JSON selection via experimental GoZ mask on a duplicate. Needs matching source_state."""

        def run(s):
            mesh = s.Mesh(source)
            ids = s.np.flatnonzero(mesh.weights(selection) >= cutoff)
            if not 0 < len(ids) <= 500000:
                raise ValueError("Select 1 to 500000 points")
            return mesh.topology, ids.tolist()

        topology, indices = await asyncio.to_thread(offline, run)
        return await geometry(
            ctx,
            mode="mask",
            indices=indices,
            topology=topology,
            subtool_index=subtool_index,
            source_state=source_state,
        )

    @register
    async def zbrush_deform_region(
        source: str,
        selection: str,
        operation: Operation,
        output: str,
        strength: float,
        max_displacement: Positive,
        vector: Point = (0, 1, 0),
        center: Point = (0, 0, 0),
    ) -> dict:
        """Preview a weighted edit as a new position-only OBJ. Vector is translation or axis. Twist uses radians per unit. Apply with update_mesh and original source_state."""
        return await asyncio.to_thread(
            offline,
            lambda s: s.Mesh(source).deform(
                operation, selection, strength, vector, center, max_displacement, output
            ),
        )

    @register
    async def zbrush_create_primitive(
        shape: Shape,
        output: str,
        center: Point = (0, 0, 0),
        dimensions: Point = (1, 1, 1),
        radius: Positive = 1,
        height: Positive = 2,
        minor_radius: Positive = 0.25,
        curve: list[Point] | None = None,
    ) -> dict:
        """Create a new OBJ for append_mesh. Dimensions are full box/ellipsoid extents. Tube follows curve plus center. Axial shapes use Z."""

        def run(s):
            c = s.trimesh.creation
            if min(s.vec(dimensions)) <= 0:
                raise ValueError("Positive extents required")
            if shape == "box":
                mesh = c.box(extents=dimensions)
            elif shape in ("sphere", "ellipsoid"):
                mesh = c.icosphere(subdivisions=3)
                mesh.apply_scale(
                    s.vec(dimensions) / 2 if shape == "ellipsoid" else radius
                )
            elif shape == "torus":
                if minor_radius >= radius:
                    raise ValueError("Major radius must exceed minor radius")
                mesh = c.torus(major_radius=radius, minor_radius=minor_radius)
            elif shape == "tube":
                if not curve or not 2 <= len(curve) <= 4096:
                    raise ValueError("Expected 2 to 4096 curve points")
                mesh = s.tube(curve, radius)
            else:
                mesh = getattr(c, shape)(radius=radius, height=height)
                mesh.apply_translation(-mesh.bounds.mean(axis=0))
            mesh.apply_translation(s.vec(center))
            return s.write_obj(output, mesh.vertices, mesh.faces)

        return await asyncio.to_thread(offline, run)

    @register
    async def zbrush_capture_contact_sheet(
        ctx: Context, views: list[str] | None = None
    ) -> Image:
        """Capture standard views into one labeled PNG and restore transform."""
        with tempfile.TemporaryDirectory() as folder:
            result = await geometry(
                ctx,
                "capture_views",
                directory=str(Path(folder) / "views"),
                views=views or ["front", "left", "back", "right"],
            )
            return await asyncio.to_thread(sheet, result["files"])

    @register
    async def zbrush_prepare_for_painter(low: str, high: str, output: str) -> dict:
        """Preflight an OBJ pair and write a new JSON handoff manifest. Checks low UV references, bounds and _low/_high naming. Does not launch Painter."""

        def run(s):
            import hashlib

            files = {}
            warnings = []
            for role, name in (("low", low), ("high", high)):
                path = s.path_for(name)
                mesh = s.Mesh(name)
                digest = hashlib.sha256()
                count = 0
                missing = 0
                with path.open("rb") as stream:
                    for line in stream:
                        digest.update(line)
                        row = line.partition(b"#")[0].split()
                        if row[:1] == [b"vt"]:
                            if (
                                len(row) < 3
                                or not s.np.isfinite(list(map(float, row[1:3]))).all()
                            ):
                                raise ValueError("Invalid UV coordinate")
                            count += 1
                        if row[:1] == [b"f"]:
                            for ref in row[1:]:
                                uv = ref.split(b"/")
                                if len(uv) < 2 or not uv[1]:
                                    missing += 1
                                elif not 1 <= abs(int(uv[1])) <= count:
                                    raise ValueError("Invalid UV reference")
                files[role] = {
                    "path": name,
                    "sha256": digest.hexdigest(),
                    "faces": len(mesh.faces),
                    "bounds": mesh.mesh.bounds.tolist(),
                    "missing_uv_corners": missing,
                }
                if role == "low" and missing:
                    warnings.append("Low mesh needs UVs")
                if not path.stem.endswith("_" + role):
                    warnings.append(f"Expected _{role} suffix")
            if Path(low).stem.removesuffix("_low") != Path(high).stem.removesuffix(
                "_high"
            ):
                warnings.append("Pair names differ")
            if not s.np.allclose(
                files["low"]["bounds"], files["high"]["bounds"], rtol=0.05, atol=0.001
            ):
                warnings.append("Check scale and alignment")
            if files["high"]["faces"] <= files["low"]["faces"]:
                warnings.append("High mesh has no more faces than low mesh")
            result = {
                "files": files,
                "warnings": warnings,
                "coordinate_space": "OBJ export",
            }
            with s.path_for(output, ".json").open("x", encoding="utf8") as f:
                json.dump(result, f, indent=2)
            return result

        return await asyncio.to_thread(offline, run)

    # A single worker bounds the number of large OBJ snapshots held by queued work.
    from uuid import uuid4

    from pydantic import validate_call

    jobs = {}
    worker = asyncio.Lock()
    functions = {
        fn.__name__: validate_call(fn)
        for fn in (
            zbrush_analyze_mesh,
            zbrush_compare_geometry,
            zbrush_save_selection,
            zbrush_deform_region,
            zbrush_create_primitive,
            zbrush_prepare_for_painter,
            zbrush_raycast,
        )
    }

    async def execute(job, arguments):
        async with worker:
            job["status"] = "running"
            try:
                job["result"] = await functions[job["tool"]](**arguments)
                job["status"] = "completed"
            except Exception as exc:  # noqa: BLE001 - record background job failures for polling
                job.update(status="failed", message=str(exc)[:1000])

    @register
    async def zbrush_start_job(tool: str, arguments: dict) -> dict:
        """Queue a file-only geometry tool by full zbrush_ name. No live SDK calls. Poll get_job_status for result."""
        if tool not in functions:
            raise ValueError(f"Choose one of {sorted(functions)}")
        if len(jobs) >= 32:
            key = next((k for k, j in jobs.items() if j["task"].done()), None)
            if key is None:
                raise RuntimeError("Queue full")
            del jobs[key]
        key = uuid4().hex
        job = jobs[key] = {"job_id": key, "tool": tool, "status": "queued"}
        job["task"] = asyncio.create_task(execute(job, arguments))
        return {"job_id": key}

    @register
    async def zbrush_get_job_status(job_id: str) -> dict:
        """Get state and result of an offline job in this server session."""
        return {k: v for k, v in jobs[job_id].items() if k != "task"}

    @register
    async def zbrush_list_jobs() -> dict:
        """List up to 32 recent offline jobs in this session."""
        return {
            "jobs": [
                {k: j[k] for k in ("job_id", "tool", "status")} for j in jobs.values()
            ]
        }

    @register
    async def zbrush_cancel_job(job_id: str) -> dict:
        """Cancel only queued work. Running file operations continue to completion."""
        job = jobs[job_id]
        if job["status"] == "queued":
            job["task"].cancel()
            job["status"] = "cancelled"
        return {"status": job["status"]}
