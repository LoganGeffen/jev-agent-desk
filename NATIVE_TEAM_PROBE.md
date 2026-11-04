# Disposable native team tool probe

`probe_team_native.py` checks the native Codex dynamic-tool boundary using a new persistent thread and a temporary synthetic SQLite store. It makes two bounded real model turns using existing CLI authentication. It never attaches to an existing thread, requests microphone/speaker access, or reads communication sources.

Run from the configured project virtual environment:

```sh
python -m unittest test_team_native_probe -v
python probe_team_native.py --output .run/native-team-probe.json --timeout 120
```

The model defaults to the native catalog's default. `--model NAME` requires an exact catalog match; it never silently falls back. Timeout is per protocol request/turn, at most 300 seconds. Each turn accepts at most eight dynamic-tool callbacks. This live probe is separate from synthetic test discovery and spends subscription allowance.

## What a passing receipt establishes

1. The host writes an exact synthetic directive durably before starting inference.
2. The native thread invokes `team_ack_directive` and `team_read_state`; the callback must match the exact thread and turn.
3. Acknowledgement references an existing authorized directive. Model arguments cannot invent authority or replace its text.
4. The host commits a receipt before returning tool success. Duplicate call IDs are idempotent only for identical input; changed input is rejected.
5. After closing both app-server and SQLite, a fresh app-server resumes the same thread without receiving another `dynamicTools` declaration.
6. The resumed model actually calls the restored read tool and receives the persisted acknowledged directive. Native completion events report successful tool results.
7. The disposable thread is archived. Its synthetic native history remains in the normal CLI archive; the temporary database and workspace are removed.

The JSON report records CLI/model versions, exact synthetic thread/turn/call IDs, callback receipts, completion events, checks and limitations. It contains no authentication values, raw reasoning, or private source data. Protocol failures retain method and error code; raw provider stderr is captured privately during the process and is not included in the report. A failed cleanup is explicit rather than claimed successful.

## Isolation and authority

The process uses existing CLI authentication without copying credentials or editing global configuration. Per-process overrides disable configured MCP servers, apps, plugins, hooks, shell tools, web search, delegation and host skill discovery. The thread has no execution environments and uses read-only permissions. Project instruction loading is disabled for this isolated probe. The current implementation supports configured MCP names composed of letters, digits, hyphens and underscores; an unexpected name blocks startup instead of guessing an override.

The synthetic store models a host-authorized receipt seam, not natural-language interpretation or the production team runtime. The host records authority before inference and binds it to the native turn; the model only acknowledges that existing source. Integrating `team_runtime.ConversationTools` must retain runtime-supplied `UserPrincipal`, exact identity validation, and the distinction between authenticated user directives and worker proposals.

## Evidence and limits

On 2026-11-04, CLI `0.166.0` with catalog default `gpt-6.1-sol` passed the disposable ack/read and restart/resume sequence. Eight synthetic tests cover stale thread/turn rejection, invented directives, changed duplicate calls, exact persistence, transaction failure, extra arguments and callback ordering before the turn-start response.

This does **not** establish physical phone/native voice behavior, live voice reconnect, background/foreground turn concurrency, deployment uptime, source monitoring, full team coordination, or integration with `team_runtime`. Those remain separate acceptance checks. The callback API is experimental; regenerate the installed schemas when changing its protocol contract:

```sh
codex app-server generate-json-schema --experimental --out /tmp/team-native-schema
```
