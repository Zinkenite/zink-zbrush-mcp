"""Win32 dialog automation helper scoped to a specific ZBrush process ID."""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wintypes
import os
import re
import threading
import time
from typing import Any, Dict, List, Optional, Set, Tuple

_WM_SETTEXT = 0x000C
_WM_KEYDOWN = 0x0100
_WM_KEYUP = 0x0101
_BM_CLICK = 0x00F5
_VK_RETURN = 0x0D
_IDOK = 1
_IDYES = 6
_SMTO_ABORTIFHUNG = 0x0002
_MSG_TIMEOUT_MS = 2000

_OVERWRITE_KEYWORDS = ("replace", "overwrite", "already exist", "remplacer", "existe déjà")
_SAVE_TITLES = {"save", "save as", "save file", "please save file", "export",
                "please enter file name to save maps",
                "export file", "enregistrer", "enregistrer sous", "exporter"}


def _is_save_title(title: str, kind: str = "maps") -> bool:
    title = title.casefold().strip().rstrip(".…").strip()
    if title == "please save file":
        return kind == "fbx"
    if title == "please enter file name to save maps":
        return kind == "maps"
    return title in _SAVE_TITLES


if os.name == "nt":
    _user32 = ctypes.windll.user32
    _WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    _user32.EnumWindows.argtypes = [_WNDENUMPROC, wintypes.LPARAM]
    _user32.EnumWindows.restype = wintypes.BOOL

    _user32.EnumChildWindows.argtypes = [wintypes.HWND, _WNDENUMPROC, wintypes.LPARAM]
    _user32.EnumChildWindows.restype = wintypes.BOOL

    _user32.IsWindowVisible.argtypes = [wintypes.HWND]
    _user32.IsWindowVisible.restype = wintypes.BOOL

    _user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    _user32.GetWindowThreadProcessId.restype = wintypes.DWORD

    _user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    _user32.GetClassNameW.restype = ctypes.c_int

    _user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    _user32.GetWindowTextW.restype = ctypes.c_int

    _user32.FindWindowExW.argtypes = [
        wintypes.HWND,
        wintypes.HWND,
        wintypes.LPCWSTR,
        wintypes.LPCWSTR,
    ]
    _user32.FindWindowExW.restype = wintypes.HWND

    _user32.GetDlgItem.argtypes = [wintypes.HWND, ctypes.c_int]
    _user32.GetDlgItem.restype = wintypes.HWND
    _user32.GetDlgCtrlID.argtypes = [wintypes.HWND]
    _user32.GetDlgCtrlID.restype = ctypes.c_int
    _user32.GetParent.argtypes = [wintypes.HWND]
    _user32.GetParent.restype = wintypes.HWND

    _user32.SendMessageTimeoutW.argtypes = [
        wintypes.HWND,
        wintypes.UINT,
        wintypes.WPARAM,
        ctypes.c_void_p,
        wintypes.UINT,
        wintypes.UINT,
        ctypes.POINTER(ctypes.c_size_t),
    ]
    _user32.SendMessageTimeoutW.restype = ctypes.c_ssize_t

    _user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    _user32.PostMessageW.restype = wintypes.BOOL

    _user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
    _user32.GetWindowRect.restype = wintypes.BOOL
else:
    _user32 = None


def _get_class_name(hwnd: int) -> str:
    buf = ctypes.create_unicode_buffer(256)
    _user32.GetClassNameW(hwnd, buf, 256)
    return buf.value


def _get_window_text(hwnd: int) -> str:
    buf = ctypes.create_unicode_buffer(512)
    _user32.GetWindowTextW(hwnd, buf, 512)
    return buf.value


def _send_msg_timeout(hwnd: int, msg: int, wparam: int, lparam: int) -> bool:
    result = ctypes.c_size_t(0)
    ok = _user32.SendMessageTimeoutW(
        hwnd,
        msg,
        wparam,
        lparam,
        _SMTO_ABORTIFHUNG,
        _MSG_TIMEOUT_MS,
        ctypes.byref(result),
    )
    return bool(ok) and (msg != _WM_SETTEXT or bool(result.value))


def _find_zbrush_dialogs(zbrush_pid: int) -> List[int]:
    """Return visible top-level #32770 dialog HWNDs owned by zbrush_pid."""
    matches: List[int] = []

    def _callback(hwnd, _lparam):
        if _user32.IsWindowVisible(hwnd):
            pid = wintypes.DWORD(0)
            _user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            if pid.value == zbrush_pid and _get_class_name(hwnd) == "#32770":
                matches.append(int(hwnd))
        return True

    cb = _WNDENUMPROC(_callback)
    _user32.EnumWindows(cb, 0)
    return matches


