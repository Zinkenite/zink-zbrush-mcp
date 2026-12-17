"""Geometry transfer contracts with a stateful, file-backed SDK stand-in."""
import asyncio
import struct
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from zbrush_plugin import mcp_bridge as bridge

OBJ = b"v 0 0 0\nv 1 0 0\nv 1 1 0\nv 0 1 0\ng cat\nf 1/1 2/2 3/3 4/4\n"


class SDK:
    def __init__(self):
        self.items = [OBJ]
        self.levels = [4]
        self.maximum = [4]
        self.index = 0
        self.cancel = False
        self.actions = []

    def get_subtool_count(self):
        return len(self.items)

    def get_active_subtool_index(self):
        return self.index

    def get_subtool_id(self, tool=-1, index=-1):
        return 42 + (self.index if index < 0 else index)

    def select_subtool(self, index):
        self.index = index

    def query_mesh3d(self, key):
        return [[4], [1]][key]

    def exists(self, path):
        return True

    def get(self, path):
        return self.levels[self.index]

    def set(self, path, level):
        self.levels[self.index] = level

    def get_max(self, path):
        return self.maximum[self.index]

    def set_next_filename(self, name):
        self.file = Path(name)

    def press(self, path):
        self.actions.append(path)
        if path == "Tool:Export":
            self.file.write_bytes(self.items[self.index])
        elif path == "Tool:SubTool:Duplicate":
            self.items.append(self.items[self.index])
            self.levels.append(self.levels[self.index])
            self.maximum.append(self.maximum[self.index])
            self.index += 1
        elif path == "Tool:Geometry:Del Higher":
            self.maximum[self.index] = 1
        elif path == "Tool:Import":
            if not self.cancel:
                self.items[self.index] = self.file.read_bytes()
        else:
            raise AssertionError(path)


