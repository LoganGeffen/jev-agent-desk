# Conversational assistant service

The opt-in assistant runs inside `TeamMonitor`, using its existing `TeamRuntime`
database, sources, scheduler, supervision and scoped memory. It adds ordered
conversation records, native backing reasoning, worker connections, delegated
assignments and attention reconciliation. It does not replace the classification
model named Jev, the browser Jarvis conversation, or installed voice services.

## Start an isolated instance

Add `assistant` to a monitor configuration. Use a private directory and a separate
socket; do not open a second runtime against a database already owned by a monitor.
The installed monitors must be changed through their owning process at a suitable
activation boundary. Nothing in this change modifies their configuration.

```json
{
  "db": "team.sqlite3",
  "socket": "monitor.sock",
  "scope": "project",
  "poll_seconds": 10,
  "role_seconds": 300,
  "provider_timeout": 120,
  "sources": [],
  "assistant": {
    "socket": "assistant.sock",
    "principal_id": "local-user",
    "model": "gpt-6.1-sol",
    "worker_profiles": {
      "analysis": {
        "cwd": "/absolute/isolated/worktree",
        "executable": "/absolute/path/to/claude",
        "model": "haiku",
        "system_prompt": "Work within the user's assigned scope. Report missing evidence explicitly.",
        "tools": []
      }
    }
  }
}
```

Use the configured Python environment:

```sh
python -m team_runtime serve --config /absolute/private/config.json
python -m team_runtime.assistant_host --socket /absolute/private/assistant.sock --conversation my-work
```

The console records original text and shows replies and eligible updates while
waiting for more input. At home, natural requests can select an available worker,
launch an allowlisted profile or delegate an allowlisted assignment. A forwarded
message retains the original words and event reference. While a worker is selected,
subsequent text goes directly to that exact worker. The host `return_home` action
returns control without cancelling its work. The console does not interpret arbitrary
worker-directed text as a control command; native voice switching remains owned by
the guarded voice controller.

The private socket supports `open`, `user_text`, `workers`, `select_worker`,
`return_home`, `context`, `status`, `events`, `acknowledge`, `launch_worker`,
`delegate`, `track_delegation`, `reconcile_delegation` and `retry_backing`.
`--action` and JSON `--arguments` are diagnostic client controls. Clients must retain
the same conversation ID across reconnection. No network endpoint is created.
`assistant_mcp` exposes read-only context and workers; model-authored tool arguments
cannot manufacture original user input.

## Ownership and evidence

- The backing model reasons over bounded current records and can retrieve original
  evidence through scoped `team_recall` and `team_record`. It proposes state changes
  and configured actions; software admits them against the original user event,
  current recipient and mandate. Background evidence cannot authorize new work.
- Software owns committed corrections, open obligations, source cursors, exact
  process/thread identities, durable attempts, receipts and acknowledgment. A model
  reply cannot turn submission into completion or speech generation into hearing.
- Source changes and worker outcomes schedule background reconciliation. Routine or
  irrelevant updates remain context. Relevant results can become nudges. Native
  voice delivery still requires the existing media owner's eligibility controls.
- A newer user instruction fences an older answer. New terminal worker evidence or
  external source/coverage changes also fence an answer generated without them;
  one reasoning-only refresh is allowed before any proposed effects are admitted.
- A persistent Claude stream owns one process/session. An existing Codex worker uses
  its verified loaded-runtime queue; it does not paste over a composer draft.
  Restarting the assistant cannot attach to an arbitrary Claude terminal. Retained
  exchanges survive, but a lost stream is reported unavailable; no resume or
  replacement is attempted automatically.

## Durable delegated work

Configure `assistant.delegation` with `run_root`, `orchestration_root`, `agent_lead`,
optional `agent_lead_config`, and `max_heavyweight` (at most two).
`delegation_profiles` maps assignment names to isolated linked `worktree`, `agent`,
`acceptance_criteria`, optional `model`, `effort` and `review_required`. Paths and
execution policy come from host configuration, never generated model arguments.
The orchestration root must be an existing authorized policy episode.

Launches use the existing TeamRuntime grant/target/effect ledger and `agent-lead`.
Assignments survive assistant process restart; lifecycle comes from validated run
records and receipts. A blocked receipt remains blocked even if some task steps
finished. Owner completion and independent review are separate. These headless
leads are observable through their recorded tmux/run identity, but are not falsely
advertised as interactive workers. Uncertain launches never retry automatically.

## Native voice attachment

`AssistantHost(..., voice_factory=...)` accepts an optional
`NativeVoiceObservationHost` using the same service, principal, database and an
existing subscribed `CodexAppServer` connection. The voice owner must supply the
exact selected `codex-live` worker binding, guarded media fence, thread, fresh
subscription epoch and retained-start sequence boundary. This is intentionally not
a configuration option that guesses the current live call.

The observer records original native user transcripts without dispatching them
again. It records native assistant utterances separately from backing replies.
The installed protocol does not provide reliable per-utterance backing linkage or
proof of audible playback; those fields remain unknown. A sequence gap, changed
recipient or disconnected subscription stops admission. A restart requires a fresh
verified attachment. Detaching the observer never stops audio or the worker.

Application-owned voice can use `AssistantVoiceBridge` for original utterance,
backing reply, rendition, playback and interruption records. Its admission checks
preserve media ownership and prohibit old output from restarting interrupted speech.
Neither adapter is a new microphone frontend or proof of laptop/phone experience.
No live native voice service was replaced or activated by this build.

## Validation and operational boundary

The disposable actual-model workflow exercised source polling, native backing
reasoning, natural worker selection, a real persistent Claude worker continuing
while home reasoning ran, automatic attention, acknowledgment, source outage and a
fresh process reading the same database with only two recent conversation events.
A separate real-model test retrieved an older source absent from the initial view.
A detached delegated worker continued after the assistant process exited and its
validated blocked receipt informed the restarted assistant.

Protocol tests additionally exercise actual installed Codex queue/control with
synthetic inference, exact recipient/correlation, composer preservation, voice
observation and media interruption fences. Those tests do not establish model
judgment or physical audio quality. Private prompts/results remain under `.run/`
and are excluded from commits.

Production activation, end-to-end physical microphone/phone verification, native
speech-to-backing attribution and live reattachment of arbitrary Claude terminals
are not claimed. The existing browser path remains separately operable. Stop the
staged monitor to stop this service; detached delegated jobs remain independently
supervised and must be handled by their exact run identities.
