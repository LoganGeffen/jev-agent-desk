# Native CLI voice switching

This slice moves Codex's existing native voice between exact CLI conversations. It does not create a
voice proxy, persona, prompt router, or replacement session. The native TUI remains the only voice client
and the app-server remains the thread owner. The user always talks to the real thread with its own context.

## Boundary

`team_runtime.voice_switching` owns one serialized lease, a durable return stack, exact thread/backend/tmux
bindings, and a private loopback control socket. `team_runtime.voice_switch_mcp` exposes only
`voice_switch`, `voice_return`, `voice_switch_status` and `voice_notices` to the native conversation.

A transition is:

1. Revalidate source and destination thread ID, cwd, shared backend, tmux pane, process generation, and
   Codex 0.167.0 F8 key.
2. Persist the transition generation before any external action.
3. Release the source through the pidfd opened when its exact media launcher reported readiness. The
   kernel delivers the signal only to that process incarnation; an exited or replaced launcher means
   nothing is signalled and the transition stops with `unknown` ownership. The launcher closes its helper,
   Codex stops its own realtime session, and the controller requires the backend close plus the launcher's
   close acknowledgement or exit. No F8 toggle or thread-only stop RPC is used for stopping.
4. Send F8 only to the validated destination pane; require `thread/realtime/started` from a subscribed
   controller connection. A failure after validation is ambiguous: the result stays `start_requested`, the
   key is never resent, and a later exact start plus readiness can still commit.
5. Require the destination launcher's transport, devices, and startup controls acknowledgement, bound to
   the destination pane process tree. Only then commit the owner and return stack and focus the pane.

Every app-server start from admission through commit is fenced: the one expected destination start is
allowed; any other start becomes `conflict` and is never stopped. A lost app-server subscription makes
every later decision fail closed (`backend_disconnected`); a mid-transition loss records `uncertain`.
Restart the service and declare known-empty voice again. Each result reports `timing_ms` per stage.

Codex 0.167.0 does not expose a query for a phone or other client call that was already active before the
controller subscribed. Initial `no_owner` declaration is therefore an activation boundary, not discovery:
perform it only with all clients known quiet.

## Add another existing conversation without ending voice

The orchestrator first locates the existing thread and its shared-daemon CLI pane. If the thread has an
active standalone writer, leave that work intact; do not migrate it merely to satisfy a switch. Once the
host has inspected the exact thread/cwd and pane/process identity, save one target object using the same
fields as a `targets` entry in the config and admit it:

```sh
python -m team_runtime.voice_switching register-target --socket /private/control.sock --json /private/target.json
```

Admission validates the live backend and pane, persists the binding, and leaves current voice, return
history and agent work unchanged. It does not start voice. Existing bindings cannot be overwritten; alias,
thread and pane collisions are refused. Normal switch-time identity checks still apply. The user asks to
talk to a session naturally; these are host operations, not commands the user must manage.

## Orchestrator notices

`team_runtime.voice_notice_bridge` reads the background supervisor's private status socket and submits
fresh reviewed results or blockers for explicitly mapped supervision IDs. It matches notice evidence to
the current supervised run and requires both owner and reviewer receipt references for results. Source
text is ignored; labels come from the authorized topic map. Delivery has two tiers:

- **Orchestrator context.** A host template goes into the `home` thread with `thread/inject_items`
  (`context_queued`). This reaches that backing model on its next turn only.
- **Live voice.** One coalesced host line goes into whichever session currently owns voice, using
  `thread/realtime/appendText` with the developer role (`voice_mode: "aware"`) or spoken host text
  (`voice_mode: "speak"`). In another session the line says it is from the orchestrator, tells the session
  not to act on it, and suggests "back to the orchestrator" at a natural pause. It waits for: no user hold
  (`voice_notices`), outside quiet hours, the cooldown, and a short gap after observed realtime activity.
  Expired notices are dropped. No line is sent when no voice is confirmed, so a late notice never starts
  audio. `voice_submitted` means the realtime session accepted it, not that anyone heard it.

The bridge never claims or settles the supervisor inbox: that remains available to the orchestrator.
Its separate durable attempt ledger prevents repeat submission, including after a timeout or restart.
Routine progress, bare idle events, unmapped work and notices older than ten minutes do not trigger it.
Disconnected voice or missing activity observations retain context without attempting speech. Activity
events are not physical silence measurements; natural timing of the voice model remains unverified.

After installing the existing background-supervision service, map its authorized `supervision_id` values
to short labels in a private JSON file, then run this separate foreground service (or supervise it normally):

```sh
python -m team_runtime.voice_notice_bridge --supervisor /private/supervision.sock \
  --controller /private/control.sock --topics /private/voice-topics.json \
  --state /private/voice-notice-attempts.sqlite
```

