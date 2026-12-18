# SubTool organization in 2.5

Update the standalone bridge and Python server together. Restart ZBrush and the MCP client. Check `zbrush_get_capabilities` before editing. The advanced profile exposes all the tools below.

## Inspect and select

Use `zbrush_scene_snapshot` for the current tool's ordered IDs, names, visibility, subdivision levels and folder membership. Pass `include_poly_count=true` to include counts. IDs identify live SubTools and can change after a reload. The scene token covers the process, active tool index and ordered IDs. It does not detect vertex edits, folder changes or renames.

`zbrush_select_subtool_id` resolves a live ID immediately. `zbrush_edit_subtool_by_id` also performs a supported action in the same UI callback. For example, use the following arguments to query ID 123.

```json
{"subtool_id": 123, "action": "get_mesh_info"}
```

For close-ups, pass a normalized crop such as `[0.25, 0.1, 0.75, 0.6]` in the `zbrush_see_viewport` request. The origin is top left. The four values are left, top, right and bottom.

## Combine, inspect and split

1. Take a snapshot. Check the names and IDs of every input, including hidden parts.
2. Call `zbrush_merge_subtools` with the selected IDs and a name. Example arguments follow.

```json
{"subtool_ids": [123, 456], "name": "Clothing"}
```

3. Inspect the returned IDs, group names and face counts. The server verifies the re-exported topology and group counts. Sources remain in place by default.
4. To remove originals as part of the merge, supply `remove_sources=true` and an unused absolute `.ZPR` checkpoint path **on the original call**. Only use this with explicit permission. The operation rejects sources with upper subdivision levels, rechecks source geometry and output before cleanup, and reports partial failures. A checkpoint changes the active save path.

The tools transfer level-one triangle and quad positions, faces and groups through local OBJ files without welding. The output is a geometry copy. UVs, textures, paint, layers, masks, subdivision history and animation are not carried over. Keep sources for those attributes. Enable OBJ group import and export. Verify the scene visually when source export scales differ.

- `zbrush_merge_visible` and `zbrush_group_visible` combine parts flagged visible. Check folder visibility and Solo separately, or pass explicit IDs.
- `zbrush_merge_down` combines the active and next SubTool into a copy.
- `zbrush_split_by_polygroups` and `zbrush_split_disconnected` append one copy per group or vertex-connected component. The split limit is 128 outputs.
- `zbrush_autogroups` assigns one group per connected component on a new copy. `zbrush_create_polygroups` takes disjoint, zero-based face lists such as `{"Cuff":[0,1,2]}` in `assignments`. Use the base OBJ face order.

## Name and arrange

`zbrush_rename_subtools` accepts a `names` mapping from decimal IDs to names. `zbrush_create_folder` creates a named folder at a selected ID. Both use a temporary, fixed ZScript with the bundled Windows MacroData ZFileUtils library. This loads a new current script. Use 1–40 ASCII letters, numbers, underscores, internal spaces or hyphens. The bridge checks the resulting name.

`zbrush_reorder_subtools` moves one ID to a zero-based destination. `zbrush_move_to_folder` targets a unique folder name. Expand folders before moving. A move can stop partway if the UI changes the order unexpectedly. Refresh the snapshot before continuing.

## Deletion and recovery

Single deletion now requires a target and explicit `confirm=true`. Prefer an ID. For `zbrush_delete_subtools`, supply 1–128 distinct IDs and a fresh scene token. Preview the IDs and obtain permission before confirming. Optionally supply an unused absolute checkpoint path. The bridge handles the per-operation confirmation in the SDK, verifies the remaining IDs after every removal and stops at the first discrepancy. It does not disable future warnings.

A timeout can leave an operation running. Never automatically repeat a destructive call. Check `zbrush_get_bridge_activity` for the last recorded delete or naming phase and timestamp, inspect `zbrush_get_dialog_state` for standard dialogs and take a fresh snapshot once the bridge responds. The phase record is historical, not proof of an open dialog. Custom overlays may still require interaction.

Before the bridge starts, `zbrush_startup_notice` can inspect a Windows ZBrush PID and optionally acknowledge only the exact English QuickSave recovery notice. It does not load a recovery file.

`zbrush_restore_checkpoint` requests opening an existing absolute ZPR with explicit confirmation. Save pending work first. ZBrush can still prompt. Check the snapshot because the SDK does not verify the active project path. These workflows are checkpoint-backed and do not provide automatic rollback.
