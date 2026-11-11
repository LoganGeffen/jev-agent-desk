# Windows voice controls

`VoicePushToTalk.cs` is the existing Windows framed helper with independent local
Stop replies/Resume replies and a per-process fresh-press gate for F10/button PTT.
Stop replies mutes the live output stream; it does not stop the microphone, call,
or backing agent. Resume replies is explicit. Holding F10 across a switch cannot
open the next helper's microphone until release and a new press.

Build with the existing .NET Framework compiler (no new dependencies):

```
csc.exe /nologo /target:exe /out:VoicePushToTalk.exe /reference:System.Windows.Forms.dll /reference:System.Drawing.dll /reference:System.Web.Extensions.dll VoicePushToTalk.cs
VoicePushToTalk.exe --self-test
```

Stage a new versioned executable name beside the existing `voice_browser.py`;
select it only for the guarded launcher through `CODEX_VOICE_WINDOWS_HELPER` at
a coordinated stop. Keep the existing executable for other live chats and rollback.
The basename is unrestricted; browser assets resolve from the executable directory.
It uses the existing browser-runtime Python environment. Do not run the staged executable without
`--self-test` merely to inspect it: normal startup launches its media child.

For scripted host controls, first read controller status. Then use its exact
`generation`, `audio.session_id`, and `audio.helper_identity`:

```
python -m team_runtime.voice_switching audio-controls --socket SOCKET --generation GEN --session-id SESSION --helper-identity PID:START --speaker-suppressed on
```

Use `off` to lift that host gate. Local Stop replies remains independent: lifting
the host gate cannot undo a local stop. In the native TUI path, F9 toggles the
host microphone gate; F10/button hold controls the local microphone gate. Using F9 for both caused native
key-repeat to toggle mute during a hold. The guarded external path has its
own host controls. An uncertain acknowledgement is not retried automatically.

`voice_browser.py` preserves the installed 0.167.0 browser media adapter and adds
safe failure diagnostics. It emits an allowlisted reason and operation, UTC time,
and helper PID to stderr and atomically updates `voice-last-failure.json` beside
the script. It never writes the raw exception, SDP, credentials or transcript.
Unrecognized exceptions remain `unclassified`; this does not implement session
rollover or reconnect audio. Stage this script beside the helper only at a
coordinated stop, retaining the previous script for rollback. Existing running
helpers keep their loaded code. Run `python voice_browser.py --self-test` without
opening media; `test_voice_browser_diagnostics.py` verifies actual failure-path
reporting and cleanup using a disposable host.
