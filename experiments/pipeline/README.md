# Measuring overlap between MCP calls

The timer probe runs in a separate stdio server. It never imports the desktop controller, reads the screen, sends input or changes the default tool set.

1. StartProbe schedules a 15-second timer and immediately returns a fresh six-character challenge with status pending.
2. The client reads that challenge, reverses its characters and submits FinishProbe. The answer depends on the first response.
3. FinishProbe timestamps the first correct answer **before** waiting for the timer. It returns the final report. An incorrect answer does not count and repeated correct joins use the first timestamp.

A positive result requires `before_deadline=true`. The `next_call_ms` interval includes protocol and client overhead. It cannot isolate inference time. `overlap_ms` is the earlier of the second request and the configured deadline, measured from scheduling. `remaining_ms` is the unused timer interval when the request arrived. A late join does not prove that the client cannot overlap work.

## Reproduce

From the experiment worktree, run `uv sync --frozen --extra dev` and `uv run --frozen python -m pytest experiments/pipeline -q -s`. The stdio test uses a scripted client with a one-second pause. Run it separately from the real-model test.

For a real client, register a temporary server named `overlap-probe` in a disposable workspace. Set the command to the absolute path of this worktree's virtual environment Python and pass the absolute path of `experiments/pipeline/probe.py` as its first argument. Optionally pass `--receipt` and a fresh absolute output file. The report contains only status and timings. Use a fresh server process and a new receipt path per trial. Remove the temporary registration after testing.

Suggested prompt

> Only use overlap-probe. Call StartProbe exactly once. Immediately call FinishProbe with the challenge characters reversed. Return its result. If the tools are unavailable, stop.

## Boundaries

The timer stands in for independent read-only work. A positive result does not show a speedup in desktop workflows. A live implementation must preserve ordering, focus and ownership checks, validate the preceding result before dependent actions, and cancel queued work on physical Esc, disconnect or explicit release. This experiment does not dispatch background desktop actions.

## Optional desktop experiment

The regular desktop server has a separate, default-off experiment. Use an isolated cooperative stdio process with WINDOWS_MCP_PIPELINE=1. Restart without the variable to disable it. HTTP transports ignore the switch. No additional MCP tools are registered.

Use one Batch when all steps are known. If planning really needs another turn and can proceed without knowing whether a control is ready, the first Batch can return early.

Example first Batch (replace the title and labels with observed names)

    {"window":"Options","steps":[{"op":"activate","role":"TabItem","text":"Advanced"},{"op":"prefetch","role":"ListItem","text":"Beta"}]}

Only a PIPELINE_PENDING response includes a ticket. This is not confirmation of readiness. Copy the returned ticket into the next Batch.

    {"window":"Options","steps":[{"op":"resume","ticket":"<ticket>"},{"op":"activate","role":"ListItem","text":"Beta"},{"op":"verify","role":"ListItem","text":"Beta","selected":true}]}

The server queues a read-only UIA lookup on its single existing worker. No hardware input is queued. Polling has a two-second budget, though a native UIA call can block longer and delay other calls. Resume consumes the ticket and checks the foreground window, title, process, control generation, user interaction epoch, unique visible enabled control, runtime ID and rectangle again. Tickets expire after 20 seconds or earlier on control release. A failed recheck requires fresh observation. Do not replay prior actions. Physical Esc still stops control.

Shortcut, activate, fill and verify can accompany the markers. Bind the exact foreground title. To check a **known owned dialog** after a shortcut or button, set only the final prefetch step's window to its exact title. The next Batch must bind that dialog directly. A foreign window, changed owner, different handle, changed control, user interaction or expired lease invalidates the check. Do not combine markers with recipes, screenshots, non-default error handling or state dumps. Other tools do not participate in this ticket protocol. Never count a pending check as proof of success.

### Compact steps and local checks

