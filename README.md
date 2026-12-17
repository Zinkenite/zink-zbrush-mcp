# ZBrush MCP Server

Connect ZBrush 2026 on Windows to an AI assistant through the Model Context Protocol (MCP). A compatible client can inspect the open sculpt, run ZBrush tools, and automate repetitive work like preparing subtools for export.

The MCP client launches the Python server over standard input and output. The server talks to a local bridge running inside ZBrush, where commands use the ZBrush Python SDK.

## What you can do

| Workflow | Capabilities |
| --- | --- |
| Inspect a sculpt | List subtools, check visibility, read mesh counts and subdivision levels, and capture the viewport. |
| Edit and organize | Select, duplicate, or hide subtools, adjust transforms, configure brushes, apply strokes and masks, and toggle symmetry. |
| Prepare geometry | Subdivide, decimate, remesh with DynaMesh or ZRemesher, and batch-process subtools. |
| Review and export | Apply materials and Polypaint fills, capture BPR renders, save turntable frames, export OBJ, FBX, or STL meshes, and run Multi Map Exporter. |

## What's new in 2.2.0

This release adds 11 tools for a total of 78. You can now export a base mesh, edit it externally, and transfer the new positions to a duplicate while checking topology and subdivision levels.

| Task | MCP tools |
| --- | --- |
| Add a prop as a separate subtool | `zbrush_import_mesh`, `zbrush_append_mesh` |
| Read base geometry and exported groups | `zbrush_get_mesh_data` (OBJ or NPZ), `zbrush_get_polygroups` |
| Apply a matching OBJ or individual vertex edits | `zbrush_update_mesh`, `zbrush_set_vertex_positions` |
| Mask selected points on a duplicate | `zbrush_mask_by_vertices` (experimental GoZ support) |
| Run up to 32 ordered operations and report timings | `zbrush_batch_commands` |
| Save multiple views or a new project copy | `zbrush_capture_views`, `zbrush_create_checkpoint` |
| Inspect standard Windows dialogs | `zbrush_get_dialog_state` |

See [Geometry workflows](GEOMETRY.md) for example requests, file formats, verification checks and a live acceptance checklist. The new SDK workflows have automated mock coverage. Test imports and masks on a disposable project before using them on production sculpts.

### Upgrading from 2.1

1. Save your work and close ZBrush. Update the server checkout on `main` with `git pull --ff-only` and rerun the dependency installation below.
2. Replace the installed copy of [mcp_bridge.py](zbrush_plugin/mcp_bridge.py) at the path used by your existing startup script.
3. Restart ZBrush and your MCP client. Ask the client to run `zbrush_get_info` and confirm that the bridge reports `2.2.0`.

## Getting started

You’ll need Windows, ZBrush 2026 with its Python SDK, Python 3.10 or later, and an MCP client that supports local stdio servers. Run ZBrush and the MCP client under the same Windows account.

### 1. Install the server

In PowerShell, run the following.

```powershell
git clone https://github.com/Zinkenite/zink-zbrush-mcp.git
Set-Location zink-zbrush-mcp
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

### 2. Install the ZBrush bridge

1. Close ZBrush. Copy [mcp_bridge.py](zbrush_plugin/mcp_bridge.py) into `C:\Users\Public\Documents\ZBrushData2026\ZStartup\ZPlugs64`, or your installation’s equivalent directory. If you use a different location, set `ZBRUSH_MCP_BRIDGE_PATH` to the full path of the copied file in ZBrush’s environment.
2. Open your ZBrush user Python folder at `%APPDATA%\Maxon\Maxon ZBrush 2026_<id>\Python`, using your installation’s actual folder name. If the `Python` folder is missing, create it.
3. Save a copy of [init_example.py](zbrush_plugin/init_example.py) in that folder as `init.py`. If you already have an `init.py`, use the example to add the bridge loader to your existing startup script.
4. Launch ZBrush. The bridge listens at `127.0.0.1:9877` by default.

### 3. Connect your MCP client

For clients that use an `mcpServers` JSON configuration, add the following entry and replace the example paths with the absolute paths on your machine. Restart the client, then ask it to run `zbrush_get_info` to check the connection.

```json
{
  "mcpServers": {
    "zbrush": {
      "command": "C:\\path\\to\\zink-zbrush-mcp\\.venv\\Scripts\\python.exe",
      "args": ["C:\\path\\to\\zink-zbrush-mcp\\mcp_server.py"]
    }
  }
}
```

## Try it

With a project open in ZBrush, try asking your assistant to do one of the following.

- “List the visible subtools and tell me which has the most polygons.”
- “Frame the active subtool and show me the viewport.”
- “Export the active subtool as an OBJ to `C:\Exports\sculpt.obj`.”
- “Append `C:\Exports\chair.obj` as a separate subtool using the current subtool's scale.”
- “Capture front, left and three-quarter views in a new directory at `C:\Exports\review-01`.”

For OBJ imports, use triangles and quads. For pose updates, keep the same vertex order and face connectivity. Save a checkpoint first. A failed batch can leave earlier edits in place.

Some FBX and Multi Map Exporter operations can prompt for input in the ZBrush window. Use a fresh output directory for exports that generate multiple files.

## Development

Run the test suite from the repository root. It uses a mock ZBrush SDK and can run without ZBrush open.

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```

## License

[GNU General Public License v3.0](LICENSE).