class Geometry(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.file = Path(temp.name) / "mesh.obj"
        self.sdk = SDK()
        patches = patch.multiple(bridge, ZBRUSH_AVAILABLE=True, zbc=self.sdk)
        patches.start()
        self.addCleanup(patches.stop)
        self.b = bridge.ZBrushMCPBridge()
        self.run_mesh = self.b._mesh_transfer

    def test_roundtrip(self):
        data = self.run_mesh("read", str(self.file))
        self.assertEqual(data["groups"], {"cat": 1})
        self.assertEqual(self.sdk.levels, [4])
        self.run_mesh("positions", topology=data["topology"],
                      positions=[{"index": 1, "xyz": [8, 9, 10]}])
        self.assertEqual(self.sdk.levels, [4, 4])
        self.assertEqual(self.sdk.items, [OBJ, OBJ.replace(b"1 0 0", b"8 9 10")])

    def test_stale_source(self):
        data = self.run_mesh("read", str(self.file))
        self.sdk.items[0] = OBJ.replace(b"1 0 0", b"2 0 0")
        with self.assertRaisesRegex(ValueError, "Source changed"):
            self.run_mesh("update", str(self.file), source_state=data["source_state"])
        with self.assertRaisesRegex(ValueError, "source_state"):
            self.run_mesh("update", str(self.file), duplicate=False)
        self.assertEqual(len(self.sdk.items), 1)

    def test_preflight(self):
        result = self.b._handlers["validate_batch"]([{"action":"duplicate_subtool"}])
        self.assertTrue(result["valid"])
        self.assertEqual(len(self.sdk.items), 1)

    def test_in_place(self):
        state = self.run_mesh("groups")["source_state"]
        self.file.write_bytes(OBJ.replace(b"1 0 0", b"7 0 0"))
        self.run_mesh("update", str(self.file), duplicate=False, source_state=state)
        self.assertEqual(self.sdk.items, [self.file.read_bytes()])
        self.assertEqual(self.sdk.levels, [4])

    def test_append_only_flattens_copy(self):
        self.file.write_bytes(OBJ)
        self.run_mesh("append", str(self.file))
        self.assertEqual(self.sdk.maximum, [4, 1])

    def test_invalid_input_before_duplicate(self):
        for bad in (b"f 1 2 3 4 5", b"f 1 2 3 2", b"f 0 1 2", b"f 1 2 8",
                    b"f 1 4 3 2", b"v inf 1 1\nf 1 2 3"):
            self.file.write_bytes(OBJ.split(b"f ")[0] + bad)
            with self.assertRaises(ValueError):
                self.run_mesh("update", str(self.file))
        self.assertEqual(self.sdk.items, [OBJ])

    def test_stale_and_duplicate_indices(self):
        data = self.run_mesh("groups")
        with self.assertRaises(ValueError):
            self.run_mesh("mask", indices=[1], topology="stale")
        for idx in ([0, 0], [4], [-1], [True]):
            with self.assertRaises(ValueError):
                self.run_mesh("positions", topology=data["topology"],
                              positions=[dict(index=i, xyz=[1, 2, 3]) for i in idx])
        self.assertNotIn("Tool:Import", self.sdk.actions)

    def test_read_exclusive(self):
        self.file.write_bytes(b"keep")
        with self.assertRaises(FileExistsError):
            self.run_mesh("read", str(self.file))
        self.assertEqual(self.file.read_bytes(), b"keep")

    def test_cancelled_import(self):
        self.file.write_bytes(OBJ.replace(b"1 0 0", b"3 0 0"))
        self.sdk.cancel = True
        with self.assertRaisesRegex(RuntimeError, "verification"):
            self.run_mesh("update", str(self.file))
        self.assertEqual(self.sdk.index, 0)
        self.assertEqual(self.sdk.levels, [4, 4])

    def test_duplicate_identity(self):
        self.file.write_bytes(OBJ)
        with patch.object(self.sdk, "get_subtool_id", return_value=42):
            with self.assertRaises(RuntimeError):
                self.run_mesh("append", str(self.file))
        self.assertNotIn("Tool:Geometry:Del Higher", self.sdk.actions)

    def test_goz_mask(self):
        data = b"GoZb"+bytes(28)+struct.pack("<IIQ", 10001, 64, 4)+bytes(48+16)
        masked = bridge._goz_mask(data, 4, [1, 3])
        self.assertEqual(masked[-24:-16], b"\xff\xff\x00\x00"*2)
        self.assertEqual(masked, bridge._goz_mask(masked, 4, [1, 3], verify=True))
        for bad in (data[:39], data[:-17], data, b""):
            with self.assertRaises((RuntimeError, ValueError)):
                bridge._goz_mask(bad, 4, [2], verify=True)

    def test_views_restore_on_error(self):
        self.sdk.get_transform = lambda: tuple(range(9))
        transforms = []
        self.sdk.set_transform = lambda *a: transforms.append(a)
        with self.assertRaises(AssertionError):
            self.b._capture_views(str(self.file.parent / "views"), ["front"])
        self.assertEqual(transforms[-1], tuple(range(9)))

    def test_batch_preflight_and_partial_failure(self):
        steps = [{"action": "set_subdiv", "params": {"level": 1}}]
        with self.assertRaises(ValueError):
            self.b._batch_commands(steps+[{"action": "execute_python"}])
        self.assertEqual(self.sdk.levels, [4])
        expired = self.b._batch_commands(steps, deadline=0)
        self.assertEqual(expired["failed_index"], 0)
        result = self.b._batch_commands(steps+[{"action": "select_subtool", "params": {"index": 7}},
                                               {"action": "duplicate_subtool"}])
        self.assertEqual(result["failed_index"], 1)
        self.assertEqual(self.sdk.levels, [1])

    def test_npz_negative_triangle_indices(self):
        import zipfile
        self.sdk.items[0] = OBJ.split(b"f ")[0] + b"f -4 -3 -2\n"
        path = self.file.with_suffix(".npz")
        self.run_mesh("read", str(path))
        with zipfile.ZipFile(path) as archive:
            self.assertEqual(archive.read("faces.npy")[-16:], struct.pack("<4i", 0, 1, 2, -1))
            self.assertTrue(archive.read("vertices.npy").startswith(b"\x93NUMPY"))

    def test_batch_import_and_timing(self):
        self.file.write_bytes(OBJ)
        response = self.b._execute_command({"type": "batch_commands", "params": {
            "commands": [{"action": "import_mesh", "params": {"filepath": str(self.file)}}]
        }})
        self.assertTrue(response["result"]["success"])
        self.assertGreaterEqual(response["handler_ms"], 0)
        self.assertGreaterEqual(response["result"]["results"][0]["ms"], 0)

    def test_tool_schemas(self):
        import mcp_server
        names = {tool.name for tool in asyncio.run(mcp_server.mcp.list_tools())}
        for name in ("import_mesh", "append_mesh", "update_mesh", "set_vertex_positions",
                     "get_mesh_data", "get_polygroups", "mask_by_vertices", "capture_views",
                     "batch_commands", "get_dialog_state", "create_checkpoint"):
            self.assertIn("zbrush_"+name, names)