`--once` executes one intake pass. This bridge does not install or register the supervisor itself.

## Phone as microphone and speaker

`tools/phone_voice_bridge.py` lets a phone browser be the media endpoint of the same native sessions. SSH or
any other tunnel carries only the page and signalling; audio flows over WebRTC from the phone. Codex
credentials, the thread and the controller stay on the laptop.

```sh
umask 077; python3 -c 'import secrets; print(secrets.token_urlsafe(32))' > ~/.config/jev-voice/phone-token
python tools/phone_voice_bridge.py serve --port 8765 \
  --token-file ~/.config/jev-voice/phone-token \
  --socket ~/.local/state/jev-voice-switch/phone-relay.sock
python tools/phone_voice_bridge.py select phone --socket ~/.local/state/jev-voice-switch/phone-relay.sock
```

The relay listens on 127.0.0.1 only. Reach it from the phone through a private tunnel that ends on
loopback. A private HTTPS proxy or iOS SSH local forward is a candidate transport; actual Safari secure
context, cross-app tunnel persistence and background audio require physical verification. Open
`/phone#token=TOKEN` and explicitly enable microphone/audio. One phone can attach at a time; a wrong token is refused;
replies for an ended session are dropped; a phone disconnect ends that voice session without replay.
Selection applies to the next voice start and never moves an active call.
`select laptop` restores the Windows bridge.

## Activation after review

An explicit user request to resume an existing goal can be applied through the native `/goal resume`
command, including while a turn is running. First verify the exact thread and that its composer is empty;
preserve any draft instead of overwriting it. Submit the command separately from task text, then verify
the stored goal status and footer. The model's `update_goal` tool has no resume action, but that does not
require asking the user to repeat an already authorized request. Do not infer success from submitted keys.

Do this only when the two conversations are idle and native voice is stopped. The current Phase F process
must not be migrated while it is in use.

1. Reopen each established thread in its own pane on the same shared daemon:

   ```sh
   codex -c 'tui.terminal_title=["session-id"]' resume THREAD_ID --remote unix:///path/to/codex-daemon.sock
   ```

2. Copy `docs/voice-switch.example.json` to a private owner-only directory. Set `home` to the
   orchestrator key and review `notice_policy`. Fill the exact daemon and tmux
   sockets, cwd, window/pane IDs, and `process` value (`pane_pid:start_ticks`). Keep a standalone-owned
   thread as `backend_mode: "standalone"`; the controller will refuse it. Verify every final binding:

   ```sh
   python -m team_runtime.voice_switching inspect --config /private/voice-switch.json --target orchestrator
   python -m team_runtime.voice_switching inspect --config /private/voice-switch.json --target phase-f
   ```

3. Install the reviewed launcher with voice stopped. Back up both current files first. The launcher
   transparently forwards the existing framed helper protocol, adds readiness/close datagrams, honours the
   release signal from the controller, and reads the optional owner-only media endpoint selection.

   ```sh
   cp -p /home/logan/.local/lib/codex-windows-voice/upgrade-0.167.0/launch.py \
     /home/logan/.local/lib/codex-windows-voice/upgrade-0.167.0/launch.py.pre-voice-switch
   cp -p /home/logan/.codex/packages/standalone/releases/0.167.0-x86_64-unknown-linux-musl/codex-resources/voice/bin/codex-voice-host \
     /home/logan/.codex/packages/standalone/releases/0.167.0-x86_64-unknown-linux-musl/codex-resources/voice/bin/codex-voice-host.pre-voice-switch
   install -m 700 tools/codex_voice_launcher.py /home/logan/.local/lib/codex-windows-voice/upgrade-0.167.0/launch.py
   install -m 700 tools/codex_voice_launcher.py /home/logan/.codex/packages/standalone/releases/0.167.0-x86_64-unknown-linux-musl/codex-resources/voice/bin/codex-voice-host
   ```

4. Start the controller from the configured environment. It takes the owner-private lifetime lock before
   opening state or replacing either Unix socket, so a second service refuses without disturbing the first:

   ```sh
   python -m team_runtime.voice_switching serve --config /private/voice-switch.json
   ```

5. Add the stdio MCP server to the account used by both conversations, using the canonical integrated
   checkout as `PYTHONPATH`, then reopen the conversations at an idle point so the tools are present:

   ```sh
   codex mcp add --env PYTHONPATH=/path/to/integrated/jev-agent-desk native_voice_switch -- \
     /path/to/python -m team_runtime.voice_switch_mcp \
     --socket /home/logan/.local/state/jev-voice-switch/control.sock
   ```

