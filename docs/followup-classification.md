# Reviewing retained planning candidates

Review labels are separate from task state. `candidate` remains visible; `context_only` and `duplicate` leave the default working shortlist. No label closes a task, changes ownership, replaces an evidence date, deletes a row, or authorizes work. Unknown or unreviewed concerns remain visible. A candidate revision change invalidates its old review and makes it visible for re-evaluation.

`team_recall collection=followups` retains every raw candidate with its latest review annotation. `team_recall collection=followup_classifications` retains review history. Registry `candidate_review` reports total, currently reviewed, unreviewed/changed, exclusions and shortlist size. Registry revision changes on review, so pagination clients can detect concurrent changes.

A duplicate names an exact supplied canonical candidate and cites shared original evidence. The canonical must remain visible; chains, cycles, or hiding a canonical with active duplicate links are refused. Model reasoning still decides whether the evidence concerns the same task. Historical evidence alone is not grounds to hide a candidate.

For a bounded existing-candidate review, run:

```
python -m team_runtime.review_followups --db /path/to/team.sqlite3 --scope work \
  --record-id 52 --record-id 930 --batch-file /private/review-batch.json --model MODEL
```

This resolves stored originals, supplies at most24 selected candidates and48KB original units to the existing tools-disabled provider, and saves an owner-only batch. Missing originals and upstream omissions remain explicit. No database change occurs. The actual provider schema must include `followup_classifications`; an empty result is zero reviewed candidates, never full completion.

After inspecting the batch, stop the owning monitor for a coordinated offline apply, then repeat with `--apply` to commit only the saved classifications. Restart the owning monitor after apply. The existing owner lock rejects apply while the monitor is running; there is no parallel database owner or lock bypass. Reusing the batch file avoids another model call. Both candidate and duplicate canonical revisions are checked against current state. A changed candidate requires a fresh review batch; never rewrite a saved revision to force application. The apply flag is a local trusted operation within the existing same-user database boundary, not remote authorization. CLI calls do not send messages, launch work, close commitments or alter voice/session state.
