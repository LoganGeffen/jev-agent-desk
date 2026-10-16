# Minecraft Desk

The patched AgentCraft client represents the conversations already attached to
Jev Desk. Conversation history and message delivery stay in Desk. This is an
isolated local Minecraft world with a development player identity.

## Build

The mod source is [AgentCraft](https://github.com/blendi-remade/agentcraft), pinned
to `8fe3ad23489b06f9142c6382bc23d31090c6b406`, plus `agentcraft.patch` in this directory.
Its MIT license is preserved in `AGENTCRAFT-LICENSE`. The tested local checkout is
`/home/logan/projects/jev-minecraft-agentcraft-20261015`. `SOURCE.json` records the
exact source tree, patch checksum and tested jar checksum.

To reconstruct in a new directory, clone upstream, check out that commit and apply
the patch:

```sh
git clone https://github.com/blendi-remade/agentcraft /path/to/agentcraft-desk
cd /path/to/agentcraft-desk
git checkout 8fe3ad23489b06f9142c6382bc23d31090c6b406
git apply /path/to/jev-desk/minecraft/agentcraft.patch
cd mod
JAVA_HOME=/usr/lib/jvm/java-25-openjdk-amd64 \
  GRADLE_USER_HOME="$PWD/../.gradle-home" \
  bash gradlew build --no-daemon --max-workers=1 \
  -Dorg.gradle.parallel=false -Dorg.gradle.configuration-cache=false \
  '-Dorg.gradle.jvmargs=-Xmx1536m -Dfile.encoding=UTF-8'
cd ..
JAVA_HOME=/usr/lib/jvm/java-25-openjdk-amd64 \
  PATH=/usr/lib/jvm/java-25-openjdk-amd64/bin:$PATH bash tools/desk-harness.sh
```

The output is `mod/build/libs/agentcraft-0.1.0.jar`. Minecraft 26.3, Java 25,
Fabric Loader 0.19.5 and Fabric API 0.161.0+26.3 are pinned. On this machine run
Gradle and the task game sequentially to limit memory use.

## Connect and launch

Attach Desk to the intended existing tmux session using the normal launcher,
adding `--minecraft-port 28778`. Use `--independent-selection` and a separate
run directory. See the parent README for the complete `attach-start` command and
voice settings. No provider key goes into Minecraft. Do not start a second Desk
against an already occupied HTTP port.

From the Desk repository in WSL:

```sh
.venv/bin/python tools/minecraft_client.py --start \
  --instance /mnt/c/Users/logan/AppData/Local/JevDesk/minecraft-desk-20261015 \
  --mod-jar /home/logan/projects/jev-minecraft-agentcraft-20261015/mod/build/libs/agentcraft-0.1.0.jar \
  --bridge-port 28778 --dev-port 28779
```

The launcher verifies the installed Minecraft assets and downloads the pinned
Fabric dependencies into the isolated instance. It uses the launcher's bundled
Java 25; the Windows PATH Java is unsuitable. `--vanilla`, `--java`, `--mod-jar`
and `--instance` override machine-specific paths. WSL mirrored networking must
allow Windows to reach Desk's loopback sockets.

`--prepare-only` prepares without opening the game. `--status` and `--stop` take
the same `--instance`; stopping verifies the recorded process identity and its
owned control port before requesting a normal game exit. The instance has its
own world, options and ownership files. An unrelated Minecraft window is not
controlled. `--dev-test` enables extra development input commands and is only
needed for automated UI checks.

## Controls

- Look at a character and hold **V** to talk. Releasing it finishes recognition
  and sends the recognized words once to the conversation captured at onset.
- **R** reads that character's current reply. Its original text is available in
  the card. An exactly correlated reply to your voice message reads automatically.
- **B** stops audio. It does not interrupt the agent.
- Right-click opens a character's card for typed messages and reply text.

Characters approach for a current unread reply or required input. These are
reply states, not a declaration that the overall task is complete. Listening
does not resolve required input. Identity changes, incomplete recognition and
uncertain delivery never silently retarget or retry a message.

Native push-to-talk uses explicit recognition commits at release and during
long recordings, preserving the final captured audio fragment. It waits for all
commit acknowledgements before delivery; a timeout sends nothing. The browser
continues using its existing silence-based recognition. The provider's
[manual commit protocol](https://elevenlabs.io/docs/eleven-api/guides/how-to/speech-to-text/realtime/transcripts-and-commit-strategies)
defines the segment boundaries.

## Verification

Run the Desk tests from its virtual environment:

```sh
.venv/bin/python -m unittest test_minecraft_bridge test_minecraft_client test_voice test_attach
```

The mod's `tools/desk-harness.sh` exercises the real Java capture/playback classes
against a local fake relay, including cancellation and incomplete transcripts.
Cloud checks use generated audio and disposable conversations. They do not prove
physical microphone intelligibility or audible speaker playback. In-game
checks use an isolated Windows client and synthetic sessions; existing live
agent conversations receive no test inputs.
