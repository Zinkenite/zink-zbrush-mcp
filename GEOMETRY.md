# Geometry workflows in 2.3

Install the matching standalone bridge and restart ZBrush and your MCP client after saving your work. Run `zbrush_get_info` and check bridge version 2.3.0. The bridge still runs on the ZBrush UI thread. It needs no NumPy installation or unrestricted Python execution.

## Pose a duplicate

1. Call `zbrush_create_checkpoint` with an unused absolute .ZPR filepath. This uses Save As, so subsequent saves refer to the checkpoint.
2. Select a PolyMesh3D with all geometry visible. Call `zbrush_get_mesh_data` with an unused absolute .obj or .npz filepath and optionally a zero-based subtool_index. Keep both topology and source_state. Use an existing parent directory.
3. Edit positions in OBJ export coordinates. Keep the vertex order, faces, winding and object scale. For a full edit call `zbrush_update_mesh` with the edited OBJ filepath and token. For a small edit use `zbrush_set_vertex_positions` with the token and a positions list such as `[{"index": 12, "xyz": [0.1, 0.2, 0.3]}]`. These are absolute positions, indexed from zero. NPZ is a read format with float64 vertices (N × 3) and int32 faces (M × 4), zero based with -1 in the fourth column of triangles. Keep large payloads in files. Socket frames are limited to 8 MiB.
4. Both updates default to a selected duplicate. The source stays in the project and may overlap the result. Inspect the returned index before hiding the source. Passing duplicate=false modifies the selected source. The token describes connectivity, so two poses of the same mesh can share a token. Pass source_state for every edit. It is mandatory in place and checks process, SubTool ID, connectivity and exported base positions. It cannot detect changes confined to higher levels, UVs, colors or masks.
5. The bridge reads level 1, retains source OBJ records outside the edited coordinates, imports with set_next_filename, re-exports to compare positions and connectivity, then checks the subdivision stack. A count mismatch, changed export settings or cancelled import can produce a verification error. An error after import can leave a changed target or an extra duplicate. Inspect before retrying.

## Add a prop

`zbrush_import_mesh` and `zbrush_append_mesh` are equivalent. Supply an absolute local OBJ filepath and optionally a reference subtool_index. The bridge checks triangle and quad indices before duplicating the reference, verifies the new ID and removes higher levels only on the duplicate. It relies on inherited export settings for placement and checks re-exported positions in order. Use matching axes, units and vertex ordering. Triangulate n-gons first. Only use trusted files. No material transfer or automatic physical fitting is implied.

## Inspect and mask

- `zbrush_get_polygroups` counts faces per exported OBJ group. Enable group export. The default group alone can mean group information is unavailable.
- `zbrush_mask_by_vertices` takes indices and the topology token. This experimental path replaces the mask on a duplicate using a GoZ template and checks the exported mask bytes. Requires GoZ support through Tool Export and Import, matching GoZ and OBJ point order, and mask export enabled. Test a known point on a disposable mesh before using it on a sculpt. Existing masks on the duplicate are replaced.
- `zbrush_capture_views` accepts a new absolute directory and unique views from front, back, left, right, top, bottom and three_quarter. It fits each view and restores the transform even after an error. Partial PNGs can remain.
- `zbrush_get_dialog_state` reports standard visible Windows dialogs owned by the last connected ZBrush PID. Prime the cache with zbrush_get_info before long tasks. Refresh it after restarting ZBrush. Custom notes, plugin windows and busy UI states can be missed. The tool does not dismiss anything.

## Batch and measure

Pass the following to `zbrush_batch_commands`.

```json
{
  "commands": [
    {"action": "get_active_subtool"},
    {"action": "get_mesh_info"},
    {"action": "get_transform"}
  ]
}
```

The schema lists allowed actions. Params use bridge handler names, for example set_subdiv takes level, select_subtool takes index, and update_mesh takes filepath. The mesh_transfer action also accepts read, groups, mask and positions via mode. Up to 32 ordered steps run in one socket request. All action names and signatures are checked first. State-dependent checks run at each step. Indices can shift after duplication. The first failure returns a zero-based failed_index and completed results. No rollback or automatic replay occurs. A deadline stops later steps but cannot cancel an SDK call already in progress.

Compare roundtrip_ms with queue_ms (client lock wait), handler_ms (bridge execution), and per-step ms. The remainder includes serialization, transfer and UI scheduling. Time the same operations on the same project before drawing conclusions about speed.

## Live acceptance checklist

Use a disposable project with two subtools and a subdivided test mesh. Verify a read restores the source level, one vertex changes on a duplicate, a mismatched face fails before duplication, and a prop retains scale and placement. Check masks visually, inspect each view and compare the restored transform. Stop if a modal appears. A timeout does not establish whether an operation finished. The automated tests simulate the SDK and cannot certify dialog-free operation on a particular installation.

## Offline sculpting example

Use unused absolute local paths in existing folders. Start with a low-resolution base OBJ from zbrush_get_mesh_data. The numerical libraries run in the MCP environment. Memory consumption scales with mesh size and can be substantial on dense sculpts.

1. Run zbrush_analyze_mesh with the OBJ as source. Choose a point in OBJ units. Symmetry RMS measures nearest reflected vertex distance across the bounding-box midplane. zbrush_raycast accepts a 3D origin and direction in this same space. Quads are triangulated for surface queries.
2. Run zbrush_save_selection with source, output (new JSON), mode geodesic, center and radius. This follows polygon edges from the nearest vertex. Other modes include sphere, box, height, normal, curvature (Laplacian magnitude), island and group. Grow or shrink steps convert weights to a binary selection. Selections are reusable by topology. zbrush_restore_selection applies a thresholded mask on a duplicate.
3. Run zbrush_deform_region with source, selection (JSON), output (new OBJ), operation move, vector [0,1,0], strength 0.01 and max_displacement 0.02. Adjust values to model scale. Also supports smooth, inflate, flatten, twist, taper and approximate nearest-neighbor symmetrize. The preview carries positions and faces only.
4. Use zbrush_compare_geometry with source and edited to inspect displacement. If acceptable, submit the preview to zbrush_update_mesh with the original source_state and topology and keep duplicate enabled. Inspect with zbrush_capture_contact_sheet. Stop on any verification failure.

zbrush_create_primitive writes a new OBJ for later append. Tube uses a polyline and a fixed radius. Check sharp bends for intersections. zbrush_prepare_for_painter checks OBJ pair names, UV references and bounds and writes a JSON manifest. It does not check UV overlap or transfer assets to another app.

## Execution

zbrush_start_job takes a full tool name and arguments for offline analysis, raycasting, comparisons, selections, previews, primitive generation or Painter preflight. Use zbrush_list_jobs and zbrush_get_job_status for results. zbrush_cancel_job cancels queued jobs only. Jobs are serialized within this queue and held in memory for up to 32 entries. Native SDK operations remain synchronous.

zbrush_validate_batch checks signatures without running steps. It cannot predict SDK results or roll back edits. zbrush_get_operation_history keeps the latest 100 calls in memory without arguments. Multi Map Exporter filters changes by expected file extensions. Use a dedicated output folder because unrelated matching files can still be counted.
