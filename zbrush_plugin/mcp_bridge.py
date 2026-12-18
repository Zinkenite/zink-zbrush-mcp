"""ZBrush MCP Bridge Plugin - Runs inside ZBrush to receive commands.

This plugin creates a TCP socket server inside ZBrush's main UI thread (via a
Win32 SetTimer pump on Windows) that listens for JSON commands from the MCP
server and executes them using the ZBrush 2026 Python SDK.

Installation:
    1. Copy this file to your ZBrush ZStartup/ZPlugs64 directory.
    2. Load via ZBrush Python init.py (see init_example.py) or ZScript > Python > Load.

The plugin listens on localhost:9877 by default (configurable via
ZBRUSH_MCP_HOST and ZBRUSH_MCP_PORT environment variables).

Protocol:
    Commands are newline-delimited JSON objects:
        {"id": "...", "token": "...", "type": "command_name", "params": {...}}
    Responses are newline-delimited JSON objects:
        {"id": "...", "status": "success"|"error", "result": {...}}
"""

import contextlib
import hashlib
import io
import json
import math
import os
import secrets
import select
import socket
import sys
import tempfile
import threading
import time
import traceback
from typing import Any, Callable, Dict, List, Optional, Tuple

BRIDGE_VERSION = "2.5.0"


_MAX_FRAME = 8 * 1024 * 1024
_MAX_CLIENTS = 8


def _publish_token(port: int, token: str) -> None:
    directory = os.path.join(os.environ["LOCALAPPDATA"], "ZBrushMCP")
    os.makedirs(directory, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=directory, delete=False) as tmp:
        tmp.write(token.encode("ascii"))
    try:
        os.replace(tmp.name, os.path.join(directory, f"{port}.token"))
    finally:
        if os.path.exists(tmp.name):
            os.unlink(tmp.name)


def _compute_bridge_hash() -> str:
    try:
        with open(__file__, "rb") as f:
            return hashlib.sha256(f.read()).hexdigest()[:12]
    except Exception:
        return "unknown"


BRIDGE_HASH = _compute_bridge_hash()

_MAX_LOG_BYTES = 512 * 1024
_KEEP_LOG_BYTES = 128 * 1024
_LOG_PATH = os.environ.get("ZBRUSH_BRIDGE_LOG") or os.path.join(
    tempfile.gettempdir(), "zbrush_mcp_bridge.log"
)

if os.name == "nt":
    import ctypes
    import ctypes.wintypes as wintypes

    _user32 = ctypes.windll.user32
    TIMERPROC = ctypes.WINFUNCTYPE(
        None, wintypes.HWND, wintypes.UINT, ctypes.c_size_t, wintypes.DWORD
    )
    WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    _user32.SetTimer.argtypes = [wintypes.HWND, ctypes.c_size_t, wintypes.UINT, TIMERPROC]
    _user32.SetTimer.restype = ctypes.c_size_t
    _user32.KillTimer.argtypes = [wintypes.HWND, ctypes.c_size_t]
    _user32.KillTimer.restype = wintypes.BOOL
    _user32.EnumWindows.argtypes = [WNDENUMPROC, wintypes.LPARAM]
    _user32.EnumWindows.restype = wintypes.BOOL
    _user32.IsWindowVisible.argtypes = [wintypes.HWND]
    _user32.IsWindowVisible.restype = wintypes.BOOL
    _user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    _user32.GetWindowThreadProcessId.restype = wintypes.DWORD
    _user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    _user32.GetClassNameW.restype = ctypes.c_int
    _user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
    _user32.GetWindowRect.restype = wintypes.BOOL
else:
    ctypes = None
    wintypes = None
    _user32 = None
    TIMERPROC = None
    WNDENUMPROC = None


def _log(msg: str) -> None:
    """Append a timestamped log line with bounded file growth."""
    try:
        if os.path.exists(_LOG_PATH) and os.path.getsize(_LOG_PATH) > _MAX_LOG_BYTES:
            with open(_LOG_PATH, "rb") as f:
                f.seek(-_KEEP_LOG_BYTES, os.SEEK_END)
                tail = f.read()
            nl = tail.find(b"\n")
            if nl != -1:
                tail = tail[nl + 1 :]
            with open(_LOG_PATH, "wb") as f:
                f.write(tail)
        ts = time.strftime("%Y-%m-%d %H:%M:%S")
        with open(_LOG_PATH, "a", encoding="utf-8") as f:
            f.write(f"[{ts}] [tid={threading.get_ident()}] {msg}\n")
            f.flush()
    except Exception:
        pass


# ZBrush SDK imports (only available inside ZBrush)
try:
    from zbrush import commands as zbc
    import zbrush.utils as zbu

    ZBRUSH_AVAILABLE = True
except ImportError:
    zbc = None
    zbu = None
    ZBRUSH_AVAILABLE = False

_log(
    f"mcp_bridge loaded: version={BRIDGE_VERSION} hash={BRIDGE_HASH} "
    f"ZBRUSH_AVAILABLE={ZBRUSH_AVAILABLE}"
)


_MME_PATHS: Dict[str, str] = {
    # Top-level toggles and global MME settings
    "displacement": "ZPlugin:Multi Map Exporter:Displacement",
    "vector_displacement": "ZPlugin:Multi Map Exporter:Vector Displacement",
    "normal": "ZPlugin:Multi Map Exporter:Normal",
    "texture_from_polypaint": "ZPlugin:Multi Map Exporter:Texture From Polypaint",
    "ambient_occlusion": "ZPlugin:Multi Map Exporter:Ambient Occlusion",
    "cavity": "ZPlugin:Multi Map Exporter:Cavity",
    "export_mesh": "ZPlugin:Multi Map Exporter:Export Mesh",
    "subtools": "ZPlugin:Multi Map Exporter:SubTools",
    "merge_maps": "ZPlugin:Multi Map Exporter:Merge Maps",
    "flip_v": "ZPlugin:Multi Map Exporter:Flip V",
    "map_size": "ZPlugin:Multi Map Exporter:Map Size",
    "map_border": "ZPlugin:Multi Map Exporter:Map Border",
    # Displacement map options
    "disp_subdiv_level": "ZPlugin:Multi Map Exporter:Export Options:Displacement Map:SubDiv Level",
    "disp_adaptive": "ZPlugin:Multi Map Exporter:Export Options:Displacement Map:Adaptive",
    "disp_dp_subpix": "ZPlugin:Multi Map Exporter:Export Options:Displacement Map:DPSubPix",
    "disp_smooth_uv": "ZPlugin:Multi Map Exporter:Export Options:Displacement Map:SmoothUV",
    "disp_mid": "ZPlugin:Multi Map Exporter:Export Options:Displacement Map:Mid",
    "disp_32bit": "ZPlugin:Multi Map Exporter:Export Options:Displacement Map:32Bit",
    "disp_exr": "ZPlugin:Multi Map Exporter:Export Options:Displacement Map:EXR",
    "disp_scale": "ZPlugin:Multi Map Exporter:Export Options:Displacement Map:Scale",
    # Normal map options
    "normal_tangent": "ZPlugin:Multi Map Exporter:Export Options:Normal Map:Tangent",
    "normal_adaptive": "ZPlugin:Multi Map Exporter:Export Options:Normal Map:Adaptive",
    "normal_smooth_uv": "ZPlugin:Multi Map Exporter:Export Options:Normal Map:SmoothUV",
    "normal_snormals": "ZPlugin:Multi Map Exporter:Export Options:Normal Map:SNormals",
}

_CAMERA_VIEWS: Dict[str, Tuple[float, float, float]] = {
    "front": (0.0, 0.0, 0.0),
    "back": (0.0, 180.0, 0.0),
    "left": (0.0, 90.0, 0.0),
    "right": (0.0, -90.0, 0.0),
    "top": (90.0, 0.0, 0.0),
    "bottom": (-90.0, 0.0, 0.0),
    "three_quarter": (15.0, -35.0, 0.0),
}


def _find_main_zbrush_hwnd() -> Optional[int]:
    """Locate ZBrush's primary top-level window HWND owned by the current PID."""
    if os.name != "nt" or _user32 is None:
        return None
    current_pid = os.getpid()
    candidates: List[Tuple[int, int, int]] = []

    def _cb(hwnd, _lparam):
        try:
            if not _user32.IsWindowVisible(hwnd):
                return True
            pid = wintypes.DWORD(0)
            _user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            if pid.value != current_pid:
                return True
            cls_buf = ctypes.create_unicode_buffer(256)
            _user32.GetClassNameW(hwnd, cls_buf, 256)
            cls_name = cls_buf.value
            rect = wintypes.RECT()
            area = 0
            if _user32.GetWindowRect(hwnd, ctypes.byref(rect)):
                area = max(0, rect.right - rect.left) * max(0, rect.bottom - rect.top)
            priority = 1 if "zbrush" in cls_name.lower() else 0
            candidates.append((priority, area, int(hwnd)))
        except Exception:
            pass
        return True

    cb = WNDENUMPROC(_cb)
    _user32.EnumWindows(cb, 0)
    if not candidates:
        return None
    candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)
    return candidates[0][2]



def _xyz(values):
    if len(values) != 3 or any(isinstance(v, bool) for v in values):
        raise ValueError("Expected three coordinates")
    xyz = tuple(float(v) for v in values)
    if not all(math.isfinite(v) and abs(v) <= 3.4e38 for v in xyz):
        raise ValueError("Coordinates must be finite float32 values")
    return xyz


def _obj(path):
    """Read the geometry contract only. Retain the source file for UV-safe edits."""
    if not os.path.isabs(path) or not path.lower().endswith(".obj"):
        raise ValueError("Expected an absolute local OBJ path")
    vertices, groups, faces = [], {}, 0
    digest = hashlib.sha256()
    group = "default"
    largest = 0
    with open(path, encoding="utf-8-sig", errors="replace") as stream:
        for line in stream:
            fields = line.partition("#")[0].split()
            if not fields:
                continue
            key, *args = fields
            if key == "v":
                vertices.append(_xyz(args[:3]))
            elif key == "g":
                group = " ".join(args) or "default"
            elif key == "f":
                if len(args) not in (3, 4):
                    raise ValueError("Triangulate n-gons before import to avoid a blocking dialog")
                ids = [int(a.split("/")[0]) for a in args]
                ids = [i if i >= 0 else len(vertices) + i + 1 for i in ids]
                if min(ids) < 1 or len(set(ids)) != len(ids):
                    raise ValueError("Invalid OBJ face indices")
                largest = max(largest, *ids)
                digest.update((" ".join(map(str, ids)) + "\n").encode())
                groups[group] = groups.get(group, 0) + 1
                faces += 1
    if not faces or largest > len(vertices):
        raise ValueError("Empty mesh or out-of-range face index")
    digest.update(str(len(vertices)).encode())
    return vertices, {"vertices": len(vertices), "faces": faces,
                      "topology": digest.hexdigest(), "groups": groups}