6. With all voice stopped, declare the initial no-owner state once, then start native voice in the
   orchestrator through the controller:

   ```sh
   python -m team_runtime.voice_switching initialize-no-owner \
     --known-empty \
     --socket /home/logan/.local/state/jev-voice-switch/control.sock
   python -m team_runtime.voice_switching start --target orchestrator \
     --socket /home/logan/.local/state/jev-voice-switch/control.sock
   ```

After `result: "switched"`, natural requests such as “switch to Phase F” and “back to the orchestrator”
use the MCP tools. `start_requested`, `conflict`, `uncertain`, `unknown` and `no_owner` are not
successful switches.

## Rollback

Stop native voice and stop the controller and any phone relay. Run `select laptop` (or delete
`~/.local/state/jev-voice-switch/media-endpoint.json`). Restore the two backed-up 0.167.0 helper files,
remove the `native_voice_switch` MCP entry, and reopen the CLI conversations at an idle point. The controller database
and sockets may remain for inspection; deleting them is not required. Rollback does not alter thread
history or interrupt agent work.

```sh
install -m 700 /home/logan/.local/lib/codex-windows-voice/upgrade-0.167.0/launch.py.pre-voice-switch \
  /home/logan/.local/lib/codex-windows-voice/upgrade-0.167.0/launch.py
install -m 700 /home/logan/.codex/packages/standalone/releases/0.167.0-x86_64-unknown-linux-musl/codex-resources/voice/bin/codex-voice-host.pre-voice-switch \
  /home/logan/.codex/packages/standalone/releases/0.167.0-x86_64-unknown-linux-musl/codex-resources/voice/bin/codex-voice-host
codex mcp remove native_voice_switch
```

## Verification boundary

Automated tests use a disposable shared app-server, real Codex 0.167.0 TUI panes and real thread/process
identities, the native F8 path, the staged launcher with real pidfd release, a loopback synthetic
model/realtime provider, and a synthetic media bridge or synthetic phone client. They prove A→B→A routing,
background-turn continuity, live-voice notice arrival on the destination's realtime sideband
(`session.context.append`), and the phone relay path without opening a microphone or speaker. Measured
`timing_ms` covers control and synthetic media only. They do not prove the Windows bridge's physical
microphone, sustained playback, human listening quality, whether the voice model mentions a notice, iPhone
Safari capture/background/route behavior, native iPhone task switching, or behavior after a future Codex
update. Those remain physical activation checks.

## Guarded transport mode (staged; native patch required)

Config version 3 replaces the F8/helper-release driver with a media adapter. The adapter opens the same
Windows or phone helper and talks to the exact existing thread through the shared app-server. The thread
keeps its context, tools and background work. Native TUI panes remain available for text and observation.
Version 2 retains the existing TUI-owned media behavior.

Version 3 requires the separately built native `thread/realtime/startIfIdle` and
`thread/realtime/stopIfSession` methods. Unsupported servers refuse these method names; the adapter never
falls back to ordinary start/stop or terminal keys. Guarded start refuses an occupied thread. Every
attempt receives a fresh UUID persisted before submission; guarded stop supplies that exact ID and requires
`stopped: true`. Never adopt a legacy thread-default realtime ID as an ownership generation.

Use the existing configuration shape with `version: 3` and this additional object, filled from the
reviewed installed helper/build and the user's existing device choices:

```json
"transport": {
  "helper": "/absolute/path/to/codex-voice-host",
  "build_commit": "086ccc833bc9cf01024ad2dd6af7dbd421b6bf9a",
  "selection": {"microphone": "existing input", "speaker": "existing output", "channel": [1]},
  "controls": {"microphoneMuted": false, "speakerSuppressed": false}
}
```

The launcher still selects laptop or phone media through its existing endpoint selection. The adapter
uses backend-managed replies and native thread startup context. It never invents a replacement persona,
replays user prompts, overwrites a composer, or stops agent work. A switch commits only after the exact
started session, SDP, transport, devices and restored controls are observed. Readiness from another
attempt is rejected. Helper loss removes confirmed ownership. Ambiguous submission is retained without
retry; startup failure may leave backend ownership uncertain even after this adapter closes its own media.

Stage the patched daemon and adapter on disposable sockets first. Live migration requires the existing
call and active work to reach a safe idle boundary, preservation of exact threads/drafts/goals, and
verification after resuming those same threads on the staged daemon. This source change does not install
a binary, edit live configuration, migrate sessions or activate a call.

`test_voice_transport` exercises the actual framed helper subprocess with a synthetic guarded backend:
A→B→A, independent background work, notice routing/deduplication, unsupported servers, replacement-call
protection, uncertain startup, lost media and stale readiness. Existing TUI adapter tests remain separate.
A build of the native patch and an integration run against that patched daemon are still required; these
Python tests do not establish native compilation, physical handoff latency or iPhone behavior.
