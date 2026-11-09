# Native CLI voice switching

This slice moves Codex's existing native voice between exact CLI conversations. It does not create a
voice proxy, persona, prompt router, or replacement session. The native TUI remains the only media
owner and the app-server remains the thread owner.

## Boundary

`team_runtime.voice_switching` owns one serialized lease, a durable return stack, exact thread/backend/tmux
bindings, and a private loopback control socket. `team_runtime.voice_switch_mcp` exposes only
`voice_switch`, `voice_return`, and `voice_switch_status` to the native conversation.

A transition is:

1. Revalidate source and destination thread ID, cwd, shared backend, tmux pane, process generation, and
   Codex 0.167.0 F8 key.
2. Persist the transition generation before any external action.
3. Revalidate the exact source helper, then send F8 to that source TUI. The native client closes its own
   media generation; require its backend close plus exact media-helper exit or close acknowledgement. The
   controller never submits the unconditioned thread-only stop RPC itself.
4. Send F8 only to the validated destination pane; require `thread/realtime/started` from a subscribed
   controller connection.
5. Require the destination helper's transport, devices, and startup controls acknowledgement, bound to
   the destination pane process tree. Only then commit the owner and return stack and focus the pane.

No device acknowledgement means `start_requested`, not `switched`. A failed return does not pop the
return target. An unrelated realtime start becomes `conflict`; the controller never stops it. A restart
forgets any claimed owner and requires reconciliation.

Every app-server start from transition admission through commit is fenced. The one expected destination
start is allowed; any other or duplicate start commits `conflict`, preserves the return stack, and prevents
further effects. A missing start event after F8 remains `start_requested` because key acceptance is
ambiguous; it is never treated as known `no_owner`.

Codex 0.167.0 does not expose a query for a phone or other client call that was already active before the
controller subscribed. Initial `no_owner` declaration is therefore an activation boundary, not discovery:
perform it only with all clients known quiet. The controller also refuses initialization when it observes
an app-server realtime owner or a media helper in any registered CLI pane. Once subscribed, every observed
out-of-band start becomes `conflict` and is never stopped automatically.

## Activation after review

Do this only when the two conversations are idle and native voice is stopped. The current Phase F process
must not be migrated while it is in use.

1. Reopen each established thread in its own pane on the same shared daemon:

   ```sh
   codex -c 'tui.terminal_title=["session-id"]' resume THREAD_ID --remote unix:///path/to/codex-daemon.sock
   ```

2. Copy `docs/voice-switch.example.json` to a private owner-only directory. Fill the exact daemon and tmux
   sockets, cwd, window/pane IDs, and `process` value (`pane_pid:start_ticks`). Keep a standalone-owned
   thread as `backend_mode: "standalone"`; the controller will refuse it. Verify every final binding:

   ```sh
   python -m team_runtime.voice_switching inspect --config /private/voice-switch.json --target orchestrator
   python -m team_runtime.voice_switching inspect --config /private/voice-switch.json --target phase-f
   ```

3. Install the reviewed telemetry candidate with voice stopped. Back up both current files first. The
   candidate transparently forwards the existing framed helper protocol and adds only a readiness datagram.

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
use the MCP tools. `start_requested`, `conflict`, `uncertain`, and `no_owner` are not successful switches.

## Background-supervisor seam

The controller does not observe runs or duplicate supervisor task state. The supervisor owner may pass one
claimed `result` or `blocker` notice to the `notice` CLI action. Results require a validated receipt. The
controller expires first, deduplicates by `notice_id`, ignores all source text, and injects only a bounded
host template into the current backing thread.

`context_queued` means only that `thread/inject_items` accepted next-turn backing-model context. It is not
realtime voice context, delivery to the user, task completion, or speech. Therefore the supervisor adapter
must settle that claim as `uncertain`, not `delivered`; it must not retry automatically. Rejection before
submission maps to `failed`, and a submission exception maps to `uncertain`. Routine progress and bare idle
events are not accepted as result notices.

## Rollback

Stop native voice and stop the controller. Restore the two backed-up 0.167.0 helper files, remove the
`native_voice_switch` MCP entry, and reopen the CLI conversations at an idle point. The controller database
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
identities, the native F8 path, a loopback synthetic model/realtime provider, and a mock media helper. They
prove A→B→A routing and background-turn continuity without opening a microphone or speaker. They do not
prove the Windows bridge's physical microphone, sustained playback, human listening quality, iPhone
switching, or behavior after a future Codex update. Those remain physical activation checks.