def _find_zbrush_main_window(zbrush_pid: int) -> int:
    """Return the largest visible non-dialog top-level window HWND owned by zbrush_pid."""
    best_hwnd = 0
    best_area = 0

    def _callback(hwnd, _lparam):
        nonlocal best_hwnd, best_area
        if _user32.IsWindowVisible(hwnd):
            pid = wintypes.DWORD(0)
            _user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            if pid.value == zbrush_pid and _get_class_name(hwnd) != "#32770":
                rect = wintypes.RECT()
                if _user32.GetWindowRect(hwnd, ctypes.byref(rect)):
                    area = max(0, rect.right - rect.left) * max(0, rect.bottom - rect.top)
                    if area > best_area:
                        best_area = area
                        best_hwnd = int(hwnd)
        return True

    cb = _WNDENUMPROC(_callback)
    _user32.EnumWindows(cb, 0)
    return best_hwnd


def _scan_dir_changes(out_dir: str, before_snapshot: Dict[str, Tuple[int, int]]) -> Dict[str, Tuple[int, int]]:
    """Return {name: (mtime_ns, size)} for non-empty files added or modified since before_snapshot."""
    if not out_dir or not os.path.isdir(out_dir):
        return {}
    changes: Dict[str, Tuple[int, int]] = {}
    for entry in os.scandir(out_dir):
        if entry.is_file():
            st = entry.stat()
            meta = (st.st_mtime_ns, st.st_size)
            if st.st_size > 0 and before_snapshot.get(entry.name) != meta:
                changes[entry.name] = meta
    return changes


def _collect_dialog_body_text(dialog_hwnd: int) -> str:
    """Collect visible text from Static controls inside a #32770 dialog."""
    parts: List[str] = [_get_window_text(dialog_hwnd)]

    def _child_cb(child_hwnd, _lparam):
        if _get_class_name(child_hwnd) == "Static":
            txt = _get_window_text(child_hwnd)
            if txt:
                parts.append(txt)
        return True

    cb = _WNDENUMPROC(_child_cb)
    _user32.EnumChildWindows(dialog_hwnd, cb, 0)
    return " ".join(parts).lower()


def _is_overwrite_prompt(dialog_hwnd: int, filepath: str) -> bool:
    body = _collect_dialog_body_text(dialog_hwnd)
    name = os.path.basename(filepath).lower()
    return bool(name and re.search(r"(?<![\w.-])" + re.escape(name) + r"(?![\w.-])", body)) and any(
        kw in body for kw in _OVERWRITE_KEYWORDS
    )


def _find_save_filename_edit(dialog_hwnd: int) -> int:
    """Locate the filename Edit control inside a Win32 Save File dialog."""
    combo_ex = _user32.FindWindowExW(dialog_hwnd, None, "ComboBoxEx32", None)
    if combo_ex:
        combo = _user32.FindWindowExW(combo_ex, None, "ComboBox", None)
        if combo:
            edit = _user32.FindWindowExW(combo, None, "Edit", None)
            if edit:
                return int(edit)

    for ctrl_id in (1148, 1001):
        ctrl = _user32.GetDlgItem(dialog_hwnd, ctrl_id)
        if ctrl:
            cls = _get_class_name(ctrl)
            if cls == "Edit":
                return int(ctrl)
            edit = _user32.FindWindowExW(ctrl, None, "Edit", None)
            if edit:
                return int(edit)

    # Modern Common Item Dialogs nest the filename combo under DirectUIHWND.
    # Restrict the search to the filename edit, never the folder search box.
    matches = []

    def _find(child, _):
        if (_user32.GetDlgCtrlID(child) == 1001 and _get_class_name(child) == "Edit"
                and _user32.IsWindowVisible(child)
                and _get_class_name(_user32.GetParent(child)) == "ComboBox"):
            matches.append(int(child))
        return True

    _user32.EnumChildWindows(dialog_hwnd, _WNDENUMPROC(_find), 0)
    return matches[0] if len(matches) == 1 else 0