def _write_npz(path, points, source):
    """NumPy v1 arrays without requiring NumPy in ZBrush's embedded interpreter."""
    import struct
    import zipfile

    def header(dtype, rows, columns):
        spec = repr({"descr": dtype, "fortran_order": False, "shape": (rows, columns)})
        padding = (-(11 + len(spec))) % 64
        body = spec.encode("ascii") + b" " * padding + b"\n"
        return b"\x93NUMPY\x01\x00" + struct.pack("<H", len(body)) + body

    faces = bytearray()
    seen = 0
    with open(source, "rb") as stream:
        for line in stream:
            fields = line.partition(b"#")[0].split()
            if fields and fields[0] == b"v":
                seen += 1
            if fields and fields[0] == b"f":
                ids = [int(f.split(b"/")[0]) for f in fields[1:]]
                ids = [i-1 if i > 0 else seen+i for i in ids]
                faces.extend(struct.pack("<4i", *(ids + [-1]*(4-len(ids)))))
    with zipfile.ZipFile(path, "x") as archive:
        with archive.open("vertices.npy", "w") as stream:
            stream.write(header("<f8", len(points), 3))
            for xyz in points:
                stream.write(struct.pack("<3d", *xyz))
        archive.writestr("faces.npy", header("<i4", len(faces)//16, 4)+faces)


def _rewrite_obj(source, dest, changes):
    index = 0
    with open(source, "rb") as src, open(dest, "xb") as out:
        for line in src:
            fields = line.split()
            if fields and fields[0] == b"v":
                if index in changes:
                    line = b" ".join([b"v", *(("%.10g" % n).encode() for n in changes[index]),
                                      *fields[4:]]) + b"\n"
                index += 1
            out.write(line)


def _goz_mask(data, count, selected, verify=False):
    """Replace the 16-bit mask chunk in a ZBrush-exported GoZ template."""
    import struct
    if not data.startswith(b"GoZb"):
        raise ValueError("Invalid GoZ template")
    pos = 32
    out = bytearray(data[:pos])
    found = False
    observed = None
    while pos + 8 <= len(data):
        tag, size = struct.unpack_from("<II", data, pos)
        if tag == 0:
            break
        if size < 8 or pos + size > len(data):
            raise ValueError("Invalid GoZ chunk")
        if tag == 10001:
            if size != 16 + 12 * count or struct.unpack_from("<Q", data, pos+8)[0] != count:
                raise ValueError("GoZ point count mismatch")
            found = True
        if tag == 30002:
            observed = data[pos+16:pos+size]
        else:
            out.extend(data[pos:pos+size])
        pos += size
    if not found or len(data)-pos < 4 or any(data[pos:]):
        raise ValueError("Incomplete GoZ mesh")
    out.extend(struct.pack("<IIQ", 30002, 16+2*count, count))
    mask = bytearray(b"\xff\xff" * count)
    for i in selected:
        if type(i) is not int or not 0 <= i < count:
            raise ValueError("Invalid mask index")
        struct.pack_into("<H", mask, i*2, 0)
    if verify and observed != mask:
        raise RuntimeError("Mask verification failed. Inspect the duplicate")
    return bytes(out + mask + data[pos:])


class ZBrushMCPBridge:
    """Bridge between MCP server and ZBrush."""

    def __init__(self, host: str = "localhost", port: int = 9877):
        if host not in ("localhost", "127.0.0.1"):
            raise ValueError("The bridge must bind to loopback")
        self.host = "127.0.0.1"
        self._token = secrets.token_hex(32)
        self.port = port
        self._server_socket: Optional[socket.socket] = None
        self._running = False
        self._timer_id: int = 0
        self._timer_hwnd = None
        self._timer_cb = None
        self._in_tick = False
        self._first_tick_logged = False
        self._clients: List[socket.socket] = []
        self._buffers: Dict[socket.socket, bytearray] = {}
        self._outgoing: Dict[socket.socket, memoryview] = {}

        self._handlers = {
            "scene_snapshot": self._snapshot,
            "select_id": self._activate_id,
            "edit_by_id": self._edit_by_id,
            "delete_ids": self._delete_ids,
            "reorder": self._reorder,
            "move_folder": self._move_folder,
            "name_item": self._name_item,
            "mesh_transfer": self._mesh_transfer,
            "capture_views": self._capture_views,
            "batch_commands": self._batch_commands,
            "validate_batch": lambda commands: self._batch_commands(commands, validate_only=True),
            # System
            "get_zbrush_info": self._handle_get_zbrush_info,
            "press": self._handle_press,
            "get": self._handle_get,
            "set": self._handle_set,
            "get_ui_info": self._handle_get_ui_info,
            "execute_python": self._handle_execute_python,
            "undo": self._handle_undo,
            "redo": self._handle_redo,
            # Scene
            "new_document": self._handle_new_document,
            "load_project": self._handle_load_project,
            "save_project": self._handle_save_project,
            "get_document_info": self._handle_get_document_info,
            "set_document_settings": self._handle_set_document_settings,
            "clear_canvas": self._handle_clear_canvas,
            # Subtool
            "list_subtools": self._handle_list_subtools,
            "select_subtool": self._handle_select_subtool,
            "create_subtool": self._handle_create_subtool,
            "duplicate_subtool": self._handle_duplicate_subtool,
            "delete_subtool": self._handle_delete_subtool,
            "set_subtool_visibility": self._handle_set_subtool_visibility,
            "rename_subtool": self._handle_rename_subtool,
            "get_active_subtool": self._handle_get_active_subtool,
            "show_all_subtools": self._handle_show_all_subtools,
            "hide_all_subtools": self._handle_hide_all_subtools,
            "solo_subtool": self._handle_solo_subtool,
            # Transform & Camera
            "get_transform": self._handle_get_transform,
            "set_transform": self._handle_set_transform,
            "move_subtool": self._handle_move_subtool,
            "rotate_subtool": self._handle_rotate_subtool,
            "scale_subtool": self._handle_scale_subtool,
            "reset_transform": self._handle_reset_transform,
            "center_pivot": self._handle_center_pivot,
            "fit_to_view": self._handle_fit_to_view,
            "set_camera_view": self._handle_set_camera_view,
            # Sculpting
            "select_brush": self._handle_select_brush,
            "get_brush_settings": self._handle_get_brush_settings,
            "set_brush_settings": self._handle_set_brush_settings,
            "perform_stroke": self._handle_perform_stroke,
            "perform_strokes": self._handle_perform_strokes,
            "list_brushes": self._handle_list_brushes,
            "set_draw_size": self._handle_set_draw_size,
            "set_z_intensity": self._handle_set_z_intensity,
            "toggle_zadd": self._handle_toggle_zadd,
            "toggle_zsub": self._handle_toggle_zsub,
            "enable_symmetry": self._handle_enable_symmetry,
            "disable_symmetry": self._handle_disable_symmetry,
            # Mesh
            "get_mesh_info": self._handle_get_mesh_info,
            "set_subdiv": self._handle_set_subdiv,
            "subdivide": self._handle_subdivide,
            "decimate": self._handle_decimate,
            "dynamesh": self._handle_dynamesh,
            "zremesher": self._handle_zremesher,
            "lower_subdivision": self._handle_lower_subdivision,
            "higher_subdivision": self._handle_higher_subdivision,
            "delete_lower_subdivisions": self._handle_delete_lower_subdivisions,
            "delete_higher_subdivisions": self._handle_delete_higher_subdivisions,
            "mirror": self._handle_mirror,
            "close_holes": self._handle_close_holes,
            "make_polymesh3d": self._handle_make_polymesh3d,
            # Masking
            "mask_all": self._handle_mask_all,
            "clear_mask": self._handle_clear_mask,
            "invert_mask": self._handle_invert_mask,
            "mask_by_feature": self._handle_mask_by_feature,
            "blur_mask": self._handle_blur_mask,
            "sharpen_mask": self._handle_sharpen_mask,
            "grow_mask": self._handle_grow_mask,
            "shrink_mask": self._handle_shrink_mask,
            "mask_by_intensity": self._handle_mask_by_intensity,
            "mask_by_noise": self._handle_mask_by_noise,
            "hide_masked": self._handle_hide_masked,
            "show_mesh_all": self._handle_show_mesh_all,
            "delete_hidden": self._handle_delete_hidden,
            # Material
            "apply_material": self._handle_apply_material,
            "fill_color": self._handle_fill_color,
            "generate_map": self._handle_generate_map,
            "list_materials": self._handle_list_materials,
            "enable_polypaint": self._handle_enable_polypaint,
            "disable_polypaint": self._handle_disable_polypaint,
            "polypaint_from_texture": self._handle_polypaint_from_texture,
            "texture_from_polypaint": self._handle_texture_from_polypaint,
            "set_main_color": self._handle_set_main_color,
            "set_secondary_color": self._handle_set_secondary_color,
            "swap_colors": self._handle_swap_colors,
            # Multi Map Exporter
            "multi_map_export": self._handle_multi_map_export,
            "get_mme_settings": self._handle_get_mme_settings,
            "set_mme_settings": self._handle_set_mme_settings,
            # Render
            "render_bpr": self._handle_render_bpr,
            "export_viewport": self._handle_export_viewport,
            "capture_viewport": self._handle_capture_viewport,
            "export_mesh": self._handle_export_mesh,
            "quick_save_image": self._handle_quick_save_image,
            "set_render_size": self._handle_set_render_size,
            "set_render_settings": self._handle_set_render_settings,
            "render_turntable_frame": self._handle_render_turntable_frame,
            "export_depth_map": self._handle_export_depth_map,
            # Timeline
            "get_timeline_info": self._handle_get_timeline_info,
            "set_timeline_frame": self._handle_set_timeline_frame,
            "create_keyframe": self._handle_create_keyframe,
            "delete_keyframe": self._handle_delete_keyframe,
            "render_turntable": self._handle_render_turntable,
            "play_timeline": self._handle_play_timeline,
            "stop_timeline": self._handle_stop_timeline,
            "goto_first_frame": self._handle_goto_first_frame,
            "goto_last_frame": self._handle_goto_last_frame,
            "next_frame": self._handle_next_frame,
            "previous_frame": self._handle_previous_frame,
            "set_timeline_range": self._handle_set_timeline_range,
            "list_keyframes": self._handle_list_keyframes,
            # Batch
            "batch_decimate": self._handle_batch_decimate,
            "batch_export": self._handle_batch_export,
            "batch_subdivide": self._handle_batch_subdivide,
            "batch_apply_material": self._handle_batch_apply_material,
            "batch_rename": self._handle_batch_rename,
            "batch_visibility": self._handle_batch_visibility,
            "batch_dynamesh": self._handle_batch_dynamesh,
            "batch_zremesher": self._handle_batch_zremesher,
            "batch_mirror": self._handle_batch_mirror,
            "process_files": self._handle_process_files,
        }

    # =========================================================================
    # Server Lifecycle & Socket Pump
    # =========================================================================

    def start(self) -> None:
        """Start the bridge server on ZBrush's main thread via Win32 SetTimer."""
        if self._running:
            return

        if os.name != "nt" or _user32 is None:
            raise OSError("Win32 SetTimer bridge pump is only supported on Windows")

        try:
            self._server_socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            self._server_socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            self._server_socket.bind((self.host, self.port))
            self._server_socket.listen(4)
            self._server_socket.setblocking(False)

            self._token = secrets.token_hex(32)
            _publish_token(self.port, self._token)
            self._running = True
            self._first_tick_logged = False
            self._timer_cb = TIMERPROC(self._on_timer)

            hwnd = _find_main_zbrush_hwnd()
            if hwnd:
                self._timer_hwnd = hwnd
                self._timer_id = _user32.SetTimer(hwnd, 9877, 50, self._timer_cb)
            if not self._timer_id:
                self._timer_hwnd = None
                self._timer_id = _user32.SetTimer(None, 0, 50, self._timer_cb)
            if not self._timer_id:
                raise OSError("SetTimer returned 0")

            _log(
                f"Bridge timer started on {self.host}:{self.port} "
                f"(hwnd={self._timer_hwnd}, timer_id={self._timer_id})"
            )
            print(f"ZBrush MCP Bridge v{BRIDGE_VERSION} started on {self.host}:{self.port}")
        except BaseException as e:
            _log(f"Bridge start failed: {e}\n{traceback.format_exc()}")
            self.stop()
            raise

    def stop(self) -> None:
        """Stop the bridge server and clean up sockets/timer."""
        self._running = False
        if self._timer_id and _user32 is not None:
            try:
                _user32.KillTimer(self._timer_hwnd, self._timer_id)
            except Exception:
                pass
            self._timer_id = 0
        self._timer_hwnd = None
        self._timer_cb = None

        for client in list(self._clients):
            self._close_client(client)
        self._clients.clear()
        self._buffers.clear()

        if self._server_socket:
            try:
                self._server_socket.close()
            except Exception:
                pass
            self._server_socket = None
        _log("ZBrush MCP Bridge stopped")

    def _close_client(self, client: socket.socket) -> None:
        if client in self._clients:
            self._clients.remove(client)
        self._buffers.pop(client, None)
        self._outgoing.pop(client, None)
        try:
            client.close()
        except Exception:
            pass

    def _on_timer(self, hwnd, msg, id_event, dw_time) -> None:
        if not self._running or self._in_tick:
            return
        if not self._first_tick_logged:
            self._first_tick_logged = True
            _log(f"First timer tick fired (hwnd={hwnd}, id_event={id_event})")
        self._in_tick = True
        try:
            self._poll_once()
        except BaseException as e:
            _log(f"_on_timer exception: {e}\n{traceback.format_exc()}")
        finally:
            self._in_tick = False

    def _poll_once(self) -> None:
        if not self._server_socket:
            return

        watch = [self._server_socket] + list(self._clients)
        try:
            readers = [sock for sock in watch if sock not in self._outgoing]
            readable, writable, errored = select.select(readers, list(self._outgoing), watch, 0.0)
        except Exception as e:
            _log(f"select error: {e}")
            for client in list(self._clients):
                if client.fileno() == -1:
                    self._close_client(client)
            return

        for sock in errored:
            if sock is not self._server_socket:
                self._close_client(sock)

        for sock in writable:
            if sock not in self._outgoing:
                continue
            pending = self._outgoing[sock]
            try:
                sent = sock.send(pending[:65536])
            except BlockingIOError:
                continue
            except OSError:
                self._close_client(sock)
                continue
            if not sent:
                self._close_client(sock)
            elif sent == len(pending):
                del self._outgoing[sock]
            else:
                self._outgoing[sock] = pending[sent:]

        for sock in readable:
            if sock in errored:
                continue
            if sock is self._server_socket:
                try:
                    client, addr = self._server_socket.accept()
                    if len(self._clients) >= _MAX_CLIENTS:
                        client.close()
                        continue
                    client.setblocking(False)
                    self._clients.append(client)
                    self._buffers[client] = bytearray()
                    _log(f"Client connected from {addr}")
                except BlockingIOError:
                    pass
                except Exception as e:
                    _log(f"accept error: {e}")
            else:
                try:
                    data = sock.recv(65536)
                except BlockingIOError:
                    continue
                except Exception as e:
                    _log(f"recv error: {e}")
                    self._close_client(sock)
                    continue

                if not data:
                    _log("Client sent EOF")
                    self._close_client(sock)
                    continue

                self._buffers[sock].extend(data)

        # One request per client per tick. A slow reader cannot block the UI.
        for client in list(self._clients):
            if client not in self._outgoing:
                self._drain_client_buffer(client)

    def _drain_client_buffer(self, client: socket.socket) -> None:
        buf = self._buffers[client]
        end = buf.find(b"\n")
        if end > _MAX_FRAME or (end < 0 and len(buf) > _MAX_FRAME):
            self._close_client(client)
            return
        if end < 0:
            return

        try:
            command = json.loads(buf[:end].decode("utf-8"))
            del buf[:end + 1]
            if not isinstance(command, dict):
                raise ValueError
            token = command.pop("token", None)
            if not isinstance(token, str) or not secrets.compare_digest(token, self._token):
                raise ValueError
            req_id = command.get("id")
            if not isinstance(req_id, str) or not 1 <= len(req_id) <= 128:
                raise ValueError
            if not isinstance(command.get("type"), str) or not isinstance(command.get("params", {}), dict):
                raise ValueError
        except (ValueError, TypeError, RecursionError):
            self._close_client(client)
            return

        deadline = command.get("deadline")
        if (type(deadline) not in (int, float) or not 0 < deadline < math.inf
                or time.monotonic() >= deadline):
            response = {"id": req_id, "status": "error",
                        "message": "Missing or expired request deadline. Command was not run. Use server 2.1+."}
        else:
            response = self._execute_command(command)
        try:
            payload = json.dumps(response, allow_nan=False).encode("utf-8")
            if len(payload) > _MAX_FRAME:
                raise ValueError
        except (ValueError, TypeError, RecursionError):
            payload = json.dumps({
                "id": req_id, "status": "error",
                "message": "Command ran but its result was invalid or exceeded 8 MiB. Check before retrying.",
            }).encode("utf-8")
        self._outgoing[client] = memoryview(payload + b"\n")

    def _execute_command(self, command: Dict[str, Any]) -> Dict[str, Any]:
        req_id = command.get("id")
        cmd_type = command.get("type", "")
        params = command.get("params", {})

        handler = self._handlers.get(cmd_type)
        if not handler:
            resp: Dict[str, Any] = {"status": "error", "message": f"Unknown command: {cmd_type}"}
            if req_id is not None:
                resp["id"] = req_id
            return resp

        try:
            if not ZBRUSH_AVAILABLE:
                raise RuntimeError("The ZBrush SDK is unavailable")
            if cmd_type == "execute_python" and os.getenv("ZBRUSH_MCP_ALLOW_PYTHON") != "1":
                raise PermissionError("Python execution disabled. Set ZBRUSH_MCP_ALLOW_PYTHON=1 before starting ZBrush to opt in.")
            _log(f"Calling handler for {cmd_type}")
            started = time.monotonic()
            if cmd_type in ("batch_commands", "delete_ids"):
                params = dict(params, deadline=command.get("deadline"))
            result = handler(**params)
            elapsed = (time.monotonic() - started) * 1000
            _log(f"Handler for {cmd_type} returned")
            resp = {"status": "success", "result": result, "handler_ms": round(elapsed, 3)}
            if req_id is not None:
                resp["id"] = req_id
            return resp
        except BaseException as e:
            _log(f"Handler {cmd_type} raised {type(e).__name__}")
            resp = {"status": "error", "message": str(e)}
            if req_id is not None:
                resp["id"] = req_id
            return resp

    # =========================================================================
    # Shared Helpers
    # =========================================================================

    def _handle_multi_map_export(self, subtool_index: Optional[int] = None) -> Dict[str, Any]:
        return self._with_subtool(
            subtool_index, lambda: self._handle_press("ZPlugin:Multi Map Exporter:Create All Maps")
        )

    @staticmethod
    def _select_checked(index: int) -> None:
        if type(index) is not int or not 0 <= index < zbc.get_subtool_count():
            raise IndexError(f"Invalid subtool index: {index}")
        zbc.select_subtool(index)
        if zbc.get_active_subtool_index() != index:
            raise RuntimeError(f"ZBrush did not select subtool {index}")

    def _with_subtool(self, subtool_index: Optional[int], fn: Callable[[], Any]) -> Any:
        """Execute fn with subtool_index active, restoring the previous subtool."""
        if not ZBRUSH_AVAILABLE or subtool_index is None:
            return fn()
        prev = zbc.get_active_subtool_index()
        switched = subtool_index != prev
        try:
            if switched:
                self._select_checked(subtool_index)
            return fn()
        finally:
            if switched:
                try:
                    self._select_checked(prev)
                except Exception:
                    pass

    def _freeze(self, fn: Callable[[], Any]) -> Any:
        """Execute fn inside zbc.freeze() to suppress UI redraw flicker."""
        if not ZBRUSH_AVAILABLE or not hasattr(zbc, "freeze"):
            return fn()
        box: List[Any] = []
        err: List[BaseException] = []

        def _inner() -> None:
            try:
                box.append(fn())
            except BaseException as exc:
                err.append(exc)

        zbc.freeze(_inner)
        if err:
            raise err[0]
        return box[0] if box else None

    def _get_current_subtool_name(self, fallback_index: int) -> str:
        """Read active subtool name as a clean basename."""
        for getter in (
            lambda: zbc.get_title("Tool:Current Tool"),
            lambda: zbc.get_active_tool_path(),
        ):
            try:
                val = getter()
                if val and str(val).strip():
                    base = os.path.basename(str(val).strip().replace("\\", "/"))
                    if base:
                        return base
            except Exception:
                pass
        return f"SubTool_{fallback_index}"

    @staticmethod
    def _color_to_255(color: Dict[str, Any]) -> Tuple[int, int, int]:
        """Convert RGB dict (0.0-1.0 floats or 0-255 ints) to clamped 0..255 ints."""
        vals = [float(color.get("r", 0)), float(color.get("g", 0)), float(color.get("b", 0))]
        scale = 255.0 if max(vals) <= 1.0 else 1.0
        return tuple(max(0, min(255, int(round(v * scale)))) for v in vals)  # type: ignore[return-value]

    @staticmethod
    def _build_stroke(points: List[Dict[str, Any]]) -> Any:
        """Build a zbc.Stroke object from point dicts using uppercase hex ZScript coords."""
        if not points or len(points) < 2:
            raise ValueError("Stroke requires at least 2 points")
        coords = "".join(
            f"H{max(0, int(round(float(p['x'])))):X}V{max(0, int(round(float(p['y'])))):X}"
            for p in points
        )
        stroke_str = f"(ZObjStrokeV02n{len(points)}={coords})"
        return zbc.Stroke(stroke_str)

    @staticmethod
    def _axis_to_mod(axis: str) -> int:
        axis_map = {"x": 1, "y": 2, "z": 4}
        key = str(axis).lower()
        if key not in axis_map:
            raise ValueError(f"Invalid axis '{axis}'. Must be 'x', 'y', or 'z'.")
        return axis_map[key]

    @staticmethod
    def _scan_presets(subdirs: List[str], ext: str, search: Optional[str] = None) -> List[str]:
        """Scan ZBrush installation folders for preset files (.zbp / .zmt)."""
        base_dir = os.path.dirname(sys.executable) if sys.executable else ""
        roots = [base_dir] if base_dir else []
        for fallback in (r"C:\Program Files\Maxon ZBrush 2026",):
            if fallback not in roots and os.path.isdir(fallback):
                roots.append(fallback)

        names = set()
        ext_lower = ext.lower()
        for root in roots:
            for sub in subdirs:
                target = os.path.join(root, sub)
                if not os.path.isdir(target):
                    continue
                for dirpath, _, filenames in os.walk(target):
                    for fn in filenames:
                        if fn.lower().endswith(ext_lower):
                            names.add(os.path.splitext(fn)[0])

        sorted_names = sorted(names, key=str.lower)
        if search:
            q = search.lower()
            sorted_names = [n for n in sorted_names if q in n.lower()]
        return sorted_names

    @staticmethod
    def _json_safe(val: Any) -> Any:
        if val is None or isinstance(val, (bool, int, float, str)):
            return val
        if isinstance(val, (list, tuple)):
            return [ZBrushMCPBridge._json_safe(v) for v in val]
        if isinstance(val, dict):
            return {str(k): ZBrushMCPBridge._json_safe(v) for k, v in val.items()}
        return repr(val)

    # =========================================================================
    # System Handlers
    # =========================================================================

    def _handle_get_zbrush_info(self) -> Dict[str, Any]:
        """Get ZBrush version, memory usage, PID, and bridge version/hash."""
        if ZBRUSH_AVAILABLE:
            raw_ver = zbc.zbrush_info(0)
            if isinstance(raw_ver, float):
                ver_str = f"{raw_ver:.3f}".rstrip("0").rstrip(".")
            else:
                ver_str = str(raw_ver)
            mem_used = int(round(float(zbc.zbrush_info(3))))
            total_ram = int(round(float(zbc.zbrush_info(8))))
            return {
                "version": ver_str,
                "platform": sys.platform,
                "memory_used": mem_used,
                "total_memory_mb": total_ram,
                "pid": os.getpid(),
                "bridge_version": BRIDGE_VERSION,
                "bridge_hash": BRIDGE_HASH,
            }
        return {
            "version": "Mock Mode",
            "platform": sys.platform,
            "memory_used": 0,
            "total_memory_mb": 0,
            "pid": os.getpid(),
            "bridge_version": BRIDGE_VERSION,
            "bridge_hash": BRIDGE_HASH,
        }

    def _handle_press(self, path: str) -> Dict[str, Any]:
        if ZBRUSH_AVAILABLE:
            zbc.press(path)
        return {"pressed": path}

    def _handle_get(self, path: str) -> Dict[str, Any]:
        if ZBRUSH_AVAILABLE:
            return {"value": zbc.get(path)}
        return {"value": 0}

    def _handle_set(self, path: str, value: float) -> Dict[str, Any]:
        if ZBRUSH_AVAILABLE:
            zbc.set(path, value)
        return {"set": path, "value": value}

    def _handle_get_ui_info(self, path: str) -> Dict[str, Any]:
        if not ZBRUSH_AVAILABLE:
            return {
                "path": path,
                "exists": False,
                "title": None,
                "value": None,
                "min": None,
                "max": None,
                "is_enabled": None,
                "is_disabled": None,
            }
        exists = bool(zbc.exists(path))
        info: Dict[str, Any] = {
            "path": path,
            "exists": exists,
            "title": None,
            "value": None,
            "min": None,
            "max": None,
            "is_enabled": None,
            "is_disabled": None,
        }
        if not exists:
            return info
        for field, fn in (
            ("title", lambda: zbc.get_title(path)),
            ("value", lambda: zbc.get(path)),
            ("min", lambda: zbc.get_min(path)),
            ("max", lambda: zbc.get_max(path)),
            ("is_enabled", lambda: bool(zbc.is_enabled(path))),
            ("is_disabled", lambda: bool(zbc.is_disabled(path))),
        ):
            try:
                info[field] = fn()
            except Exception:
                pass
        return info

    def _handle_execute_python(
        self,
        code: str,
        return_expression: Optional[str] = None,
    ) -> Dict[str, Any]:
        if not ZBRUSH_AVAILABLE:
            return {"executed": False, "error": "ZBrush SDK not available"}

        stdout_buf = io.StringIO()
        stderr_buf = io.StringIO()
        namespace: Dict[str, Any] = {
            "zbc": zbc,
            "zbu": zbu,
            "os": os,
            "sys": sys,
            "json": json,
        }
        with contextlib.redirect_stdout(stdout_buf), contextlib.redirect_stderr(stderr_buf):
            exec(compile(code, "<zbrush_mcp_exec>", "exec"), namespace)
            ret_val = None
            if return_expression:
                ret_val = eval(compile(return_expression, "<zbrush_mcp_eval>", "eval"), namespace)

        return {
            "executed": True,
            "stdout": stdout_buf.getvalue(),
            "stderr": stderr_buf.getvalue(),
            "return_value": self._json_safe(ret_val),
        }

    def _handle_undo(self, steps: int = 1) -> Dict[str, Any]:
        if type(steps) is not int or not 1 <= steps <= 50:
            raise ValueError("History steps must be between 1 and 50")
        count = steps
        if ZBRUSH_AVAILABLE:
            for _ in range(count):
                zbc.press("Edit:Tool:Undo")
        return {"undone": count}

    def _handle_redo(self, steps: int = 1) -> Dict[str, Any]:
        if type(steps) is not int or not 1 <= steps <= 50:
            raise ValueError("History steps must be between 1 and 50")
        count = steps
        if ZBRUSH_AVAILABLE:
            for _ in range(count):
                zbc.press("Edit:Tool:Redo")
        return {"redone": count}

    # =========================================================================
    # Scene Handlers
    # =========================================================================

    def _handle_new_document(
        self,
        width: int = 2048,
        height: int = 2048,
        clear_existing: bool = True,
    ) -> Dict[str, Any]:
        if ZBRUSH_AVAILABLE:
            if clear_existing:
                zbc.press("Document:New Document")
            zbc.set("Document:Width", width)
            zbc.set("Document:Height", height)
            zbc.press("Document:Resize")
        return {"width": width, "height": height}

    def _handle_load_project(self, filepath: str) -> Dict[str, Any]:
        if ZBRUSH_AVAILABLE:
            if not os.path.exists(filepath):
                raise FileNotFoundError(f"Project file not found: {filepath}")
            zbc.set_next_filename(filepath)
            zbc.press("File:Open")
        return {"requested_path": filepath, "load_verified": False}

    def _handle_save_project(
        self,
        filepath: Optional[str] = None,
        save_as: bool = False,
    ) -> Dict[str, Any]:
        if ZBRUSH_AVAILABLE:
            if filepath:
                parent = os.path.dirname(os.path.abspath(filepath))
                if parent:
                    os.makedirs(parent, exist_ok=True)
                if os.path.exists(filepath):
                    raise FileExistsError("Choose a new project filename or save the current project in ZBrush")
                zbc.set_next_filename(filepath)
                zbc.press("File:Save As")
                if not os.path.isfile(filepath) or not os.path.getsize(filepath):
                    raise RuntimeError("ZBrush did not write the requested project file")
            else:
                zbc.press("File:Save As" if save_as else "File:Save")
        return {"saved": filepath or "current", "file_verified": bool(filepath)}

    def _handle_get_document_info(self) -> Dict[str, Any]:
        if ZBRUSH_AVAILABLE:
            return {
                "width": int(zbc.get("Document:Width")),
                "height": int(zbc.get("Document:Height")),
                "filepath": None,
                "modified": None,
                "save_state_known": False,
            }
        return {"width": 2048, "height": 2048, "filepath": None, "modified": None, "save_state_known": False}

    def _handle_set_document_settings(self, **kwargs) -> Dict[str, Any]:
        if ZBRUSH_AVAILABLE:
            resized = False
            if "width" in kwargs and kwargs["width"] is not None:
                zbc.set("Document:Width", kwargs["width"])
                resized = True
            if "height" in kwargs and kwargs["height"] is not None:
                zbc.set("Document:Height", kwargs["height"])
                resized = True
            if resized:
                zbc.press("Document:Resize")
            if "background_color" in kwargs and kwargs["background_color"] is not None:
                r, g, b = self._color_to_255(kwargs["background_color"])
                zbc.set("Document:Back", zbc.rgb(r, g, b))
        return {"updated": True}

    def _handle_clear_canvas(self) -> Dict[str, Any]:
        if ZBRUSH_AVAILABLE:
            zbc.press("Document:Clear")
        return {"cleared": True}

    # =========================================================================
    # Subtool Handlers
    # =========================================================================

    def _handle_list_subtools(
        self,
        include_hidden: bool = True,
        include_poly_count: bool = False,
    ) -> Dict[str, Any]:
        if not ZBRUSH_AVAILABLE:
            return {
                "subtools": [
                    {"index": 0, "name": "Mock SubTool", "visible": True, "sdiv": 1, "max_sdiv": 1}
                ],
                "active_index": 0,
            }

        def _collect() -> Dict[str, Any]:
            count = zbc.get_subtool_count()
            active = zbc.get_active_subtool_index()
            subtools = []
            try:
                for i in range(count):
                    try:
                        status = zbc.get_subtool_status(i)
                        visible = bool(status & 0x01)
                    except Exception:
                        visible = True
                    if not include_hidden and not visible:
                        continue

                    self._select_checked(i)
                    name = self._get_current_subtool_name(i)
                    sdiv = 1
                    max_sdiv = 1
                    try:
                        if zbc.exists("Tool:Geometry:SDiv"):
                            sdiv = int(zbc.get("Tool:Geometry:SDiv"))
                            max_sdiv = int(zbc.get_max("Tool:Geometry:SDiv"))
                    except Exception:
                        pass

                    st: Dict[str, Any] = {
                        "index": i,
                        "name": name,
                        "visible": visible,
                        "sdiv": sdiv,
                        "max_sdiv": max_sdiv,
                        "subdivision_level": sdiv,
                    }
                    if hasattr(zbc, "get_subtool_id"):
                        st["id"] = zbc.get_subtool_id(-1, i)
                    if include_poly_count:
                        try:
                            st["poly_count"] = int(zbc.query_mesh3d(1)[0])
                            st["vertex_count"] = int(zbc.query_mesh3d(0)[0])
                        except Exception:
                            st["poly_count"] = 0
                            st["vertex_count"] = 0
                    subtools.append(st)
            finally:
                try:
                    self._select_checked(active)
                except Exception:
                    pass
            return {"subtools": subtools, "active_index": active}

        return self._freeze(_collect)

    def _handle_select_subtool(
        self,
        index: Optional[int] = None,
        name: Optional[str] = None,
    ) -> Dict[str, Any]:
        if ZBRUSH_AVAILABLE:
            if index is not None:
                count = zbc.get_subtool_count()
                if index < 0 or index >= count:
                    raise IndexError(f"Subtool index {index} out of range (0..{count - 1})")
                self._select_checked(index)
                return {"selected": index, "name": self._get_current_subtool_name(index)}
            if name is not None:
                idx = -1
                try:
                    located = zbc.locate_subtool_by_name(name)
                    if isinstance(located, list):
                        idx = located[0] if located else -1
                    else:
                        idx = int(located)
                except Exception:
                    idx = -1

                if idx < 0:
                    target = name.strip().lower()

                    def _find_by_name() -> int:
                        count = zbc.get_subtool_count()
                        prev = zbc.get_active_subtool_index()
                        try:
                            for i in range(count):
                                self._select_checked(i)
                                if self._get_current_subtool_name(i).lower() == target:
                                    return i
                        finally:
                            try:
                                self._select_checked(prev)
                            except Exception:
                                pass
                        return -1

                    idx = self._freeze(_find_by_name)

                if idx < 0:
                    raise ValueError(f"Subtool not found: {name}")
                self._select_checked(idx)
                return {"selected": idx, "name": self._get_current_subtool_name(idx)}
            raise ValueError("Either 'index' or 'name' must be provided")
        return {"selected": index if index is not None else name}

    def _handle_create_subtool(
        self,
        primitive: str = "sphere",
        name: Optional[str] = None,
        append: bool = True,
    ) -> Dict[str, Any]:
        primitive_map = {
            "sphere": "Tool:Sphere3D",
            "cube": "Tool:Cube3D",
            "cylinder": "Tool:Cylinder3D",
            "plane": "Tool:Plane3D",
            "cone": "Tool:Cone3D",
            "torus": "Tool:Ring3D",
        }
        note = None
        if ZBRUSH_AVAILABLE:
            if append:
                zbc.press("Tool:SubTool:Append")
            zbc.press(primitive_map.get(primitive, "Tool:Sphere3D"))
            if name:
                # Do not press Tool:SubTool:Rename (opens a blocking modal text dialog).
                # Only rename safely via set_tool_path when a single subtool exists.
                if zbc.get_subtool_count() == 1:
                    zbc.set_tool_path(zbc.get_active_tool_index(), name)
                else:
                    note = "Skipped Tool:SubTool:Rename on multi-subtool tool to avoid modal dialog"
        res: Dict[str, Any] = {"created": primitive, "name": name}
        if note:
            res["note"] = note
        return res

    def _handle_duplicate_subtool(
        self,
        source_index: Optional[int] = None,
        new_name: Optional[str] = None,
    ) -> Dict[str, Any]:
        if ZBRUSH_AVAILABLE:
            if source_index is not None:
                self._select_checked(source_index)
            zbc.press("Tool:SubTool:Duplicate")
        result = {"duplicated": True}
        if new_name:
            result["note"] = "Duplicate created without renaming. Rename it in ZBrush."
        return result

    @staticmethod
    def _ids():
        ids = [zbc.get_subtool_id(-1, n) for n in range(zbc.get_subtool_count())]
        if len(set(ids)) != len(ids) or any(type(i) is not int or i < 0 for i in ids):
            raise RuntimeError("Missing or duplicate SubTool IDs")
        return ids

    def _resolve(self, identity):
        ids = self._ids()
        if type(identity) is not int or identity not in ids:
            raise ValueError(f"Stale SubTool ID {identity}. Refresh scene snapshot")
        return ids.index(identity)

    def _activate_id(self, identity):
        self._select_checked(self._resolve(identity))
        if zbc.get_subtool_id() != identity:
            raise RuntimeError("Selected SubTool changed")
        return {"subtool_id": identity, "index": zbc.get_active_subtool_index()}

    def _edit_by_id(self, subtool_id, action, params=None):
        import inspect
        allowed = {"set_subtool_visibility", "set_subdiv", "get_mesh_info", "get_transform",
                   "move_subtool", "rotate_subtool", "scale_subtool", "clear_mask",
                   "invert_mask", "mask_all", "blur_mask", "subdivide", "apply_material",
                   "fill_color", "close_holes", "duplicate_subtool", "fit_to_view",
                   "center_pivot", "export_mesh", "show_mesh_all"}
        if action not in allowed or action not in self._handlers:
            raise ValueError("Unsupported SubTool action")
        args = dict(params or {})
        if any("index" in k or k in ("subtool_id", "export_all", "new_name") for k in args):
            raise ValueError("Target is supplied exclusively by SubTool ID")
        handler = self._handlers[action]
        inspect.signature(handler).bind(**args)
        self._activate_id(subtool_id)
        return dict(target_id=subtool_id, result=handler(**args), active_id=zbc.get_subtool_id())

    def _snapshot(self, include_poly_count=False):
        data = self._handle_list_subtools(True, include_poly_count)
        ids = self._ids()
        for row in data["subtools"]:
            i = row["index"]
            row["id"] = ids[i]
            folder = zbc.get_subtool_folder_index(i)
            row["folder_index"] = folder
            row["folder"] = zbc.get_subtool_folder_name(i) if folder >= 0 else None
        signature = [os.getpid(), zbc.get_active_tool_index(), ids]
        data.update(active_id=zbc.get_subtool_id(), total_count=len(ids),
                    scene_token=hashlib.sha256(json.dumps(signature).encode()).hexdigest())
        return data

    def _status(self, **fields):
        # The UI thread may be blocked inside press(). Readers never need the bridge lock.
        if not getattr(self, "_running", False) or not os.getenv("LOCALAPPDATA"):
            return
        path = os.path.join(os.environ["LOCALAPPDATA"], "ZBrushMCP", f"{self.port}.status")
        try:
            with tempfile.NamedTemporaryFile(dir=os.path.dirname(path), delete=False) as out:
                out.write(json.dumps(dict(fields, pid=os.getpid(), time=time.time())).encode())
            os.replace(out.name, path)
        except OSError:
            _log("Could not publish operation status")

    def _handle_delete_subtool(self, index=None, confirm=False, subtool_id=None):
        if not ZBRUSH_AVAILABLE:
            raise RuntimeError("The ZBrush SDK is unavailable")
        if index is not None:
            if subtool_id is not None and self._resolve(subtool_id) != index:
                raise ValueError("ID and index disagree")
            self._select_checked(index)
        target = zbc.get_subtool_id() if subtool_id is None else subtool_id
        return self._delete_ids([target], confirm)

    def _delete_ids(self, subtool_ids, confirm=False, scene_token=None, checkpoint=None,
                    deadline=None):
        before = self._ids()
        if not isinstance(subtool_ids, list) or not 1 <= len(subtool_ids) <= 128:
            raise ValueError("Supply 1 to 128 SubTool IDs")
        if any(type(x) is not int for x in subtool_ids) or len(set(subtool_ids)) != len(subtool_ids):
            raise ValueError("Expected distinct integer IDs")
        if not set(subtool_ids) < set(before):
            raise ValueError("Stale IDs or attempted removal of the final SubTool")
        if scene_token is not None and self._snapshot()["scene_token"] != scene_token:
            raise ValueError("Scene changed. Refresh snapshot")
        if confirm is not True:
            return dict(success=False, status="confirmation_required", targets=subtool_ids,
                        recovery="Verify target IDs and authorization, then pass confirm=true")
        if checkpoint:
            if not os.path.isabs(checkpoint) or not checkpoint.lower().endswith(".zpr"):
                raise ValueError("Use a new absolute .ZPR path")
            self._handle_save_project(checkpoint)
        done = []
        expected = before[:]
        for target in subtool_ids:
            try:
                if deadline and time.monotonic() >= deadline:
                    raise TimeoutError("Deadline expired before next deletion")
                if self._ids() != expected:
                    raise RuntimeError("Scene changed during batch")
                self._activate_id(target)
                if not zbc.is_enabled("Tool:SubTool:Delete"):
                    raise RuntimeError("Delete unavailable")
                self._status(action="delete", phase="awaiting_sdk", target=target, completed=done)
                zbc.press_key("2", lambda: zbc.press("Tool:SubTool:Delete"))
                expected.remove(target)
                if self._ids() != expected:
                    raise RuntimeError("Delete cancelled or unexpected IDs after deletion")
                done.append(target)
            except Exception as exc:
                result = dict(success=False, status="unverified", completed=done,
                              failed_id=target, error=str(exc), checkpoint=checkpoint,
                              recovery="Inspect scene snapshot before retrying")
                self._status(action="delete", **result)
                return result
        self._status(action="delete", phase="verified", completed=done)
        return dict(deleted=True, completed=done, remaining_ids=expected, checkpoint=checkpoint)

    def _reorder(self, subtool_id, destination, folder_name=None):
        ids = self._ids()
        if type(destination) is not int or not 0 <= destination < len(ids):
            raise ValueError("Destination outside list")
        self._activate_id(subtool_id)
        for _ in range(2 * len(ids) + 2):
            pos = self._resolve(subtool_id)
            folder = zbc.get_subtool_folder_index(pos)
            if pos == destination and (folder_name is None or
                    (folder >= 0 and zbc.get_subtool_folder_name(pos) == folder_name)):
                return dict(index=pos, subtool_id=subtool_id, folder_index=folder)
            if pos == destination:
                raise RuntimeError("Reached index outside requested folder. Inspect snapshot")
            direction = 1 if destination > pos else -1
            path = "Tool:SubTool:MoveDown" if direction > 0 else "Tool:SubTool:MoveUp"
            if not zbc.is_enabled(path):
                raise RuntimeError("Move unavailable. Inspect folder state")
            zbc.press(path)
            new = self._ids()
            if (zbc.get_subtool_id() != subtool_id or
                    [i for i in new if i != subtool_id] != [i for i in ids if i != subtool_id]
                    or new.index(subtool_id) not in (pos, pos + direction)):
                raise RuntimeError("Unexpected move. Inspect snapshot")
            if new.index(subtool_id) == pos and zbc.get_subtool_folder_index(pos) == folder:
                raise RuntimeError("Move did not change order or folder")
        raise RuntimeError("Move limit reached")

    def _move_folder(self, subtool_id, folder_name):
        members = [i for i in range(len(self._ids())) if zbc.get_subtool_folder_index(i) >= 0
                   and zbc.get_subtool_folder_name(i) == folder_name]
        if not members or len({zbc.get_subtool_folder_index(i) for i in members}) != 1:
            raise ValueError("Expected one matching folder")
        pos = self._resolve(subtool_id)
        destination = max(min(members), min(pos, max(members)))
        return self._reorder(subtool_id, destination, folder_name)

    def _name_item(self, subtool_id, name, folder=False):
        import re
        if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9 _-]{0,39}", name) or name.endswith(" "):
            raise ValueError("Use 1-40 ASCII letters, numbers, underscores, spaces or hyphens")
        pos = self._activate_id(subtool_id)["index"]
        action = "New Folder" if folder else "Rename"
        path = "Tool:SubTool:" + action
        if not zbc.is_enabled(path):
            raise RuntimeError("Naming unavailable in this ZBrush build")
        # Use the bundled ZFileUtils via its ZScript ABI, never a caller-provided DLL.
        import ctypes
        buf = ctypes.create_unicode_buffer(32768)
        if not ctypes.windll.kernel32.GetModuleFileNameW(None, buf, len(buf)):
            raise RuntimeError("Cannot locate ZBrush installation")
        dll = os.path.join(os.path.dirname(buf.value), "ZStartup", "ZPlugs64",
                           "MacroData", "ZFileUtils64.dll").replace(chr(92), "/")
        if not os.path.isfile(dll) or not re.fullmatch(r"[A-Za-z0-9_ ./():+-]+", dll):
            raise RuntimeError("ZFileUtils unavailable")
        self._name_tmp = tempfile.TemporaryDirectory(prefix="zink-name-")
        script = os.path.join(self._name_tmp.name, "name.txt")
        with open(script, "x", encoding="ascii") as out:
            out.write(f'[If,([SubToolGetID]=={subtool_id}),\n'
                      f'[FileExecute,"{dll}",RenameSetNext,"{name}"]\n[IPress,"{path}"]\n]\n')
        self._status(action=action, phase="awaiting_sdk", target=subtool_id)
        zbc.set_next_filename(script)
        zbc.press("ZScript:Load")
        pos = self._activate_id(subtool_id)["index"]
        actual = zbc.get_subtool_folder_name(pos) if folder else self._get_current_subtool_name(pos)
        self._status(action=action, phase="verified" if actual == name else "unverified",
                     target=subtool_id)
        if actual != name:
            raise RuntimeError("Name not verified. Inspect scene before retrying")
        return dict(subtool_id=subtool_id, name=actual, folder=folder)

    def _handle_set_subtool_visibility(
        self,
        index: Optional[int] = None,
        visible: bool = True,
    ) -> Dict[str, Any]:
        if ZBRUSH_AVAILABLE:
            target_idx = index if index is not None else zbc.get_active_subtool_index()
            status = zbc.get_subtool_status(target_idx)
            new_status = (status | 0x01) if visible else (status & ~0x01)
            zbc.set_subtool_status(target_idx, new_status)
            return {"index": target_idx, "visible": visible}
        return {"index": index, "visible": visible}

    def _handle_rename_subtool(
        self,
        index: Optional[int] = None,
        new_name: str = "",
    ) -> Dict[str, Any]:
        if not new_name:
            raise ValueError("new_name must be non-empty")
        if ZBRUSH_AVAILABLE:
            if index is not None:
                self._select_checked(index)
            return self._name_item(zbc.get_subtool_id(), new_name)
        return {"renamed": new_name}

    def _handle_get_active_subtool(self) -> Dict[str, Any]:
        if ZBRUSH_AVAILABLE:
            idx = zbc.get_active_subtool_index()
            name = self._get_current_subtool_name(idx)
            try:
                visible = bool(zbc.get_subtool_status(idx) & 0x01)
            except Exception:
                visible = True
            sdiv = 1
            max_sdiv = 1
            try:
                if zbc.exists("Tool:Geometry:SDiv"):
                    sdiv = int(zbc.get("Tool:Geometry:SDiv"))
                    max_sdiv = int(zbc.get_max("Tool:Geometry:SDiv"))
            except Exception:
                pass
            poly_count = 0
            vertex_count = 0
            try:
                vertex_count = int(zbc.query_mesh3d(0)[0])
                poly_count = int(zbc.query_mesh3d(1)[0])
            except Exception:
                pass
            return {
                "index": idx,
                "name": name,
                "visible": visible,
                "sdiv": sdiv,
                "max_sdiv": max_sdiv,
                "subdivision_level": sdiv,
                "poly_count": poly_count,
                "vertex_count": vertex_count,
            }
        return {"index": 0, "name": "Mock", "visible": True, "sdiv": 1, "max_sdiv": 1}

    def _handle_show_all_subtools(self) -> Dict[str, Any]:
        if ZBRUSH_AVAILABLE:
            def _show() -> int:
                count = zbc.get_subtool_count()
                for i in range(count):
                    status = zbc.get_subtool_status(i)
                    zbc.set_subtool_status(i, status | 0x01)
                return count

            count = self._freeze(_show)
            return {"shown": True, "count": count}
        return {"shown": True}

    def _handle_hide_all_subtools(self) -> Dict[str, Any]:
        if ZBRUSH_AVAILABLE:
            def _hide_others() -> int:
                count = zbc.get_subtool_count()
                active = zbc.get_active_subtool_index()
                for i in range(count):
                    status = zbc.get_subtool_status(i)
                    if i == active:
                        zbc.set_subtool_status(i, status | 0x01)
                    else:
                        zbc.set_subtool_status(i, status & ~0x01)
                return count

            count = self._freeze(_hide_others)
            return {"hidden_others": True, "count": count}
        return {"hidden": True}

    def _handle_solo_subtool(self, index: Optional[int] = None) -> Dict[str, Any]:
        if ZBRUSH_AVAILABLE:
            if index is not None:
                self._select_checked(index)
            zbc.set("Transform:Solo", 1)
        return {"soloed": True}

    # =========================================================================
    # Transform & Camera Handlers
    # Note: zbc.get_transform() / set_transform() order is:
    # (pos_x, pos_y, pos_z, scale_x, scale_y, scale_z, rot_x, rot_y, rot_z)
    # =========================================================================

    def _handle_get_transform(self, subtool_index: Optional[int] = None) -> Dict[str, Any]:
        if ZBRUSH_AVAILABLE:
            def _get() -> Dict[str, Any]:
                t = zbc.get_transform()
                return {
                    "position": {"x": float(t[0]), "y": float(t[1]), "z": float(t[2])},
                    "scale": {"x": float(t[3]), "y": float(t[4]), "z": float(t[5])},
                    "rotation": {"x": float(t[6]), "y": float(t[7]), "z": float(t[8])},
                }

            return self._with_subtool(subtool_index, _get)
        return {
            "position": {"x": 0.0, "y": 0.0, "z": 0.0},
            "scale": {"x": 1.0, "y": 1.0, "z": 1.0},
            "rotation": {"x": 0.0, "y": 0.0, "z": 0.0},
        }

    def _handle_set_transform(
        self,
        subtool_index: Optional[int] = None,
        position: Optional[Dict] = None,
        rotation: Optional[Dict] = None,
        scale: Optional[Dict] = None,
    ) -> Dict[str, Any]:
        if ZBRUSH_AVAILABLE:
            def _set() -> Dict[str, Any]:
                t = list(zbc.get_transform())
                px, py, pz = t[0], t[1], t[2]
                sx, sy, sz = t[3], t[4], t[5]
                rx, ry, rz = t[6], t[7], t[8]
                if position is not None:
                    px = float(position.get("x", px))
                    py = float(position.get("y", py))
                    pz = float(position.get("z", pz))
                if scale is not None:
                    sx = float(scale.get("x", sx))
                    sy = float(scale.get("y", sy))
                    sz = float(scale.get("z", sz))
                if rotation is not None:
                    rx = float(rotation.get("x", rx))
                    ry = float(rotation.get("y", ry))
                    rz = float(rotation.get("z", rz))
                zbc.set_transform(px, py, pz, sx, sy, sz, rx, ry, rz)
                return {
                    "set": True,
                    "position": {"x": px, "y": py, "z": pz},
                    "scale": {"x": sx, "y": sy, "z": sz},
                    "rotation": {"x": rx, "y": ry, "z": rz},
                }

            return self._with_subtool(subtool_index, _set)
        return {"set": True}

    def _handle_move_subtool(
        self,
        subtool_index: Optional[int] = None,
        offset: Optional[Dict] = None,
    ) -> Dict[str, Any]:
        if ZBRUSH_AVAILABLE and offset:
            def _move() -> Dict[str, Any]:
                t = zbc.get_transform()
                zbc.set_transform(
                    t[0] + float(offset.get("x", 0.0)),
                    t[1] + float(offset.get("y", 0.0)),
                    t[2] + float(offset.get("z", 0.0)),
                    t[3], t[4], t[5],
                    t[6], t[7], t[8],
                )
                return {"moved": True}

            return self._with_subtool(subtool_index, _move)
        return {"moved": True}

    def _handle_rotate_subtool(
        self,
        subtool_index: Optional[int] = None,
        angles: Optional[Dict] = None,
        center: Optional[Dict] = None,
    ) -> Dict[str, Any]:
        if ZBRUSH_AVAILABLE and angles:
            def _rot() -> Dict[str, Any]:
                t = zbc.get_transform()
                zbc.set_transform(
                    t[0], t[1], t[2],
                    t[3], t[4], t[5],
                    t[6] + float(angles.get("x", 0.0)),
                    t[7] + float(angles.get("y", 0.0)),
                    t[8] + float(angles.get("z", 0.0)),
                )
                return {"rotated": True}

            return self._with_subtool(subtool_index, _rot)
        return {"rotated": True}

    def _handle_scale_subtool(
        self,
        subtool_index: Optional[int] = None,
        factors: Optional[Dict] = None,
    ) -> Dict[str, Any]:
        if ZBRUSH_AVAILABLE and factors:
            def _scale() -> Dict[str, Any]:
                t = zbc.get_transform()
                zbc.set_transform(
                    t[0], t[1], t[2],
                    t[3] * float(factors.get("x", 1.0)),
                    t[4] * float(factors.get("y", 1.0)),
                    t[5] * float(factors.get("z", 1.0)),
                    t[6], t[7], t[8],
                )
                return {"scaled": True}

            return self._with_subtool(subtool_index, _scale)
        return {"scaled": True}

    def _handle_reset_transform(self, subtool_index: Optional[int] = None) -> Dict[str, Any]:
        if ZBRUSH_AVAILABLE:
            def _reset() -> Dict[str, Any]:
                t = zbc.get_transform()
                zbc.set_transform(t[0], t[1], t[2], t[3], t[4], t[5], 0.0, 0.0, 0.0)
                zbc.press("Transform:Fit")
                return {"reset": True}

            return self._with_subtool(subtool_index, _reset)
        return {"reset": True}

    def _handle_center_pivot(self, subtool_index: Optional[int] = None) -> Dict[str, Any]:
        if ZBRUSH_AVAILABLE:
            def _center() -> Dict[str, Any]:
                if zbc.exists("Tool:Geometry:Position:X Position"):
                    zbc.set("Tool:Geometry:Position:X Position", 0.0)
                    zbc.set("Tool:Geometry:Position:Y Position", 0.0)
                    zbc.set("Tool:Geometry:Position:Z Position", 0.0)
                return {"centered": True}

            return self._with_subtool(subtool_index, _center)
        return {"centered": True}

    def _handle_fit_to_view(self, subtool_index: Optional[int] = None) -> Dict[str, Any]:
        if ZBRUSH_AVAILABLE:
            def _fit() -> Dict[str, Any]:
                zbc.press("Transform:Fit")
                return {"fitted": True}

            return self._with_subtool(subtool_index, _fit)
        return {"fitted": True}

    def _handle_set_camera_view(self, view: str, fit: bool = True) -> Dict[str, Any]:
        key = str(view).lower()
        if key not in _CAMERA_VIEWS:
            raise ValueError(f"Unknown view '{view}'. Valid views: {sorted(_CAMERA_VIEWS)}")
        rx, ry, rz = _CAMERA_VIEWS[key]
        if ZBRUSH_AVAILABLE:
            t = zbc.get_transform()
            zbc.set_transform(t[0], t[1], t[2], t[3], t[4], t[5], rx, ry, rz)
            if fit:
                zbc.press("Transform:Fit")
        return {"view": key, "rotation": {"x": rx, "y": ry, "z": rz}, "fitted": fit}

    # =========================================================================
    # Sculpting Handlers
    # =========================================================================

    def _handle_select_brush(self, brush_name: str) -> Dict[str, Any]:
        if ZBRUSH_AVAILABLE:
            zbc.press(f"Brush:{brush_name}")
        return {"selected": brush_name}

    def _handle_get_brush_settings(self) -> Dict[str, Any]:
        if ZBRUSH_AVAILABLE:
            brush_name = "Standard"
            try:
                raw_title = zbc.get_title("Brush:Current Brush")
                if raw_title:
                    brush_name = os.path.splitext(
                        os.path.basename(str(raw_title).replace("\\", "/"))
                    )[0]
            except Exception:
                pass
            return {
                "name": brush_name,
                "size": int(zbc.get("Draw:Draw Size")),
                "intensity": float(zbc.get("Draw:Z Intensity")),
                "focal_shift": int(zbc.get("Draw:Focal Shift")),
                "zadd": bool(zbc.get("Draw:ZAdd")),
                "zsub": bool(zbc.get("Draw:ZSub")),
                "rgb": bool(zbc.get("Draw:Rgb")),
                "color": {"r": 1.0, "g": 1.0, "b": 1.0},
            }
        return {
            "name": "Standard",
            "size": 64,
            "intensity": 25.0,
            "focal_shift": 0,
            "zadd": True,
            "zsub": False,
            "rgb": False,
            "color": {"r": 1.0, "g": 1.0, "b": 1.0},
        }

    def _handle_set_brush_settings(self, **kwargs) -> Dict[str, Any]:
        if ZBRUSH_AVAILABLE:
            if kwargs.get("size") is not None:
                zbc.set("Draw:Draw Size", kwargs["size"])
            if kwargs.get("intensity") is not None:
                zbc.set("Draw:Z Intensity", kwargs["intensity"])
            if kwargs.get("focal_shift") is not None:
                zbc.set("Draw:Focal Shift", kwargs["focal_shift"])
            if kwargs.get("zadd") is not None:
                zbc.set("Draw:ZAdd", 1 if kwargs["zadd"] else 0)
            if kwargs.get("zsub") is not None:
                zbc.set("Draw:ZSub", 1 if kwargs["zsub"] else 0)
            if kwargs.get("rgb") is not None:
                zbc.set("Draw:Rgb", 1 if kwargs["rgb"] else 0)
            if kwargs.get("color") is not None:
                r, g, b = self._color_to_255(kwargs["color"])
                zbc.set_color(r, g, b)
        return {"updated": True}

    def _handle_perform_stroke(self, points: list, **kwargs) -> Dict[str, Any]:
        if ZBRUSH_AVAILABLE:
            if kwargs.get("brush_name"):
                zbc.press(f"Brush:{kwargs['brush_name']}")
            if kwargs.get("brush_size") is not None:
                zbc.set("Draw:Draw Size", kwargs["brush_size"])
            if kwargs.get("brush_intensity") is not None:
                zbc.set("Draw:Z Intensity", kwargs["brush_intensity"])
            stroke = self._build_stroke(points)
            if zbc.canvas_stroke(stroke) is False:
                raise RuntimeError("ZBrush rejected the canvas stroke")
        return {"strokes": 1, "points": len(points)}

    def _handle_perform_strokes(self, strokes: list, **kwargs) -> Dict[str, Any]:
        if ZBRUSH_AVAILABLE:
            if kwargs.get("brush_name"):
                zbc.press(f"Brush:{kwargs['brush_name']}")
            for pts in strokes:
                stroke = self._build_stroke(pts)
                zbc.canvas_stroke(stroke)
        return {"strokes": len(strokes)}

    def _handle_list_brushes(
        self,
        category: Optional[str] = None,
        search: Optional[str] = None,
    ) -> Dict[str, Any]:
        query = search or category
        brushes = self._scan_presets(["ZData\\BrushPresets", "ZBrushes"], ".zbp", search=query)
        return {"brushes": brushes, "count": len(brushes)}

    def _handle_set_draw_size(self, size: int) -> Dict[str, Any]:
        if ZBRUSH_AVAILABLE:
            zbc.set("Draw:Draw Size", size)
        return {"size": size}

    def _handle_set_z_intensity(self, intensity: float) -> Dict[str, Any]:
        if ZBRUSH_AVAILABLE:
            zbc.set("Draw:Z Intensity", intensity)
        return {"intensity": intensity}

    def _handle_toggle_zadd(self) -> Dict[str, Any]:
        if ZBRUSH_AVAILABLE:
            zbc.press("Draw:ZAdd")
            return {"zadd": bool(zbc.get("Draw:ZAdd"))}
        return {"zadd": True}

    def _handle_toggle_zsub(self) -> Dict[str, Any]:
        if ZBRUSH_AVAILABLE:
            zbc.press("Draw:ZSub")
            return {"zsub": bool(zbc.get("Draw:ZSub"))}
        return {"zsub": False}

    def _handle_enable_symmetry(self, axis: str = "x") -> Dict[str, Any]:
        key = str(axis).lower()
        if key not in ("x", "y", "z"):
            raise ValueError(f"Invalid symmetry axis '{axis}'. Must be 'x', 'y', or 'z'.")
        if ZBRUSH_AVAILABLE:
            zbc.set("Transform:Activate Symmetry", 1)
            zbc.set(f"Transform:>{key.upper()}<", 1)
        return {"symmetry": key}

    def _handle_disable_symmetry(self) -> Dict[str, Any]:
        if ZBRUSH_AVAILABLE:
            zbc.set("Transform:Activate Symmetry", 0)
        return {"symmetry": None}

    # =========================================================================
    # Mesh Handlers
    # =========================================================================

    def _handle_get_mesh_info(
        self,
        subtool_index: Optional[int] = None,
        include_geometry_stats: bool = True,
        **kwargs,
    ) -> Dict[str, Any]:
        if not ZBRUSH_AVAILABLE:
            return {
                "poly_count": 1000,
                "polygon_count": 1000,
                "vertex_count": 500,
                "subdivision_level": 1,
                "current_subdiv": 1,
                "max_subdivision_level": 1,
                "subdivision_levels": 1,
                "is_polymesh": True,
                "is_watertight": True,
                "bounds": None,
                "uv_bounds": None,
                "udim_tiles": [],
                "surface_area": None,
                "volume": None,
            }

        def _inspect() -> Dict[str, Any]:
            vertex_count = int(zbc.query_mesh3d(0)[0])
            poly_count = int(zbc.query_mesh3d(1)[0])
            bounds = None
            uv_bounds = None
            udim_tiles: List[int] = []
            try:
                bounds = list(zbc.query_mesh3d(2))
            except Exception:
                pass
            try:
                uv_bounds = list(zbc.query_mesh3d(3))
            except Exception:
                pass
            try:
                seen_tiles = set()
                tile = zbc.query_mesh3d(4)
                for _ in range(200):
                    if not tile or len(tile) < 2:
                        break
                    u, v = int(tile[0]), int(tile[1])
                    if u < 0 or v < 0:
                        break
                    udim = 1001 + u + v * 10
                    if udim in seen_tiles:
                        break
                    seen_tiles.add(udim)
                    udim_tiles.append(udim)
                    tile = zbc.query_mesh3d(5)
            except Exception:
                pass

            current_subdiv = 1
            subdivision_levels = 1
            try:
                if zbc.exists("Tool:Geometry:SDiv"):
                    current_subdiv = int(zbc.get("Tool:Geometry:SDiv"))
                    subdivision_levels = int(zbc.get_max("Tool:Geometry:SDiv"))
            except Exception:
                pass

            is_watertight = False
            try:
                is_watertight = bool(zbc.is_polymesh3d_solid())
            except Exception:
                pass

            surface_area = None
            volume = None
            if include_geometry_stats:
                try:
                    surface_area = float(zbc.get_polymesh3d_area())
                except Exception:
                    pass
                try:
                    if is_watertight:
                        volume = float(zbc.get_polymesh3d_volume())
                except Exception:
                    pass

            return {
                "poly_count": poly_count,
                "polygon_count": poly_count,
                "vertex_count": vertex_count,
                "subdivision_level": current_subdiv,
                "current_subdiv": current_subdiv,
                "max_subdivision_level": subdivision_levels,
                "subdivision_levels": subdivision_levels,
                "is_polymesh": True,
                "is_watertight": is_watertight,
                "bounds": bounds,
                "uv_bounds": uv_bounds,
                "udim_tiles": sorted(udim_tiles),
                "surface_area": surface_area,
                "volume": volume,
            }

        return self._with_subtool(subtool_index, _inspect)

    def _handle_set_subdiv(
        self,
        level: int,
        subtool_index: Optional[int] = None,
    ) -> Dict[str, Any]:
        if not ZBRUSH_AVAILABLE:
            return {"previous_sdiv": 1, "current_sdiv": level, "max_sdiv": 1}

        def _set() -> Dict[str, Any]:
            if not zbc.exists("Tool:Geometry:SDiv"):
                return {"previous_sdiv": 1, "current_sdiv": 1, "max_sdiv": 1}
            prev_sdiv = int(zbc.get("Tool:Geometry:SDiv"))
            max_sdiv = int(zbc.get_max("Tool:Geometry:SDiv"))
            target = max_sdiv if int(level) == -1 else max(1, min(int(level), max_sdiv))
            zbc.set("Tool:Geometry:SDiv", target)
            return {
                "previous_sdiv": prev_sdiv,
                "current_sdiv": int(zbc.get("Tool:Geometry:SDiv")),
                "max_sdiv": max_sdiv,
            }

        return self._with_subtool(subtool_index, _set)

    def _handle_subdivide(
        self,
        subtool_index: Optional[int] = None,
        levels: int = 1,
        smooth: bool = True,
        **kwargs,
    ) -> Dict[str, Any]:
        if ZBRUSH_AVAILABLE:
            def _div() -> Dict[str, Any]:
                has_smt = zbc.exists("Tool:Geometry:Smt")
                prev_smt = zbc.get("Tool:Geometry:Smt") if has_smt else None
                try:
                    if has_smt:
                        zbc.set("Tool:Geometry:Smt", 1 if smooth else 0)
                    for _ in range(max(1, int(levels))):
                        zbc.press("Tool:Geometry:Divide")
                finally:
                    if has_smt and prev_smt is not None:
                        try:
                            zbc.set("Tool:Geometry:Smt", prev_smt)
                        except Exception:
                            pass
                return {"subdivided": True, "levels": levels}

            return self._with_subtool(subtool_index, _div)
        return {"subdivided": True, "levels": levels}

    def _handle_decimate(
        self,
        subtool_index: Optional[int] = None,
        target_percentage: float = 50.0,
        keep_uvs: bool = True,
        **kwargs,
    ) -> Dict[str, Any]:
        if ZBRUSH_AVAILABLE:
            def _dec() -> Dict[str, Any]:
                zbc.set("ZPlugin:Decimation Master:% of decimation", target_percentage)
                if zbc.exists("ZPlugin:Decimation Master:Keep UVs"):
                    zbc.set("ZPlugin:Decimation Master:Keep UVs", 1 if keep_uvs else 0)
                zbc.press("ZPlugin:Decimation Master:Pre-process Current")
                zbc.press("ZPlugin:Decimation Master:Decimate Current")
                return {"decimated": True, "target_percentage": target_percentage}

            return self._with_subtool(subtool_index, _dec)
        return {"decimated": True, "target_percentage": target_percentage}

    def _handle_dynamesh(
        self,
        subtool_index: Optional[int] = None,
        resolution: int = 128,
        blur: Optional[int] = None,
        project: Optional[bool] = None,
        **kwargs,
    ) -> Dict[str, Any]:
        if ZBRUSH_AVAILABLE:
            def _dyna() -> Dict[str, Any]:
                zbc.set("Tool:Geometry:DynaMesh:Resolution", resolution)
                if blur is not None and zbc.exists("Tool:Geometry:DynaMesh:Blur"):
                    zbc.set("Tool:Geometry:DynaMesh:Blur", blur)
                if project is not None and zbc.exists("Tool:Geometry:DynaMesh:Project"):
                    zbc.set("Tool:Geometry:DynaMesh:Project", 1 if project else 0)
                zbc.press("Tool:Geometry:DynaMesh:DynaMesh")
                return {"dynamesh": True, "resolution": resolution}

            return self._with_subtool(subtool_index, _dyna)
        return {"dynamesh": True, "resolution": resolution}

    def _handle_zremesher(
        self,
        subtool_index: Optional[int] = None,
        target_poly_count: float = 5.0,
        adaptive: bool = True,
        keep_groups: bool = False,
        keep_creases: bool = False,
        **kwargs,
    ) -> Dict[str, Any]:
        target_k = float(target_poly_count)
        if target_k > 100.0:
            target_k = target_k / 1000.0
        target_k = max(0.1, min(100.0, target_k))
        if ZBRUSH_AVAILABLE:
            def _remesh() -> Dict[str, Any]:
                zbc.set("Tool:Geometry:ZRemesher:Target Polygons Count", target_k)
                if zbc.exists("Tool:Geometry:ZRemesher:Adapt"):
                    zbc.set("Tool:Geometry:ZRemesher:Adapt", 1 if adaptive else 0)
                if zbc.exists("Tool:Geometry:ZRemesher:KeepGroups"):
                    zbc.set("Tool:Geometry:ZRemesher:KeepGroups", 1 if keep_groups else 0)
                if zbc.exists("Tool:Geometry:ZRemesher:KeepCreases"):
                    zbc.set("Tool:Geometry:ZRemesher:KeepCreases", 1 if keep_creases else 0)
                zbc.press("Tool:Geometry:ZRemesher:ZRemesher")
                return {"zremeshed": True, "target_poly_count_k": target_k}

            return self._with_subtool(subtool_index, _remesh)
        return {"zremeshed": True, "target_poly_count_k": target_k}

    def _handle_lower_subdivision(self, subtool_index: Optional[int] = None, **kwargs) -> Dict[str, Any]:
        if ZBRUSH_AVAILABLE:
            return self._with_subtool(
                subtool_index, lambda: (zbc.press("Tool:Geometry:Lower Res"), {"lower": True})[1]
            )
        return {"lower": True}

    def _handle_higher_subdivision(self, subtool_index: Optional[int] = None, **kwargs) -> Dict[str, Any]:
        if ZBRUSH_AVAILABLE:
            return self._with_subtool(
                subtool_index, lambda: (zbc.press("Tool:Geometry:Higher Res"), {"higher": True})[1]
            )
        return {"higher": True}

    def _handle_delete_lower_subdivisions(self, subtool_index: Optional[int] = None, **kwargs) -> Dict[str, Any]:
        if ZBRUSH_AVAILABLE:
            return self._with_subtool(
                subtool_index, lambda: (zbc.press("Tool:Geometry:Del Lower"), {"deleted": True})[1]
            )
        return {"deleted": True}

    def _handle_delete_higher_subdivisions(self, subtool_index: Optional[int] = None, **kwargs) -> Dict[str, Any]:
        if ZBRUSH_AVAILABLE:
            return self._with_subtool(
                subtool_index, lambda: (zbc.press("Tool:Geometry:Del Higher"), {"deleted": True})[1]
            )
        return {"deleted": True}

    def _handle_mirror(
        self,
        axis: str = "x",
        merge: bool = True,
        subtool_index: Optional[int] = None,
        **kwargs,
    ) -> Dict[str, Any]:
        mod = self._axis_to_mod(axis)
        if ZBRUSH_AVAILABLE:
            def _mir() -> Dict[str, Any]:
                if merge:
                    path = "Tool:Geometry:Modify Topology:Mirror And Weld"
                else:
                    path = "Tool:Deformation:Mirror"
                zbc.set_mod(path, mod)
                zbc.press(path)
                return {"mirrored": True, "axis": axis.lower(), "merge": merge}

            return self._with_subtool(subtool_index, _mir)
        return {"mirrored": True, "axis": axis.lower(), "merge": merge}

    def _handle_close_holes(self, subtool_index: Optional[int] = None, **kwargs) -> Dict[str, Any]:
        if ZBRUSH_AVAILABLE:
            def _close() -> Dict[str, Any]:
                path = (
                    "Tool:Geometry:Modify Topology:Close Holes"
                    if zbc.exists("Tool:Geometry:Modify Topology:Close Holes")
                    else "Tool:Geometry:Close Holes"
                )
                zbc.press(path)
                return {"closed": True}

            return self._with_subtool(subtool_index, _close)
        return {"closed": True}

    def _handle_make_polymesh3d(self, subtool_index: Optional[int] = None, **kwargs) -> Dict[str, Any]:
        if ZBRUSH_AVAILABLE:
            return self._with_subtool(
                subtool_index, lambda: (zbc.press("Tool:Make PolyMesh3D"), {"converted": True})[1]
            )
        return {"converted": True}

    # =========================================================================
    # Masking Handlers
    # =========================================================================

    def _handle_mask_all(self, subtool_index: Optional[int] = None, intensity: float = 1.0, **kwargs) -> Dict[str, Any]:
        if intensity != 1.0:
            raise ValueError("Only full mask intensity is supported")
        if ZBRUSH_AVAILABLE:
            return self._with_subtool(
                subtool_index, lambda: (zbc.press("Tool:Masking:Mask All"), {"masked": True})[1]
            )
        return {"masked": True}

    def _handle_clear_mask(self, subtool_index: Optional[int] = None, **kwargs) -> Dict[str, Any]:
        if ZBRUSH_AVAILABLE:
            return self._with_subtool(
                subtool_index, lambda: (zbc.press("Tool:Masking:Clear"), {"cleared": True})[1]
            )
        return {"cleared": True}

    def _handle_invert_mask(self, subtool_index: Optional[int] = None, **kwargs) -> Dict[str, Any]:
        if ZBRUSH_AVAILABLE:
            return self._with_subtool(
                subtool_index, lambda: (zbc.press("Tool:Masking:Inverse"), {"inverted": True})[1]
            )
        return {"inverted": True}

    def _handle_mask_by_feature(
        self,
        feature: str,
        subtool_index: Optional[int] = None,
        intensity: float = 1.0,
        **kwargs,
    ) -> Dict[str, Any]:
        if intensity != 1.0:
            raise ValueError("Only full mask intensity is supported")
        feature_map = {
            "cavity": "Tool:Masking:Mask By Cavity",
            "peaks": "Tool:Masking:Mask Peaks And Valleys",
            "border": "Tool:Masking:Mask Border",
            "smoothness": "Tool:Masking:Mask By Smoothness",
            "intensity": "Tool:Masking:Mask By Color:Mask By Intensity",
            "noise": "Tool:Masking:Mask By Noise",
        }
        if feature not in feature_map:
            raise ValueError(
                f"Unknown mask feature '{feature}'. Supported: {sorted(feature_map)}"
            )
        if ZBRUSH_AVAILABLE:
            return self._with_subtool(
                subtool_index, lambda: (zbc.press(feature_map[feature]), {"masked_by": feature})[1]
            )
        return {"masked_by": feature}

    def _handle_blur_mask(
        self,
        iterations: int = 1,
        subtool_index: Optional[int] = None,
        **kwargs,
    ) -> Dict[str, Any]:
        if ZBRUSH_AVAILABLE:
            def _blur() -> Dict[str, Any]:
                for _ in range(max(1, int(iterations))):
                    zbc.press("Tool:Masking:Blur Mask")
                return {"blurred": iterations}

            return self._with_subtool(subtool_index, _blur)
        return {"blurred": iterations}

    def _handle_sharpen_mask(
        self,
        iterations: int = 1,
        subtool_index: Optional[int] = None,
        **kwargs,
    ) -> Dict[str, Any]:
        if ZBRUSH_AVAILABLE:
            def _sharpen() -> Dict[str, Any]:
                for _ in range(max(1, int(iterations))):
                    zbc.press("Tool:Masking:Sharpen Mask")
                return {"sharpened": iterations}

            return self._with_subtool(subtool_index, _sharpen)
        return {"sharpened": iterations}

    def _handle_grow_mask(
        self,
        iterations: int = 1,
        subtool_index: Optional[int] = None,
        **kwargs,
    ) -> Dict[str, Any]:
        if ZBRUSH_AVAILABLE:
            def _grow() -> Dict[str, Any]:
                for _ in range(max(1, int(iterations))):
                    zbc.press("Tool:Masking:Grow Mask")
                return {"grown": iterations}

            return self._with_subtool(subtool_index, _grow)
        return {"grown": iterations}

    def _handle_shrink_mask(
        self,
        iterations: int = 1,
        subtool_index: Optional[int] = None,
        **kwargs,
    ) -> Dict[str, Any]:
        if ZBRUSH_AVAILABLE:
            def _shrink() -> Dict[str, Any]:
                for _ in range(max(1, int(iterations))):
                    zbc.press("Tool:Masking:Shrink Mask")
                return {"shrunk": iterations}

            return self._with_subtool(subtool_index, _shrink)
        return {"shrunk": iterations}

    def _handle_mask_by_intensity(self, subtool_index: Optional[int] = None, **kwargs) -> Dict[str, Any]:
        if ZBRUSH_AVAILABLE:
            return self._with_subtool(
                subtool_index,
                lambda: (
                    zbc.press("Tool:Masking:Mask By Color:Mask By Intensity"),
                    {"masked_by": "intensity"},
                )[1],
            )
        return {"masked_by": "intensity"}

    def _handle_mask_by_noise(self, subtool_index: Optional[int] = None, **kwargs) -> Dict[str, Any]:
        if ZBRUSH_AVAILABLE:
            return self._with_subtool(
                subtool_index,
                lambda: (zbc.press("Tool:Masking:Mask By Noise"), {"masked_by": "noise"})[1],
            )
        return {"masked_by": "noise"}

    def _handle_hide_masked(self, subtool_index: Optional[int] = None, **kwargs) -> Dict[str, Any]:
        if ZBRUSH_AVAILABLE:
            return self._with_subtool(
                subtool_index, lambda: (zbc.press("Tool:Visibility:HidePt"), {"hidden": True})[1]
            )
        return {"hidden": True}

    def _handle_show_mesh_all(self, subtool_index: Optional[int] = None, **kwargs) -> Dict[str, Any]:
        if ZBRUSH_AVAILABLE:
            return self._with_subtool(
                subtool_index, lambda: (zbc.press("Tool:Visibility:ShowPt"), {"shown": True})[1]
            )
        return {"shown": True}

    def _handle_delete_hidden(self, subtool_index: Optional[int] = None, **kwargs) -> Dict[str, Any]:
        if ZBRUSH_AVAILABLE:
            def _del() -> Dict[str, Any]:
                path = (
                    "Tool:Geometry:Modify Topology:Del Hidden"
                    if zbc.exists("Tool:Geometry:Modify Topology:Del Hidden")
                    else "Tool:Geometry:Del Hidden"
                )
                zbc.press(path)
                return {"deleted": True}

            return self._with_subtool(subtool_index, _del)
        return {"deleted": True}

    # =========================================================================
    # Material Handlers
    # =========================================================================

    def _handle_apply_material(
        self,
        material_name: str,
        subtool_index: Optional[int] = None,
        **kwargs,
    ) -> Dict[str, Any]:
        if ZBRUSH_AVAILABLE:
            return self._with_subtool(
                subtool_index,
                lambda: (zbc.press(f"Material:{material_name}"), {"applied": material_name})[1],
            )
        return {"applied": material_name}

    def _handle_fill_color(
        self,
        color: Dict,
        subtool_index: Optional[int] = None,
        fill_mode: str = "object",
        **kwargs,
    ) -> Dict[str, Any]:
        if fill_mode != "object":
            raise ValueError("Only object fill is supported")
        r, g, b = self._color_to_255(color)
        if ZBRUSH_AVAILABLE:
            def _fill() -> Dict[str, Any]:
                zbc.set_color(r, g, b)
                zbc.press("Color:FillObject")
                return {"filled": True, "rgb": [r, g, b]}

            return self._with_subtool(subtool_index, _fill)
        return {"filled": True, "rgb": [r, g, b]}

    def _handle_generate_map(
        self,
        map_type: str,
        subtool_index: Optional[int] = None,
        resolution: int = 2048,
        filepath: Optional[str] = None,
        **kwargs,
    ) -> Dict[str, Any]:
        if filepath is not None:
            raise ValueError("Use Multi Map Exporter to write maps to disk")
        if map_type not in ("normal", "displacement"):
            raise ValueError(
                f"Map type '{map_type}' is not supported by zbrush_generate_map. "
                "Use 'normal' or 'displacement', or use zbrush_multi_map_export for MME maps."
            )
        if ZBRUSH_AVAILABLE:
            def _gen() -> Dict[str, Any]:
                if zbc.exists("Tool:UV Map:Delete UV") and not zbc.is_enabled("Tool:UV Map:Delete UV"):
                    raise ValueError("The selected subtool needs UVs before generating a map")
                if zbc.exists("Tool:UV Map:UV Map Size"):
                    zbc.set("Tool:UV Map:UV Map Size", resolution)
                if map_type == "normal":
                    create, clone = "Tool:Normal Map:Create NormalMap", "Tool:Normal Map:Clone NM"
                else:
                    create, clone = "Tool:Displacement Map:Create DispMap", "Tool:Displacement Map:Clone Disp"
                if not zbc.exists(create) or not zbc.is_enabled(create):
                    raise RuntimeError(f"{create} unavailable. Check subdivision level and UVs.")
                # In 2026.001 the SDK create_* functions can return without a usable map.
                zbc.press(create)
                if not zbc.exists(clone) or not zbc.is_enabled(clone):
                    raise RuntimeError("No map available after generation. Check UVs and subdivision level.")
                return {
                    "generated": map_type,
                    "resolution": resolution,
                    "filepath": filepath,
                }

            return self._with_subtool(subtool_index, _gen)
        return {"generated": map_type, "resolution": resolution, "filepath": filepath}

    def _handle_list_materials(self, search: Optional[str] = None) -> Dict[str, Any]:
        materials = self._scan_presets(["ZData\\Materials", "ZMaterials"], ".zmt", search=search)
        return {"materials": materials, "count": len(materials)}

    def _handle_enable_polypaint(self, subtool_index: Optional[int] = None, **kwargs) -> Dict[str, Any]:
        if ZBRUSH_AVAILABLE:
            return self._with_subtool(
                subtool_index,
                lambda: (zbc.set("Tool:Polypaint:Colorize", 1), {"enabled": True})[1],
            )
        return {"enabled": True}

    def _handle_disable_polypaint(self, subtool_index: Optional[int] = None, **kwargs) -> Dict[str, Any]:
        if ZBRUSH_AVAILABLE:
            return self._with_subtool(
                subtool_index,
                lambda: (zbc.set("Tool:Polypaint:Colorize", 0), {"disabled": True})[1],
            )
        return {"disabled": True}

    def _handle_polypaint_from_texture(self, subtool_index: Optional[int] = None, **kwargs) -> Dict[str, Any]:
        if ZBRUSH_AVAILABLE:
            return self._with_subtool(
                subtool_index,
                lambda: (
                    zbc.press("Tool:Polypaint:Polypaint From Texture"),
                    {"converted": True},
                )[1],
            )
        return {"converted": True}

    def _handle_texture_from_polypaint(self, subtool_index: Optional[int] = None, **kwargs) -> Dict[str, Any]:
        if ZBRUSH_AVAILABLE:
            return self._with_subtool(
                subtool_index,
                lambda: (zbc.press("Tool:Texture Map:New From Polypaint"), {"converted": True})[1],
            )
        return {"converted": True}

    def _handle_set_main_color(self, color: Dict, **kwargs) -> Dict[str, Any]:
        r, g, b = self._color_to_255(color)
        if ZBRUSH_AVAILABLE:
            zbc.set_color(r, g, b)
        return {"set": True, "rgb": [r, g, b]}

    def _handle_set_secondary_color(self, color: Dict, **kwargs) -> Dict[str, Any]:
        raise NotImplementedError("ZBrush SDK does not expose a separate secondary color setter")

    def _handle_swap_colors(self) -> Dict[str, Any]:
        if ZBRUSH_AVAILABLE:
            zbc.press("Color:SwitchColor")
        return {"swapped": True}

    # =========================================================================
    # Multi Map Exporter Settings
    # =========================================================================

    def _handle_get_mme_settings(self) -> Dict[str, Any]:
        if not ZBRUSH_AVAILABLE:
            return {k: 0 for k in _MME_PATHS}
        settings: Dict[str, Any] = {}
        for key, path in _MME_PATHS.items():
            try:
                if zbc.exists(path):
                    settings[key] = zbc.get(path)
                else:
                    settings[key] = None
            except Exception:
                settings[key] = None
        return settings

    def _handle_set_mme_settings(self, settings: Dict[str, Any]) -> Dict[str, Any]:
        unknown = [k for k in settings if k not in _MME_PATHS]
        if unknown:
            raise ValueError(
                f"Unknown MME setting(s): {unknown}. Valid keys: {sorted(_MME_PATHS)}"
            )
        if ZBRUSH_AVAILABLE:
            for key, val in settings.items():
                path = _MME_PATHS[key]
                if not zbc.exists(path):
                    raise ValueError(f"MME UI path does not exist: {path}")
                num_val = float(int(val)) if isinstance(val, bool) else float(val)
                zbc.set(path, num_val)
        return self._handle_get_mme_settings()

    # =========================================================================
    # Render Handlers
    # =========================================================================

    def _handle_render_bpr(
        self,
        subsample: Optional[int] = None,
        shadows: Optional[bool] = None,
        ao: Optional[bool] = None,
        sss: Optional[bool] = None,
        **kwargs,
    ) -> Dict[str, Any]:
        if ZBRUSH_AVAILABLE:
            if subsample is not None and zbc.exists("Render:BPR RenderPass:SPix"):
                zbc.set("Render:BPR RenderPass:SPix", subsample)
            if shadows is not None and zbc.exists("Render:Render Properties:Shadows"):
                zbc.set("Render:Render Properties:Shadows", 1 if shadows else 0)
            if ao is not None and zbc.exists("Render:Render Properties:AO"):
                zbc.set("Render:Render Properties:AO", 1 if ao else 0)
            if sss is not None and zbc.exists("Render:Render Properties:SSS"):
                zbc.set("Render:Render Properties:SSS", 1 if sss else 0)
            zbc.press("Render:BPR")
        return {"rendered": True}

    def _handle_export_viewport(
        self,
        filepath: str,
        render_bpr: bool = False,
        **kwargs,
    ) -> Dict[str, Any]:
        parent = os.path.dirname(os.path.abspath(filepath))
        if parent:
            os.makedirs(parent, exist_ok=True)
        if ZBRUSH_AVAILABLE:
            if render_bpr:
                zbc.press("Render:BPR")
            zbc.set_next_filename(filepath)
            zbc.press("Document:Export")
            return {
                "exported": filepath,
                "width": int(zbc.get("Document:Width")),
                "height": int(zbc.get("Document:Height")),
            }
        return {"exported": filepath, "width": 2048, "height": 2048}

    def _handle_capture_viewport(
        self,
        filepath: str,
        max_size: int = 800,
        render_bpr: bool = False,
        **kwargs,
    ) -> Dict[str, Any]:
        parent = os.path.dirname(os.path.abspath(filepath))
        if parent:
            os.makedirs(parent, exist_ok=True)
        if ZBRUSH_AVAILABLE:
            if render_bpr:
                zbc.press("Render:BPR")
            zbc.set_next_filename(filepath)
            zbc.press("Document:Export")
            return {
                "success": True,
                "filepath": filepath,
                "width": int(zbc.get("Document:Width")),
                "height": int(zbc.get("Document:Height")),
            }
        return {"success": True, "filepath": filepath, "width": max_size, "height": max_size}

    def _checked_copy(self):
        before = zbc.get_subtool_count()
        existing = {zbc.get_subtool_id(-1, n) for n in range(before)}
        if len(existing) != before:
            raise RuntimeError("Cannot verify source identities")
        zbc.press("Tool:SubTool:Duplicate")
        index = zbc.get_active_subtool_index()
        if zbc.get_subtool_count() != before+1 or zbc.get_subtool_id() in existing:
            raise RuntimeError("Could not verify duplicate selection, stopping before import")
        return index

    def _mesh_transfer(self, mode, filepath=None, subtool_index=None, positions=None,
                       indices=None, duplicate=True, topology=None, source_state=None, subtool_id=None):
        if subtool_id is not None:
            resolved = self._resolve(subtool_id)
            if subtool_index is not None and subtool_index != resolved:
                raise ValueError("ID and index disagree")
            subtool_index = resolved
        if mode not in ("append", "update", "positions", "mask", "read", "groups"):
            raise ValueError("Unknown mesh operation")
        if type(duplicate) is not bool:
            raise ValueError("Expected boolean duplicate flag")
        if mode in ("mask", "positions") and not topology:
            raise ValueError("A topology token is required")
        original_id = zbc.get_subtool_id()
        keep = False
        try:
            if subtool_index is not None:
                self._select_checked(subtool_index)
            with tempfile.TemporaryDirectory(prefix="zink-") as folder:
                base = os.path.join(folder, "base.obj")
                incoming = os.path.join(folder, "edit.obj")
                if mode != "append":
                    levels = self._handle_set_subdiv(1)
                    try:
                        if levels["current_sdiv"] != 1:
                            raise RuntimeError("Base subdivision unavailable")
                        self._handle_export_mesh(base)
                        counts = [int(zbc.query_mesh3d(k)[0]) for k in (0, 1)]
                    finally:
                        restored = self._handle_set_subdiv(levels["previous_sdiv"])
                        if restored["current_sdiv"] != levels["previous_sdiv"]:
                            raise RuntimeError("Cannot restore original subdivision")
                    points, meta = _obj(base)
                    if counts != [meta["vertices"], meta["faces"]]:
                        raise ValueError("Incomplete export. Check visibility and OBJ export options")
                    identity = zbc.get_subtool_id()
                    state_hash = hashlib.sha256(f"{os.getpid()}:{identity}:{meta['topology']}".encode())
                    import struct
                    for point in points:
                        state_hash.update(struct.pack("<3d", *point))
                    meta.update(source_state=state_hash.hexdigest(), source_id=identity)
                    if source_state is not None and source_state != meta["source_state"]:
                        raise ValueError("Source changed. Read the mesh again before editing")
                    if mode in ("positions", "update") and not duplicate and not source_state:
                        raise ValueError("In-place edits require source_state from get_mesh_data")
                    if topology is not None and meta["topology"] != topology:
                        raise ValueError("Stale topology token")
                if mode in ("read", "groups"):
                    if mode == "read":
                        if not os.path.isabs(filepath):
                            raise ValueError("Expected absolute mesh output path")
                        if filepath.lower().endswith(".npz"):
                            _write_npz(filepath, points, base)
                        elif filepath.lower().endswith(".obj"):
                            import shutil
                            with open(base, "rb") as src, open(filepath, "xb") as out:
                                shutil.copyfileobj(src, out)
                        else:
                            raise ValueError("Expected OBJ or NPZ output")
                        meta["filepath"] = filepath
                    return meta
                if mode in ("append", "update"):
                    incoming = filepath
                    new, details = _obj(incoming)
                    if mode == "update":
                        if details["topology"] != meta["topology"]:
                            raise ValueError("Face order, winding or point count differs")
                        incoming = os.path.join(folder, "edit.obj")
                        _rewrite_obj(base, incoming, dict(enumerate(new)))
                    else:
                        meta = details
                if mode == "positions":
                    if not positions:
                        raise ValueError("No positions supplied")
                    changes = {}
                    for row in positions:
                        i = row["index"]
                        if type(i) is not int or not 0 <= i < len(points) or i in changes:
                            raise ValueError("Invalid or repeated vertex index")
                        changes[i] = _xyz(row["xyz"])
                    _rewrite_obj(base, incoming, changes)
                if mode == "mask":
                    if not indices or any(type(i) is not int or not 0 <= i < len(points) for i in indices):
                        raise ValueError("Invalid or empty vertex selection")
                copied = duplicate or mode in ("append", "mask")
                if copied:
                    self._checked_copy()
                target = zbc.get_active_subtool_index()
                state = self._handle_set_subdiv(1)
                try:
                    if state["current_sdiv"] != 1:
                        raise RuntimeError("Cannot select base subdivision")
                    if mode == "append" and state["max_sdiv"] > 1:
                        zbc.press("Tool:Geometry:Del Higher")
                        if self._handle_set_subdiv(1)["max_sdiv"] != 1:
                            raise RuntimeError("Duplicate still has upper levels")
                    if mode == "mask":
                        template = os.path.join(folder, "base.GoZ")
                        incoming = os.path.join(folder, "masked.GoZ")
                        zbc.set_next_filename(template)
                        zbc.press("Tool:Export")
                        with open(template, "rb") as src, open(incoming, "xb") as out:
                            out.write(_goz_mask(src.read(), len(points), indices))
                    zbc.set_next_filename(incoming)
                    zbc.press("Tool:Import")
                    if zbc.get_active_subtool_index() != target:
                        raise RuntimeError("Import changed active subtool unexpectedly")
                    if int(zbc.query_mesh3d(0)[0]) != meta["vertices"] or int(zbc.query_mesh3d(1)[0]) != meta["faces"]:
                        raise RuntimeError("Imported counts differ. Inspect the target before retrying")
                    if mode == "mask":
                        verify = os.path.join(folder, "verify.GoZ")
                        zbc.set_next_filename(verify)
                        zbc.press("Tool:Export")
                        with open(verify, "rb") as stream:
                            _goz_mask(stream.read(), len(points), indices, verify=True)
                    if mode in ("update", "positions", "append"):
                        check = os.path.join(folder, "check.obj")
                        self._handle_export_mesh(check)
                        actual, after = _obj(check)
                        expected = new if mode != "positions" else (changes.get(i, p) for i, p in enumerate(points))
                        if (mode != "append" and after["topology"] != meta["topology"]) or len(actual) != meta["vertices"] or any(
                            not math.isclose(x, y, rel_tol=1e-5, abs_tol=1e-6)
                            for a, b in zip(actual, expected) for x, y in zip(a, b)
                        ):
                            raise RuntimeError("Position or topology verification failed")
                finally:
                    if mode != "append" and zbc.get_active_subtool_index() == target:
                        restored = self._handle_set_subdiv(state["previous_sdiv"])
                        if restored["max_sdiv"] != state["max_sdiv"] or restored["current_sdiv"] != state["previous_sdiv"]:
                            raise RuntimeError("Subdivision stack changed during import")
                keep = True
                return dict(meta, subtool_index=target, subtool_id=zbc.get_subtool_id(), duplicated=copied, mode=mode,
                            verification="mask" if mode == "mask" else "positions")
        finally:
            if not keep and zbc.get_subtool_id() != original_id:
                for n in range(zbc.get_subtool_count()):
                    if zbc.get_subtool_id(-1, n) == original_id:
                        self._select_checked(n)
                        break

    def _capture_views(self, directory, views):
        if not views or len(set(views)) != len(views) or any(v not in _CAMERA_VIEWS for v in views):
            raise ValueError("Expected unique standard view names")
        if not os.path.isabs(directory):
            raise ValueError("Expected absolute output directory")
        os.makedirs(directory, exist_ok=False)
        previous = zbc.get_transform()
        paths = []
        try:
            for view in views:
                self._handle_set_camera_view(view)
                path = os.path.join(directory, view+".png")
                self._handle_export_viewport(path)
                if not os.path.getsize(path):
                    raise RuntimeError("Missing viewport output: "+path)
                paths.append(path)
        finally:
            zbc.set_transform(*previous[:9])
        return {"files": paths}

    def _batch_commands(self, commands, deadline=None, validate_only=False):
        import inspect
        allowed = {"get_mesh_info", "get_active_subtool", "list_subtools", "select_subtool",
                   "duplicate_subtool", "set_subdiv", "set_subtool_visibility", "get_transform",
                   "set_camera_view", "clear_mask", "invert_mask", "mesh_transfer"}
        if not 1 <= len(commands) <= 32:
            raise ValueError("Expected 1-32 steps")
        commands = [dict(item) for item in commands]
        for item in commands:
            name = item["action"]
            if name in ("import_mesh", "append_mesh", "update_mesh"):
                mode = "update" if name == "update_mesh" else "append"
                item["params"] = dict(item.get("params", {}), mode=mode)
                item["action"] = name = "mesh_transfer"
            if name not in allowed:
                raise ValueError("Unsupported batch action: "+name)
            params = item.get("params", {})
            if name == "mesh_transfer":
                mode = params.get("mode")
                if mode not in ("read", "groups", "positions", "mask", "append", "update"):
                    raise ValueError("Invalid mesh operation")
                if mode in ("read", "append", "update") and not params.get("filepath"):
                    raise ValueError("Missing filepath")
            if name == "duplicate_subtool" and params.get("new_name"):
                raise ValueError("Batch duplication does not support renaming")
            inspect.signature(self._handlers[name]).bind(**params)
        if validate_only:
            return {"valid": True, "actions": [c["action"] for c in commands],
                    "scope": "Signatures only. Scene state and files unchecked. No rollback."}
        results = []
        for item in commands:
            start = time.monotonic()
            name = item["action"]
            try:
                if deadline is not None and start >= deadline:
                    raise TimeoutError("Batch expired before step")
                if name == "duplicate_subtool":
                    args = item.get("params", {})
                    if args.get("source_index") is not None:
                        self._select_checked(args["source_index"])
                    value = {"index": self._checked_copy()}
                else:
                    value = self._handlers[name](**item.get("params", {}))
                if name == "set_subdiv":
                    requested = item["params"]["level"]
                    if value["current_sdiv"] != (value["max_sdiv"] if requested == -1 else requested):
                        raise RuntimeError("Requested subdivision unavailable")
                if value.get("success") is False or value.get("error"):
                    raise RuntimeError(str(value))
                results.append({"action": name, "result": value,
                                "ms": round((time.monotonic()-start)*1000, 3)})
            except Exception as exc:
                return {"success": False, "failed_index": len(results), "error": str(exc),
                        "results": results}
        return {"success": True, "results": results}


    def _handle_export_mesh(
        self,
        filepath: str,
        format: str = "obj",
        subtool_index: Optional[int] = None,
        subdiv_level: Optional[int] = None,
        export_all: bool = False,
        overwrite: bool = False,
        **kwargs,
    ) -> Dict[str, Any]:
        fmt = str(format).lower()
        format_map = {
            "obj": "Tool:Export",
            "fbx": "ZPlugin:FBX ExportImport:Export",
            "stl": "ZPlugin:3D Print Hub:Export to STL",
        }
        if fmt not in format_map:
            raise ValueError(
                f"Unsupported export format '{format}'. Supported formats: {sorted(format_map)}"
            )

        if not ZBRUSH_AVAILABLE:
            return {
                "exported": filepath,
                "exists": False,
                "file_size": 0,
                "subdiv_exported": subdiv_level,
            }

        parent = os.path.dirname(os.path.abspath(filepath))
        if parent:
            os.makedirs(parent, exist_ok=True)

        before = os.stat(filepath) if os.path.isfile(filepath) else None
        if before and not overwrite:
            raise FileExistsError(f"Destination exists: {filepath}")
        prev_subtool = zbc.get_active_subtool_index()
        prev_sdiv: Optional[int] = None
        target_sdiv: Optional[int] = None
        try:
            if subtool_index is not None and subtool_index != prev_subtool:
                self._select_checked(subtool_index)

            if subdiv_level is not None and zbc.exists("Tool:Geometry:SDiv"):
                prev_sdiv = int(zbc.get("Tool:Geometry:SDiv"))
                max_sdiv = int(zbc.get_max("Tool:Geometry:SDiv"))
                target_sdiv = (
                    max_sdiv
                    if int(subdiv_level) == -1
                    else max(1, min(int(subdiv_level), max_sdiv))
                )
                if target_sdiv != prev_sdiv:
                    zbc.set("Tool:Geometry:SDiv", target_sdiv)
            elif zbc.exists("Tool:Geometry:SDiv"):
                target_sdiv = int(zbc.get("Tool:Geometry:SDiv"))

            if fmt == "fbx":
                if export_all and zbc.exists("ZPlugin:FBX ExportImport:All"):
                    zbc.set("ZPlugin:FBX ExportImport:All", 1)
                elif not export_all and zbc.exists("ZPlugin:FBX ExportImport:Selected"):
                    zbc.set("ZPlugin:FBX ExportImport:Selected", 1)

            zbc.set_next_filename(filepath)
            zbc.press(format_map[fmt])
        finally:
            if prev_sdiv is not None and zbc.exists("Tool:Geometry:SDiv"):
                try:
                    if int(zbc.get("Tool:Geometry:SDiv")) != prev_sdiv:
                        zbc.set("Tool:Geometry:SDiv", prev_sdiv)
                except Exception:
                    pass
            if subtool_index is not None and subtool_index != prev_subtool:
                try:
                    self._select_checked(prev_subtool)
                except Exception:
                    pass

        if not os.path.isfile(filepath):
            raise RuntimeError(f"Export produced no file at {filepath}")
        after = os.stat(filepath)
        if not after.st_size or (before and (before.st_mtime_ns, before.st_size) == (after.st_mtime_ns, after.st_size)):
            raise RuntimeError(f"Export produced an empty or unchanged file at {filepath}")
        return {
            "exported": filepath,
            "exists": True,
            "file_size": after.st_size,
            "subdiv_exported": target_sdiv,
        }

    def _handle_quick_save_image(self, filename: Optional[str] = None, **kwargs) -> Dict[str, Any]:
        if ZBRUSH_AVAILABLE:
            if filename:
                zbc.set_next_filename(filename)
            zbc.press("Document:Export")
        return {"saved": filename or "quick_save"}

    def _handle_set_render_size(self, width: int, height: int, **kwargs) -> Dict[str, Any]:
        if ZBRUSH_AVAILABLE:
            zbc.set("Document:Width", width)
            zbc.set("Document:Height", height)
            zbc.press("Document:Resize")
        return {"width": width, "height": height}

    def _handle_set_render_settings(
        self,
        shadows: Optional[bool] = None,
        ao: Optional[bool] = None,
        sss: Optional[bool] = None,
        wax: Optional[bool] = None,
        **kwargs,
    ) -> Dict[str, Any]:
        if ZBRUSH_AVAILABLE:
            mapping = (
                (shadows, "Render:Render Properties:Shadows"),
                (ao, "Render:Render Properties:AO"),
                (sss, "Render:Render Properties:SSS"),
                (wax, "Render:Render Properties:WaxPreview"),
            )
            for val, path in mapping:
                if val is not None and zbc.exists(path):
                    zbc.set(path, 1 if val else 0)
        return {"updated": True}

    def _handle_render_turntable_frame(
        self,
        angle: float,
        filepath: str,
        render_bpr: bool = True,
        **kwargs,
    ) -> Dict[str, Any]:
        parent = os.path.dirname(os.path.abspath(filepath))
        if parent:
            os.makedirs(parent, exist_ok=True)
        if ZBRUSH_AVAILABLE:
            t = zbc.get_transform()
            try:
                zbc.set_transform(t[0], t[1], t[2], t[3], t[4], t[5], t[6], t[7] + angle, t[8])
                if render_bpr:
                    zbc.press("Render:BPR")
                zbc.set_next_filename(filepath)
                zbc.press("Document:Export")
            finally:
                zbc.set_transform(*t)
        return {"rendered": filepath}

    def _handle_export_depth_map(self, filepath: str, **kwargs) -> Dict[str, Any]:
        raise NotImplementedError("Handler 'export_depth_map' is not implemented for ZBrush 2026")

    # =========================================================================
    # Timeline Handlers
    # =========================================================================

    def _handle_get_timeline_info(self) -> Dict[str, Any]:
        norm = float(zbc.get_timeline_time())
        return {
            "normalized_time": norm,
            "current_frame": int(round(norm * 100.0)),
            "frame_unit": "percent",
            "keyframe_count": int(zbc.get_keyframes_count()),
        }

    def _handle_set_timeline_frame(self, frame: int, **kwargs) -> Dict[str, Any]:
        norm = max(0.0, min(1.0, float(frame) / 100.0))
        if ZBRUSH_AVAILABLE:
            zbc.set_timeline_time(norm)
        return {"frame": frame, "normalized_time": norm}

    def _handle_create_keyframe(
        self, frame: Optional[int] = None, subtool_index: Optional[int] = None, **kwargs
    ) -> Dict[str, Any]:
        norm = None if frame is None else max(0.0, min(1.0, float(frame) / 100.0))
        self._with_subtool(subtool_index, lambda: zbc.new_keyframe(norm))
        return {"created": True, "frame": frame}

    def _handle_delete_keyframe(
        self, frame: int, subtool_index: Optional[int] = None, **kwargs
    ) -> Dict[str, Any]:
        self._with_subtool(subtool_index, lambda: zbc.delete_keyframe(frame))
        return {"deleted": frame}

    def _handle_render_turntable(
        self,
        output_dir: str,
        frames: int = 36,
        format: str = "png",
        render_bpr: bool = True,
        **kwargs,
    ) -> Dict[str, Any]:
        os.makedirs(output_dir, exist_ok=True)
        if format not in ("png", "jpg") or not 4 <= frames <= 360:
            raise ValueError("Choose PNG or JPG and 4 to 360 frames")
        files = [os.path.join(output_dir, f"frame_{i:04d}.{format}") for i in range(frames)]
        if any(os.path.exists(path) for path in files):
            raise FileExistsError("Turntable frames already exist. Choose a new output directory.")
        if ZBRUSH_AVAILABLE:
            t0 = zbc.get_transform()
            try:
                for i in range(frames):
                    angle = (360.0 * i) / frames
                    zbc.set_transform(
                        t0[0], t0[1], t0[2],
                        t0[3], t0[4], t0[5],
                        t0[6], t0[7] + angle, t0[8],
                    )
                    if render_bpr:
                        zbc.press("Render:BPR")
                    out_path = files[i]
                    zbc.set_next_filename(out_path)
                    zbc.press("Document:Export")
                    if not os.path.isfile(out_path) or not os.path.getsize(out_path):
                        raise RuntimeError(f"Missing or empty frame {i}. Earlier frames remain in {output_dir}.")
            finally:
                zbc.set_transform(*t0)
        return {"frames_rendered": len(files), "output_dir": output_dir, "files": files}

    def _handle_play_timeline(self) -> Dict[str, Any]:
        if ZBRUSH_AVAILABLE:
            zbc.press("Movie:Timeline:Show")
        return {"playing": True}

    def _handle_stop_timeline(self) -> Dict[str, Any]:
        return {"stopped": True}

    def _handle_goto_first_frame(self) -> Dict[str, Any]:
        if ZBRUSH_AVAILABLE:
            zbc.set_timeline_time(0.0)
        return {"frame": 0}

    def _handle_goto_last_frame(self) -> Dict[str, Any]:
        if ZBRUSH_AVAILABLE:
            zbc.set_timeline_time(1.0)
        return {"frame": 100}

    def _handle_next_frame(self) -> Dict[str, Any]:
        if ZBRUSH_AVAILABLE:
            t = min(1.0, float(zbc.get_timeline_time()) + 0.01)
            zbc.set_timeline_time(t)
            return {"frame": int(round(t * 100.0))}
        return {"frame": 1}

    def _handle_previous_frame(self) -> Dict[str, Any]:
        if ZBRUSH_AVAILABLE:
            t = max(0.0, float(zbc.get_timeline_time()) - 0.01)
            zbc.set_timeline_time(t)
            return {"frame": int(round(t * 100.0))}
        return {"frame": 0}

    def _handle_set_timeline_range(self, start: int, end: int, **kwargs) -> Dict[str, Any]:
        raise NotImplementedError("ZBrush timeline uses normalized 0.0-1.0 time without fixed range")

    def _handle_list_keyframes(self, **kwargs) -> Dict[str, Any]:
        if ZBRUSH_AVAILABLE:
            cnt = int(zbc.get_keyframes_count())
            kfs = [float(zbc.get_keyframe_time(i)) for i in range(cnt)]
            return {"keyframes": kfs}
        return {"keyframes": []}

    # =========================================================================
    # Batch Handlers
    # =========================================================================

    def _resolve_batch_indices(
        self,
        subtool_indices: Optional[List[int]] = None,
        skip_hidden: bool = True,
    ) -> List[int]:
        count = zbc.get_subtool_count()
        indices = list(range(count)) if subtool_indices is None else subtool_indices
        if any(type(i) is not int or not 0 <= i < count for i in indices):
            raise IndexError("Batch contains invalid subtool indices")
        if len(set(indices)) != len(indices):
            raise ValueError("Duplicate batch indices would repeat an operation")
        if not skip_hidden:
            return indices
        # Resolve all visibility flags before making any changes.
        return [i for i in indices if zbc.get_subtool_status(i) & 0x01]

    def _run_batch(
        self,
        subtool_indices: Optional[List[int]],
        skip_hidden: bool,
        op: Callable[[int], Dict[str, Any]],
        use_freeze: bool = False,
    ) -> Dict[str, Any]:
        if not ZBRUSH_AVAILABLE:
            return {"total": 0, "succeeded": 0, "failed": 0, "results": []}

        def _exec() -> Dict[str, Any]:
            prev = zbc.get_active_subtool_index()
            indices = self._resolve_batch_indices(subtool_indices, skip_hidden)
            results: List[Dict[str, Any]] = []
            succeeded = 0
            failed = 0
            try:
                for idx in indices:
                    try:
                        self._select_checked(idx)
                        res = op(idx)
                        ok = res.pop("success", True)
                        results.append({"index": idx, "success": ok, **res})
                        if ok:
                            succeeded += 1
                        else:
                            failed += 1
                    except Exception as e:
                        failed += 1
                        results.append({"index": idx, "success": False, "error": str(e)})
            finally:
                try:
                    self._select_checked(prev)
                except Exception:
                    pass
            return {
                "total": len(indices),
                "succeeded": succeeded,
                "failed": failed,
                "results": results,
            }

        return self._freeze(_exec) if use_freeze else _exec()

    def _handle_batch_decimate(
        self,
        subtool_indices: Optional[List[int]] = None,
        target_percentage: float = 50.0,
        keep_uvs: bool = True,
        skip_hidden: bool = True,
        **kwargs,
    ) -> Dict[str, Any]:
        return self._run_batch(
            subtool_indices,
            skip_hidden,
            lambda idx: self._handle_decimate(
                subtool_index=None, target_percentage=target_percentage, keep_uvs=keep_uvs
            ),
        )

    def _handle_batch_export(
        self,
        output_dir: str,
        format: str = "obj",
        subtool_indices: Optional[List[int]] = None,
        skip_hidden: bool = True,
        name_prefix: str = "",
        overwrite: bool = False,
        subdiv_level: Optional[int] = None,
        **kwargs,
    ) -> Dict[str, Any]:
        os.makedirs(output_dir, exist_ok=True)

        if any(c in name_prefix for c in "/\\:"):
            raise ValueError("name_prefix must not contain path separators or drive letters")
        used_names = set()

        def _export_one(idx: int) -> Dict[str, Any]:
            raw_name = self._get_current_subtool_name(idx)
            safe_name = "".join(c if c.isalnum() or c in "-_." else "_" for c in raw_name)
            stem = f"{name_prefix}{safe_name}" or f"subtool_{idx}"
            filename = f"{stem}.{format}"
            suffix = 2
            while filename.casefold() in used_names:
                filename = f"{stem}_{suffix}.{format}"
                suffix += 1
            used_names.add(filename.casefold())
            out_path = os.path.join(output_dir, filename)
            res = self._handle_export_mesh(
                filepath=out_path,
                overwrite=overwrite,
                format=format,
                subtool_index=None,
                subdiv_level=subdiv_level,
            )
            return {"name": raw_name, "success": res.get("exists", False), **res}

        return self._run_batch(subtool_indices, skip_hidden, _export_one)

    def _handle_batch_subdivide(
        self,
        subtool_indices: Optional[List[int]] = None,
        levels: int = 1,
        skip_hidden: bool = True,
        **kwargs,
    ) -> Dict[str, Any]:
        return self._run_batch(
            subtool_indices,
            skip_hidden,
            lambda idx: self._handle_subdivide(subtool_index=None, levels=levels),
            use_freeze=True,
        )

    def _handle_batch_apply_material(
        self,
        material_name: str,
        subtool_indices: Optional[List[int]] = None,
        skip_hidden: bool = True,
        **kwargs,
    ) -> Dict[str, Any]:
        return self._run_batch(
            subtool_indices,
            skip_hidden,
            lambda idx: self._handle_apply_material(
                material_name=material_name, subtool_index=None
            ),
            use_freeze=True,
        )

    def _handle_batch_rename(self, **kwargs) -> Dict[str, Any]:
        raise NotImplementedError("Batch rename of individual subtools is not exposed by ZBrush SDK")

    def _handle_batch_visibility(
        self,
        subtool_indices: Optional[List[int]] = None,
        visible: bool = True,
        **kwargs,
    ) -> Dict[str, Any]:
        if not ZBRUSH_AVAILABLE:
            return {"total": 0, "succeeded": 0, "failed": 0, "results": []}

        def _vis() -> Dict[str, Any]:
            indices = self._resolve_batch_indices(subtool_indices, skip_hidden=False)
            results = []
            succeeded = 0
            failed = 0
            for idx in indices:
                try:
                    status = zbc.get_subtool_status(idx)
                    new_status = (status | 0x01) if visible else (status & ~0x01)
                    zbc.set_subtool_status(idx, new_status)
                    succeeded += 1
                    results.append({"index": idx, "visible": visible, "success": True})
                except Exception as e:
                    failed += 1
                    results.append({"index": idx, "success": False, "error": str(e)})
            return {
                "total": len(indices),
                "succeeded": succeeded,
                "failed": failed,
                "results": results,
            }

        return self._freeze(_vis)

    def _handle_batch_dynamesh(
        self,
        resolution: int = 128,
        subtool_indices: Optional[List[int]] = None,
        skip_hidden: bool = True,
        **kwargs,
    ) -> Dict[str, Any]:
        return self._run_batch(
            subtool_indices,
            skip_hidden,
            lambda idx: self._handle_dynamesh(subtool_index=None, resolution=resolution),
        )

    def _handle_batch_zremesher(
        self,
        target_poly_count: float = 5.0,
        subtool_indices: Optional[List[int]] = None,
        skip_hidden: bool = True,
        **kwargs,
    ) -> Dict[str, Any]:
        return self._run_batch(
            subtool_indices,
            skip_hidden,
            lambda idx: self._handle_zremesher(
                subtool_index=None, target_poly_count=target_poly_count
            ),
        )

    def _handle_batch_mirror(
        self,
        axis: str = "x",
        merge: bool = True,
        subtool_indices: Optional[List[int]] = None,
        skip_hidden: bool = True,
        **kwargs,
    ) -> Dict[str, Any]:
        return self._run_batch(
            subtool_indices,
            skip_hidden,
            lambda idx: self._handle_mirror(axis=axis, merge=merge, subtool_index=None),
        )

    def _handle_process_files(self, **kwargs) -> Dict[str, Any]:
        raise NotImplementedError("Handler 'process_files' is not implemented")


# =============================================================================
# Plugin Entry Point
# =============================================================================

def start_bridge() -> ZBrushMCPBridge:
    """Start the MCP bridge server, stopping any previous instance first."""
    prev = getattr(sys, "_zbrush_mcp_bridge", None)
    if prev is not None:
        try:
            prev.stop()
        except Exception:
            pass

    host = os.environ.get("ZBRUSH_MCP_HOST", "localhost")
    port = int(os.environ.get("ZBRUSH_MCP_PORT", "9877"))

    bridge = ZBrushMCPBridge(host=host, port=port)
    bridge.start()
    sys._zbrush_mcp_bridge = bridge

    return bridge


if __name__ == "__main__" or (ZBRUSH_AVAILABLE and __name__ != "zbrush_mcp_batch"):
    _bridge = start_bridge()
