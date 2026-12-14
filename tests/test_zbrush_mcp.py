"""Unit tests for zink-zbrush-mcp bridge plugin, socket client, and server tools."""

import asyncio
import importlib.util
import io
import json
import os
import socket
import struct
import sys
import tempfile
import threading
import unittest
import zlib
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(REPO_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "src"))

BRIDGE_PATH = REPO_ROOT / "zbrush_plugin" / "mcp_bridge.py"
spec = importlib.util.spec_from_file_location("mcp_bridge_under_test", str(BRIDGE_PATH))
mcp_bridge = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mcp_bridge)

from zbrush_mcp.modules.bridge import BridgeError, SocketBridge
from zbrush_mcp.modules.render import RenderModule


def _make_minimal_png(width: int, height: int) -> bytes:
    """Create a valid minimal RGBA PNG without requiring Pillow."""
    raw = b"".join(b"\x00" + (b"\x80\x80\x80\xff" * width) for _ in range(height))

    def _chunk(tag: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(tag + data) & 0xFFFFFFFF
        return struct.pack("!I", len(data)) + tag + data + struct.pack("!I", crc)

    ihdr = struct.pack("!IIBBBBB", width, height, 8, 6, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", ihdr)
        + _chunk(b"IDAT", zlib.compress(raw))
        + _chunk(b"IEND", b"")
    )


class FakeZBC:
    """Mock ZBrush 2026 `zbrush.commands` module matching verified SDK signatures."""

    def __init__(self):
        self.pressed = []
        self.mods = {}
        self.ui = {
            "Tool:Geometry:SDiv": 2.0,
            "Tool:Geometry:Smt": 1.0,
            "Tool:Geometry:DynaMesh:Resolution": 128.0,
            "Tool:Geometry:DynaMesh:Blur": 2.0,
            "Tool:Geometry:DynaMesh:Project": 0.0,
            "Tool:Geometry:ZRemesher:Target Polygons Count": 5.0,
            "Tool:Geometry:ZRemesher:Adapt": 1.0,
            "Tool:Geometry:ZRemesher:KeepGroups": 0.0,
            "Tool:Geometry:ZRemesher:KeepCreases": 0.0,
            "ZPlugin:Decimation Master:% of decimation": 50.0,
            "ZPlugin:Decimation Master:Keep UVs": 0.0,
            "Draw:Draw Size": 64.0,
            "Draw:Z Intensity": 25.0,
            "Draw:Focal Shift": 0.0,
            "Draw:ZAdd": 1.0,
            "Draw:ZSub": 0.0,
            "Draw:Rgb": 0.0,
            "Transform:Activate Symmetry": 1.0,
            "Transform:>X<": 1.0,
            "Transform:>Y<": 0.0,
            "Transform:>Z<": 0.0,
            "Transform:Solo": 0.0,
            "Document:Width": 2048.0,
            "Document:Height": 2048.0,
            "Tool:Polypaint:Colorize": 0.0,
            "Tool:UV Map:UV Map Size": 4096.0,
            "Render:BPR RenderPass:SPix": 3.0,
            "Render:Render Properties:Shadows": 1.0,
            "Render:Render Properties:AO": 0.0,
            "Render:Render Properties:SSS": 0.0,
            "Render:Render Properties:WaxPreview": 0.0,
            "ZPlugin:Multi Map Exporter:Displacement": 1.0,
            "ZPlugin:Multi Map Exporter:Map Size": 2048.0,
            "ZPlugin:Multi Map Exporter:Export Options:Displacement Map:32Bit": 1.0,
            "ZPlugin:Multi Map Exporter:Export Options:Displacement Map:EXR": 1.0,
        }
        self.titles = {
            "Brush:Current Brush": r"C:\Program Files\Maxon ZBrush 2026\ZData\BrushPresets\ClayBuildup.zbp",
            "Tool:Current Tool": r"C:\Users\Public\Documents\ZBrushData2026\ZPluginData\MultiMapExporterData\bust_LP",
        }
        self.subtools = [
            {"name": r"C:\tmp\bust_LP", "status": 0x01, "polys": 12000, "verts": 12002},
            {"name": "eyes", "status": 0x00, "polys": 2000, "verts": 2002},
        ]
        self.active_subtool = 0
        self.active_tool = 48
        # (pos_x, pos_y, pos_z, scale_x, scale_y, scale_z, rot_x, rot_y, rot_z)
        self.transform = [100.0, 200.0, 0.0, 500.0, 500.0, 500.0, -5.0, 30.0, 0.0]
        self.colors = []
        self.strokes = []
        self.next_filename = None
        self.timeline_time = 0.25
        self.keyframes = [0.0, 0.5, 1.0]
        self.freeze_calls = 0

    class Stroke:
        def __init__(self, spec_str: str):
            self.spec_str = spec_str

    def zbrush_info(self, idx: int) -> float:
        return {0: 2026.001, 3: 4096.5, 8: 32768.0}.get(idx, 0.0)

    def exists(self, path: str) -> bool:
        return path in self.ui or path in self.titles or path in (
            "Tool:Geometry:Modify Topology:Mirror And Weld",
            "Tool:Deformation:Mirror",
            "Tool:Geometry:Modify Topology:Close Holes",
            "Tool:Geometry:Modify Topology:Del Hidden",
        )

    def get(self, path: str) -> float:
        if path not in self.ui:
            raise ValueError(f"Missing UI item: {path}")
        return self.ui[path]

    def set(self, path: str, value: float) -> None:
        self.ui[path] = float(value)

    def get_min(self, path: str) -> float:
        return 1.0 if path == "Tool:Geometry:SDiv" else 0.0

    def get_max(self, path: str) -> float:
        return 5.0 if path == "Tool:Geometry:SDiv" else 100.0

    def get_title(self, path: str) -> str:
        if path == "Tool:Current Tool":
            return self.subtools[self.active_subtool]["name"]
        return self.titles[path]

    def press(self, path: str) -> None:
        self.pressed.append(path)
        if path == "Tool:Export" and self.next_filename:
            with open(self.next_filename, "w", encoding="utf-8") as f:
                f.write("o exported\n")
        elif path == "Document:Export" and self.next_filename:
            with open(self.next_filename, "wb") as f:
                f.write(_make_minimal_png(1600, 1200))

    def set_next_filename(self, filepath: str) -> None:
        self.next_filename = filepath

    def set_mod(self, path: str, val: int) -> None:
        self.mods[path] = val

    def rgb(self, r: int, g: int, b: int) -> int:
        return (int(r) << 16) + (int(g) << 8) + int(b)

    def set_color(self, r: int, g: int, b: int) -> None:
        assert isinstance(r, int) and isinstance(g, int) and isinstance(b, int)
        assert 0 <= r <= 255 and 0 <= g <= 255 and 0 <= b <= 255
        self.colors.append((r, g, b))

    def canvas_stroke(self, stroke) -> bool:
        self.strokes.append(stroke.spec_str)
        return True

    def freeze(self, fn) -> None:
        self.freeze_calls += 1
        fn()

    def get_subtool_count(self) -> int:
        return len(self.subtools)

    def get_active_subtool_index(self) -> int:
        return self.active_subtool

    def select_subtool(self, index: int) -> None:
        self.active_subtool = index

    def get_subtool_status(self, index: int) -> int:
        return self.subtools[index]["status"]

    def set_subtool_status(self, index: int, value: int) -> None:
        self.subtools[index]["status"] = value

    def locate_subtool_by_name(self, name: str) -> int:
        for i, st in enumerate(self.subtools):
            if os.path.basename(st["name"].replace("\\", "/")) == name:
                return i
        return -1

    def get_active_tool_index(self) -> int:
        return self.active_tool

    def get_active_tool_path(self) -> str:
        return self.subtools[self.active_subtool]["name"]

    def set_tool_path(self, index: int, path: str) -> int:
        self.subtools[self.active_subtool]["name"] = path
        return 1

    def query_mesh3d(self, prop: int):
        st = self.subtools[self.active_subtool]
        if prop == 0:
            return [st["verts"]]
        if prop == 1:
            return [st["polys"]]
        if prop == 2:
            return [-1.0, -1.0, -1.0, 1.0, 1.0, 1.0]
        if prop == 3:
            return [0.0, 0.0, 2.0, 1.0]
        if prop == 4:
            return [0.0, 0.0]
        if prop == 5:
            return [-1.0, -1.0]
        return []

    def is_polymesh3d_solid(self) -> bool:
        return True

    def get_polymesh3d_area(self) -> float:
        return 42.5

    def get_polymesh3d_volume(self) -> float:
        return 10.25

    def get_transform(self):
        return list(self.transform)

    def set_transform(self, px, py, pz, sx, sy, sz, rx, ry, rz):
        self.transform = [px, py, pz, sx, sy, sz, rx, ry, rz]

    def get_timeline_time(self) -> float:
        return self.timeline_time

    def set_timeline_time(self, t: float) -> int:
        self.timeline_time = t
        return 1

    def get_keyframes_count(self) -> int:
        return len(self.keyframes)

    def get_keyframe_time(self, idx: int) -> float:
        return self.keyframes[idx]

    def new_keyframe(self, t=None) -> int:
        self.keyframes.append(self.timeline_time if t is None else t)
        return len(self.keyframes)

    def delete_keyframe(self, idx: int) -> int:
        self.keyframes.pop(idx)
        return 1


class TestExportFormats(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.obj = Path(tmp.name) / "input.obj"
        self.stl = Path(tmp.name) / "output.stl"
        self.vertices = "v 0 0 0\nv 1 0 0\nv 1 1 0\nv 0 1 0\n"

    def test_stl_quad_normals_and_negative_indices(self):
        from zbrush_mcp.modules.stl import convert_obj
        self.obj.write_text(self.vertices + "f -4/1 -3/2 -2/3 -1/4 # quad\n")
        result = convert_obj(self.obj, self.stl, False)
        data = self.stl.read_bytes()
        self.assertEqual(len(data), 184)
        self.assertEqual(result["triangles"], 2)
        self.assertEqual(struct.unpack_from("<I", data, 80), (2,))
        for start in [84, 134]:
            self.assertEqual(struct.unpack_from("<3f", data, start), (0, 0, 1))

    def test_invalid_stl_preserves_destination(self):
        from zbrush_mcp.modules.stl import convert_obj
        self.stl.write_bytes(b"keep")
        for face in ["f 1 2 0", "f 1 3 6", "f 1 1 1", "f 1 2 3 4 5", "v nan 0 0"]:
            self.obj.write_text(self.vertices + face)
            with self.assertRaises(ValueError):
                convert_obj(self.obj, self.stl, True)
            self.assertEqual(self.stl.read_bytes(), b"keep")

    def test_stl_overwrite_is_opt_in(self):
        from zbrush_mcp.modules.stl import convert_obj
        self.obj.write_text(self.vertices + "f 1 2 3")
        self.stl.write_bytes(b"keep")
        with self.assertRaises(FileExistsError):
            convert_obj(self.obj, self.stl, False)
        self.assertEqual(self.stl.read_bytes(), b"keep")
        self.assertEqual(convert_obj(self.obj, self.stl, True)["triangles"], 1)

    def test_dialog_titles_match_the_requested_operation(self):
        from zbrush_mcp.win32_dialogs import _is_save_title
        self.assertTrue(_is_save_title("Please Save File...", "fbx"))
        self.assertTrue(_is_save_title("Please enter file name to Save maps...", "maps"))
        self.assertFalse(_is_save_title("Please Save File...", "maps"))
        self.assertFalse(_is_save_title("Please enter file name to Save maps...", "fbx"))
        for title in ("Closing Project", "Save changes?", "Export to STL File...", "Open"):
            self.assertFalse(_is_save_title(title, "fbx"))


class TestBridgeHandlers(unittest.TestCase):
    def setUp(self):
        self.fake_zbc = FakeZBC()
        self.p1 = patch.object(mcp_bridge, "zbc", self.fake_zbc)
        self.p2 = patch.object(mcp_bridge, "ZBRUSH_AVAILABLE", True)
        self.p1.start()
        self.p2.start()
        self.bridge = mcp_bridge.ZBrushMCPBridge()

    def tearDown(self):
        self.p1.stop()
        self.p2.stop()

    def test_unsupported_mask_and_fill_do_not_modify_the_scene(self):
        with self.assertRaises(ValueError):
            self.bridge._handle_mask_all(intensity=0.25)
        with self.assertRaises(ValueError):
            self.bridge._handle_mask_by_feature("border", intensity=0.25)
        with self.assertRaises(ValueError):
            self.bridge._handle_fill_color({}, fill_mode="mask")
        self.assertFalse(self.fake_zbc.pressed)

    def test_keyframe_targets_requested_subtool(self):
        with patch.object(self.fake_zbc, "new_keyframe") as create:
            create.side_effect = lambda t: self.assertEqual(self.fake_zbc.active_subtool, 1)
            self.bridge._handle_create_keyframe(50, subtool_index=1)
            create.assert_called_once_with(0.5)
        self.assertEqual(self.fake_zbc.active_subtool, 0)

    def test_selection_failure_prevents_delete(self):
        with patch.object(self.fake_zbc, "select_subtool", return_value=None):
            with self.assertRaises(RuntimeError):
                self.bridge._handle_delete_subtool(index=1)
        self.assertEqual(self.fake_zbc.pressed, [])

    def test_batch_preflight_rejects_bad_targets_before_edit(self):
        for indices in ([0, 0], [0, -1], [0, 2]):
            with self.assertRaises((ValueError, IndexError)):
                self.bridge._handle_batch_subdivide(subtool_indices=indices)
        with patch.object(self.fake_zbc, "get_subtool_status", side_effect=[1, RuntimeError()]):
            with self.assertRaises(RuntimeError):
                self.bridge._handle_batch_subdivide()
        self.assertEqual(self.fake_zbc.pressed, [])

    def test_export_rejects_existing_or_stale_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "existing.obj"
            path.write_text("original")
            with self.assertRaises(FileExistsError):
                self.bridge._handle_export_mesh(str(path))
            with patch.object(self.fake_zbc, "press"):
                with self.assertRaisesRegex(RuntimeError, "unchanged"):
                    self.bridge._handle_export_mesh(str(path), overwrite=True)
            self.assertEqual(path.read_text(), "original")

    def test_batch_export_disambiguates_subtools(self):
        self.fake_zbc.subtools[1]["name"] = "bust_LP"
        with tempfile.TemporaryDirectory() as tmp:
            result = self.bridge._handle_batch_export(tmp, skip_hidden=False)
            self.assertEqual(result["succeeded"], 2)
            self.assertEqual(sorted(os.listdir(tmp)), ["bust_LP.obj", "bust_LP_2.obj"])
            self.assertEqual(self.fake_zbc.active_subtool, 0)
            with self.assertRaises(ValueError):
                self.bridge._handle_batch_export(tmp, name_prefix="../")

    def test_multi_map_restores_selection_on_exception(self):
        with patch.object(self.fake_zbc, "press", side_effect=RuntimeError("cancelled")):
            with self.assertRaisesRegex(RuntimeError, "cancelled"):
                self.bridge._handle_multi_map_export(1)
        self.assertEqual(self.fake_zbc.active_subtool, 0)

    def test_python_disabled_even_for_raw_commands(self):
        handler = MagicMock()
        self.bridge._handlers["execute_python"] = handler
        with patch.dict(os.environ, {"ZBRUSH_MCP_ALLOW_PYTHON": "0"}):
            result = self.bridge._execute_command({"type": "execute_python"})
        self.assertEqual(result["status"], "error")
        handler.assert_not_called()

    def test_expired_or_missing_deadline_never_executes(self):
        for deadline in (None, -1, 0, 0.01, "later", float("nan"), float("inf")):
            client = MagicMock()
            command = {"id": "test", "token": self.bridge._token, "type": "undo"}
            if deadline is not None:
                command["deadline"] = deadline
            self.bridge._buffers[client] = bytearray(json.dumps(command) + "\n", "utf-8")
            self.bridge._drain_client_buffer(client)
            result = json.loads(bytes(self.bridge._outgoing[client]))
            self.assertEqual(result["status"], "error")
            self.assertFalse(self.fake_zbc.pressed)

    def test_missing_map_is_not_reported_as_success(self):
        with patch.object(self.fake_zbc, "exists", return_value=True), patch.object(
            self.fake_zbc, "is_enabled", create=True, side_effect=lambda path: "Clone" not in path
        ):
            with self.assertRaisesRegex(RuntimeError, "No map"):
                self.bridge._handle_generate_map("normal")
            self.assertIn("Tool:Normal Map:Create NormalMap", self.fake_zbc.pressed)

    def test_maps_use_native_controls_and_require_uvs(self):
        with patch.object(self.fake_zbc, "exists", return_value=True), patch.object(
            self.fake_zbc, "is_enabled", create=True, return_value=False
        ) as enabled:
            with self.assertRaisesRegex(ValueError, "UVs"):
                self.bridge._handle_generate_map("displacement")
            self.assertFalse(self.fake_zbc.pressed)
            enabled.return_value = True
            self.bridge._handle_generate_map("displacement")
            self.assertEqual(self.fake_zbc.pressed, ["Tool:Displacement Map:Create DispMap"])

    def test_turntable_preflight_and_camera_recovery(self):
        with tempfile.TemporaryDirectory() as tmp:
            existing = Path(tmp) / "frame_0003.png"
            existing.write_bytes(b"keep")
            with self.assertRaises(FileExistsError):
                self.bridge._handle_render_turntable(tmp, frames=4)
            self.assertEqual(existing.read_bytes(), b"keep")
            self.assertFalse(self.fake_zbc.pressed)
        with tempfile.TemporaryDirectory() as tmp, patch.object(self.fake_zbc, "press"):
            original = self.fake_zbc.get_transform()
            with self.assertRaisesRegex(RuntimeError, "Missing"):
                self.bridge._handle_render_turntable(tmp, frames=4)
            self.assertEqual(self.fake_zbc.get_transform(), original)

    def test_unwritten_project_is_an_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaisesRegex(RuntimeError, "did not write"):
                self.bridge._handle_save_project(str(Path(tmp) / "missing.zpr"))

    def test_zero_steps_cannot_undo(self):
        with self.assertRaises(ValueError):
            self.bridge._handle_undo(0)
        self.assertFalse(self.fake_zbc.pressed)

    def test_bad_frames_never_dispatch(self):
        for data in (b"[]\n", b"bad\n", b"\xff\n", b'{"id":"a","type":"undo"}\n',
                     b'{"id":"a","type":"undo","token":"wrong"}\n', b"x" * 129):
            client = MagicMock()
            self.bridge._buffers[client] = bytearray(data)
            with patch.object(mcp_bridge, "_MAX_FRAME", 128):
                self.bridge._drain_client_buffer(client)
            client.close.assert_called_once()
        self.assertFalse(self.fake_zbc.pressed)

    def test_overwrite_requires_requested_file(self):
        from zbrush_mcp import win32_dialogs as dialogs
        for text, expected in (("confirm save", False), ("replace other.obj", False),
                               ("replace prefix-bust.obj", False), ("replace bust.obj?", True)):
            with patch.object(dialogs, "_collect_dialog_body_text", return_value=text):
                self.assertEqual(dialogs._is_overwrite_prompt(1, "bust.obj"), expected)

    def test_get_zbrush_info(self):
        res = self.bridge._handle_get_zbrush_info()
        self.assertEqual(res["version"], "2026.001")
        self.assertEqual(res["memory_used"], 4096)
        self.assertEqual(res["total_memory_mb"], 32768)
        self.assertEqual(res["bridge_version"], mcp_bridge.BRIDGE_VERSION)

    def test_list_and_select_subtools(self):
        res = self.bridge._handle_list_subtools(include_hidden=True, include_poly_count=True)
        self.assertGreaterEqual(self.fake_zbc.freeze_calls, 1)
        self.assertEqual(res["subtools"][0]["name"], "bust_LP")
        self.assertEqual(res["subtools"][0]["poly_count"], 12000)
        self.assertEqual(self.bridge._handle_select_subtool(index=0)["selected"], 0)
        with self.assertRaises(ValueError):
            self.bridge._handle_select_subtool(name="does_not_exist")

    def test_visibility_and_hide_all(self):
        self.bridge._handle_set_subtool_visibility(index=1, visible=True)
        self.assertEqual(self.fake_zbc.subtools[1]["status"] & 0x01, 1)
        self.bridge._handle_hide_all_subtools()
        self.assertEqual(self.fake_zbc.subtools[0]["status"] & 0x01, 1)
        self.assertEqual(self.fake_zbc.subtools[1]["status"] & 0x01, 0)

    def test_transform_order_and_camera_views(self):
        t = self.bridge._handle_get_transform()
        self.assertEqual(t["position"], {"x": 100.0, "y": 200.0, "z": 0.0})
        self.assertEqual(t["scale"], {"x": 500.0, "y": 500.0, "z": 500.0})
        self.assertEqual(t["rotation"], {"x": -5.0, "y": 30.0, "z": 0.0})

        self.bridge._handle_rotate_subtool(angles={"x": 0.0, "y": 15.0, "z": 0.0})
        self.assertEqual(self.fake_zbc.transform[3:6], [500.0, 500.0, 500.0])
        self.assertEqual(self.fake_zbc.transform[6:9], [-5.0, 45.0, 0.0])

        self.bridge._handle_scale_subtool(factors={"x": 2.0, "y": 0.5, "z": 1.0})
        self.assertEqual(self.fake_zbc.transform[3:6], [1000.0, 250.0, 500.0])

        self.bridge._handle_set_transform(position={"x": 10.0, "y": 20.0, "z": 30.0})
        self.assertEqual(self.fake_zbc.transform[0:3], [10.0, 20.0, 30.0])
        self.assertEqual(self.fake_zbc.transform[3:6], [1000.0, 250.0, 500.0])

        self.bridge._handle_set_camera_view(view="front", fit=True)
        self.assertEqual(self.fake_zbc.transform[6:9], [0.0, 0.0, 0.0])
        self.assertIn("Transform:Fit", self.fake_zbc.pressed)

    def test_colors_strokes_brush_and_symmetry(self):
        self.bridge._handle_fill_color(color={"r": 1.0, "g": 0.5, "b": 0.0})
        self.assertEqual(self.fake_zbc.colors[-1], (255, 128, 0))
        self.assertIn("Color:FillObject", self.fake_zbc.pressed)

        self.bridge._handle_perform_stroke(
            points=[{"x": 100, "y": 150}, {"x": 200, "y": 250}],
            brush_size=32,
            brush_intensity=40.0,
        )
        self.assertEqual(self.fake_zbc.strokes[-1], "(ZObjStrokeV02n2=H64V96HC8VFA)")
        self.assertEqual(self.fake_zbc.ui["Draw:Draw Size"], 32.0)

        bs = self.bridge._handle_get_brush_settings()
        self.assertEqual(bs["name"], "ClayBuildup")
        self.assertEqual(bs["size"], 32)

        self.bridge._handle_enable_symmetry("y")
        self.assertEqual(self.fake_zbc.ui["Transform:Activate Symmetry"], 1.0)
        self.assertEqual(self.fake_zbc.ui["Transform:>Y<"], 1.0)
        self.bridge._handle_disable_symmetry()
        self.assertEqual(self.fake_zbc.ui["Transform:Activate Symmetry"], 0.0)

    def test_mesh_operations_and_mme(self):
        self.bridge._handle_subdivide(levels=2, smooth=False)
        self.assertEqual(self.fake_zbc.pressed.count("Tool:Geometry:Divide"), 2)
        self.assertEqual(self.fake_zbc.ui["Tool:Geometry:Smt"], 1.0)

        self.bridge._handle_decimate(target_percentage=25.0, keep_uvs=True)
        self.assertIn("ZPlugin:Decimation Master:Pre-process Current", self.fake_zbc.pressed)
        self.assertIn("ZPlugin:Decimation Master:Decimate Current", self.fake_zbc.pressed)

        self.bridge._handle_zremesher(target_poly_count=5000, adaptive=True, keep_groups=True)
        self.assertEqual(self.fake_zbc.ui["Tool:Geometry:ZRemesher:Target Polygons Count"], 5.0)
        self.assertEqual(self.fake_zbc.ui["Tool:Geometry:ZRemesher:KeepGroups"], 1.0)

        self.bridge._handle_mirror(axis="x", merge=True)
        self.assertEqual(
            self.fake_zbc.mods["Tool:Geometry:Modify Topology:Mirror And Weld"], 1
        )
        self.bridge._handle_mirror(axis="z", merge=False)
        self.assertEqual(self.fake_zbc.mods["Tool:Deformation:Mirror"], 4)

        mme = self.bridge._handle_set_mme_settings({"map_size": 4096, "disp_32bit": True})
        self.assertEqual(mme["map_size"], 4096.0)
        self.assertEqual(mme["disp_32bit"], 1.0)

    def test_batch_turntable_undo_and_presets(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            res_exp = self.bridge._handle_batch_export(output_dir=tmpdir, format="obj", subdiv_level=1)
            self.assertEqual(res_exp["succeeded"], 1)
            self.assertTrue(os.path.exists(os.path.join(tmpdir, "bust_LP.obj")))

            res_tt = self.bridge._handle_render_turntable(output_dir=tmpdir, frames=4, render_bpr=False)
            self.assertEqual(res_tt["frames_rendered"], 4)

        res_dec = self.bridge._handle_batch_decimate(target_percentage=30.0)
        self.assertEqual(res_dec["succeeded"], 1)
        res_mat = self.bridge._handle_batch_apply_material(material_name="MatCap Gray")
        self.assertEqual(res_mat["succeeded"], 1)
        self.bridge._handle_undo(steps=2)
        self.bridge._handle_redo(steps=1)
        self.assertEqual(self.fake_zbc.pressed.count("Edit:Tool:Undo"), 2)
        self.assertEqual(self.fake_zbc.pressed.count("Edit:Tool:Redo"), 1)


class TestPluginTransport(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.plugin = mcp_bridge.ZBrushMCPBridge()
        self.addCleanup(self.plugin.stop)
        listener = socket.socket()
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        listener.setblocking(False)
        self.plugin._server_socket = listener
        self.port = listener.getsockname()[1]
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.env = {"LOCALAPPDATA": tmp.name, "ZBRUSH_PORT": str(self.port),
                    "ZBRUSH_MCP_ALLOW_PYTHON": "0"}
        for ctx in (patch.dict(os.environ, self.env), patch.object(mcp_bridge, "ZBRUSH_AVAILABLE", True),
                    patch.object(mcp_bridge, "zbc", FakeZBC())):
            ctx.start()
            self.addCleanup(ctx.stop)
        mcp_bridge._publish_token(self.port, self.plugin._token)
        self.task = asyncio.create_task(self.pump())

    async def pump(self):
        while True:
            self.plugin._poll_once()
            await asyncio.sleep(0.005)

    async def asyncTearDown(self):
        self.task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await self.task

    async def test_queue_timeout_never_sends_edit(self):
        bridge = SocketBridge("127.0.0.1", self.port)
        async with bridge._lock:
            with self.assertRaisesRegex(BridgeError, "expired in queue"):
                await bridge.send_command("undo", timeout=0.01)
        self.assertFalse(bridge.is_connected())
        self.assertFalse(mcp_bridge.zbc.pressed)

    async def test_real_socket_pump_and_token_rotation(self):
        bridge = SocketBridge("127.0.0.1", self.port, timeout=3)
        self.addAsyncCleanup(bridge.disconnect)
        self.plugin._handlers["echo"] = lambda value: value
        for value in ("sculpt" * 30000, "second session", 0):
            self.plugin._token = os.urandom(32).hex()
            mcp_bridge._publish_token(self.port, self.plugin._token)
            reply = await bridge.send_command("echo", {"value": value})
            self.assertEqual(reply["result"], value)

    async def test_mcp_stdio_to_plugin(self):
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client

        params = StdioServerParameters(
            command=sys.executable, args=[str(REPO_ROOT / "mcp_server.py")], env=self.env
        )
        async with stdio_client(params) as streams:
            async with ClientSession(*streams) as session:
                await session.initialize()
                names = {tool.name for tool in (await session.list_tools()).tools}
                self.assertIn("zbrush_export_mesh", names)
                self.assertNotIn("zbrush_execute_python", names)
                reply = await session.call_tool("zbrush_get_info", {})
                self.assertFalse(reply.isError, reply.content)
                info = json.loads(reply.content[0].text)
                self.assertTrue(info["is_connected"], info)
                self.assertEqual(info["bridge_version"], mcp_bridge.BRIDGE_VERSION)
                for name, args in (
                    ("get_mesh_info", {"request": {"subtool_index": 500}}),
                    ("batch_subdivide", {"request": {"subtool_index": 1}}),
                    ("undo", {"steps": 0}),
                    ("set_frame", {"request": {"frame": 101}}),
                    ("generate_map", {"request": {"map_type": "normal", "filepath": "bad.png"}}),
                ):
                    failed = await session.call_tool("zbrush_" + name, args)
                    self.assertTrue(failed.isError, (name, failed.content))
                self.assertFalse(mcp_bridge.zbc.pressed)
                doc = await session.call_tool("zbrush_get_document_info", {})
                self.assertIsNone(json.loads(doc.content[0].text)["modified"])
                mcp_bridge.zbc.ui.update({"Movie:Modifiers:Playback FPS": 48,
                                         "Movie:Modifiers:Recording FPS": 24,
                                         "Movie:Timeline:Duration": 30})
                reply = await session.call_tool("zbrush_get_timeline_info", {})
                timeline = json.loads(reply.content[0].text)
                self.assertEqual(timeline["normalized_time"], 0.25)
                self.assertEqual(timeline["recording_fps"], 24)
                self.assertEqual(timeline["playback_fps"], 48)
                self.assertIsNone(timeline["total_frames"])



class TestSocketBridgeAndServer(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        token = patch("zbrush_mcp.modules.bridge._session_token", return_value="a" * 64)
        token.start()
        self.addCleanup(token.stop)

    async def test_socket_bridge_request_matching_and_auto_reconnect(self):
        call_count = 0
        drop_first = True

        async def handle_client(reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
            nonlocal call_count, drop_first
            while True:
                line = await reader.readline()
                if not line:
                    break
                call_count += 1
                req = json.loads(line.decode("utf-8"))
                if drop_first:
                    drop_first = False
                    writer.close()
                    await writer.wait_closed()
                    return
                # Send a spurious mismatched response id first, then the matching id
                bad_resp = {"id": "wrong", "status": "success", "result": {"ok": False}}
                good_resp = {"id": req["id"], "status": "success", "result": {"echo": req["type"]}}
                writer.write((json.dumps(bad_resp) + "\n" + json.dumps(good_resp) + "\n").encode("utf-8"))
                await writer.drain()
            writer.close()

        server = await asyncio.start_server(handle_client, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        bridge = SocketBridge(host="127.0.0.1", port=port, timeout=2.0)
        try:
            await bridge.connect()
            resp = await bridge.send_command("ping", {})
            self.assertEqual(resp["result"]["echo"], "ping")
            self.assertEqual(call_count, 2)
        finally:
            await bridge.disconnect()
            server.close()
            await server.wait_closed()

    async def test_lost_reply_never_replays_an_edit(self):
        requests = []

        async def drop_reply(reader, writer):
            requests.append(json.loads(await reader.readline())["type"])
            writer.close()
            await writer.wait_closed()

        async with await asyncio.start_server(drop_reply, "127.0.0.1", 0) as server:
            bridge = SocketBridge("127.0.0.1", server.sockets[0].getsockname()[1])
            with self.assertRaises(BridgeError):
                await bridge.send_command("delete_subtool")
            self.assertEqual(requests, ["delete_subtool"])

    async def test_cancellation_discards_stream(self):
        received = asyncio.Event()

        async def hang(reader, writer):
            await reader.readline()
            received.set()
            await reader.read()
            writer.close()

        async with await asyncio.start_server(hang, "127.0.0.1", 0) as server:
            bridge = SocketBridge("127.0.0.1", server.sockets[0].getsockname()[1])
            task = asyncio.create_task(bridge.send_command("undo"))
            await asyncio.wait_for(received.wait(), 2)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            self.assertFalse(bridge.is_connected())

    async def test_missing_response_id_is_an_error(self):
        async def reply(reader, writer):
            await reader.readline()
            writer.write(b'{"status":"success"}\n')
            await writer.drain()
            writer.close()

        async with await asyncio.start_server(reply, "127.0.0.1", 0) as server:
            bridge = SocketBridge("127.0.0.1", server.sockets[0].getsockname()[1])
            with self.assertRaisesRegex(BridgeError, "response ID"):
                await bridge.send_command("undo")

    async def test_socket_bridge_timeout(self):
        async def slow_client(reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
            await reader.readline()
            await asyncio.sleep(1.0)
            writer.close()

        server = await asyncio.start_server(slow_client, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        bridge = SocketBridge(host="127.0.0.1", port=port, timeout=0.15)
        try:
            await bridge.connect()
            with self.assertRaises(BridgeError):
                await bridge.send_command("slow", {})
        finally:
            await bridge.disconnect()
            server.close()
            await server.wait_closed()

    async def test_capture_viewport_resize(self):
        class StubBridge:
            async def send_command(self, cmd, params=None, timeout=None):
                with open(params["filepath"], "wb") as f:
                    f.write(_make_minimal_png(1200, 600))
                return {"status": "success", "result": {"width": 1200, "height": 600}}

        mod = RenderModule(StubBridge())
        data = await mod.capture_viewport(max_size=300)
        self.assertTrue(data.startswith(b"\x89PNG"))
        try:
            from PIL import Image as PILImage

            with PILImage.open(io.BytesIO(data)) as img:
                self.assertLessEqual(max(img.size), 300)
        except ImportError:
            pass

    async def test_mcp_press_and_set_report_errors(self):
        import mcp_server

        class ErrClient:
            async def press(self, ui_path):
                raise RuntimeError("Interface item not found")

            async def set_value(self, ui_path, value):
                raise RuntimeError("Interface item not found")

        ctx = SimpleNamespace(
            request_context=SimpleNamespace(lifespan_context=SimpleNamespace(client=ErrClient()))
        )
        r1 = await mcp_server.zbrush_press_button("Invalid:Path", ctx)
        r2 = await mcp_server.zbrush_set_ui_value("Invalid:Path", 1.0, ctx)
        self.assertFalse(r1["success"])
        self.assertFalse(r2["success"])

    def test_detect_udim_patterns(self):
        import mcp_server

        files = [
            {"path": r"F:\tex\body_disp_disp.1001.exr"},
            {"path": r"F:\tex\body_disp_disp.1002.exr"},
            {"path": r"F:\tex\horns_disp_1001.tif"},
            {"path": r"F:\tex\single_map.tif"},
        ]
        self.assertEqual(
            mcp_server._detect_udim_patterns(files),
            [
                r"F:\tex\body_disp_disp.<UDIM>.exr",
                r"F:\tex\horns_disp_<UDIM>.tif",
            ],
        )

    def test_auto_fill_dismisses_completion_note_after_files_settle(self):
        from zbrush_mcp import win32_dialogs as dialogs

        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "body_disp.tif"
            before = {}
            stats = {"save_dialogs_handled": 1}
            stop_event = threading.Event()
            posted = []

            def fake_post(hwnd, msg, wparam, lparam):
                posted.append((hwnd, msg, wparam, lparam))
                if msg == dialogs._WM_KEYUP:
                    stop_event.set()
                return True

            (Path(tmp) / "body_disp_disp.1001.exr").write_bytes(b"exr-data")

            with patch.object(dialogs, "_find_zbrush_dialogs", return_value=[]), patch.object(
                dialogs, "_find_zbrush_main_window", return_value=4242
            ), patch.object(dialogs._user32, "PostMessageW", side_effect=fake_post):
                result = dialogs.auto_fill_zbrush_save_dialog(
                    1234,
                    str(target),
                    True,
                    stop_event,
                    stats,
                    poll_interval=0.01,
                    before_snapshot=before,
                    dismiss_completion_note=True,
                    completion_settle_seconds=0.03,
                    dismiss_retry_interval=0.1,
                )

            self.assertEqual(result["completion_notes_dismissed"], 1)
            self.assertEqual(
                posted,
                [
                    (4242, dialogs._WM_KEYDOWN, dialogs._VK_RETURN, 0),
                    (4242, dialogs._WM_KEYUP, dialogs._VK_RETURN, 0),
                ],
            )

    def test_auto_fill_does_not_dismiss_without_save_dialog_or_files(self):
        from zbrush_mcp import win32_dialogs as dialogs

        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "body_disp.tif"
            stop_event = threading.Event()
            stats = {}
            posted = []

            def stop_soon(*_args, **_kwargs):
                stop_event.set()
                return 4242

            with patch.object(dialogs, "_find_zbrush_dialogs", return_value=[]), patch.object(
                dialogs, "_find_zbrush_main_window", side_effect=stop_soon
            ), patch.object(dialogs._user32, "PostMessageW", side_effect=lambda *a: posted.append(a) or True):
                threading.Timer(0.06, stop_event.set).start()
                result = dialogs.auto_fill_zbrush_save_dialog(
                    1234,
                    str(target),
                    True,
                    stop_event,
                    stats,
                    poll_interval=0.01,
                    before_snapshot={},
                    dismiss_completion_note=True,
                    completion_settle_seconds=0.02,
                )

            self.assertEqual(result["completion_notes_dismissed"], 0)
            self.assertEqual(posted, [])

    async def test_multi_map_export_timeout_reports_written_files_and_udims(self):
        import inspect
        import mcp_server

        sig = inspect.signature(mcp_server.zbrush_multi_map_export)
        self.assertEqual(sig.parameters["timeout"].default, 150.0)

        with tempfile.TemporaryDirectory() as tmp:
            out_path = Path(tmp) / "body_disp.tif"

            class TimeoutClient:
                async def get_info(self):
                    return SimpleNamespace(pid=9999)

                async def execute_raw(self, cmd, params=None, timeout=None):
                    (Path(tmp) / "body_disp_disp.1001.exr").write_bytes(b"tile1")
                    (Path(tmp) / "body_disp_disp.1002.exr").write_bytes(b"tile2")
                    raise TimeoutError("timed out waiting for ZBrush")

            ctx = SimpleNamespace(
                request_context=SimpleNamespace(lifespan_context=SimpleNamespace(client=TimeoutClient()))
            )
            with patch.object(mcp_server, "auto_fill_zbrush_save_dialog"):
                res = await mcp_server.zbrush_multi_map_export(
                    output_filepath=str(out_path),
                    subtool_index=0,
                    overwrite=True,
                    ctx=ctx,
                )

            self.assertFalse(res["success"])
            self.assertEqual(len(res["exported_files"]), 2)
            self.assertEqual(
                res["udim_patterns"],
                [str(Path(tmp) / "body_disp_disp.<UDIM>.exr")],
            )
            self.assertIn("hint", res)
            self.assertIn("completion note", res["hint"])


if __name__ == "__main__":
    unittest.main()
