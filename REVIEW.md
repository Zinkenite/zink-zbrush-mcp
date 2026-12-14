# ZBrush MCP review

Reviewed GitHub revision `94ae230` against the installed 1.0 server and plugin. The original 11 tests passed. I would not use that revision for unattended edits on a valuable sculpt.

## Findings addressed in this branch

| Priority | What went wrong in 1.0 | Change |
| --- | --- | --- |
| Critical | The socket accepted commands from any local caller, including arbitrary Python execution in ZBrush. | Restrict the listener to IPv4 loopback, rotate a per-user session token on startup, require it on each request, and disable Python by default in both processes. |
| Critical | After the peer read a delete request and dropped its reply, a loopback test counted two delete requests for one call. | Retry only a small allowlist of queries. Discard failed or cancelled streams. Report uncertain outcomes. |
| High | A failed selection could direct an edit at the current subtool. Visibility lookup errors counted hidden targets as visible. Duplicate indices repeated edits. | Verify selection before edits. Validate the entire target list and resolve visibility before starting a batch. |
| High | Masked fill and fractional mask intensity were silently ignored. Duplicate naming was reported even when no rename occurred. | Reject unsupported options before edits and surface the naming limitation. |
| High | A stale mesh file counted as a successful export. Subtools with the same sanitized name could overwrite each other. A generic confirmation could be mistaken for an overwrite prompt. | Check file changes, disambiguate names, require explicit mesh overwrite, and narrow dialog matching. |
| High | Partial requests accumulated without a limit. A slow reader could block the UI thread during socket writes. | Limit frames and connections, decode complete lines, validate response IDs, and send bounded chunks on writable sockets. |

## Remaining release risks

1. **Repeat live checks after upgrades.** The automated suite uses a simulated SDK. Follow the [live checklist](README.md#development--tests) on a disposable project when ZBrush, plugins or UI language change.
2. **Treat the Windows account as trusted.** The token is readable by other processes running as the same user. Raw UI operations still have broad power. Avoid granting an untrusted agent access to the server.
3. **Supervise exports.** Dialog detection is heuristic. The export lock covers one server process. A separate client or a human can still interact with the same ZBrush instance. Multi Map Exporter infers output from file changes, so unrelated writes to its output directory can cause false positives.
4. **Treat batches as partial operations.** A failure does not roll back earlier edits. Inspect per-item results. Timeout and cancellation stop waiting for the reply, but cannot undo a running SDK call.
5. **Keep the supported surface honest.** The standalone plugin only serves sockets. File mode lacks a bundled responder and batch launch remains unverified. Some lower-level Python methods still accept options the SDK handlers ignore, including mesh UV and polypaint flags. The large plugin and duplicate request models make drift likely. Add contract tests for every tool before expanding the API.

## Verification

The 2.1 suite passed 37 tests on Windows under Python 3.12 and 3.14. The registered stdio server exposed 67 tools with valid input schemas. Live checks covered a subset of those tools on ZBrush 2026.

- A stroke moved 690 vertices in a comparison of OBJ files. Subdivision increased the face count from 11,066 to 44,064. Undo and redo restored the expected counts. A separate ZRemesher run reduced 11,066 faces to 3,516.
- Four turntable views produced distinct PNGs. The view returned to within 0.002 degrees of the original. Timeline position uses percent. Recording and playback rates can differ.
- Native normal and displacement maps produced 1024 × 1024 sidecars. Multi Map Exporter wrote a displacement EXR and required manual dismissal of a completion message.
- Batch export produced two binary FBX files and two STL meshes with 21,932 and 88,128 triangles. STL uses OBJ coordinates. Verify physical scale before printing.
- A queued brush change expired while a modal dialog blocked ZBrush. After dismissal the brush size remained 64. An operation that already started can still finish after a timeout.
- Saving created a project file and reloading required a save decision. The SDK cannot reliably verify unsaved changes or project identity after loading. Check the open scene before further edits.

The optional agent harness and GitHub Actions matrix were not run locally.
