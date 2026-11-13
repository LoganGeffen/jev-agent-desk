# Bounded historical reconciliation

`team_runtime.backfill` collects historical source evidence into a separate SQLite
ledger. It never opens the team runtime or edits existing continuous cursors.
Source account/workspace checks and the existing read-only integration allowlist
remain in force. Intake is evidence, not permission to send, execute or reopen work.

For the requested Oct30–Nov13 reconciliation, use an explicit timezone-aware cutoff:

```
python -m team_runtime.backfill --config .run/work-monitor/config.json \
  --ledger .run/day-plan-20261113/visibility-replay/provider-backfill.sqlite3 \
  --start 2026-10-30T00:00:00-04:00 --end 2026-11-13T10:00:00-05:00 --steps 8
```

Zero steps initializes/reports without provider reads. Each positive step advances
one task by a bounded page batch; at most100 steps are accepted per invocation.
Reuse the same arguments to resume. A process lock prevents simultaneous collectors.
Bounds/configuration are immutable for an existing ledger. Read errors preserve
its cursor and emit a coverage-only event; they never reset live source cursors.

The plan includes configured Gmail/Drive/Slack sources, a separately labeled current
Gmail draft inventory, and exact reads of the two Manny Nov3 request references when
inside the selected bounds. Draft inventory is current at collection, including older
unsent drafts; it is not a reconstruction of drafts at the historical cutoff.
Historical search bounds do not restrict hydrated thread context: later replies can
appear with their actual provider dates, preserving newer closure evidence.

Search exhaustion is not complete content coverage. Every source retains pagination,
truncation/unreadable-content/old-thread/attachment limitations. Exact Manny requests
are confirmed only when their original timestamp occurs in the provider response;
a missing exact message remains an explicit gap even if the listing ends. Messages
remain distinct; replies in an exact read share that request's origin reference.
Provider timestamps, labels and exact item references survive ingestion. No model
supplies evidence timestamps. Gmail label-only changes refresh hydrated evidence.

After collection, the monitor can read the spool as an additional source:

```json
{"id":"history-20261030-20261113","kind":"historical_backfill","path":"/absolute/path/provider-backfill.sqlite3"}
```

The factory constructs `BackfillSource(source_id, scope, path)`. It reads one staged
event per poll, with a durable job/sequence cursor under the **new** source ID.
Replayed batches use stable event IDs, making runtime intake idempotent. A different
job or scope cannot silently replace the consumer's current ledger. Existing
source IDs and cursors remain unchanged. Runtime owns ingestion/analysis; this
collector does not create a second runtime owner or reset processed records.

Payloads retain existing connected-source shapes and add:

- `historical_reconciliation`: job ID, original source ID, start/end, mode and evidence-only policy.
- `backfill_coverage`: bounds, inventory/window mode, listing completion, content gaps,
  collection time and explicit limitations.
- Exact Slack `followup_evidence`: exact-message `ref`, requested-thread `origin_ref`,
  original provider `source_at`, redacted bounded `text`, truncation and content hash.

Coverage-only events describe planned sources and failed reads even when no source
content was obtained. They are coverage metadata, not follow-up candidates. Registry
replay of already retained originals is a separate root-owned operation; original
evidence dates must determine precedence over ingestion time.

Validation: `python -m unittest test_team_backfill test_team_connected_content test_team_connected_sources`.
Tests use synthetic integrations and disposable ledgers/runtime DBs, covering fixed
bounds, resume, drafts, exact request timestamps, errors, pagination splitting,
label transitions, stable intake and unchanged continuous cursors.
