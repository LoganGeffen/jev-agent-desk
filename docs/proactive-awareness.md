# Proactive awareness

`team_runtime.proactive` reads existing scope databases and working briefs, then stages at most two cited suggestions. It does not send messages, change calendars, or control other agents. The delivery adapter owns the exact destination and at-most-once submission.

The evaluator uses the existing Codex login through an ephemeral, read-only, tool-disabled process. Existing interactive model/settings are unchanged. Configuration may specify a separate analyst model. No live provider call is part of the synthetic tests.

Required configuration keys:

```json
{
  "db": "/private/state/proactive.sqlite3",
  "databases": {
    "jev": "/private/state/jev.sqlite3",
    "work": "/private/state/work.sqlite3",
    "personal": "/private/state/personal.sqlite3"
  },
  "working_memory": "/private/state/working-memory",
  "interval_seconds": 300,
  "source_freshness_seconds": 600,
  "max_event_age_seconds": 21600,
  "provider_timeout": 90
}
```

Run one evaluation with `python -m team_runtime.proactive --config CONFIG --once`. Without `--once`, evaluations repeat at the configured interval, never faster than once per minute. Semantic snapshots are evaluated once per hour unless evidence, user direction, or working context changes. Snapshot digests exclude ingestion references and polling success times. Future calendar starts also create time-based triggers without requiring new ingestion.

Delivery integration:

```python
candidate = store.claim(mandates=current_mandates(config), sources=current_sources(config))
# Immediately before submission, recheck both vectors and candidate['expires_at'].
store.settle(candidate['id'], 'delivered')  # or uncertain / failed
```

Claim is atomic and respects expiry, quiet hours and global cooldown. A crash after claiming leaves `delivering`, blocking subsequent claims until the delivery adapter reconciles it. Uncertain delivery is never automatically resubmitted. The ledger deduplicates exact source opportunities durably, and related topic keys for seven days. Expired, undelivered candidates can be reconsidered if the source remains timely. Every candidate retains its source excerpts, citations and current mandate/source vectors.

Message freshness uses the original Gmail or Slack timestamp, never ingestion time. Calendar reminders require a timestamped upcoming start and a recently successful calendar poll; latest cancellation/unavailability records suppress older states. All-day or unknown-time events cannot trigger. Historical briefs and sessions can support a connection but cannot trigger an interruption. Brief citations explicitly identify the intermediate synthesis and preserve underlying references.

Limits: excerpts are bounded to 200 stored events per source, eight selected items per source, 48 trigger items and 16 context items overall. These views cannot prove calendar absence or task completion. Calendar suggestions must ask rather than assert absence. Semantic relevance and matching an appointment to an existing calendar event remain model judgments; tests establish plumbing and deterministic gates, not their accuracy. Sources without trustworthy original timestamps do not trigger. Physical phone notifications and audio are outside this module.

The deployed runner is `jev-proactive.service`. It evaluates every five minutes
and checks delivery every fifteen seconds. Configuration and private receipts live
in `.run/proactive-20261108/`. Default quiet hours are 22:00–08:00 America/New_York;
attempts are spaced at least one hour apart. `systemctl --user stop
jev-proactive.service` pauses proactive suggestions without stopping polling.

Delivery uses the existing shared daemon and exact central thread. A durable
journal records the client message ID, destination and text digest before enqueue;
native user intake excludes only exact authenticated journal matches. Unknown
messages remain human input. Uncertain delivery is never retried automatically.

Codex does not offer an atomic idle-and-enqueue operation. A user turn starting
between checks may cause a suggestion to queue behind it. The adapter never
steers or interrupts that turn, attempts to cancel its own queued item when it
observes invalidation, and asks the destination to suppress stale suggestions.
This is not an atomic freshness guarantee. Shared transcript delivery was tested
with a disposable server; physical phone notifications and audio were not tested.