In the opt-in cooperative server, an array may mix literal strings and objects. The strings expand once before validation. There is no command interpreter, interpolation or chaining with semicolons. Use an exact foreground window title and the default stop-on-error behavior. Short forms:

- `key ctrl+tab` or `key alt+f,a` sends an ordered shortcut sequence under the original per-chord checks.
- `go TabItem General` activates an exact named target. `see Button Apply` verifies availability only.
- `next Button Apply` starts a read-only check in the same window. `resume TICKET` consumes it.
- For values and punctuation-sensitive arguments keep the normal object form. Short arrays also accept fill, paste, set_number and grid objects outside the ticket protocol. Use the original all-object interface for coordinates, window switching and recipes.

Example for a known modal transition with a necessary planning break:

    {"window":"Editor","steps":["key ctrl+p",{"op":"prefetch","window":"Print","role":"Button","text":"Cancel"}]}
    {"window":"Print","steps":["resume REPLACE_WITH_TICKET","see Button Cancel"]}

Group stable work in roughly 6–8 actions. Plan only 2–5 near transitions and stop at an unknown surface. The plugin rechecks the interaction epoch and held input at local boundaries and retains each existing foreground check. Boundaries account for chord count, activation, target switches and UI transitions. They never split a shortcut sequence, queue subsequent input or turn a failed segment into a retry. The planning sizes are guidance, not hard limits on legacy arrays.

### Timing check on Windows

A disposable WinForms dialog enabled its list 1.2 seconds after switching tabs. Each path selected Beta, verified selection through UIA and independently checked the fixture's selection event. Two repetitions per path, in forward and reverse order. Two-call cases used a fixed 0.75 second client delay. Elapsed seconds exclude startup and reset.

| Method | Run 1 | Run 2 |
| --- | ---: | ---: |
| Verify before client delay | 2.466 | 2.470 |
| Verify after client delay | 1.453 | 1.452 |
| Prefetch during client delay, recheck on resume | 1.741 | 1.734 |
| One Batch with known steps, no client delay | 1.741 | 1.707 |

The test also released control before resume and verified that no item was selected. This small synthetic comparison does not measure model latency or end-to-end performance in a client.

## Quality and timing checks

In the cooperative experimental stdio server, pass a short public checklist on the first Batch, for example `review={"items":["layout","title","path","reopen"],"seconds":600,"batches":60}`. The two budgets are optional estimates from that Batch to the latest Batch, not hard limits or a count of all tools. Give `review={"checked":["title"]}` on a later call only after observing evidence. Replacing the list starts a new review. ControlStatus reports outstanding checks and release resets the review without blocking the user. The list is model-reported, never an independent certification. An empty list is not proof of quality.

For any supported UIA graphic, use original screen pixels and half-open rectangles. `graphic(mode="inspect",loc=[x,y],avoid=[[left,top,right,bottom]])` returns the current bounds, containing viewport, whether the supplied rectangles are clear and the nearest legal corner. With `mode="place"` an exact target stays exact by default. If the task permits nearby placement, set `fit=true`, supply the desired `to` and 1–16 observed avoid rectangles. The closest clear position is selected by Euclidean distance. Check the final bounds and a readable screenshot, particularly after reopening. A target too large for the remaining space returns NO_SPACE without dispatch. Close an unnecessary panel or adjust the layout only when appropriate, then remeasure. No new chart, copy, cut or resize is generated.

Batch remembers the clipboard sequence for a confirmed pending Ctrl+X across calls in the same opt-in server. Clipboard-based replacement is refused until the transfer is resolved. This is not a global clipboard lock. Independent tools, applications and other clients can change the clipboard. Never replay an uncertain transfer. Use direct navigation without pasting text, then verify the destination.

The local UIA readiness poll retains the caller's timeout. Fast providers use a shorter backoff cap. Expensive providers keep the original longer backoff. Explicit evidence requests remain available on local geometry errors, while redundant automatic state and image captures are skipped.
