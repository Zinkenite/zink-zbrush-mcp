"""Example ZBrush 2026 Python startup loader (`init.py`).

Copy this file to your ZBrush 2026 user Python directory so the MCP bridge
starts automatically whenever ZBrush launches:
    %APPDATA%\\Maxon\\Maxon ZBrush 2026_<id>\\Python\\init.py
"""

import os
import runpy
import socket
import sys

BRIDGE_PATH = os.environ.get(
    "ZBRUSH_MCP_BRIDGE_PATH",
    r"C:\Users\Public\Documents\ZBrushData2026\ZStartup\ZPlugs64\mcp_bridge.py",
)


def _is_port_open(host: str, port: int) -> bool:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.settimeout(0.2)
            return sock.connect_ex((host, port)) == 0
    except Exception:
        return False


def _start_mcp_bridge() -> None:
    if getattr(sys, "_zbrush_mcp_bridge_started", False):
        return

    host = os.environ.get("ZBRUSH_MCP_HOST", "127.0.0.1")
    port = int(os.environ.get("ZBRUSH_MCP_PORT", "9877"))

    if _is_port_open(host, port):
        sys._zbrush_mcp_bridge_started = True
        return

    if os.path.isfile(BRIDGE_PATH):
        sys._zbrush_mcp_bridge_globals = runpy.run_path(BRIDGE_PATH, run_name="__main__")
        sys._zbrush_mcp_bridge_started = True


try:
    _start_mcp_bridge()
except Exception as exc:
    print(f"ZBrush MCP init error: {exc}")
