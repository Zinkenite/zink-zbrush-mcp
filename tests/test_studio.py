import tempfile
import unittest
from pathlib import Path
from typing import get_args

import mcp_server
from src.zbrush_mcp import spatial
from src.zbrush_mcp.studio import Mode, Operation, Shape
from zbrush_plugin.mcp_bridge import _obj


class Studio(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.source = str(self.root / "demo_low.obj")
        self.output = str(self.root / "demo_high.obj")
        self.selection = str(self.root / "selection.json")
        Path(self.source).write_text(
            "v 0 0 0\nv 1 0 0\nv 1 1 0\nv 0 1 0\ng a\nf -4 -3 -2 -1\n"
        )

    async def call(self, name, **args):
        return await mcp_server.mcp.call_tool("zbrush_" + name, args)

    async def test_primitives(self):
        for shape in get_args(Shape):
            path = str(self.root / (shape + ".obj"))
            await self.call(
                "create_primitive",
                shape=shape,
                output=path,
                curve=[[0, 0, 0], [0, 0, 2], [1, 0, 3]],
            )
            self.assertTrue(spatial.Mesh(path).mesh.is_watertight, shape)
            self.assertGreater(_obj(path)[1]["faces"], 0)
        await self.call("analyze_mesh", source=self.source)
        await self.call(
            "prepare_for_painter", low=self.source, high=path, output=self.selection
        )
        self.assertIn("Low mesh needs UVs", Path(self.selection).read_text())

    async def test_edits(self):
        await self.call(
            "save_selection",
            source=self.source,
            output=self.selection,
            mode="geodesic",
            radius=1.5,
        )
        mesh = spatial.Mesh(self.source)
        self.assertEqual(mesh.topology, _obj(self.source)[1]["topology"])
        self.assertEqual(mesh.weights(self.selection)[2], 0)
        for op in get_args(Operation):
            path = str(self.root / (op + ".obj"))
            await self.call(
                "deform_region",
                operation=op,
                source=self.source,
                selection=self.selection,
                output=path,
                strength=0.5,
                max_displacement=2,
            )
            self.assertEqual(_obj(path)[1]["topology"], mesh.topology)
            if op == "move":
                self.assertEqual(mesh.compare(spatial.Mesh(path))["changed"], 3)
                await self.call("compare_geometry", source=self.source, edited=path)
        with self.assertRaisesRegex(ValueError, "exceeds"):
            mesh.deform("move", self.selection, 5, [0, 1, 0], [0, 0, 0], 1, self.output)
        self.assertFalse(Path(self.output).exists())
        with self.assertRaises(FileExistsError):
            mesh.save(mesh.weights(self.selection), self.selection)

    def test_selection_and_ray(self):
        mesh = spatial.Mesh(self.source)
        for mode in get_args(Mode):
            weights = mesh.select(mode, [0, 0, 0], 2, [0, 0, 1], 0, "a", 0, "")
            self.assertGreater(weights.sum(), 0)
        self.assertEqual(mesh.ray([0.2, 0.3, 1], [0, 0, -1])["distance"], 1)
        self.assertFalse(mesh.ray([2, 2, 1], [0, 0, -1])["hit"])

    async def test_job(self):
        import asyncio
        import json

        async def result(name, **kwargs):
            response = await self.call(name, **kwargs)
            blocks = response[0] if isinstance(response, tuple) else response
            return json.loads(blocks[0].text)

        with self.assertRaisesRegex(Exception, "Choose one"):
            await result("start_job", tool="zbrush_delete_subtool", arguments={})
        job = await result(
            "start_job", tool="zbrush_analyze_mesh", arguments={"source": self.source}
        )
        for _ in range(100):
            status = await result("get_job_status", **job)
            if status["status"] == "completed":
                break
            await asyncio.sleep(0.01)
        self.assertEqual(status["result"]["faces"], 1)
