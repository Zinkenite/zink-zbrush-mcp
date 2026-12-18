"""Regression coverage for the standalone bridge and organization tools."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from src.zbrush_mcp import organize
from zbrush_plugin import mcp_bridge as bridge


class SDK:
    def __init__(self):
        self.ids = [12, 14, 16, 18]
        self.index = 0
        self.keys = []
        self.cancel = None

    def get_subtool_count(self):
        return len(self.ids)

    def get_active_subtool_index(self):
        return self.index

    def get_subtool_id(self, tool=-1, index=-1):
        return self.ids[self.index if index == -1 else index]

    def select_subtool(self, index):
        self.index = index

    def is_enabled(self, path):
        return True

    def press_key(self, key, fn):
        self.keys.append(key)
        fn()

    def press(self, path):
        if path != "Tool:SubTool:Delete":
            raise AssertionError(path)
        if self.ids[self.index] != self.cancel:
            self.ids.pop(self.index)
            self.index = 0


class DeleteTests(unittest.TestCase):
    def setUp(self):
        self.sdk = SDK()
        self.bridge = bridge.ZBrushMCPBridge()
        mock = patch.multiple(bridge, zbc=self.sdk, ZBRUSH_AVAILABLE=True)
        mock.start()
        self.addCleanup(mock.stop)

    def test_requires_confirmation(self):
        result = self.bridge._delete_ids([14])
        self.assertEqual(result["status"], "confirmation_required")
        self.assertEqual(self.sdk.keys, [])

    def test_no_partial_edits_on_bad_ids(self):
        for ids in ([], [14, 14], [12, 1000], self.sdk.ids, [True]):
            with self.assertRaises(ValueError):
                self.bridge._delete_ids(ids, True)
        self.assertEqual(self.sdk.keys, [])

    def test_order_and_index_guards(self):
        with (
            patch.object(self.bridge, "_snapshot", return_value={"scene_token": "new"}),
            self.assertRaises(ValueError),
        ):
            self.bridge._delete_ids([12], True, "old")
        with self.assertRaises(ValueError):
            self.bridge._handle_delete_subtool(index=2, subtool_id=14, confirm=True)
        self.assertEqual(self.sdk.keys, [])

    def test_resolves_ids_after_each_delete(self):
        result = self.bridge._delete_ids([12, 16], True)
        self.assertEqual(result["remaining_ids"], [14, 18])
        self.assertEqual(self.sdk.keys, ["2", "2"])

    def test_cancelled_operation_is_not_success(self):
        self.sdk.cancel = 14
        result = self.bridge._delete_ids([12, 14, 16], True)
        self.assertFalse(result["success"])
        self.assertEqual(result["completed"], [12])
        self.assertEqual(result["failed_id"], 14)
        self.assertEqual(self.sdk.ids, [14, 16, 18])

    def test_deadline_and_checkpoint_prevent_execution(self):
        result = self.bridge._delete_ids([12], True, deadline=-1)
        self.assertFalse(result["success"])
        with self.assertRaises(ValueError):
            self.bridge._delete_ids([12], True, checkpoint="relative.zpr")
        self.assertEqual(self.sdk.keys, [])

    def test_guard_inputs(self):
        with self.assertRaises(ValueError):
            self.bridge._edit_by_id(12, "delete_subtool")
        with self.assertRaises(ValueError):
            self.bridge._edit_by_id(12, "mask_all", {"subtool_index": 2})
        for name in ('"]', "a\n", "a,b", "a" * 41):
            with self.assertRaises(ValueError):
                self.bridge._name_item(12, name)


class MeshTests(unittest.TestCase):
    def test_split_merge_no_weld(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "piece.obj"
            src.write_text("v 0 0 0\nv 1 0 0\nv 1 1 0\ng trim\nf -3/1 -2/2 -1/3\n")
            piece = organize.read_mesh(src)
            dest = src.with_name("merged.obj")
            self.assertEqual(organize.write_mesh(dest, [piece, piece]), {"trim": 2})
            vertices, faces, groups = organize.read_mesh(dest)
            self.assertEqual(faces, [(0, 1, 2), (3, 4, 5)])
            parts = list(
                organize.split_mesh(vertices, faces, organize.components(faces))
            )
            self.assertEqual(len(parts), 2)
            self.assertEqual(parts[1][1][1], [(0, 1, 2)])
            with self.assertRaises(ValueError):
                list(organize.split_mesh(vertices, faces, groups))

    def test_unique_and_safe_filenames(self):
        names = set()
        self.assertEqual(organize.unique("Collar", names), "Collar")
        self.assertEqual(organize.unique("collar", names), "collar_2")
        self.assertEqual(organize.label("AUX"), "Part")
        self.assertNotIn("/", organize.label("../outside"))

    def test_bridge_connected_components(self):
        self.assertEqual(
            len(set(organize.components([(0, 1, 2), (3, 4, 5), (1, 2, 4)]))), 1
        )


class WorkflowTests(unittest.IsolatedAsyncioTestCase):
    async def test_unverified_output_never_removes_inputs(self):
        calls = []
        tools = {}

        async def fake(ctx, command=None, **kw):
            calls.append(command or kw["mode"])
            if command == "scene_snapshot":
                return {
                    "subtools": [
                        {"id": i, "name": "Part", "max_sdiv": 1} for i in [3, 4]
                    ]
                }
            if kw["mode"] == "read":
                Path(kw["filepath"]).write_text("v 0 0 0\nv 1 0 0\nv 0 1 0\nf 1 2 3\n")
                return {"source_state": "v1"}
            if kw["mode"] == "append":
                return {"subtool_id": 5, "topology": "mesh"}
            return {"groups": {"default": 2}}

        async def save(path, ctx):
            return {"success": True, "file_verified": True}

        def register(fn):
            tools[fn.__name__] = fn
            return fn

        organize.register_organization(register, fake, save)
        result = await tools["zbrush_merge_subtools"](
            [3, 4], None, remove_sources=True, checkpoint="test.zpr"
        )
        self.assertFalse(result["success"])
        self.assertFalse(result["created"][0]["verified"])
        self.assertNotIn("delete_ids", calls)


class ViewportTests(unittest.IsolatedAsyncioTestCase):
    async def test_optional_crop(self):
        import io
        from types import SimpleNamespace
        from unittest.mock import AsyncMock

        from PIL import Image

        import mcp_server as server

        out = io.BytesIO()
        Image.new("RGB", (400, 200)).save(out, "PNG")
        render = SimpleNamespace(
            capture_viewport=AsyncMock(return_value=out.getvalue())
        )
        ctx = SimpleNamespace(
            request_context=SimpleNamespace(
                lifespan_context=SimpleNamespace(client=SimpleNamespace(render=render))
            )
        )
        for crop, size in [(None, (400, 200)), ((0, 0.25, 0.25, 1), (100, 150))]:
            req = server.ZBrushCaptureViewportRequest(crop=crop)
            image = await server.zbrush_see_viewport(req, ctx)
            self.assertEqual(Image.open(io.BytesIO(image.data)).size, size)
        with self.assertRaises(RuntimeError):
            await server.zbrush_see_viewport(
                server.ZBrushCaptureViewportRequest(crop=(0.8, 0, 0.2, 1)), ctx
            )
