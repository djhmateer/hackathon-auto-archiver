# Hackathon Auto Archiver

My fork of the Bellingcat Auto Archiver (Python, Poetry): archives web content (social media posts, videos, images,
webpages) in a verifiable way. Production is a Postgres job queue on pve3: a coordinator syncs the Google Sheets and
writes results back, and seven workers (pools glan, hms and cir) each run one archiver job at a time. README_QUEUE.md
is the operations guide; specs/ holds the queue design.

The `aa-logs-pve3` project (`~/code/aa-logs-pve3`) imports the VMs' logs daily. The old cron servers 11-15 are retired
(Nov 2026); their history is in the `aa_logs` database, for comparisons only.

## HARD RULE: never touch real sites

Never run anything against a real site (yt-dlp, browsertrix-crawler, curl, a docker crawl, a script, the app), with or
without cookies, unless I explicitly say to in that message. Agreeing to "try" an approach is not permission: give the
exact command and wait. Never load `secrets/` cookies or sessions (`*_cookies.txt`, `profile.tar.gz`, `*.session`)
outside production. Why: real cookies used elsewhere trip bot detectors and get the archiver accounts banned.

## HARD RULE: production is read-only

The only hosts you may ssh to are the pve3 VMs, all on `192.168.1.212`:
301 LLM, 340 coordinator, 341-342 glanworker1-2, 343-344 hmsworker1-2, 345-347 cirworker1-3.

Read-only commands are fine (logs, `journalctl`, `df`, `SELECT`). Anything that changes a VM (restarts, edits,
installs, `INSERT`/`UPDATE`/`DELETE`, `scripts/job_queue/*.sh`) needs my go-ahead in that message; otherwise give me
the exact command. Never read a VM's `secrets/` or `.env`.

## Source control

Don't commit unless I ask for it in that message (this overrides my global instructions). Leave changes uncommitted
and say what changed. The same goes for push, pull and sync.

## Layout

- `src/auto_archiver/core/` - the pipeline: `orchestrator.py` runs feeders, extractors, enrichers, databases,
  storages and formatters in turn
- `src/auto_archiver/modules/` - one folder per module, with a `__manifest__.py`; new modules follow the same pattern
- `src/auto_archiver/job_queue/` - coordinator, worker supervisor, sheet sync and writer, alerts;
  schema in `migrations/`
- `scripts/job_queue/` - VM install, deploy and service files
- `secrets/` - orchestration YAML and credentials (not in git)

## Investigating production errors

Server times are UTC. Look in this order:

1. The queue database on the coordinator: every job, attempt, worker, timing, error, sheet write, stored file, alert
   and heartbeat (`jobs`, `sheets`, `sheet_writes`, `job_files`, `admin_alerts`, `heartbeats`):
   `ssh 192.168.1.212 -p 340 "PGPASSWORD=password psql -h localhost -U bob -d auto_archiver -c \"SELECT ...\""`
2. The coordinator's journal: `journalctl -u aa-coordinator` on 340.
3. The worker's logs (`jobs.worker`), in `~/auto-archiver/logs/`:
   - `1debug.log*` - DEBUG, every line tagged `| job <id> |`, so `grep "| job 92 |"` gives a whole job
   - `console/job_<id>.log` - ERROR-level console output and crashes, one header per attempt (kept 14 days)
   - `hangs.log` - thread stacks when a row runs over 30 minutes
   - `journalctl -u aa-worker-supervisor` for claims, kills and reboots; `journalctl -k` for OOM kills
4. `aa_logs_pve3` on localhost: check its freshness and ask me to import rather than running it.

Read the DEBUG lines around an error, not just the error pasted into the conversation.

## Running

- Tests: `poetry run pytest -m "not download"`. Never run the live tests (`-m download`, or plain `pytest`).
- Don't run the project's code outside the tests, even offline (the app, or a script calling an extractor on a
  downloaded WACZ). Reading data with plain tools (warcio, grep) is fine; to check a fix against real data, give me
  the exact command.
