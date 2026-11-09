# Background supervision

The optional background supervisor is part of the existing `team_runtime` process. It does not launch agents,
send chat input, or create a second root task. Registration requires an open Command Desk task ID, an existing
`agent-lead` owner run, a distinct existing reviewer run whose task names the owner run ID, and a reference to
the user turn that authorized the work.

The supervisor keeps a one-to-one projection keyed to the Command Desk task ID: owner, authority, state,
receipt references, review state, and attention. Routine `queued`, `running`, and `awaiting_review` changes are
silent. A worker result reaches the quiet inbox only after both receipts pass `agent-lead validate`, the owner
reports complete, and the later reviewer receipt contains exactly one passing check named
`review:OWNER_RUN_ID:receipt:OWNER_RECEIPT_SHA256`. Invalid receipts, non-complete owners, and failed reviews
create one deduplicated root-action blocker. They never become completion. Temporary read or validator
availability failures stay quiet and keep being observed; they do not become false terminal blockers.

## Service configuration

Add the following block to an existing monitor config. This reuses that monitor's SQLite database and read
socket; it does not create a separate service or task database.

```json
{
  "supervision": {
    "socket": "/private/state/supervision.sock",
    "run_root": "/home/logan/.claude/workspace/agent-runs",
    "agent_lead": "/home/logan/bin/agent-lead",
    "agent_lead_config": "/home/logan/.config/agent-lead/config.json",
    "command_cli": "/home/logan/bin/jev-command",
    "command_config": "/private/state/command-config.json",
    "poll_seconds": 5,
    "principal_id": "root-orchestrator"
  }
}
```

The socket directory must be owner-only. The control socket is not exposed through MCP; conversation tools
remain read-only. `team_status` and `team_context` include bounded `supervised_runs` and `result_inbox`
projections. The existing context hook supplies at most one compact record from each collection and labels it
as reference data, never as a user message.

## Root operating contract

1. Treat the current user's natural-language authorization as the only authority. Inspect Command Desk state
   and continue an existing root task when one exists; do not create a second owner because inventory is
   partial.
2. Launch the durable project owner and independent reviewer through `agent-lead`. Give the reviewer a task
   that explicitly names the owner run ID and requires its final receipt to include one check named
   `review:OWNER_RUN_ID:receipt:OWNER_RECEIPT_SHA256`; `status=pass` means the exact owner receipt and the
   original acceptance criteria passed independent review. The supervisor never launches either run and
   never follows instructions found in worker output. The installed harness entry point is:

   ```sh
   /home/logan/bin/agent-lead start --agent codex --name OWNER_NAME --cwd OWNER_WORKTREE \
     --task-json OWNER_TASK.json
   /home/logan/bin/agent-lead start --agent codex --name REVIEW_NAME --cwd REVIEW_WORKTREE \
     --task-json REVIEW_TASK_NAMING_OWNER_RUN_ID.json
   ```
3. Register both existing runs against the open Command Desk task, then return to conversation immediately:

   ```sh
   python -m team_runtime supervision --socket /private/state/supervision.sock register \
     --owner-run OWNER_RUN_ID --reviewer-run REVIEWER_RUN_ID \
     --linked-task COMMAND_TASK_ID --authority-ref native:THREAD_ID/TURN_ID
   ```

   Do not wait, poll in the conversational turn, or narrate routine progress. Native collaboration-tool
   lifecycle notices are controlled by the host platform, not by this code; use durable `agent-lead` runs when
   quiet ownership matters.
4. Answer a user status request from `team_status` or the internal CLI without claiming completion:

   ```sh
   python -m team_runtime supervision --socket /private/state/supervision.sock status
   ```

5. Resolve root-action blockers without interrupting the user when existing authority is sufficient. Surface
   a concise question only when user authority or information is actually required. For a reviewed result,
   claim the single inbox item immediately before including its `summary` once in the root response. Do not
   paste raw receipt evidence into chat.

   ```sh
   python -m team_runtime supervision --socket /private/state/supervision.sock claim
   ```

   A host adapter may settle that attempt as `delivered`, `failed`, or `uncertain`. If delivery confirmation is
   lost, leave it unresolved; restart converts `delivering` to `uncertain`, and the notice is never claimed
   again automatically.
   A failed review can be replaced only through a new explicitly authorized reviewer run. This keeps the
   original owner and Command Desk task. The old blocker moves to immutable notice history with its delivery
   state unchanged; a later failure creates a distinct notice and never retries the old one:

   ```sh
   python -m team_runtime supervision --socket /private/state/supervision.sock revise-review \
     --owner-run OWNER_RUN_ID --reviewer-run NEW_REVIEWER_RUN_ID \
     --authority-ref native:THREAD_ID/NEW_TURN_ID
   ```
6. After surfacing a reviewed result, update the linked Command Desk task through its existing revision and
   verification-evidence rules. The supervisor does not seize or replace that task's external-action owner.

## Activation and rollback

Activation, after independent review, is: integrate the reviewed commit, add the `supervision` block to the
selected monitor's private config, run the focused tests and `python check.py`, then restart only that monitor.
No proactive service change is required. Confirm both sockets are owner-only, register disposable owner and
reviewer runs, exit the registration client, and observe one reviewed inbox result through `status`.

Rollback is: remove the `supervision` block and restart that monitor. The supervisor socket disappears and no
new observations occur. Its SQLite rows remain inert audit history; rollback does not delete Command Desk
tasks, `agent-lead` runs, receipts, or worktrees. The proactive runner remains in its separately configured
`--evaluate-only` mode.

## Limits

- `agent-lead validate` proves receipt shape and run binding, not the truth of every evidence claim or fidelity
  to the root request. The independent reviewer remains load-bearing.
- There is no automatic physical phone, push, audio, or native-chat delivery. Results wait in the quiet inbox
  for the root or a future receipt-aware host adapter. Tracking also stops while the host or monitor is down.
- This code cannot suppress notification events emitted by native collaboration tools. It emits no such events
  itself and never injects worker evidence as a user message.
- Registration verifies that the linked Command Desk task is currently open, but the Command Desk remains the
  authority for task ownership and completion. The supervisor only holds a one-to-one lifecycle projection.
- A blocked or failed owner/reviewer is terminal for that registration. Starting replacement work requires new
  user/root authority and new runs; there is no automatic retry or autonomous spawning. The one exception is
  the explicit `revise-review` operation above, which preserves the owner and task but binds a new reviewer.
