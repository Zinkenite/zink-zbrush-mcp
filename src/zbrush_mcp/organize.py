"""SubTool organization with verified, non-welded base-geometry transfers."""

import asyncio
import json
import os
import re
import tempfile
from pathlib import Path
from typing import Literal

from mcp.server.fastmcp import Context
from pydantic import StrictBool

from .modules.bridge import BridgeError


def label(name):
    name = re.sub(r"[^A-Za-z0-9_-]", "_", name)[:45].strip("_")
    if not name or name.upper().split(".")[0] in {
        "AUX",
        "PRN",
        "CON",
        "NUL",
        *(f"COM{i}" for i in range(10)),
        *(f"LPT{i}" for i in range(10)),
    }:
        return "Part"
    return name


def unique(name, taken):
    base = label(name)
    result = base
    i = 1
    while result.casefold() in taken:
        i += 1
        result = f"{base}_{i}"
    taken.add(result.casefold())
    return result


def read_mesh(path):
    vertices, faces, groups = [], [], []
    group = "default"
    with path.open(encoding="utf-8-sig", errors="replace") as stream:
        for line in stream:
            fields = line.partition("#")[0].split()
            if not fields:
                continue
            if fields[0] == "v":
                vertices.append(" ".join(fields[:4]))
            elif fields[0] == "g":
                group = " ".join(fields[1:]) or "default"
            elif fields[0] == "f":
                ids = [int(f.split("/")[0]) for f in fields[1:]]
                face = tuple(i - 1 if i > 0 else len(vertices) + i for i in ids)
                if (
                    len(face) not in (3, 4)
                    or len(set(face)) != len(face)
                    or min(face) < 0
                ):
                    raise ValueError("Invalid triangle or quad")
                faces.append(face)
                groups.append(group)
    if not faces or max(map(max, faces)) >= len(vertices):
        raise ValueError("Missing geometry or invalid face")
    return vertices, faces, groups


def components(faces):
    parent = {}

    def root(i):
        parent.setdefault(i, i)
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    for face in faces:
        for v in face[1:]:
            parent[root(v)] = root(face[0])
    names = {}
    return [names.setdefault(root(f[0]), f"Part_{len(names) + 1}") for f in faces]


def write_mesh(path, pieces):
    offset = 0
    counts = {}
    with path.open("x", encoding="ascii") as out:
        for vertices, _, _ in pieces:
            for v in vertices:
                out.write(v + "\n")
        for vertices, faces, groups in pieces:
            last = None
            if len(faces) != len(groups):
                raise ValueError("Expected one PolyGroup per face")
            for face, group in zip(faces, groups):
                if group != last:
                    out.write("g " + group + "\n")
                    last = group
                counts[group] = counts.get(group, 0) + 1
                out.write("f " + " ".join(str(i + 1 + offset) for i in face) + "\n")
            offset += len(vertices)
    return counts


def split_mesh(vertices, faces, groups):
    parts = {}
    for face, name in zip(faces, groups):
        parts.setdefault(name, []).append(face)
    if not 2 <= len(parts) <= 128:
        raise ValueError("Expected 2 to 128 distinct groups or components")
    taken = set()
    for raw, subset in parts.items():
        name = unique(raw, taken)
        remap = {}
        local = [
            tuple(remap.setdefault(i, len(remap)) for i in face) for face in subset
        ]
        yield name, ([vertices[i] for i in remap], local, [name] * len(local))


