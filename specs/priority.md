# Spec: priority rows

Written 11 Dec 2026, after a grilling session. Built the same day, not yet deployed. Decision record: [ADR 0001](../docs/adr/0001-priority-marked-in-status-column.md).

## Goal

A sheet user can mark one row as urgent, so its job is archived before the rest of the queue, eg a post that may be
deleted soon.

## Evidence

Asked for by a client user on 10 Dec 2026, about one Instagram reel (job 6164). That job was **not** held up by the
queue: it was claimed under a second after it was added and finished 56s later. The reel had already been removed
(HikerAPI 404, and the WACZ captured Instagram's "Sorry, this page isn't available" page). That's fixed separately:
the row now says `(Instagram says the page isn't available)`.

The reason to build priority is backlogs. Wait from a job being added to its first claim (`started_at - added_at`):

| Week from | Jobs | Median | 95th percentile | Longest |
|---|---|---|---|---|
| 16 Nov 2026 | 1661 | 23 min | 6.1 h | 8.2 h |
| 23 Nov 2026 | 1100 | 8 min | 1.5 h | 3.3 h |
| 30 Nov 2026 | 1432 | 7 min | 46 min | 2.2 h |
| 7 Dec 2026 | 787 | 5 min | 53 min | 1.8 h |

Most of the time the queue is empty and priority changes nothing. During a bulk paste of hundreds of rows, a priority
row goes next instead of waiting up to hours.

## Behaviour

### Marking a row

- The user types `Priority` in the row's status column, instead of leaving it blank. Any case, surrounding spaces
  ignored. Nothing else counts: `urgent` or `high priority` is any other status, which sync ignores as it does today.
- Sync treats `Priority` like a blank status (the same checks: a valid URL, a folder where the sheet needs one), adds
  the job with `priority = true`, and writes `Queued - priority` back to the row.
- A row already queued (`Queued`, or `Queued - <reason>`) whose status is changed to `Priority` has its waiting job
  set to priority, and `Queued - priority` is written back.
- A row whose job is already running is left alone. The result overwrites the status when the job finishes.
- A finished row (eg `wacz: success`) whose status is replaced with `Priority` is archived again with priority, as
  blanking it re-archives it today.
- There's no way to take priority off. Changing `Queued - priority` back to `Queued` does nothing, as any queued row
  is left alone today. To undo it, delete the row's URL (which cancels the job) and paste it again.
- No cap on how many rows a sheet marks, and no opt-in: every sheet has it.

`Queued - priority`, not `Queued (priority)`: `db.is_queued()` only accepts `Queued` and `Queued - <reason>`, and
anything else would raise a false "Row says ... but has no active job" alert.

### Claiming

Priority jobs first, then today's order: the tab with the fewest running jobs for its weight, then the oldest job.
Priority jobs among themselves follow the same order.

Everything else still applies: pools (and the shared hms pool), site limits (`site_limits`, one at a time by
default), paused sites and `available_at`. A running job is never interrupted. So in the worst case a priority
Instagram row waits for one of Instagram's 3 slots.

Priority stays on the job through its retries (up to `MAX_ATTEMPTS`, with the usual delay) and while its site is
paused. A paused site's rows show `Queued - <site> paused` then, as now; the priority is only in the database until the
site is resumed, when the row goes back to `Queued - priority`.

### Visibility

- Dashboard: priority jobs are marked in the queued list.
- Morning report: the priority jobs finished in the last 24 hours, each with its wait. Shows whether the feature helps,
  and whether a sheet is marking everything.

## Changes

1. **Migration 024**: `ALTER TABLE jobs ADD COLUMN priority boolean NOT NULL DEFAULT false`.
2. **`db.py`**:
   - `add_job()` takes `priority`.
   - A function to set priority on a queued job, and write `Queued - priority` to its row.
   - `claim_job()`: `ORDER BY j.priority DESC, <today's order>`.
   - `STATUS_PRIORITY = "Priority"`, and the status written back for a priority job.
3. **`sync.py` `decide()`**:
   - `Priority` is handled like a blank status, giving an `ADD` with priority.
   - `Priority` on a row with a queued job gives a new action that raises that job.
4. **`db.py` `mark_paused_site_rows()`**: after a site is resumed, writes `Queued - priority` back for a priority job,
   where it writes `Queued` today. Without this it would turn `Queued - priority` into `Queued` within one cycle.
   **`queue_feeder_db.py`**: a Facebook job that pauses `facebook.com` is finished and its row blanked, so sync queues
   it again as a new job. For a priority job the row gets `Priority` instead, so the new job is one too.
5. **Dashboard and morning report**: the marking and the 24-hour list above.
6. **`README_QUEUE.md`**: replace "There are no job priorities" in *Prioritising jobs* with the text below.
7. **Tests**: `decide()` for each row case above; `claim_job()` taking a priority job ahead of an older one, and still
   respecting a busy site and the pools; a paused-then-resumed priority row.

### README text (for *Prioritising jobs*)

> A sheet user can mark a row as urgent by typing `Priority` (any case) in its status column instead of leaving it
> blank, or in place of `Queued` while its job waits. The row then shows `Queued - priority`, and its job is claimed
> before every job that isn't a priority, while still waiting for its site's slot and its pool's workers. It keeps its
> priority through retries and site pauses. There's no way to take it off: delete the URL and paste it again. Without
> priority, a worker claims from ...

## Rollout

The usual order (see *Deploying updates* in `README_QUEUE.md`):

1. `bash scripts/job_queue/deploy-coordinator.sh`: applies migration 024, then sync starts taking `Priority`.
2. `bash scripts/job_queue/deploy-workers.sh`: claims then put priority first. Until then, a priority row is queued
   and shows `Queued - priority`, but is claimed in the old order.

## Not doing

- Levels of priority (a number instead of a boolean). Only one level has been asked for.
- Lifting site limits or interrupting a running job for a priority row: ban risk, and up to ~95 minutes of lost work.
- A dashboard button. Sheet users don't use the dashboard.
- A cap per sheet. Add one if the morning report shows overuse.
