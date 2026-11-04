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

## Actual core runtime mode

When `team_runtime` is available, use:

```sh
python probe_team_native.py --core-runtime --output .run/native-team-core-probe.json
```

For separate development worktrees, set the import path explicitly:

```sh
PYTHONPATH=/path/to/core-worktree python probe_team_native.py --core-runtime --output .run/native-team-core-probe.json
```

This mode uses `TeamRuntime.record_user_intent` and `admit_correction` only from the host with an exact synthetic source, before inference. `team_read_state` calls the actual `ConversationTools.team_context` seam with a host-owned principal and scope. The model-facing catalog never includes arbitrary intent admission; `team_ack_directive` only acknowledges the already captured directive. After restart, the native callback must retrieve the same authoritative core decision. The core database and receipt sidecar are separate temporary stores: this probe does not claim an atomic production transaction across them.

Three additional tests run when `team_runtime` is importable. They check actual context/provenance, restart persistence without readmission, and that model calls cannot invoke ingress or advance the mandate. Without the optional package these tests are explicitly skipped.

## Evidence and limits

On 2026-11-04, CLI `0.166.0` with catalog default `gpt-6.1-sol` passed the disposable ack/read and restart/resume sequence. Eight synthetic tests cover stale thread/turn rejection, invented directives, changed duplicate calls, exact persistence, transaction failure, extra arguments and callback ordering before the turn-start response.

This does **not** establish physical phone/native voice behavior, live voice reconnect, background/foreground turn concurrency, deployment uptime, source monitoring, full team coordination, or complete team-runtime scheduling/effect integration. The optional core mode tests only host directive admission and native context reads. Those broader properties remain separate acceptance checks. The callback API is experimental; regenerate the installed schemas when changing its protocol contract:

```sh
codex app-server generate-json-schema --experimental --out /tmp/team-native-schema
```
