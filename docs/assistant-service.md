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

## Supporting an existing native central conversation

The owning monitor can instead set `assistant.native` with `conversation_id`,
`thread_id` and `source_id` matching its existing `native_user` source, plus
`native_support_config` pointing to the existing voice-controller configuration.
This mode keeps that loaded native conversation as the reasoning owner. The user
continues in its existing Orchestrator window; the support socket is not another
chat entry. The implementation lead's conversation is separate.

The same monitor retains the same database and source cursors. Its existing
`team_context` read response includes `conversation_support`, worker health and
an original-event reference. Bounded developer evidence is submitted to the exact
loaded home thread with `thread/inject_items`, without starting a turn. Queued
context is not proof of model consumption. Native backing reasoning can reconcile
requested changes through `native_commit`, using the latest captured original
user event and basis revision; new input invalidates older authority.

Native realtime delegation wrappers contain mixed speech and are evidence only.
Historical rows remain intact but are labelled accordingly; future wrappers do
not create user intents. Separately observed transcripts require explicit roles,
an observed subsequent home-session start, continuous subscription and confirmed
media identity. User transcripts preserve their original wording without
redispatch; assistant transcripts cannot authorize changes. Missing attribution
is a reported coverage gap. Wrappers fence older instructions even when no
original voice transcript was captured.

Automatic realtime context publication remains disabled: the installed append
method lacks atomic expected-session enforcement. Backing-history injection does
not establish spontaneous realtime awareness. Existing subscription voice and
native handoff to the backing agent remain in place. Laptop and phone experience
require separate physical acceptance. Source outages and incomplete review remain visible rather than being masked by
successful polling. The WSL analyst uses a tool-free child command path to avoid
the blocked system-bubblewrap startup probe, retaining read-only policy. Calendar
reads carry the connector account identity required by the current tool schema.

To deactivate, remove the assistant configuration and restart only its owning
monitor. Preserve the additive tables and any newer user records. Restore a
consistent database backup only for explicit corruption recovery, never as a
routine rollback that would discard subsequent user work.

## Current native session inventory

Native support lists verified live panes separately from registered control targets.
A reachable parked conversation is labelled as parked; its old alias does not imply
that it owns current project work. Standalone native sessions remain identifiable
and readable without resuming their history into another worker. `native_sessions`
returns that inventory; `native_read_session` accepts its exact `thread_id` and
returns bounded original recent messages with source references and roles.

Backing snapshots omit old synthesis bodies, repeated error records and user-turn
identifiers that merely cause an unchanged snapshot to repeat. Current decisions,
commitments, recent findings, worker replies and material coverage gaps remain
bounded, with originals available through the existing scoped memory tools and
native session reader. Absence of recent synthesis is stated explicitly.

## Native F8 and actual standalone workers

The voice controller receives authenticated readiness from native F8 launchers.
For home on the shared backend it pairs that readiness with the observed exact
session start. A standalone target uses its existing pane, thread and process,
fresh launcher readiness and pidfd-scoped release; it is labelled
`native_media_only`, with no invented backend session ID or transcript capability.
The launcher and its Windows audio child count as one media owner. Separate
launchers remain separate owners.

A committed return queues a backing-context reference to the actual worker's
thread so home can retrieve its original recent history. It does not invent a
summary or claim the worker completed. Restarting the controller preserves
external native F8 calls, but an already-running launcher cannot replay readiness:
the user must end and restart that call once before routing ownership is admitted.
Automatic realtime context publication remains disabled; native backing handoff
and the user's physical switch/return experience are separate acceptance checks.
