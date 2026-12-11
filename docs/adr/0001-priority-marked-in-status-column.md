# 0001: Priority rows are marked in the status column

Date: 11 Dec 2026. Status: accepted. Spec: [specs/priority.md](../../specs/priority.md).

## Context

Sheet users want to mark one row as urgent, so it's archived before the rest of the queue. The queue only reads each
row's URL, status and (optionally) folder columns. Sheet users work only in their sheets: they don't use the dashboard.

## Decision

A user types `Priority` in the row's status column, instead of leaving it blank. Sync treats it like a blank status,
stores `jobs.priority = true`, and writes back `Queued - priority`. Priority is one boolean, not a level.

## Alternatives rejected

- **A new `priority` column**, read like `folder`: each sheet and its config would need the column adding before anyone
  could use it, and sync would read one more column on every tab.
- **A dashboard button**: sheet users don't have the dashboard.
- **A heavier tab weight**: weight only shares workers between tabs with running jobs. A tab with none scores 0
  whatever its weight, so the oldest job still goes first.
- **`Queued (priority)` as the status written back**: `db.is_queued()` accepts only `Queued` and `Queued - <reason>`, so
  it would raise false "no active job" alerts.

## Consequences

- No sheet or config changes: every sheet has it from the deploy.
- The marker in the row is overwritten (`Queued - <site> paused`, `Archive in progress`, the result), so the database,
  not the row, holds the priority.
- Priority can't be taken off from the sheet. To undo it, delete the URL and paste it again.
- Anyone can mark every row as a priority. There's no cap; the morning report lists priority jobs so overuse shows.
