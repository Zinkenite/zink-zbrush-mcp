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

1. **Test in ZBrush before deployment.** The automated suite exercises the MCP subprocess, socket pump and handler dispatch with a simulated SDK. It cannot verify UI control names, native modal dialogs, Win32 timer delivery, real exported geometry or undo behavior. Follow the [live checklist](README.md#development--tests) on a disposable project.
2. **Treat the Windows account as trusted.** The token is readable by other processes running as the same user. Raw UI operations still have broad power. Avoid granting an untrusted agent access to the server.
3. **Supervise exports.** Dialog detection is heuristic. The export lock covers one server process. A separate client or a human can still interact with the same ZBrush instance. Multi Map Exporter infers output from file changes, so unrelated writes to its output directory can cause false positives.
4. **Treat batches as partial operations.** A failure does not roll back earlier edits. Inspect per-item results. Timeout and cancellation stop waiting for the reply, but cannot undo a running SDK call.
5. **Keep the supported surface honest.** The standalone plugin only serves sockets. File mode lacks a bundled responder and batch launch remains unverified. Some lower-level Python methods still accept options the SDK handlers ignore, including mesh UV and polypaint flags. The large plugin and duplicate request models make drift likely. Add contract tests for every tool before expanding the API.

## Verification

The revised suite passed 26 tests on Windows with Python 3.14.5 and MCP 1.30.0. The optional agent harness, live ZBrush and the GitHub Actions matrix were not run.
