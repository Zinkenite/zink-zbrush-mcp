# ZBrush MCP Server

Connect ZBrush 2026 on Windows to an AI assistant through the Model Context Protocol (MCP). A compatible client can inspect the open sculpt, run ZBrush tools, and automate repetitive work like preparing subtools for export.

## Version 2.5

[SubTool organization and recovery](ORGANIZATION.md) covers stable IDs, verified deletion, grouped merges, splitting, folders, batch renaming and viewport crops. Update both the server and the standalone bridge. Single deletion now requires an explicit target and `confirm=true`. Geometry copies use base-level faces and positions. Keep the originals for UVs, paint and subdivision history.

## Version 2.4

[Mesh sessions and preview guide](SESSIONS.md) covers the new reversible editor, camera, references, validation and tool profiles. Update the server requirements (including Rtree) and the bundled bridge together. Save work before restarting ZBrush and your MCP client.

## Version 2.3

Install the updated requirements in the server environment and replace the standalone bridge. After restarting both processes, run `zbrush_get_capabilities` and check that `matched` is true. In-place geometry edits now require the `source_state` returned by a fresh mesh read. See [the geometry guide](GEOMETRY.md) for selections, offline previews, jobs, file handoff and limitations.


The MCP client launches the Python server over standard input and output. The server talks to a local bridge running inside ZBrush, where commands use the ZBrush Python SDK.

## What you can do

| Workflow | Capabilities |
| --- | --- |
| Inspect a sculpt | List subtools, check visibility and subdivision levels, and read base mesh geometry and exported polygon groups. |
| Edit and organize | Select, duplicate, or hide subtools, adjust transforms, configure brushes, apply strokes and masks, and toggle symmetry. |
| Import and pose meshes | Append OBJ geometry as a separate subtool, export base geometry as OBJ or NPZ, and apply matching OBJ or individual vertex edits with topology and subdivision checks. |
| Prepare geometry | Subdivide, decimate, remesh with DynaMesh or ZRemesher, and mask individual vertices using experimental GoZ support. |
| Review and export | Apply materials and Polypaint fills, capture standard views and BPR renders, save turntable frames, export OBJ, FBX, or STL meshes, and run Multi Map Exporter. |
| Automate a workflow | Run up to 32 ordered operations with timing and failure reports, save project checkpoints, and inspect standard Windows dialogs. |

The [geometry workflow guide](GEOMETRY.md) covers mesh edits, file formats, verification checks, and batching.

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

### Updating an existing installation

Keep the server and bridge on matching versions. Save your work and close ZBrush, update the server checkout and its dependencies, and replace the installed bridge file. Restart ZBrush and your MCP client, then run `zbrush_get_info` to verify the connection and bridge version.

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
