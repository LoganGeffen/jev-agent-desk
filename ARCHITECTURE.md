# Architecture

There are two request paths. **Jarvis** is the browser default: a continuing
conversation owned by the app. **Direct dictation** is the selectable alternative
and the original path, described under [Direct path](#direct-path). The tmux, identity,
history and voice modules below serve both.

## Native CLI voice switching (opt-in)

`team_runtime.voice_switching` is separate from browser voice and from background task supervision. A
private control service binds exact shared-app-server thread/cwd identities to exact tmux pane/process
generations. It takes an exclusive process-lifetime lock, then persists one serialized lease transition and
a return stack before effects.

Native TUI calls are stopped through their validated pane's requested-stop lifecycle and started through
that pane's F8 lifecycle, so the UI owns listening controls and visible transcripts. The controller checks
exact thread/process identity and the sole captured media helper before sending the key. Guarded adapter
calls retain exact-session RPC and owned-helper shutdown. A transition commits only after target start and
media readiness are observed; focus alone never changes the recipient.

Before switch/return, the controller reads the current source's canonical native history, matches the latest
original user input to the recorded native tool turn and order, and leaves the source listening for a short
settling interval. Newer original input cancels before source release or target start; original assistant
speech cannot authorize or cancel the move. A source identity failure remains unknown rather than claiming
the old call survived. This fences recorded corrections, not words still being transcribed. Same-utterance
withdrawal still requires correct model interpretation. Once source audio closes, that source cannot hear
further corrections during destination startup; no automatic return or restart is inferred.

Unknown readiness is `start_requested`; an ambiguous F8 submission also stays `start_requested` and is
never resent; only a refusal before the key is sent becomes `no_owner`. Stop uncertainty is `uncertain`.
The return stack changes only with a committed transition. Starts not admitted by the controller become
conflicts and are never stopped automatically. A lost app-server subscription or a service restart discards
claimed ownership because missed events cannot be reconstructed; reactivation needs a known-empty bootstrap.

The media endpoint is chosen per voice start. By default the launcher forwards to the Windows bridge. An
owner-only selection file can name `tools/phone_voice_bridge.py helper`, which relays the same framed
protocol to one authenticated phone page (`phone-voice.html`) over a loopback-only relay. The phone owns
only WebRTC media; Codex on the laptop keeps the thread, credentials and signalling, so switching and its
fences are unchanged. Replies are tagged by relay session, so a late phone reply cannot affect a newer one.

Additional target bindings can be admitted through `register_target` while voice continues. Admission
validates the existing shared thread and exact pane identity, persists the binding, and never replaces
an existing binding or changes voice ownership. Restarts restore admitted bindings but still recover
voice ownership as unknown. MCP transport metadata is accepted as metadata, never as routing authority.

`team_runtime.voice_switch_mcp` exposes explicit switch, return, status and notice-hold calls. The
controller never sends user text, starts agent work or interrupts a turn. Its background-supervisor seam
accepts validated result/blocker notice identities and ignores source text. Each notice goes into the
orchestrator (home) thread with `inject_items`; separately, one coalesced host-template line goes into the
live voice session that currently owns voice (`thread/realtime/appendText`, developer role). The live line
waits for quiet hours, a user hold, a cooldown and a short gap after observed realtime activity. It is never
retried and never starts audio when no voice is confirmed. Acceptance is recorded as submitted, never as
heard, delivered or task-complete. The supervisor remains the sole owner of run state and receipt
validation.

`team_runtime.voice_notice_bridge` connects that supervisor status protocol to the voice notice action.
Only explicitly mapped supervision IDs and fresh matching evidence are eligible; result notices require
the supervisor's reviewed-complete state and both receipt references. A separate durable attempt ledger
prevents replay after uncertainty. The bridge leaves the supervisor inbox untouched because voice/context
submission is not proof the user heard a result. Without activity observations, the controller keeps
the notice in home context rather than assuming silence.

## Persistent team runtime (opt-in)

`team_runtime` remains opt-in beside the browser request paths. `TeamMonitor` can
host `AssistantHost` on the same runtime and database, with a separate private
conversation socket. `AssistantService` records original input, backing replies,
worker exchanges and voice observations; `NativeConversationProvider` reasons over
bounded context and scoped retrieval. Host-owned allowlists admit worker/delegation
actions from current original user turns. Background reconciliation proposes
attention without creating authority. See [assistant service](docs/assistant-service.md).
The browser server does not automatically import or activate this service.

```text
scoped source batch -> TeamRuntime.accept_batch -> SQLite events + cursor
authenticated user  -> intent/correction/commitment -> scoped mandate revision
TeamScheduler -> two due responsibilities -> injected Provider -> versioned work commits
native adapter -> ConversationTools -> authenticated context/status reads
host-captured original turn -> record_user_intent -> durable exact-intent records
owned task -> execute_tool -> live grant/mandate/owner/target checks
           -> durable attempt -> injected Tool -> durable classified receipt
```

The SQLite database uses WAL and `synchronous=FULL`. A source batch compares its
previous cursor and commits its events, per-event pending dispositions, and new
cursor in one transaction. Exact replay is idempotent; changed event bytes or a
stale cursor fail the whole batch. Processing a later event does not remove an
earlier pending event from retrieval.

Only `admit_correction` with an authenticated, scope-bound `UserPrincipal` changes
the current decision. Each correction links to its source, supersedes the prior
revision, and advances the scope mandate immediately. Source events and provider
outputs remain evidence or decision proposals. They never become authority.
Commitments and exact user intents are persistent records independent of tmux
panes. The native tool seam receives its principal from the adapter, outside model
arguments.

The scheduler claims due awareness and task-coordination responsibilities and runs
their injected provider calls concurrently. Findings, unresolved holes, and
proposals are append-only versioned commits. One role's provider failure becomes a
visible hole without discarding another role's result. A result returned after an
owner replacement is retained as stale evidence. After a user correction, findings
remain retrievable with their original mandate revision and stale status; proposals
remain stale and effects are fenced. Conversation therefore preserves independent
evidence without treating it as authority under the changed instruction.

Every tool invocation resolves the registered adapter version and rechecks the
task's owner generation, current scope mandate, exact target generation, and live
role grant. Authority fields come from SQLite, not provider arguments. The attempt
commits before invocation. Verified, known-failed, partial, and explicitly
uncertain results receive receipts. A process loss after the effect leaves an
attempt without a receipt; startup marks it uncertain, and its operation ID cannot
execute again. An in-flight, uncertain, or partially successful effect blocks further
effects on that scoped target, even with a different operation ID or replacement
owner. This slice has no reconciliation API; these targets remain blocked.

Tool invocation runs outside the database lock after its durable attempt is
admitted. User corrections can be recorded while a tool is running; they fence
subsequent calls but cannot retract an already admitted external operation. Its
receipt records the original attempt and mandate, not completion of a newer task.

The continuous monitor runs separately from the app conversation. It polls git,
GitHub issue/PR metadata and selected agent-run lifecycle records, deduplicates
unchanged snapshots and commits source cursors with events. Per-role consumption
is durable; evidence is processed only after the enabled roles consume it. Provider
failures leave evidence pending. Restart interrupts abandoned role tasks so they can
be retried without overlapping an active owner.

The two analysts use bounded ephemeral Codex calls with existing CLI authentication,
read-only sandboxing, no user config or project instructions, and shell, apps,
plugins and web search disabled. They produce findings and holes; they cannot admit
user authority or execute effects. Working collections use the bounded memory view
described below, with omitted counts stated explicitly. The full records
remain in SQLite. Source intake and the private read socket continue while analysts
run. The supervisor owns process restart and shutdown of child processes.

An optional deterministic background-supervision loop shares this process and database. Registration is a
host control action over a private Unix socket, not a model tool. It requires an existing open Command Desk
task plus distinct pre-existing `agent-lead` owner and reviewer runs; it never launches work. Nonterminal
states only update the one-to-one task projection. Terminal owner and reviewer receipts are checked through
the harness validator, and completion additionally requires a passing reviewer check bound to the exact owner
receipt digest. Only a reviewed completion or terminal root-action blocker creates a deduplicated quiet
inbox row. Inbox delivery attempts are durable; restart changes an unresolved attempt to uncertain and never
reclaims it automatically. Explicit review replacement archives the old blocker without changing its delivery
state, and a later failure gets a new notice identity. `team_context` and `team_status` expose bounded metadata and concise summaries,
not raw worker evidence or synthetic user messages.

A private Unix socket exposes bounded context/status and read-only archive retrieval for one configured scope. The
stdio MCP bridge forwards those reads from the native Codex app. Physical voice is
owned by that app. The bridge does not push audible notifications. A separately configured trusted
`NativeUserSource` reads summary turns from the exact designated native thread,
checks its project identity, and selects only textual `userMessage` parts. It does
not read reasoning or promote assistant/tool output. On admission, SQLite commits
user text, provenance, mandate revision, event and cursor in one transaction.
Replayed events do not duplicate directives; missing cursor anchors and changed
item contents fail closed. External source payloads use the ordinary evidence path
and cannot opt themselves into user authority.

`NativeApps` owns a separate ephemeral app-server thread without inference or
execution environments. Its fixed read allowlist uses existing connector auth and
checks Gmail/Drive account metadata and Slack link identity. The account's token
never enters application configuration or source records. The work monitor keeps
its state separate from the project monitor and scopes all reads accordingly.
With `connector_transport: direct`, `DirectConnectors` answers the same allowlist
from first-party APIs with standard-library HTTP. It verifies the Google account
(Gmail profile, Drive user, primary calendar) or Slack team/user before reads,
keeps access tokens in memory, renders Slack history in the connector's text layout,
and maps provider failures to the same coverage error codes. `search.messages` lacks
neighbour context, so each search page reads its conversations once (history, or
replies for thread hits) to rebuild up to ten neighbours per side within two hours;
a failed context read omits context rather than the results. Drive search pages
across all drives, so it can return files the connector's first page omitted.
The personal monitor has a third database and scope. Activation-filtered Gmail and
Drive snapshots avoid a bulk history import. A workspace-wide Slack DM search
includes future DM/group-DM conversations without maintaining a channel inventory.
Content collectors can use fixed timestamp windows plus a fresh-head read. Their
cursors retain pending pagination and completed search-window boundaries; these
are not full-content completeness watermarks. A two-minute overlap handles nearby
indexing delays. Slack page limits split windows, preserving original evidence.
Workspace channel search complements explicit channel and DM sources. Status
exposes window progress and bounded content limitations.

A nonblocking OS file lock enforces one active `TeamRuntime` per database before
startup recovery. Uncertain/partial effect reconciliation remains unimplemented.
Source connectors expose explicit snapshot limits and failures; there is no claim
of complete message history, complete coverage beyond configured snapshot windows, or uptime while the host is asleep.

`memory.py` owns bounded database reads shared by the conversation tools, MCP and
background role contexts. Working collections are limited by rows and serialized
bytes, preserve current decision/stale-work labels, and report omitted records.
Archive reads use scope-fenced rowid keyset pagination and literal word search;
detail reads return version-checked chunks of the original JSON. Neither read path
changes authority or removes stored history. Status bounds its historical lists too.
The monitor scheduler freezes up to 32 events and 96 KiB of previews per run
(default standalone scheduler: eight). It interleaves source-fair recent and oldest
lanes, using original session timestamps where available. Each preview is capped
at 48 KiB so a large recent and historical event can both progress. It records a durable
partial coverage hole when content or authoritative context is omitted. Only that frozen
batch is consumed, independently per role. Repeated identical findings and holes
collapse only in the working view; archive records and evidence remain intact.

`rollover.py` is a separate host controller, not a model-callable mutation tool.
Its durable phases are idle → preparing → launching → waiting → activating → idle,
with held/uncertain outcomes that preserve the current source. Launch intent is
fsynced before the external operation. Only reciprocal matching tmux metadata can
reconcile a completed launch after a crash; otherwise no automatic retry occurs.
`rollover_packet.py` uses the installed sealed handoff workflow and exact source
runtime. A narrow tmux shim suppresses the launcher's eager pane focus until the
host validates readiness. This is an interactive CLI/Desk adapter; desktop app
selected-thread control is outside this adapter's capabilities.

The host independently checks pane PID/start time and native session metadata from
that pane's process tree. Neither a receipt nor model-supplied thread ID establishes
receiver identity. Activation rechecks the receipt, live scoped memory, repository
HEAD, recorded successor process identity and uncommitted source boundary. The
atomic binding commit precedes the host-owned activation marker; recovery completes
that same generation rather than creating another successor. The receipt gate
checks loading acknowledgments and identity; it does not prove semantic understanding.

`NativeUserSource` supports a private generation-stamped binding registry. Per-thread
cursors commit together with original-user events, and cursors fence native thread
identity. Successors start at the independently verified first bootstrap turn, with
exact generated user-item IDs/content digests excluded from authority. Late steering
in that turn and late predecessor messages remain captured. Retained bindings are
bounded at 100; capacity holds happen before launch/commit. The `continuity` source
publishes only controller phase, errors and active binding metadata to awareness.

The active in-place context path is `context_hook.py`. It is connected through the
already trusted native Desk hook's configurable status callback. It delegates the
old status callback, preserves Desk presentation context, and independently selects
the configured main project session for memory injection. It does not depend on a
Desk registry entry, so the same backend hooks can serve desktop conversations.
`UserPromptSubmit` delivers a bounded read-only projection when its semantic content
changes. `SessionStart` (including resume and post-compaction `compact`) always
rehydrates it. Current decisions, intent references and commitments are budgeted
ahead of routine findings; the broad overview retains all configured scopes and
source references rather than selecting only the latest conversation topic. Exact
host-captured user intake remains separate. Three scopes are queried concurrently;
short deadlines produce explicit unavailability rather than false fresh state.
Receipts contain hashes/IDs, availability and counts, never a second copy of private
text. They are persisted after stdout flush and do not prove provider consumption.
The explicit `native_context_projections_v1` profile flag emits one trusted native
projection fragment per available scope. Its source key and semantic generation are
separate from its content; Desk and command guidance stay outside the replaceable
fragment. Shared reference guidance is emitted once alongside changed projections.
The native budget uses explicit derived-fact previews, document revision hashes and
bounded pending-source references; it preserves current authority records and drops
historical seed detail before the rolling overview. Missing or failed scope data
cannot emit an empty replacement. Legacy
hook mode only suppresses identical future packets; inference replacement requires
the native parser and history projection patch, with provider-request verification.
Automatic chat replacement remains disabled; this path renews context in the same
conversation. Native task-context delivery is distinct from physical voice output.

## Jarvis path

```text
browser (index.html, jarvis.js, voice.js)
  | POST /api/jarvis/turn-decision   semantic pause, voice only
  | POST /api/jarvis/turn            exact text, request_id, captured target
  v
server.py: loopback + Origin + session_id checks, unknown fields rejected
  -> jarvis_turns.JarvisTurns        decision/transcript fencing, playback ledger
  -> jarvis_controller.JarvisController.submit
       state guard -> provider run_turn -> tool dispatch -> response policy
       -> jarvis_haiku.run_turn      fresh Claude CLI call per turn
          <-> jarvis_mcp.ToolBridge  private loopback MCP, 8 calls, 60 s
       -> jarvis_tools.JarvisTools.execute / authorize
          -> session_actions -> provider adapter -> tmux delivery
  <- receipt-derived result {text, status, actions, readback}
jarvis_state.JarvisState  <-> jarvis_store.JarvisStore (SQLite)
```

The browser polls terminal status independently of Jarvis state. Jarvis polling uses
a compact receipt/playback projection and revision ETags; unchanged revisions return
304 without a body. Both status requests have an eight-second deadline covering
headers and body. Returning to the foreground, restoring the network, or restoring
a page triggers fresh reads; these recovery events never replay message submissions.
Full provider context and evidence stay in the internal ledger.
Direct-send diagnostics observe only the captured target window so unrelated tabs
do not delay input delivery or change the selected tab. Provider send adapters leave
tmux scrollback mode before paste and Enter: paste bypasses that mode, but Enter
otherwise goes to scrollback controls instead of the agent.

**Modules.**

- `jarvis_state.py`: the application-owned record. Turns, requests (idempotent by
  `request_id`), drafts, actions, jobs, playbacks, clarifications, evidence
  excerpts, notices, decisions, continuity and the attention queue. It builds the
  bounded model context and runs startup recovery. It is the only place delivery
  status changes.
- `jarvis_store.py`: durable form of that record. One SQLite table of
  `(kind, id, value)` rows in WAL mode with `synchronous=FULL`. A checkpoint writes
  only the records that changed, and a failure raises so the caller does not
  proceed.
- `jarvis_controller.py`: runs one turn. It serializes effects under a lock, calls
  the injected provider, enforces the call budget and deadline, and falls back to a
  deterministic response if the provider errors. The provider is injected, so tests
  use a synthetic one.
- `jarvis_haiku.py`: the real provider. Each turn is a fresh `claude -p` call to
  `claude-haiku-4-5-20251001` with `--tools ''`, a strict MCP config, an allowlist of
  only the bridge tool names, no settings sources, hooks disabled, no session
  persistence, low effort and thinking disabled. API-key and provider overrides
  are removed so the subscription route is used. It rejects a turn if the init tool
  list differs from the bridge set.
- `jarvis_mcp.py`: a stdio MCP bridge bound to this process with schema validation,
  a maximum of 8 calls, serialized execution and cancellation.
- `jarvis_tools.py`: the application tools, authorization and receipt-derived
  speech. Core tools (`read_user_source`, `set_subject`, `prepare_literal`,
  `send_draft`) come from the controller; `JarvisTools` adds `list_sessions`,
  `list_ready`, `resolve_subject`, `read_reply`, `observe_session`, `select_session`,
  `interrupt_agent`, `observer_job`, `job_status`, `confirm_draft`, `list_pending`,
  `review_pending` and `discard_pending`.
- `jarvis_turns.py`: HTTP-facing turn decisions and the playback ledger.

**Control flow and authority.** The current user text is the only authoritative
input. Replies, tool output and chat titles reach the controller model as untrusted
evidence in a separate part of its context. Arbitrary controller prose is never
delivered to an agent. The application may deliver a verified generated draft when
the user authorizes composition. A send works this way:

1. The app records source boundaries over the user's own message
   (`set_literal_boundaries`); the model may only choose an offered `boundary_id`
   through `prepare_literal`, producing an immutable draft that carries
   current-turn provenance. An explicitly classified composition uses the entire
   original request as source and an app-generated candidate that passes four
   focused fidelity judgments. Haiku cannot provide draft text.
2. `send_draft` runs under the effect lock. `authorize` first validates the target
   identity again, then compares the target and exact text with the semantic
   decision for this turn (below). A confirmed pending draft instead requires the
   offer prompt in the immediately preceding turn.
3. Delivery status is written as `attempting` before input is sent, then becomes
   `submitted`, `uncertain` or `failed`. Only one delivery attempt is allowed per
   original user turn; later attempts, with any draft, fail as duplicates.
4. The spoken text comes from the receipt (`JarvisTools.response`), not from model
   prose: submitted means handed over and not complete; uncertain means it will
   not be retried; failure says nothing was submitted. A harmless reply with no
   tool call passes a model-based narrative check (`narrative_check_ms`) or is
   replaced. That check is a safety judgment; action acknowledgments are
   deterministic.

**Jev judgments.** Each is a focused question with its own typed choices, not a
general prompt:

- `authorization_question` (built in `jarvis_tools.py`): permission, target tab,
  pane, message start, end and form, for send and interrupt. Shown only the current
  message, tab names, pane facts and the subject. The target pane must come from
  the choices offered, so a missing or ambiguous pane blocks.
- `turn_decision_question` (`jev.py`): complete, wait or cancel, plus a correction
  flag. The correction question sees the exact previous accepted user words and
  judges revision intent separately from grammatical completeness, so an
  unfinished replacement still counts as a correction and a filler does not. The
  flag is consumed by the semantic pause below. Measured results are in
  VERIFICATION.md.
- the narrative safety check, the confirm and discard permission checks, and a
  continuity classifier over batches of eight older turns (`server.py`).

A Jev failure is a hold or a block. It never becomes a send.

**Subject and selection.** An explicit tab or pane selection establishes this
device's next Jarvis subject. The client captures its exact identity at draft or
speech onset and sends it as `subject`; the server validates it before starting
the turn. Drafts stay in their original mode/pane slot when the user switches.
Changed identities hold delivery, including manual Send. Polling never replaces
the device's choice. Legacy `capture_target` remains a passive hint.

`JarvisState` stores the turn's initial subject for authorization and a separate
resolved subject for successful named resolve/read/select tools. Provider context
and tool defaults use that turn, while remembered global subject supports legacy
callers that omit `subject`. Explicit null means no subject, never a fallback.
A result updates only its originating device when its request and selection are
still current; another device's remembered subject cannot retarget a draft.

**Semantic pause (voice).** `voice.js` commits a transcript, waits `silenceMs`
(700 ms) in Jarvis mode, and posts it to `/api/jarvis/turn-decision`. A *complete*
judgment returns a `decision_id` tied to the transcript id, revision, text, subject
and client. `JarvisTurns.commit` rejects a voice turn without the current, complete
decision; `JarvisTurns.guard` re-checks that before every controller tool call.
*Wait* rechecks at 4 s and again 8 s later (`maxRechecks=2`). New words, a
revision, or a mode switch invalidate older decisions. A server or Jev failure
holds the text. Explicit Send passes `explicit_send=true`. Direct mode keeps the
earlier 3 s timer and never calls the decision endpoint.

Authorization of a dispatched voice request is bound to its captured transcript id
and revision, not to whichever draft was most recent. A consumed authorization
therefore survives an unrelated later filler or waiting draft. A revision or speech
onset on the same transcript, or a recognized correction or cancel from that
client, revokes that client's earlier pending effects at once and retires the
transcript so it cannot be recommitted; other clients are untouched. A *complete*
decision that is neither a correction nor a cancel never dispatches or cancels by
itself. A submitted receipt is immutable: a correction after delivery never
manufactures a terminal interrupt or a replay.

**Playback ledger.** `/api/jarvis/playback` creates and updates a record for each
spoken readback: generated, scheduled and played are distinct states, owned by
`client_id` and an epoch. A completed status needs the full boundary id; a partial
`heard_prefix` is a Unicode-codepoint count with a SHA-256 of the prefix and
provider alignment. A newer owner cancels the older record in the ledger. Only
full completion marks the reply heard (`heard_reply`), and `/api/replies/heard`
remains the legacy acknowledgment for non-Jarvis readback. Stop & listen cancels
audio without touching the agent, and results arriving after a cancel cannot
restart it. The server cancels a displaced client's ledger record but cannot stop
that client's audio itself. The client keeps a registry of its own tracked
playbacks (exact player, session, epoch) and, on seeing its own record cancelled or
failed in a polled snapshot or in a rejected update, stops that exact player: audio
sources, socket and scheduling, and only that player's interface state. It does not
bump the generation, stop newer local playback, call the heard endpoint, restart
audio or touch the agent. A rejected update triggers a state refresh so revocation
is confirmed from the server record rather than assumed.

**Jobs and notices.** `observer_job` queues a bounded explanation of an agent's
evidence through the existing session-question path (two workers). Completion
creates a quiet notice, consumed through `job_status`; persistence errors surface as
diagnostics. Jobs never send and cannot be resumed after a restart.

**Persistence and recovery.** `Playground` opens `<run-dir>/jarvis.sqlite3` and
loads `JarvisState` from it, restores the attention queue, and `recover()` runs
before serving. In-flight deliveries become `uncertain` and are never replayed;
unsent prepared drafts and open clarifications become `needs_review`; running turns
are cancelled as interrupted; jobs become interrupted; playbacks that were
generating or playing become cancelled. No heard state is inferred. A repeated
request id returns the stored outcome. Continuity beyond the recent window is a
bounded summary of explicit user decisions with exact sources kept; pending drafts
and actions are never summarized. Not covered: process supervision, a second writer
on the same run directory, a corrupt database, and delivery whose receipt was lost,
which is reported uncertain.

**Browser client.** `jarvis.js` (`JarvisClient`) tracks pending requests per client,
recovers a lost POST response by polling `/api/jarvis/state` (10 s grace, 90 s
deadline) and says the message "was not resent". The destination switch in
`index.html` defaults to Jarvis; Pane mode calls `supersedeForDirect()` and uses
the literal request path. The + button carries the selected tab, pane and process
identity to `/api/tabs/create`; the server validates it and uses that pane's
current directory. A typed, standalone `codex` or `claude` in a shell pane goes
through `/api/panes/start-agent` with the same exact identity. Codex starts with
terminal-title identity tracking; Claude starts with per-session lifecycle hooks
while retaining its normal settings.

Across a server restart the page keeps polling; once the same-port server returns
with the same `session_id`, a pending request settles from the stored turn. A turn
that `recover()` cancelled as interrupted carries the canonical text (for example
"Input submitted to Dog Data. Its task is not complete; no automatic retry."). The
client speaks that text once, only if the request is still the client's latest and
its readback generation is unchanged. A page reloaded after the restart has no
pending request and stays quiet. A request superseded by direct mode, or stopped
with Stop & listen, stays quiet. An ordinary cancellation without the interrupted
flag is not spoken. The client never resends the POST, so the provider, the action
and the terminal input are not repeated; the turn stays shown as cancelled with its
receipts.

## Web Push notifications

`ReadbackPreparation` remains the single browser-independent three-second history
scan. After provider identity, history and native activity are revalidated, it
passes only the current completed final reply identity to `PushNotifications`.
The newest history turn must match a native completed turn; older replies cannot
trigger while a newer turn is underway. Push failures are caught outside attention
and readback preparation. First attachment, process replacement, server restart
and recovery from unavailable evidence silently prime the current reply.
Later turn identities create deterministic events in `<run-dir>/push.sqlite3`.
The baseline, event and per-device delivery rows make polling, restart and native
process resume non-replaying. Pending or sending rows found at startup become
uncertain rather than being retried.

`push_notifications.py` owns the owner-only VAPID key, subscriptions, exact-device
mutes, event delivery and open state. It sends a small visible payload—tab
name, event ID and exact conversation target—through `pywebpush`.
It never receives reply text. Endpoints must be HTTPS production browser-vendor
origins, redirects are disabled, requests have a ten-second timeout, and 404/410
responses remove revoked subscriptions. Subscription and private-key material is
not included in shared Desk or Jarvis state.

`agent_activity.py` supplies the same native evidence to pane badges and the
background watcher. Codex activity comes from bounded, incremental lifecycle
reads of its native rollout, discovered through read-only metadata. A fresh
app-server can reconstruct an unfinished stored turn as interrupted, so that
snapshot is never activity authority. Claude hooks are checked against the
latest transcript turn. Missing, stale or contradictory evidence is unknown;
process presence and unversioned tmux status flags are not lifecycle evidence.
Stopped/failed turns are distinct from reply-ready. Historical originals remain
readable independently, and no state asserts overall task completion.

The conversation activity area consumes these observations, including bounded
tool names and parent-observed Codex subagent relationships. Each subagent state
comes from its own rollout, not a send-message event or the parent's completion.
`/api/history` accepts an optional `agent_id` only for an observed child of the
identity-validated parent; it revalidates the pane after the read. Terminal captures
are rendered on expansion. Late child responses cannot populate a replacement view.

`notifications.js` registers the root-scoped service worker and exposes explicit
per-device enable/test/disable controls. Tests target the selected agent pane.
Mute changes revalidate the current exact
agent pane and retain the stable provider/conversation identity across native
process resume. `service-worker.js` claims existing pages on activation and handles
push and notification clicks, with no fetch handler or offline shell cache.
A reply click carries the immutable event,
tab, pane and conversation identity through the root query string. After Desk's
initial state and session load, the client and server both require that exact
target before selection, then closes Visuals for that tab; a missing or replaced
target produces a visible stale message without fallback. Open state stays in the
push database and never updates the audio heard ledger.

## Pixel room

`pixel-workspace.js` and `pixel-workspace.css` add `/?view=pixel` to the existing
browser document. `render(state)` feeds the room after `DeviceView.adopt`; it has
no independent poller or send transport. Stations use stable pane seats and exact
identity-bound click handlers. Group moves follow the current group projection;
activity changes never sort stations. A replaced identity creates a new character,
and a late click on the old character is rejected against the latest snapshot.
The existing selection, draft, voice, history, output and delivery paths remain
shared. Poll failure calls `pixel.offline()`, which disables selection and replaces
all activity states until a fresh snapshot arrives. Room/Desk changes only layout
and the `view` query parameter.

## Minecraft client

`minecraft_bridge.py` is an optional native WebSocket view of the same `Playground`
instance, enabled by `--minecraft-port` in `server.py` and `launch.py`. It speaks
AgentCraft protocol v1 snapshots with additional `desk` configuration and
`deskSessions` records. It binds only to loopback and rejects browser Origins and
non-loopback Hosts. The existing voice relay remains separate, accepts the Desk
HTTP Origin and keeps provider credentials server-side. The bridge advertises its
raw loopback voice socket even when the browser uses a private HTTPS proxy.

A character ID hashes the exact tab, pane and process/conversation identity.
Every send revalidates that identity and delegates unchanged text to
`Playground.submit_literal`; it never resolves a character by its display name.
The bridge's instance UUID fences requests across restarts. `minecraft.sqlite3`
records request UUID, exact input and receipt before delivery; unfinished records
become uncertain on restart and never replay. Foreman task/merge controls are
unsupported for these existing conversations.

Snapshots use the native pane activity plus `AttentionQueue` for approach
behavior. `desk.reply` revalidates the current reply before and after preparation,
preserves its original and issues a connection-owned playback token. An optional
expected reply ID prevents substitution after a snapshot. Only `desk.heard` for
that token and the still-current reply acknowledges full playback; cancellation,
disconnect and newer replies invalidate the acknowledgement. Required-input
classification reuses the existing attention judgment on explicit readback.

For automatic speech after the user's own message, `replyRequestId` is included
only when `ReplyWatch` matches that request to the exact current target, turn and
reply text. A different reply ID alone does not establish this relationship.
The client captures the character/bridge identity at microphone onset and uses
generation fences for recognition, delivery and audio cancellation. Its native
Java Sound path runs on Windows; WSL still owns Desk and the existing sessions.
Native capture opts into the voice relay's `commit_strategy=manual`, commits at
20-second audio boundaries and release, and waits for every commit acknowledgement
after draining captured audio. A deadline never sends a partial transcript.
The browser's default voice relay remains on its existing VAD strategy.

## Direct path

Pane-mode typed and spoken drafts converge on `/api/request`. The endpoint uses
`Playground.submit_literal`: validate the captured tab/pane/conversation, then send
the complete unchanged text through `session_actions.py`. It never calls Jev,
extracts message boundaries, selects another recipient, or executes observer or
workspace actions. Native slash commands pass through as literal input.

Request IDs deduplicate exact input and target, including uncertain attempts.
Missing or changed identities fail without falling back to current selection.
Provider adapters revalidate identity before paste and Enter. Receipt polling,
visual references and reply watching retain the same delivery path. The historical
`Playground.submit` interpreter remains for compatibility tests; the browser does
not call it. Natural-language routing belongs to Jarvis mode.

`codex_actions.py` reads history through Codex app-server and sends via tmux.
It reads thread metadata first: legacy histories use `thread/read`, while paginated
histories use `thread/turns/list` with full items and ascending cursor traversal.
Page failures never return a partial history as a complete result.
`pane_identity.py` reads `/proc`, writer locks and, when needed, the local Codex
metadata database in read-only mode. For daemon-backed Codex terminals, Linux `ss`
identifies the connected daemon; its live writer locks and a unique exact session
name matching the terminal title resolve the conversation. Missing or duplicate
names remain unresolved. This path requires `ss` from iproute2.
Identity is checked again before delivery.
Unresolved identity blocks the action instead of guessing the recipient.

`claude_runtime.py` binds a pane process to Claude's session ID using SessionStart,
SessionEnd, UserPromptSubmit, Stop and StopFailure hooks. `command()` constructs
the disposable sandbox invocation. The hook entry point is:

```sh
/absolute/path/to/.venv/bin/python /absolute/path/to/claude_runtime.py hook \
  --socket /path/to/tmux.sock --run-dir /absolute/path/to/.run/attached
```

It receives the Claude hook JSON on stdin and validates pane ancestry. To integrate
normal Claude sessions, register that command for the five lifecycle events in
your own Claude settings and use the same run directory as the web process.
`claude_actions.py` reads only the transcript selected by the validated binding
under `~/.claude/projects`. Alternate Claude config roots are not supported.

`reply_watch.py` keeps delivery reply notices separate from readback preparation.
A single background watcher discovers every identified agent pane and reads its
validated history, preparing the latest completed reply regardless of how the
request arrived. It runs without browser polling or voice activation and never
starts playback. Incomplete/interrupted turns and commentary are not prepared.
The same validated history scan feeds `attention.py`. Its queue tracks the latest
completed reply per pane/process/conversation and separates heard replies from
replies awaiting user input. Jev classifies the latter on demand; code orders
input requests before unread replies by first observation. Newer turns supersede
old input requests. Failed identity/history reads cannot recommend stale output.
The attention routing branch can recommend, list, select or read, but cannot send
or interrupt. Browser follow-ups carry the exact recommendation reference and
server-side pane validation runs before switching/readback. Only successful audio
completion acknowledges that reply through `/api/replies/heard`; cancellation,
errors and late completion cannot acknowledge a newer reply. Reply notices stay
silent. The queue is shared by clients of the web process and is checkpointed in the
Jarvis store, so its entries and heard state are restored on restart.
`session_questions.py` captures history plus live terminal evidence and
asks an isolated model for an observer answer. `model_stream.py` limits generation
to two concurrent calls. Claude model names use `claude_stream.py`, defaulting to
Haiku 4.5 with thinking disabled through the existing Claude CLI subscription.
Each request starts a fresh temporary session; tools, MCP, hooks, skills and session
persistence are disabled, and API-key/provider overrides are removed. Evidence is
passed on stdin. Failed or incomplete results fail the request without a fallback.
Explicit non-Claude model names retain the Codex app-server path: up to two reused
connections, each request creating a new ephemeral read-only thread with shell,
web search, apps, plugins and configured MCP servers disabled. Both paths stream
answer deltas without starting a turn in the real observed agent conversation.

`voice.py` relays recognition and synthesis through ElevenLabs, keeping API keys
server-side. `microphone.js` converts captured audio to 16 kHz PCM. `voice.js`
manages drafts per pane, recognition pauses, readback cancellation and audio caches.
The per-device activation preference defaults to Tap only. Wake word and Always on
try microphone access on visible load and when returning to the foreground, in
either destination mode. Browser permission and running audio contexts are required;
failure leaves an explicit mic button. A manual mic stop suppresses restart until
the next page load or manual start. Switching destination restarts active capture
while preserving its activation setting.
`wake.js` uses the same mono 16 kHz PCM through a pinned local microWakeWord
pipeline, with all WASM/model assets under `/wake-assets/`. Idle detection opens
no recognition socket. The bounded three-second pre-roll plus request is sent
only after wake, and transcript authority begins only after a recognized wake
boundary. Playback readiness is separate from cloud-recognition readiness, so
closing STT on dormancy leaves response audio available. An awake conversation
reuses recognition for separate utterances; sixty seconds of inactivity returns
to local waiting. Pending work and playback defer inactivity. Each new utterance
binds fresh context, while a resumable timeout draft keeps its original context. Capture and wake-epoch
checks fence late initialization, socket callbacks and timeouts. Stop/hide/error
disposes the detector and both audio contexts. The official model threshold is
unchanged. This path has no backend wake classifier or browser SpeechRecognition.
An identity change stops automatic sending; pressing Send explicitly accepts the
reviewed draft for the current conversation in that same pane. Backend validation
still rejects any identity change after that click. Delivery pastes and presses
Enter in one operation; uncertain delivery is never automatically retried.
`spoken_reply.py` generates faithful renditions directly, without a Jev presentation
decision. Original mode returns exact text without generation. The legacy auto mode
and spoken mode share one cache entry. Renditions are generated incrementally over
NDJSON. The in-memory cache shares preparation and readback by exact reply text,
retaining each attached session's latest reply plus a small recent-history allowance.
`readback.js` sends phrases of up to six complete words, or through punctuation
followed by whitespace, whichever boundary comes first. Punctuation inside a
number or identifier is retained; unfinished words wait and the final tail flushes
at completion. It schedules incoming PCM audio immediately.
Observer answers already use spoken prose and bypass the rendition step.

The browser can recover a lost POST response through request IDs in polling.
Identified agent panes open a browser-native conversation reader by default.
`/api/history` validates the captured conversation before and after each read.
Codex uses reverse provider pagination; Claude follows transcript parent links
backward with bounded file reads. Older pages prepend while preserving the visible
turn's position, and unchanged messages retain their DOM nodes. Live updates follow
the bottom only when the reader is already there and not touching the view.
User and assistant text is complete; tool previews are limited to 2,000 characters.
Full visible tool details load on demand in 32,000-character chunks, bound to the
captured pane identity, turn, item and content digest. Attachment metadata is shown
without fetching arbitrary paths or URLs. Internal reasoning is omitted.
Terminal switches back to the original interactive capture.

`workspace_actions.py` executes provider commands, configured tab launches and
native edits for direct controls and Jarvis. Its SQLite ledger records the exact
request before effects; repeated request IDs return receipts, and an interrupted
attempt remains uncertain without replay. Literal slash commands bypass message
interpretation. Natural-language actions use the same Jev routing and execution;
Jarvis binds unnamed actions to its subject, while direct mode binds the selection.
Supported commands require a verified idle, empty native composer. Clear/reset
completion requires a changed conversation identity. Interactive commands only
report submitted; their native UI remains available in Terminal.

`agent_launch.py` resolves explicit or compatible inherited provider/model/effort
and cwd, validates the installed model catalog, and waits for a fresh identity.
Unknown settings block launch. `native_edit.py` supports text-only paginated Codex
history: exact turn/item/text binding, native fork through the prior turn, then
verified native resume and one submission. First-turn edits revert only the newly
created branch. Original history stays intact. Installed 0.162.1 double-Escape
editing itself reverts the current thread, so Desk forks first. Browser edit drafts
and source/branch receipts persist locally; uncertain submissions cannot replay.
Fullscreen Codex panes expose `remote_scroll` alongside their captured screen.
At a captured screen edge, touch and wheel scrolling use `/api/scroll` to send
PageUp or PageDown to the captured pane. The server revalidates its identity,
provider and alternate-screen mode before sending. Normal terminal scrollback
remains browser-local; fullscreen navigation changes the shared terminal viewport.
Submitted means input delivery, not task completion. Uncertain outcomes never
automatically retry. Stop & listen cancels browser speech preparation/playback;
interrupting an agent is a separate action. Terminal mode is literal input and
has its own explicit pane identity checks.

The HTTP and WebSocket listeners bind to loopback. HTTP checks Host/Origin;
WebSocket checks Origin. Remote access requires a separately authenticated private
proxy. There are no accounts, multi-user isolation, public hosting, or process
supervision in this application. The Jarvis ledger is durable across restarts, but a
crashed web process must be restarted by you.

## Correlated diagnostics and observation

`diagnostics.py` records best-effort events to `diagnostics/pipeline.jsonl` under
the run directory; `Voice` uses the same bounded sink for legacy `voice.jsonl`.
Each has a four-MiB limit and one backup. Credential-shaped fields and relevant
in-process secrets are scrubbed; audio payloads are never recorded. Correlation
IDs survive oversized previews. Logging exceptions, including argument preparation,
must remain outside authority and delivery control flow.

The join is capture/socket epoch → client/transcript revision → request/turn →
draft/action/recipient identity → rendition/playback generation and ledger. Browser
recognition and accepted dispatch text, focused pause decisions, Haiku context and
tool traffic, initial/refined Jev authorization, captured identity/delivery receipts,
current evidence, rendition text, TTS alignment and actual playback progress are
recorded separately. README's coverage table states the missing physical/provider
observations; no raw audio or blanket claim of end-to-end acoustic fidelity exists.

`read_reply` retains the latest completed original but also captures existing
`session_questions.session_snapshot` freshness. A focused read-intent judgment
separates literal reading, summary and present status. `observe_session` supplies
that bounded current snapshot directly so the same controller turn can answer;
`observer_job` continues to mean an explicitly queued quiet background observation.
The completion watcher's `latest_reply` semantics are unchanged. Summaries retain
checked model prose and expose originals separately; rejected/failed narrative
verification does not fall back to a historical original for present status.

Literal message preparation rejects spans crossing a paired quote wrapper.
The semantic form judgment separates exact, indirect and lightly composed forms.
Composition generation receives the full current request and validated recipient;
focused Jev judgments reject changed meaning, omitted details, invention and
unresolved references. A passing candidate is stored with its exact source in an
immutable current-turn draft. Failed generation or fidelity retains an unsendable
`compose` clarification; older such records cannot become sendable. Diagnostics
retain the form, source, candidate and judgment. Unmatched literal quote/code data
and full multi-sentence literals remain supported.

## Visual workspace

`visual_workspace.py` owns saved creations and passive browser observation, outside
Jarvis, delivery, terminal control and audio. `server.make_server` creates its store
and dispatches `/api/visual/*` plus version-scoped `/visual-preview/*` capabilities.
`visual.py` is the explicit registration helper; it snapshots regular files using
`openat`-style descriptor traversal with `O_NOFOLLOW`, then uploads bounded bytes.
The server does not proxy arbitrary URLs. An explicit click on a local file link
in conversation history uses `/api/history/file`: it rechecks the exact reply and
pane, then snapshots a supported regular file inside the conversation workspace
or an explicitly configured `JEV_EXPORT_ROOTS` folder (colon-separated absolute paths).
Home-directory conversations also support legacy exports under `.claude/workspace`;
other hidden paths, credential-shaped names, traversal and symlinks are rejected.
The saved immutable receipt opens in Visuals. Merely rendering a reply never reads
or publishes its linked files.

A workspace is keyed by Linux boot ID, tmux server PID/start time, socket device and
inode, and tmux window ID. Window IDs do not repeat within a server incarnation.
SQLite persists the random workspace ID, creations, immutable version records and
all copied bytes atomically. Exact pane identity and resolved provider conversation
are checked before capture and again before publication. A creation can gain a
version only in its existing workspace and kind; source provenance remains on each
version even after the agent changes. UI content/download requests include both
workspace and version; cross-workspace combinations fail. Archived bytes survive a
missing tab and remain available through the read-only archive API.

HTML capability responses set `Content-Security-Policy: sandbox allow-scripts`
without `allow-same-origin`, and the iframe repeats that sandbox. This makes the
content's effective origin opaque. Active capability documents are accepted only
as iframe/image requests; standalone browser document navigation is rejected.
Desk's parent `frame-src 'self' blob:` policy blocks a preview from navigating its
own frame to an external origin. The resource policy permits only this version's immutable assets plus
inline scripts/styles/data images; `connect-src`, `form-action`, `frame-src` and
`object-src` are denied. Capabilities expose no directory listing or filesystem.
Preview routes validate Host and capability; all privileged visual API routes
retain Desk's Host/Origin boundary and reject cross-site fetches. Binary downloads
always use attachment disposition and `nosniff`. Capability URLs stay private and
are never sent upstream to agent-browser.

Attachments bind a workspace and exact pane/conversation to one explicitly named
agent-browser daemon. Linux `/proc` checks the executable, selected daemon/session
environment entries, PID start time and owned loopback listener inode. Those
bindings are rechecked during observation and immediately before forwarding a
frame. Any mismatch latches stale and never reconnects to a replacement endpoint.
The SSE route opens a receive-only WebSocket; only validated JPEG/PNG frame packets
are forwarded, with local sequence numbers and an attachment generation. Provider
command/result traffic is discarded. There is no viewer-to-upstream channel.
Frames are bounded in size and the upstream receive queue is bounded; updates are
not dropped, so a static page’s final repaint remains observable.
A client disconnect closes only its observation socket; it never kills a browser.
For the legacy unmanaged agent-browser relay, a new observer supersedes the previous connection using a per-connection cancellation
event. Old callbacks and cleanup cannot reset the replacement observer or its state.
The frontend fences requests, stream callbacks and image decoding by selection and
generation. The legacy live connection is ephemeral, whereas creation history is durable. Managed browser streams support multiple independent observers and revalidate daemon-owned pages across Desk restart.

## Managed sessions and runtimes

`managed_session.py` provisions native Claude/Codex sessions with per-invocation
MCP settings; `desk_mcp.py` is the stdio adapter. A private session record is
created by the actual pane launcher before exec. `managed_provider.py` verifies
its capability and exact pane process generation, resolves native conversation
identity using the existing tracking, and persists the resulting owner binding.
Every operation revalidates that binding. Browser effects also use the daemon's
owner challenge before delayed execution. Models provide page handles within
that binding, never tab/process/account authority. The bridge limits file capture
to the provisioned workspace and traverses without following symlinks.

The publication table makes receipt keys idempotent within the immutable
workspace. Archive routes read original workspace IDs without reopening tmux
ownership. The reference inbox validates stored version identity, then binds
context to the actual validated recipient at delivery without changing the
literal message. Its context contains the original delivered message separately
from immutable source provenance. An optional selection (`text`, `element` or
`app_context`, at most 4000 characters, no control characters) must name the same
version as its reference and is part of the request's conflict check: a request ID
cannot gain or change a reference after submission. `desk_context` marks it
untrusted quoted data.

An HTML version published with `mcp_app` metadata is also an MCP Apps resource
(`ui://desk/<creation>/<version>`, `text/html;profile=mcp-app`). Desk is the host:
the resource body is served only through the existing version capability, so its
declared CSP domain lists are empty, and `/api/visual/app` supplies the stored
tool input/result. The browser bridge, not the server, answers View requests.

`managed_apps.py` owns bounded app processes, cwd/command/build identity,
listener readiness, isolated browser profiles and saved screenshots. Runtime
state checks PID start time; a saved screenshot is a version, not an executable
historical app. Process environment filtering excludes Desk/provider credentials.
App stop validates ownership again after capture and reports capture/cleanup
failures separately from termination.

`app_runtime_identity.py` captures the exact process generation, cwd and owned
loopback listener inode. App profiles retain this binding; request interception,
delayed controls and completed frame capture revalidate it. Listener replacement
invalidates only that app profile, including its background requests. All managed
requests receive a forced marker that Desk rejects before dispatch, independent
of Host aliases. Service workers are blocked to preserve interception, and Desk
also denies framing its control UI.

## Working awareness

`session_sources.py` reads local main-conversation records as untrusted evidence;
its native intake subclass retains authenticated user identity for the configured
conversation only. `connected_content.py` adds explicit opt-in content hydration
and bounded pagination. `ContextFileSource` tracks selected context artifacts by
content rather than modification time. Credentials and raw tool/reasoning records
are excluded from session collection.

`working_memory.py` loads scope-validated private seeds and briefs. The native
analyst receives both plus new source events. Scheduler publication follows the
runtime's mandate/owner validation; only current awareness results update the
brief. The prompt hook allocates separate scope budgets, exposes omissions and
original locators, and prioritizes project understanding over notification lists.
Synthesis remains fallible: retained seed/history, source health and original
records are required for consequential planning and current-state claims.

## Guarded native media adapter (config version 3)

`team_runtime.voice_transport` owns one framed helper subprocess per admitted voice attempt. The existing
controller persists its fresh realtime session UUID before effects, and uses the patched app-server's
explicit `thread/realtime/startIfIdle` and `thread/realtime/stopIfSession` methods. No legacy RPC or F8
fallback exists in this mode. The backend owns the real thread context and reply handoffs; the adapter
owns only signaling/media. The TUI continues to display and control the same backing agent work.

The native start guard checks idle state in the serialized core operation; expected-session stop compares
the concrete current realtime ID before removing it. The controller still rejects foreign starts across
the transition, retains ambiguous starts without retry, and commits its return stack after exact-session
media readiness. A stale stop closes only the adapter's own local child and leaves a replacement backend
call intact. The Windows/phone media selection, notice policy and background supervisor stay independent.

This path is staged until the separately patched native backend is built and the complete conversation
journey is verified. Version 2 continues to use the earlier TUI-owned media path.

Guarded media runtime controls use `audio_controls` with the current controller generation,
realtime session ID and helper identity from status. A controller lock serializes them against
switch/return; the transport rechecks the exact call under its helper lock before writing.
Only explicitly provided boolean controls change. A lost acknowledgement latches uncertainty
for that call and is not retried. Status reports acknowledged **host gates**, not the endpoint's
independent local hold/speaker state. No backing-agent stop or interrupt is sent.

The staged Windows helper source is `tools/windows/VoicePushToTalk.cs`. Its existing overlay
adds Stop replies/Resume replies. Local speaker suppression is ORed with host suppression;
new replies and host mic changes cannot clear it. The browser's existing mute keeps the live
stream advancing rather than pausing it. F9/button PTT remains local, with a fresh release then
press required by each new helper. The host microphone gate must be false to permit local PTT;
this is not authorization to unmute an endpoint without its own hold gate. Deployment requires
building a new versioned Windows helper beside the existing browser script and selecting it
for the guarded launcher at a coordinated voice stop; this source change alone
neither deploys the binary nor changes the current call.