def auto_fill_zbrush_save_dialog(
    zbrush_pid: int,
    filepath: str,
    overwrite: bool,
    stop_event: threading.Event,
    stats: Dict[str, Any],
    poll_interval: float = 0.15,
    *,
    kind: str = "maps",
    before_snapshot: Optional[Dict[str, Tuple[int, int]]] = None,
    dismiss_completion_note: bool = False,
    completion_settle_seconds: float = 3.0,
    dismiss_retry_interval: float = 2.0,
) -> Dict[str, Any]:
    """Watch for ZBrush Save/Overwrite dialogs (and optional completion notes) and confirm them.

    Runs in a worker thread while a blocking ZBrush plugin command (such as
    Multi Map Exporter's Create All Maps or FBX Export) executes
    on ZBrush's main thread.
    """
    stats.setdefault("save_dialogs_handled", 0)
    stats.setdefault("overwrite_dialogs_handled", 0)
    stats.setdefault("completion_notes_dismissed", 0)
    stats.setdefault("titles", [])

    if os.name != "nt" or _user32 is None or not zbrush_pid:
        return stats

    norm_path = os.path.normpath(filepath)
    out_dir = os.path.dirname(norm_path)
    handled_hwnds: Set[int] = set()
    last_changes: Dict[str, Tuple[int, int]] = {}
    last_change_ts = 0.0
    last_dismiss_ts = 0.0

    while not stop_event.is_set():
        try:
            dialogs = _find_zbrush_dialogs(zbrush_pid)
            for hwnd in dialogs:
                if stop_event.is_set() or hwnd in handled_hwnds:
                    continue

                title = _get_window_text(hwnd)
                edit_hwnd = _find_save_filename_edit(hwnd)
                ok_btn = int(_user32.GetDlgItem(hwnd, _IDOK) or 0)
                if _is_save_title(title, kind) and not (edit_hwnd and ok_btn):
                    stats["missing_control"] = "filename" if not edit_hwnd else "save"

                if (edit_hwnd and ok_btn and not stats["save_dialogs_handled"]
                        and _is_save_title(title, kind)):
                    text_buf = ctypes.create_unicode_buffer(norm_path)
                    if not _send_msg_timeout(
                        edit_hwnd,
                        _WM_SETTEXT,
                        0,
                        ctypes.cast(text_buf, ctypes.c_void_p).value or 0,
                    ):
                        continue
                    if stop_event.wait(0.1):
                        return stats
                    if not _user32.PostMessageW(ok_btn, _BM_CLICK, 0, 0):
                        continue
                    handled_hwnds.add(hwnd)
                    stats["save_dialogs_handled"] += 1
                    stats["titles"].append(title)
                    continue

                if overwrite and stats["save_dialogs_handled"] and not stats["overwrite_dialogs_handled"] and not edit_hwnd:
                    yes_btn = int(_user32.GetDlgItem(hwnd, _IDYES) or 0)
                    if yes_btn and _is_overwrite_prompt(hwnd, norm_path) and not stop_event.is_set():
                        if not _user32.PostMessageW(yes_btn, _BM_CLICK, 0, 0):
                            continue
                        handled_hwnds.add(hwnd)
                        stats["overwrite_dialogs_handled"] += 1
                        stats["titles"].append(title)

            if (
                dismiss_completion_note
                and stats["save_dialogs_handled"]
                and before_snapshot is not None
                and not dialogs
                and not stop_event.is_set()
            ):
                now = time.monotonic()
                changes = _scan_dir_changes(out_dir, before_snapshot)
                if changes != last_changes:
                    last_changes = changes
                    last_change_ts = now
                elif (
                    changes
                    and (now - last_change_ts) >= completion_settle_seconds
                    and (now - last_dismiss_ts) >= dismiss_retry_interval
                ):
                    main_hwnd = _find_zbrush_main_window(zbrush_pid)
                    if main_hwnd:
                        _user32.PostMessageW(main_hwnd, _WM_KEYDOWN, _VK_RETURN, 0)
                        _user32.PostMessageW(main_hwnd, _WM_KEYUP, _VK_RETURN, 0)
                        stats["completion_notes_dismissed"] += 1
                        last_dismiss_ts = now
        except Exception as e:
            stats["last_error"] = str(e)

        stop_event.wait(poll_interval)

    return stats


def dialog_state(pid: Optional[int]) -> Dict[str, Any]:
    """Report standard modal windows only. Custom ZBrush notes may be invisible."""
    if os.name != "nt" or not pid:
        raise RuntimeError("Requires Windows and a connected ZBrush PID")
    dialogs = [{"title": _get_window_text(hwnd), "text": _collect_dialog_body_text(hwnd)[:1024]}
               for hwnd in _find_zbrush_dialogs(pid)]
    return {"pid": pid, "dialogs": dialogs, "scope": "visible standard dialogs only"}


def startup_notice(pid: int, acknowledge: bool = False) -> dict:
    """Only acknowledge the exact informational QuickSave notice, before SDK startup."""
    if os.name != "nt" or pid <= 0:
        raise ValueError("Expected a ZBrush PID on Windows")
    kernel = ctypes.WinDLL("kernel32")
    kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.QueryFullProcessImageNameW.argtypes = [
        wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)]
    handle = kernel.OpenProcess(0x1000, False, pid)
    if not handle:
        raise ValueError("Process unavailable")
    try:
        path = ctypes.create_unicode_buffer(32768)
        size = wintypes.DWORD(len(path))
        if (not kernel.QueryFullProcessImageNameW(handle, 0, path, ctypes.byref(size))
                or os.path.basename(path.value).casefold() != "zbrush.exe"):
            raise ValueError("Expected ZBrush.exe")
        expected = ("note the most recent zbrush session was abnormally terminated. "
                    "you may view the available quicksave files in lightbox/quicksave tab.")
        dialogs = _find_zbrush_dialogs(pid)
        if len(dialogs) != 1 or " ".join(_collect_dialog_body_text(dialogs[0]).split()) != expected:
            return dict(matched=False, acknowledged=False)
        hwnd = dialogs[0]
        ok = _user32.FindWindowExW(hwnd, None, "Button", "OK")
        if not ok or _user32.GetDlgCtrlID(ok) not in (1, 2):
            raise RuntimeError("Unexpected notice controls")
        if acknowledge:
            if not _send_msg_timeout(ok, _BM_CLICK, 0, 0) or hwnd in _find_zbrush_dialogs(pid):
                raise RuntimeError("Dismissal not verified")
        return dict(matched=True, acknowledged=acknowledge, message=expected)
    finally:
        kernel.CloseHandle(handle)
