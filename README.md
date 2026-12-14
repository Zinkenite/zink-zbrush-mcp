# zink-zbrush-mcp

Model Context Protocol (MCP) server and ZBrush 2026 Python SDK bridge for AI-assisted 3D sculpting, scene inspection, lookdev export, and automation.

## Architecture

```
┌──────────────┐   stdio/MCP   ┌──────────────┐   TCP :9877   ┌───────────────────────────┐
│  MCP Client  │──────────────▶│  mcp_server  │──────────────▶│ ZBrush 2026 Main UI Thread│
│ (IDE / Agent)│◀──────────────│  (FastMCP)   │◀──────────────│ mcp_bridge.py (SetTimer)  │
└──────────────┘               └──────┬───────┘               └───────────────────────────┘
                                      │ Win32 PID-scoped dialog watcher
                                      ▼
                        Unattended Multi Map Exporter / FBX / STL Save dialogs
```

- **Main-thread Win32 `SetTimer` pump** (`zbrush_plugin/mcp_bridge.py`): Runs safely on ZBrush's UI thread without blocking ZBrush or spawning unsafe background SDK calls.
- **Auto-reconnecting async `SocketBridge`** (`src/zbrush_mcp/modules/bridge.py`): Uses `asyncio.open_connection` with request ID correlation and transparent single-retry reconnect if ZBrush restarts.
- **PID-scoped Win32 dialog automation** (`src/zbrush_mcp/win32_dialogs.py`): Automatically fills Save File and Overwrite prompts for blocking compiled plugins (`Multi Map Exporter`, `FBX ExportImport`, `3D Print Hub`).
- **UI-flicker suppression**: Uses `zbc.freeze(...)` during multi-subtool inspection and batch loops.

---

## Prerequisites

- **Maxon ZBrush 2026** (with Python SDK) on Windows
- **Python 3.10+**

---

## Installation

### 1. Clone and create a virtual environment

```bash
git clone https://github.com/Zinkenite/zink-zbrush-mcp.git
cd zink-zbrush-mcp
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
```

### 2. Install the ZBrush 2026 bridge plugin

Copy `zbrush_plugin/mcp_bridge.py` to ZBrush's `ZPlugs64` directory:

```powershell
copy zbrush_plugin\mcp_bridge.py "C:\Users\Public\Documents\ZBrushData2026\ZStartup\ZPlugs64\mcp_bridge.py"
```

### 3. Auto-start the bridge when ZBrush launches

Copy `zbrush_plugin/init_example.py` to your ZBrush 2026 user Python startup folder as `init.py`:

```powershell
copy zbrush_plugin\init_example.py "%APPDATA%\Maxon\Maxon ZBrush 2026_<id>\Python\init.py"
```

When ZBrush starts, the bridge binds `localhost:9877` (port `9877` avoids colliding with Blender MCP on `9876`).

### 4. Configure your MCP client

Add to your MCP configuration (`mcp_config.json`):

```json
{
  "mcpServers": {
    "zbrush": {
      "command": "C:\\path\\to\\zink-zbrush-mcp\\.venv\\Scripts\\python.exe",
      "args": [
        "C:\\path\\to\\zink-zbrush-mcp\\mcp_server.py"
      ],
      "env": {
        "ZBRUSH_BRIDGE_MODE": "socket",
        "ZBRUSH_HOST": "localhost",
        "ZBRUSH_PORT": "9877",
        "ZBRUSH_TIMEOUT": "60"
      }
    }
  }
}
```

---

## Available MCP Tools

| Category | Tools |
| :--- | :--- |
| **System & History** | `zbrush_get_info`, `zbrush_undo`, `zbrush_redo`, `zbrush_execute_python`, `zbrush_get_ui_info`, `zbrush_press_button`, `zbrush_get_ui_value`, `zbrush_set_ui_value` |
| **Scene & Document** | `zbrush_new_document`, `zbrush_load_project`, `zbrush_save_project`, `zbrush_get_document_info` |
| **Subtools** | `zbrush_list_subtools`, `zbrush_get_active_subtool`, `zbrush_select_subtool`, `zbrush_create_subtool`, `zbrush_duplicate_subtool`, `zbrush_delete_subtool`, `zbrush_set_subtool_visibility`, `zbrush_show_all_subtools`, `zbrush_solo_subtool`, `zbrush_rename_subtool` |
| **Transform & Camera** | `zbrush_get_transform`, `zbrush_set_transform`, `zbrush_move`, `zbrush_rotate`, `zbrush_scale`, `zbrush_fit_to_view`, `zbrush_set_camera_view` |
| **Sculpting & Symmetry** | `zbrush_select_brush`, `zbrush_get_brush_settings`, `zbrush_set_brush_settings`, `zbrush_perform_stroke`, `zbrush_list_brushes`, `zbrush_enable_symmetry`, `zbrush_disable_symmetry` |
| **Mesh & Topology** | `zbrush_get_mesh_info`, `zbrush_set_subdiv`, `zbrush_subdivide`, `zbrush_decimate`, `zbrush_dynamesh`, `zbrush_zremesher`, `zbrush_mirror`, `zbrush_close_holes` |
| **Masking** | `zbrush_mask_all`, `zbrush_clear_mask`, `zbrush_invert_mask`, `zbrush_mask_by_feature`, `zbrush_blur_mask` |
| **Materials & Polypaint** | `zbrush_apply_material`, `zbrush_fill_color`, `zbrush_generate_map`, `zbrush_list_materials` |
| **Multi Map Exporter & Export** | `zbrush_get_mme_settings`, `zbrush_set_mme_settings`, `zbrush_multi_map_export`, `zbrush_export_mesh`, `zbrush_render_bpr`, `zbrush_export_viewport`, `zbrush_see_viewport` |
| **Timeline & Batch** | `zbrush_get_timeline_info`, `zbrush_set_frame`, `zbrush_create_keyframe`, `zbrush_render_turntable`, `zbrush_batch_decimate`, `zbrush_batch_export`, `zbrush_batch_subdivide`, `zbrush_batch_apply_material` |

---

## Development & Tests

Run the unit test suite (uses Python's built-in `unittest` with a mock ZBrush SDK and local loopback socket server):

```bash
python -m unittest discover -s tests -v
```

---

## License

GNU General Public License v3.0 (see [LICENSE](LICENSE))
