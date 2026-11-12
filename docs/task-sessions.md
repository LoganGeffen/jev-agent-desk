# Delegated coexisting task sessions

`task_session_cli.py` uses the existing Desk HTTP service. It creates a separate task conversation without focusing it or retiring its parent. Session transfers still use the handoff workflow; this route cannot bypass its producer or retirement checks.

A delegate prepares a JSON spec. The root checks the task and original user authorization, then issues one grant. All launch settings and the literal initial prompt are frozen server-side. If context is supplied by file reference, its contents are not sealed by this grant: put the exact required instructions/evidence in the literal prompt or reference a reviewed immutable artifact.

Required spec fields:

- `source`: exact `{ "tab": "@…", "pane": "%…", "identity": "…" }` from fresh Desk `/api/state`.
- `issuer_thread`: the source pane's exact thread UUID.
- `delegate_thread`: recipient UUID, recorded for provenance; it is not authenticated caller identity.
- `task`: exactly `name`, `provider` (`codex` or `claude`), `model`, `effort`, `cwd`, and `prompt`. Use resolved model/effort and an existing absolute workspace directory. The prompt is literal, not shell code.
- `user_authorization`: exactly `source_ref` and `text`, retaining the original user direction that authorizes the task. The issuer checks this provenance; Desk does not independently attest that the user authored the supplied text.
- `allow_cleanup`: explicit boolean. Prefer `false` for conversations the user will continue using.

Root issuance:

```sh
python task_session_cli.py --grant /private/task-grant.json issue \
  --url http://127.0.0.1:54534 --spec /private/reviewed-task.json
```

Pass only the grant **file path** to the delegate. The CLI creates it exclusively with mode 0600 and does not print its bearer token. Do not paste the file contents into messages or commit it. Possession authorizes only the frozen task's `launch`, `status`, `read`, `cleanup`, and `revoke` operations:

```sh
python task_session_cli.py --grant /private/task-grant.json launch
python task_session_cli.py --grant /private/task-grant.json status
python task_session_cli.py --grant /private/task-grant.json read
python task_session_cli.py --grant /private/task-grant.json cleanup
```

First launch must occur within one hour of issuance. An already admitted launch returns its recorded result without creating another conversation. Monitoring and authorized cleanup remain available after that deadline until revocation. A timeout or uncertain launch is **not** permission to mint another grant or launch a replacement. Inspect the recorded result and escalate unresolved ownership. Successful launch means the new exact conversation was observed, not that its work finished.

Cleanup is deliberately limited to an unchanged, owned Codex conversation with complete bounded history containing exactly its granted initial user prompt, completed turns, idle lifecycle evidence, no active/unknown child agents, and a verified empty composer. New user messages, drafts, uncertain/active work, changed identities, paginated/missing history, and Claude sessions prevent automatic cleanup. Keep those conversations for the user. Cleanup closes only that child's pane; saved history remains. An uncertain cleanup is recorded and never automatically repeated.

This is a narrow **local bearer capability**, not cross-user isolation. Existing Desk loopback controls already trust local callers, and same-UID processes can read owner-only files. The grant does not impersonate the root or delegate, alter environment identity variables, borrow a managed-session token, or authorize arbitrary Desk operations. Revocation is available with the same CLI and `revoke` action.

Tests: `python -m unittest test_task_sessions test_agent_launch test_workspace_actions`. The task tests exercise the real CLI, HTTP routes, WorkspaceActions, and disposable tmux launch/close with a synthetic provider; no paid provider or existing conversation is used.

Validation boundary: tmux panes and HTTP/CLI transport are real disposable resources; provider identity, model catalog, task history, and empty-composer observation are synthetic. The user-message fixture preserves the observed native `id`, `clientId`, `startedAtMs`, `completedAtMs`, and `text_elements: []` shape with sanitized values. These tests do not establish paid-native launch or physical-terminal cleanup behavior. Direct human terminal input is outside the Desk input lock; use `allow_cleanup: false` when a human may continue the child.
