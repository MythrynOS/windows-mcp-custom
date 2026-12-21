# Measuring overlap between MCP calls

This opt-in experiment runs in a separate stdio server. It never imports the desktop controller, reads the screen, sends input or changes the default tool set.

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