def register_organization(register, call, save):
    @register
    async def zbrush_startup_notice(pid: int, acknowledge: StrictBool = False) -> dict:
        """Check the exact English QuickSave startup notice before connection. Never opens a file."""
        from .win32_dialogs import startup_notice

        return await asyncio.to_thread(startup_notice, pid, acknowledge)

    @register
    async def zbrush_edit_subtool_by_id(
        subtool_id: int,
        action: Literal[
            "set_subtool_visibility",
            "set_subdiv",
            "get_mesh_info",
            "get_transform",
            "move_subtool",
            "rotate_subtool",
            "scale_subtool",
            "clear_mask",
            "invert_mask",
            "mask_all",
            "blur_mask",
            "subdivide",
            "apply_material",
            "fill_color",
            "close_holes",
            "duplicate_subtool",
            "fit_to_view",
            "center_pivot",
            "show_mesh_all",
        ],
        ctx: Context,
        params: dict | None = None,
    ) -> dict:
        """Activate a live ID and perform an action in the same UI callback. Omit index parameters."""
        return await call(
            ctx, "edit_by_id", subtool_id=subtool_id, action=action, params=params
        )

    @register
    async def zbrush_scene_snapshot(
        ctx: Context, include_poly_count: bool = False
    ) -> dict:
        """List IDs, folders, visibility, levels and an order token for this live tool."""
        return await call(ctx, "scene_snapshot", include_poly_count=include_poly_count)

    @register
    async def zbrush_get_bridge_activity(ctx: Context) -> dict:
        """Read the last recorded operation phase without contacting the possibly blocked UI thread."""
        client = ctx.request_context.lifespan_context.client
        port = getattr(getattr(client, "_bridge", None), "port", 9877)
        path = Path(os.environ["LOCALAPPDATA"]) / "ZBrushMCP" / f"{port}.status"
        if not path.is_file():
            return {"phase": "unknown"}
        data = json.loads(path.read_text(encoding="utf8"))
        if client.last_pid != data["pid"]:
            return {"phase": "unknown", "last_record": data}
        return data

    @register
    async def zbrush_select_subtool_id(subtool_id: int, ctx: Context) -> dict:
        """Select by live ID even if the list has changed order."""
        return await call(ctx, "select_id", identity=subtool_id)

    @register
    async def zbrush_delete_subtools(
        subtool_ids: list[int],
        scene_token: str,
        ctx: Context,
        confirm: StrictBool = False,
        checkpoint: str | None = None,
    ) -> dict:
        """Delete authorized IDs with order guard, optional new ZPR and partial progress."""
        return await call(
            ctx,
            "delete_ids",
            subtool_ids=subtool_ids,
            confirm=confirm,
            scene_token=scene_token,
            checkpoint=checkpoint,
        )

    @register
    async def zbrush_restore_checkpoint(
        filepath: str, ctx: Context, confirm: StrictBool = False
    ) -> dict:
        """Request opening an absolute ZPR. Save first. Inspect the returned scene before edits."""
        if not confirm:
            return {"success": False, "status": "confirmation_required"}
        path = Path(filepath)
        if (
            not path.is_absolute()
            or path.suffix.lower() != ".zpr"
            or not path.is_file()
        ):
            raise ValueError("Expected an existing absolute ZPR file")
        result = await call(ctx, "load_project", filepath=filepath)
        result["scene"] = await zbrush_scene_snapshot(ctx)
        return result

    @register
    async def zbrush_reorder_subtools(
        subtool_id: int, destination: int, ctx: Context
    ) -> dict:
        """Move one ID to a zero-based list position, checking each move."""
        return await call(
            ctx, "reorder", subtool_id=subtool_id, destination=destination
        )

    @register
    async def zbrush_move_to_folder(
        subtool_id: int, folder_name: str, ctx: Context
    ) -> dict:
        """Move to a uniquely named folder by verified list steps. Expand the folder first."""
        return await call(
            ctx, "move_folder", subtool_id=subtool_id, folder_name=folder_name
        )

    @register
    async def zbrush_create_folder(subtool_id: int, name: str, ctx: Context) -> dict:
        """Create a named folder on the given ID using bundled Windows ZFileUtils."""
        return await call(
            ctx, "name_item", subtool_id=subtool_id, name=name, folder=True
        )

    @register
    async def zbrush_rename_subtools(names: dict[str, str], ctx: Context) -> dict:
        """Map decimal SubTool IDs to names using Windows ZFileUtils. Stops at first error."""
        snapshot = await zbrush_scene_snapshot(ctx)
        if any(
            not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9 _-]{0,39}", n) or n.endswith(" ")
            for n in names.values()
        ):
            raise ValueError("Invalid SubTool name")
        if not names or not set(names) <= {str(r["id"]) for r in snapshot["subtools"]}:
            raise ValueError("Missing or stale IDs")
        done = []
        for key, name in names.items():
            try:
                done.append(
                    await call(ctx, "name_item", subtool_id=int(key), name=name)
                )
            except (BridgeError, RuntimeError, OSError, ValueError, KeyError) as exc:
                return {
                    "success": False,
                    "completed": done,
                    "failed_id": key,
                    "error": str(exc),
                }
        return {"completed": done}

    async def organize(
        ctx,
        ids,
        name,
        mode,
        remove=False,
        checkpoint=None,
        assignments=None,
        snapshot=None,
    ):
        snapshot = snapshot or await zbrush_scene_snapshot(ctx)
        rows = {r["id"]: r for r in snapshot["subtools"]}
        if (
            not 1 <= len(ids) <= 128
            or len(set(ids)) != len(ids)
            or set(ids) - rows.keys()
        ):
            raise ValueError("Supply 1 to 128 distinct live IDs")
        if mode == "merge" and len(ids) < 2:
            raise ValueError("Merge requires two or more SubTools")
        if remove and (not checkpoint or any(rows[i]["max_sdiv"] != 1 for i in ids)):
            raise ValueError(
                "Source removal requires a new checkpoint and single-level sources"
            )
        if checkpoint:
            result = await save(checkpoint, ctx)
            if not result.get("success") or not result.get("file_verified"):
                raise RuntimeError("Checkpoint not verified")
        created = []
        with tempfile.TemporaryDirectory(prefix="zink-parts-") as tmp:
            root = Path(tmp)
            parts, taken, states = [], set(), {}
            for i in ids:
                path = root / f"source-{i}.obj"
                meta = await call(ctx, mode="read", filepath=str(path), subtool_id=i)
                states[i] = meta["source_state"]
                v, f, groups = await asyncio.to_thread(read_mesh, path)
                if mode == "merge":
                    groups = [unique(rows[i]["name"], taken)] * len(f)
                elif mode in ("auto", "islands"):
                    groups = await asyncio.to_thread(components, f)
                elif mode == "manual":
                    groups = [label(g) for g in groups]
                    selected = set()
                    for group, indices in assignments.items():
                        if not indices or group != label(group):
                            raise ValueError(
                                "Use simple nonempty group names and face selections"
                            )
                        for index in indices:
                            if index in selected or not 0 <= index < len(f):
                                raise ValueError("Repeated or out-of-range face")
                            selected.add(index)
                            groups[index] = group
                    if not selected:
                        raise ValueError("No faces selected")
                parts.append((v, f, groups))
            outputs = (
                [(n, [part]) for n, part in split_mesh(*parts[0])]
                if mode in ("split", "islands")
                else [(label(name), parts)]
            )
            try:
                for n, pieces in outputs:
                    folder = root / "output"
                    folder.mkdir(exist_ok=True)
                    path = folder / (n + ".obj")
                    expected = await asyncio.to_thread(write_mesh, path, pieces)
                    result = await call(
                        ctx, mode="append", filepath=str(path), subtool_id=ids[0]
                    )
                    new_id = result["subtool_id"]
                    created.append({"id": new_id, "name": n, "verified": False})
                    check = await call(ctx, mode="groups", subtool_id=new_id)
                    if (
                        check["groups"] != expected
                        or check["topology"] != result["topology"]
                        or new_id in rows
                        or check["source_id"] != new_id
                    ):
                        raise RuntimeError(
                            "PolyGroups or topology changed during transfer"
                        )
                    created[-1].update(
                        verified=True, groups=expected, faces=check["faces"]
                    )
                if remove:
                    current = await zbrush_scene_snapshot(ctx)
                    if {r["id"] for r in current["subtools"]} != set(rows) | {
                        created[0]["id"]
                    }:
                        raise RuntimeError("Unexpected scene changes before cleanup")
                    if any(
                        row["max_sdiv"] != 1
                        for row in current["subtools"]
                        if row["id"] in ids
                    ):
                        raise RuntimeError("Source subdivision stack changed")
                    for i in ids:
                        await call(
                            ctx, mode="groups", subtool_id=i, source_state=states[i]
                        )
                    await call(
                        ctx,
                        mode="groups",
                        subtool_id=created[0]["id"],
                        source_state=check["source_state"],
                    )
                    deletion = await zbrush_delete_subtools(
                        ids, current["scene_token"], ctx, True
                    )
                    if not deletion.get("deleted"):
                        return {
                            "success": False,
                            "created": created,
                            "cleanup": deletion,
                            "checkpoint": checkpoint,
                        }
            except (BridgeError, RuntimeError, OSError, ValueError, KeyError) as exc:
                return {
                    "success": False,
                    "error": str(exc),
                    "created": created,
                    "checkpoint": checkpoint,
                    "recovery": "Inspect scene before retrying. Partial copies may remain.",
                }
        return {"created": created, "sources_removed": remove, "checkpoint": checkpoint}

    @register
    async def zbrush_merge_subtools(
        subtool_ids: list[int],
        ctx: Context,
        name: str = "Merged",
        remove_sources: StrictBool = False,
        checkpoint: str | None = None,
    ) -> dict:
        """Append base geometry with one PolyGroup per ID. No weld, UVs or paint. Removal requires new ZPR."""
        return await organize(
            ctx, subtool_ids, name, "merge", remove_sources, checkpoint
        )

    @register
    async def zbrush_merge_visible(ctx: Context, name: str = "Merged") -> dict:
        """Combine visible SubTools into a grouped base mesh copy. Keeps sources."""
        snap = await zbrush_scene_snapshot(ctx)
        return await organize(
            ctx,
            [
                r["id"]
                for r in snap["subtools"]
                if r["visible"] and r.get("folder_visible", True)
            ],
            name,
            "merge",
            snapshot=snap,
        )

    @register
    async def zbrush_merge_down(ctx: Context, name: str = "Merged") -> dict:
        """Combine active and following SubTool into a grouped base mesh copy."""
        snap = await zbrush_scene_snapshot(ctx)
        i = snap["active_index"]
        return await organize(
            ctx,
            [r["id"] for r in snap["subtools"][i : i + 2]],
            name,
            "merge",
            snapshot=snap,
        )

    @register
    async def zbrush_split_by_polygroups(subtool_id: int, ctx: Context) -> dict:
        """Append one base mesh per OBJ group. Keeps the original."""
        return await organize(ctx, [subtool_id], "", "split")

    @register
    async def zbrush_split_disconnected(subtool_id: int, ctx: Context) -> dict:
        """Append one base mesh per vertex-connected island. Keeps the original."""
        return await organize(ctx, [subtool_id], "", "islands")

    @register
    async def zbrush_autogroups(
        subtool_id: int, ctx: Context, name: str = "AutoGroups"
    ) -> dict:
        """Append a base mesh copy with a PolyGroup per connected island."""
        return await organize(ctx, [subtool_id], name, "auto")

    @register
    async def zbrush_create_polygroups(
        subtool_id: int,
        assignments: dict[str, list[int]],
        ctx: Context,
        name: str = "Grouped",
    ) -> dict:
        """Assign named groups to disjoint zero-based base face lists on a new mesh."""
        return await organize(
            ctx, [subtool_id], name, "manual", assignments=assignments
        )

    @register
    async def zbrush_group_visible(ctx: Context, name: str = "Visible") -> dict:
        """Group each visible SubTool on a single new base mesh, leaving sources in place."""
        return await zbrush_merge_visible(ctx, name)
