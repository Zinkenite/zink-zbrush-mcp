# zink-zbrush-mcp

Model Context Protocol (MCP) server and ZBrush 2026 Python SDK bridge for AI-assisted 3D sculpting, scene inspection, lookdev export, and automation.

## Upgrading to 2.1

**Update the server and plugin together.** Version 2.1 requires a request deadline in addition to the session token introduced in 2.0. Back up your existing plugin and MCP configuration, close ZBrush, replace the plugin, then point the MCP client at the matching server checkout. Keep an existing startup loader if it already runs the plugin. Restart both processes and call `zbrush_get_info` to check that the bridge reports version 2.1.0. To roll back, restore both components.

- Run both processes under the same Windows account. The plugin binds to IPv4 loopback and generates a new token on startup in `%LOCALAPPDATA%\ZBrushMCP\<port>.token`. The client reads it automatically. Other processes running as your account can also read it. Only connect trusted clients.
- Python execution is disabled by default. To allow arbitrary Python code with your account's permissions, set `ZBRUSH_MCP_ALLOW_PYTHON=1` in **both** process environments before startup. The remaining tools can still edit projects, press buttons and write files.
- Mesh and batch mesh exports refuse existing paths by default. Set `overwrite=true` to allow replacement. Multi Map Exporter uses this flag for dialog automation only. Use an empty, dedicated output directory because its generated filenames depend on plugin settings.
- A lost reply or timeout can mean the edit finished. Inspect the scene before trying again. Only selected read-only queries reconnect and retry automatically.
- Only full mask intensity and object fill are supported. Individual renames in multi-subtool tools are rejected. Duplicating with a requested name returns a note when manual renaming is needed.

## Tool behavior in 2.1

- Expired socket requests are rejected before dispatch. If ZBrush is waiting for input, respond in its window. A timeout cannot stop an operation that has already started.
- MCP reports tool failures and partially failed batches with `isError`. Inspect the returned item details before retrying. Unknown fields in request objects are rejected.
- The SDK does not provide a reliable unsaved-changes flag here. `modified` is null and `save_state_known` is false. Use a fresh .zpr path for a verified save. When opening a project, answer any save prompt in ZBrush and verify the resulting scene before editing.
- Timeline positions use 0 to 100 percent. `normalized_time` is the SDK position from 0 to 1. `current_frame` is a legacy percentage. `fps` aliases playback FPS. Recording FPS and timeline duration are separate readings. Unknown values are null.
- Generate normal and displacement maps in ZBrush with UVs and a suitable subdivision level. Use Multi Map Exporter for disk output. Turntable export requires fresh filenames and checks each frame.
- Supply all three coordinates when setting a transform. Stroke pressure is currently fixed at 1.0.

### Export behavior

- STL uses a temporary ZBrush OBJ export and writes binary triangles in OBJ coordinates. This avoids 3D Print Hub exporting every subtool and asking for filenames. It does not apply printer-specific dimensions. Verify scale in your slicer. Triangles and quads are supported. The response includes the triangle count and skipped degenerate faces.
- Use fresh output directories for FBX and Multi Map Exporter. Native plugins may create additional texture and map files. Mesh overwrite protection applies to the requested mesh path only.
- FBX and Multi Map Exporter share a dialog watcher within each MCP process. Keep other clients idle during export. If the operation times out, check the ZBrush window and output directory before retrying.

## Architecture

```
┌──────────────┐   stdio/MCP   ┌──────────────┐   TCP :9877   ┌───────────────────────────┐
│  MCP Client  │──────────────▶│  mcp_server  │──────────────▶│ ZBrush 2026 Main UI Thread│
│ (IDE / Agent)│◀──────────────│  (FastMCP)   │◀──────────────│ mcp_bridge.py (SetTimer)  │
└──────────────┘               └──────┬───────┘               └───────────────────────────┘
                                      │ Win32 PID-scoped dialog watcher
                                      ▼
                        Assisted Multi Map Exporter / FBX Save dialogs
```

- ZBrush executes SDK calls on the main UI thread. A 50 ms Win32 timer handles nonblocking reads and writes. A long SDK operation can still block the UI.
- Socket mode uses newline-delimited UTF-8 JSON with a request ID and session token, an 8 MiB frame limit and up to eight connections. The included plugin serves socket mode only. File mode needs a separate responder. Batch launch is experimental.
- The Win32 watcher looks for English or French save and export dialogs owned by the reported ZBrush PID. It can miss localized or custom dialogs. Stay present for exports and avoid opening unrelated dialogs. Batch FBX opens one dialog per subtool and stops on a failed export. Multi Map Exporter can display a completion note that requires a click in ZBrush.
- For a custom port, set `ZBRUSH_MCP_PORT` in ZBrush and `ZBRUSH_PORT` in the MCP server to the same value.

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

The optional `agent.py` harness also needs `requirements-agent.txt`.

### 2. Install the ZBrush 2026 bridge plugin

Copy `zbrush_plugin/mcp_bridge.py` to ZBrush's `ZPlugs64` directory:

```powershell
copy zbrush_plugin\mcp_bridge.py "C:\Users\Public\Documents\ZBrushData2026\ZStartup\ZPlugs64\mcp_bridge.py"
```

### 3. Auto-start the bridge when ZBrush launches

Copy `zbrush_plugin/init_example.py` to your ZBrush 2026 user Python startup folder as `init.py`:

```powershell
Copy-Item zbrush_plugin\init_example.py "$env:APPDATA\Maxon\Maxon ZBrush 2026_<id>\Python\init.py"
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

Run the test suite (uses Python's built-in `unittest` with a mock ZBrush SDK, local loopback sockets and an MCP stdio subprocess):

```bash
python -m unittest discover -s tests -v
```

---

Before release, run a live smoke test in a disposable project. Check the bridge version, inspect two subtools, hide one, capture the viewport, export the visible mesh to OBJ and verify selection and subdivision restoration. Try a second export to the same path and confirm it is refused. Check FBX, STL and Multi Map Exporter dialogs manually. Restart ZBrush and rerun `zbrush_get_info`.

## License

GNU General Public License v3.0 (see [LICENSE](LICENSE))
