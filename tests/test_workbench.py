import json
import tempfile
import unittest
from pathlib import Path
from typing import get_args

import numpy as np
import trimesh

import mcp_server
from src.zbrush_mcp.inspection import Camera, inspect
from src.zbrush_mcp.sessions import Mode, register_sessions
from src.zbrush_mcp.spatial import write_obj
from src.zbrush_mcp.workbench import Session


class Workbench(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.obj = str(self.root / "sample.obj")
        mesh = trimesh.creation.icosphere(subdivisions=1)
        write_obj(self.obj, mesh.vertices, mesh.faces)
        self.s = Session(self.obj)

    async def call(self, tool, **args):
        data = await mcp_server.mcp.call_tool("zbrush_" + tool, args)
        blocks = data[0] if isinstance(data, tuple) else data
        return (
            json.loads(blocks[0].text) if blocks[0].type == "text" else blocks[0].data
        )

    async def test_mcp(self):
        key = (await self.call("open_mesh_session", source=self.obj))["session"]
        await self.call(
            "region",
            session=key,
            name="tip",
            action="sphere",
            point=[0, 0, 1],
            radius=0.7,
        )
        await self.call("mesh_session", session=key, action="snapshot", name="first")
        await self.call(
            "sculpt_surface",
            session=key,
            operation="stroke",
            points=[[0, 0, 1], [0.5, 0, 0.8]],
            radius=0.8,
            region="tip",
            name="test",
            strength=0.1,
            max_displacement=0.2,
        )
        for action, peak in [("undo", 0), ("redo", 0.1), ("weight", 0.05)]:
            await self.call(
                "mesh_session", session=key, action=action, name="test", weight=0.5
            )
            self.assertAlmostEqual(
                (await self.call("validate_sculpt", session=key, deep=True))["peak"],
                peak,
            )
        save = str(self.root / "project.json")
        await self.call("mesh_session", session=key, action="save", output=save)
        await self.call("mesh_session", session=key, action="restore", name="first")
        reopened = await self.call("open_mesh_session", source=self.obj, project=save)
        self.assertEqual(reopened["layers"], {"test": 0.5})
        self.assertTrue(
            await self.call(
                "render_analysis",
                session=key,
                view={"size": 128},
                mode="ids",
                subtools=[reopened["session"]],
            )
        )
        with self.assertRaisesRegex(Exception, "Peak"):
            await self.call(
                "run_workflow", session=key, workflow="refine", max_displacement=1e-12
            )
        self.assertEqual((await self.call("mesh_session", session=key))["layers"], {})
        self.assertTrue(
            (await self.call("surface_query", session=key, points=[[0, 0, 1]]))[
                "samples"
            ]
        )
        view = {"size": 128}
        png = str(self.root / "ref.png")
        await self.call(
            "render_analysis", session=key, view=view, mode="silhouette", output=png
        )
        labels = {}
        for i, p in enumerate([[1, 0, 0], [-1, 0, 0], [0, 1, 0]]):
            await self.call(
                "region", session=key, action="landmark", name=str(i), point=p
            )
            labels[str(i)] = (
                await self.call("camera_query", session=key, view=view, point=p)
            )["xy_depth"][:2]
        result = await self.call(
            "match_reference", session=key, view=view, landmarks=labels, reference=png
        )
        self.assertAlmostEqual(result["iou"], 1)
        for workflow in (
            "refine",
            "print_check",
            "game_asset",
            "retopology_check",
            "presentation",
        ):
            await self.call(
                "run_workflow",
                session=key,
                workflow=workflow,
                max_displacement=0.5,
                output=str(self.root / "views"),
            )
        for k in (key, reopened["session"]):
            await self.call("mesh_session", session=k, action="discard")

    def test_views(self):
        s = self.s
        c = Camera(s, 128, (0, 0, 0), 1, (0, 0))
        hit = c.pick(s, c.project(np.array([0, 0, 1]))[:2])
        np.testing.assert_allclose(hit["xyz"], [0, 0, 1])
        for mode in get_args(Mode):
            self.assertTrue(c.render(s, mode)[0].startswith(b"\x89PNG"))
        self.assertFalse(inspect(s, True)["blocking"])

    def test_deformations(self):
        for op in ("arap", "laplacian", "rbf", "taubin", "bilateral"):
            s = Session(self.obj)
            s.landmarks = {"tip": 0, "base": 2}
            targets = {"tip": s.vertices[0] + 0.02, "base": s.vertices[2]}
            s.edit(op, "a", "", 1, 1, [], 1, targets, 2, None, False)
            self.assertGreater(inspect(s)["peak"], 0)
        s = self.s
        s.region("sphere", "fixed", [], s.vertices[0], 0.1, 0, "", None)
        s.protected.add("fixed")
        s.edit("move", "a", "", 1, 1, [[0.5, 0, 0]], 1, {}, 1, None, False)
        np.testing.assert_equal(s.vertices[0], s.base.v[0])
        self.assertEqual(s.path([s.vertices[1], s.vertices[2]])[-1], 2)

    async def test_live_contract(self):
        tools = {}

        async def bridge(ctx, **args):
            if args["mode"] == "read":
                Path(args["filepath"]).write_bytes(Path(self.obj).read_bytes())
                return {"source_state": "original"}
            self.assertTrue(args["duplicate"])
            self.assertEqual(args["source_state"], "original")
            self.assertTrue(Path(args["filepath"]).exists())
            return {"success": True}

        register_sessions(lambda f: tools.setdefault(f.__name__, f), bridge)
        key = (await tools["zbrush_open_mesh_session"](None))["session"]
        await tools["zbrush_sculpt_surface"](key, "move", "a", 1, points=[[0.1, 0, 0]])
        with self.assertRaises(ValueError):
            await tools["zbrush_commit_mesh_session"](key, 0, 1, None)
        self.assertTrue(
            (await tools["zbrush_commit_mesh_session"](key, 1, 1, None))["success"]
        )

    def test_quality(self):
        path = str(self.root / "cross.obj")
        Path(path).write_text(
            "v 0 0 0\nv 2 0 0\nv 0 2 0\nv 0.5 0.5 -1\nv 0.5 0.5 1\nv 1 1 1\nf 1 2 3\nf 4 5 6\n"
        )
        report = inspect(Session(path), True)
        self.assertTrue(report["blocking"])
        self.assertGreater(report["intersecting_pairs"], 0)
        self.assertEqual(report["boundary_edges"], 6)

    def test_transfers(self):
        s = self.s
        target = Session(self.obj)
        target.edit("move", "shift", "", 1, 1, [[0.05, 0, 0]], 1, {}, 1, None, False)
        for op in ("detail", "project"):
            s.edit(op, op, "", 0.1, 1, [], 1, {}, 1, target, False)
        target.region("sphere", "patch", [], target.vertices[0], 0.4, 0, "", None)
        s.region("transfer", "left", ["patch"], [], 1, 0, "", target)
        s.region("mirror", "right", ["left"], [0, 0, 0], 1, 0, "", None)
        s.region("union", "pair", ["left", "right"], [], 1, 0, "", None)
        self.assertGreater(s.regions["pair"].sum(), s.regions["left"].sum())

    def test_lattice_and_volume(self):
        box = trimesh.creation.box()
        path = str(self.root / "box.obj")
        write_obj(path, box.vertices, box.faces)
        s = Session(path)
        s.landmarks = {str(i): i for i in range(8)}
        s.edit(
            "lattice",
            "warp",
            "",
            1,
            1,
            [],
            1,
            {str(i): v * [1.2, 1, 1] for i, v in enumerate(s.vertices)},
            1,
            None,
            True,
        )
        self.assertAlmostEqual(s.surface.volume, 1)
