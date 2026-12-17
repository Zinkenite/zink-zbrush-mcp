# Mesh sessions in 2.4

The external MCP process owns this editor. Install requirements.txt in its Python environment. The standalone ZBrush plugin still needs no numerical packages. Start both processes with matching files and check zbrush_get_capabilities. Use small base meshes first.

## First reversible edit

1. Call zbrush_open_mesh_session with an absolute source OBJ for offline work. For a live session omit source and pass a zero-based subtool_index. Show all geometry first. The live read exports level 1 and restores the original subdivision. Keep the returned session ID.
2. Run zbrush_render_analysis with that session and view {}. The default preview is 512 square. Call zbrush_camera_query with the same view and a pixel [255,255]. Choose a visible surface pixel if that misses. Save the returned xyz.
3. Call zbrush_region with action sphere, name cheek, point set to that xyz and radius appropriate to the OBJ units. Use geodesic for distance along polygon edges. Set action protect on a region to freeze its nonzero vertices during future edits. Protection does not retroactively constrain layer weights.
4. Call zbrush_sculpt_surface. An example in model units follows. Replace the ID and choose distances appropriate for your model.

```json
{
  "session": "SESSION_ID",
  "operation": "move",
  "name": "lift",
  "region": "cheek",
  "points": [[0, 0.01, 0]],
  "max_displacement": 0.015
}
```

5. Render mode difference and inspect zbrush_validate_sculpt with deep true. Use zbrush_mesh_session with action weight, name lift and weight 0.5 to halve the effect. The same tool manages undo, redo, remove, snapshot and restore. Snapshots refer to layer stacks. Regions, protection and landmarks are independent. Up to 32 layer edits can be undone.
6. Save a new project JSON with action save and an absolute output. Restore it with project on open against exactly matching base coordinates and connectivity. JSON stores current layers, named regions, protections and landmark indices. Keep the original OBJ or ZBrush project separately. History, snapshots and identity tokens are process-local. Export writes positions and faces only.
7. For live sessions call zbrush_sync_mesh_session to check the source, then zbrush_commit_mesh_session with the reviewed revision and total max_displacement. This checks the base fingerprint again in ZBrush and targets a duplicate. If stale, reopen. A timeout can leave a changed scene. Inspect before retrying. Save a ZPR checkpoint independently to protect native data. The bridge cannot detect edits confined to higher levels or attributes.
8. Use zbrush_list_mesh_sessions for inventory and zbrush_mesh_session action discard to release memory.

## Editing methods

- zbrush_surface_query samples closest triangle points or computes an edge path between ordered points. A stroke layer follows this path with smooth radial falloff and signed strength along normals. These are base-vertex displacements, independent of the active SDK brush. They cannot create detail finer than the mesh.
- Define landmarks with zbrush_region action landmark. Supply absolute OBJ targets keyed by landmark name for arap, laplacian or rbf. Include fixed landmarks at their current coordinates to anchor the shape. ARAP alternates local rotations and a sparse solve. Lattice uses eight controls, one per bounding-box octant, and trilinear interpolation.
- Taubin smoothing alternates positive and negative steps. Bilateral smoothing uses normal similarity with radius as bandwidth. Project samples the nearest triangle on other_session. Detail adds a high-pass displacement from matching topology. Optional preserve_volume globally rescales closed meshes and requires no partial selection or protection.
- Use region actions union, intersection, subtract and mirror with inputs naming existing regions. Transfer uses nearest vertices in a second session in the same coordinate system. Inspect transfers around thin surfaces.

## Preview and reference matching

Views accept size (64 to 1536), angles (XYZ degrees), zoom and pan (pixel offset). The orthographic camera looks along negative camera Z. Pixel origin is top left. Reuse an identical view for rendering and picking. This camera is independent of the native ZBrush viewport.

Modes include clay, depth, normals, silhouette, wireframe, curvature, ao, ids, difference and landmarks. Depth is normalized per frame. AO is a screen-space approximation. Curvature uses the graph Laplacian. IDs color named regions or additional subtools supplied as aligned session IDs, in list order after the main session. Preview heatmaps use per-frame ranges. Use numeric reports for quantitative comparisons.

Use a square PNG with transparent background or white silhouette on black. Set the view orientation, then call zbrush_match_reference with at least two distinct projected landmarks and their target pixels. The fit solves scale and translation only. The output includes a reusable view, silhouette intersection over union, RMS error and per-landmark XYZ correction vectors in the image plane. Add these vectors to current landmark positions before passing absolute targets to the solver. Repeat for other views. Unobserved depth and occlusion require review.

## Validation and workflows

Quick checks cover degeneracy, nonmanifold edges, boundary edges, winding consistency, normal reversal relative to the base, area variation, mirrored nearest-neighbor error, volume, displacement and UV area variation when UVs are present. Deep mode adds nonincident edge/triangle crossings and inward ray thickness samples on closed volumes. Coplanar overlaps, missed thin spots, unusual topology and UV angle distortion can escape detection. Large intentional rotations may trigger reversal warnings. The commit gate rejects degeneracies, nonmanifold edges, reversed normals and detected crossings. It permits open meshes. A passing result does not certify printability.

zbrush_run_workflow supports refine (reversible Taubin layer with rollback on failed inspection), presentation (four clay screenshots), retopology_check (groups and quad counts), print_check (volume and thickness review) and game_asset (UV and geometry review). Combine game_asset with zbrush_prepare_for_painter on existing high and low OBJ files for a handoff manifest. Checks leave retopology, UV repair, physical scale decisions and external application transfer to the artist.

## Configuration

- ZBRUSH_TOOL_PROFILE selects essential, geometry, sculpting, production, procedural (existing primitive tools) or advanced (default). Profiles control discovery and are not security boundaries.
- ZBRUSH_SESSION_MB defaults to 512. The budget estimates cached geometry, regions and layers. Parsing, acceleration structures, rendering, deep inspection and sparse factorizations can use considerably more memory. Session operations run serially off the MCP event loop. Long operations may continue after a client timeout.
- ZBRUSH_RECOVERY_DIR optionally names an existing local directory for a fresh project JSON before each live commit. Files are retained until manually removed.
- zbrush_get_operation_history reports median observed call durations in milliseconds for recent successful calls. Size and machine dependent timings are estimates only.
