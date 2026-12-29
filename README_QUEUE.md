# Job queue: operations guide

How to install, run, deploy and operate the Postgres job queue. The design, and the reasoning behind it, are in [specs/queue-spec.md](specs/queue-spec.md).

## Contents

- [Overview](#overview)
- [Configuration](#configuration)
- [Running locally](#running-locally)
- [Installing a coordinator VM](#installing-a-coordinator-vm)
- [Installing a worker VM](#installing-a-worker-vm)
- [Deploying updates](#deploying-updates)
- [Pools and organisations](#pools-and-organisations)
- [Prioritising jobs](#prioritising-jobs)
- [Updating the OS](#updating-the-os)
- [Turning a spreadsheet on and off](#turning-a-spreadsheet-on-and-off)
- [Stopping a worker](#stopping-a-worker)
- [Monitoring](#monitoring)
- [Troubleshooting](#troubleshooting)
- [Manual archives](#manual-archives)
- [Archive stats](#archive-stats)
- [Backups](#backups)
- [Schema migrations](#schema-migrations)
- [Reference: timings and limits](#reference-timings-and-limits)

## Overview

| Component | Where it runs | What it does |
|---|---|---|
| Postgres | Coordinator VM | Holds the queue: `sheets`, `jobs`, `sheet_writes`, `job_files`, `admin_alerts`, `heartbeats`, `drive_folders` |
| Coordinator (`aa-coordinator`) | Coordinator VM, one only | Runs four steps in a loop on one thread. **Sync** reads the sheets and queues rows. The **sheet writer** writes statuses and results back to the sheets. **Cleanup** requeues jobs whose worker has died. **Alerts** emails the alerts that need acting on. |
| Worker supervisor (`aa-worker-supervisor`) | Each worker VM | Claims one job at a time and runs the archiver for it as a child process. It renews the job's lease and enforces the time limit. |

A row moves through the queue like this:

1. Sync finds a row with a URL and a blank status, adds a job and sets the row to `Queued`.
2. A worker claims the job, and the row shows `Archive in progress (<worker_name>)`.
3. The archiver saves its result to Postgres. The sheet writer copies it to the row.

Only the sheet writer writes to the sheets. It sends only each job's latest status, and the archiver owns the status cell, so it overwrites whatever is there. Before each write it re-reads the row's URL. If the URL has changed, the rows have moved, so it drops that job's writes and raises a `writer_discarded` alert instead of writing to the wrong row. The result stays in Postgres.

Run every command from the repo root.

## Configuration

The database connection string is read from a `.env` file in the repo root, which git ignores:

```
AA_DATABASE_URL=postgresql://<user>:<password>@<host>:5432/auto_archiver
```

On the coordinator, the same file also holds the Postmark settings for alert emails. Put them in your own `.env`, and `deploy-coordinator.sh` copies them across. Until they're set, the coordinator logs a warning every 5 minutes while an alert is waiting to be emailed:

```
POSTMARK_API_TOKEN=<server token>
POSTMARK_FROM_EMAIL=<an address with a Postmark sender signature>
ALERT_EMAIL_TO=<where alerts go>
```

The install scripts create this file. Sheet configs (`secrets/orchestration-*.yaml`), service accounts, cookies and sessions are not in git and must be copied to each VM.

## Running locally

```bash
poetry run python -m auto_archiver.job_queue.migrate              # apply any pending migrations
poetry run python -m auto_archiver.job_queue.coordinator          # terminal 1
poetry run python -m auto_archiver.job_queue.worker_supervisor    # terminal 2
```

The supervisor accepts `--worker <name>` (the default is the hostname) and `--reboot-at HH:MM` (UK time; if it's left out, the worker never reboots itself).

The coordinator's steps can also be run on their own, for debugging:

```bash
poetry run python -m auto_archiver.job_queue.sync run --once
poetry run python -m auto_archiver.job_queue.writer run --once
```

## Installing a coordinator VM

Target: Ubuntu 26.04. The script also installs Postgres 18.

```bash
git clone https://github.com/djhmateer/hackathon-auto-archiver.git ~/auto-archiver
cd ~/auto-archiver
bash scripts/job_queue/install-coordinator.sh
```

Run it as your normal user, not root. It is safe to run again. It installs Postgres, creates the database, writes `.env`, applies the migrations and installs the `aa-coordinator` service. It doesn't start the service.

Then:

1. Copy each sheet's config and service account into `secrets/`.
2. If a firewall sits between the coordinator and the workers, open port 5432 to the workers.
3. Register each sheet. Its tabs start **off**, so sync doesn't read them until you enable them (see [Turning a spreadsheet on and off](#turning-a-spreadsheet-on-and-off)):

   ```bash
   poetry run python -m auto_archiver.job_queue.sync register secrets/<config>.yaml
   ```

4. Start the service and watch its log:

   ```bash
   sudo systemctl start aa-coordinator
   j                                   # alias for journalctl -u aa-coordinator -f, from your next login
   ```

Postgres accepts remote connections only from subnets the VM is directly attached to (`samenet` in `pg_hba.conf`). A worker on another subnet needs its own `pg_hba.conf` line.

## Installing a worker VM

Target: Ubuntu 26.04.

To make the VM on Proxmox, run `scripts/job_queue/new-worker-vm.sh` as root on the Proxmox host. It makes a full clone of the Ubuntu 26.04 template (VM 1001), with 6 GB of memory, the cores of an existing worker and a 64 GB disk, and starts it. Set `STORAGE=vm-storage` to put its disks there.

To change the workers' Proxmox hardware later (eg `qm set <vmid> --memory 6144`), run `scripts/job_queue/restart-worker-vms.sh` as root on the Proxmox host. A reboot from inside the VM, like the daily one, leaves the change pending. It shuts down and starts each worker VM in turn (341 to 347, or the ids you give it), and refuses any VM whose name doesn't contain `worker`. A job running on a VM as it goes down is killed and retried, so run it when the queue is quiet.

The template was installed from the ISO, so cloud-init is off and the clone is still a copy of it: its hostname, machine-id (which is also its DHCP client id) and SSH host keys, and a 15 GB `/`. The hostname is the worker's name on the queue. So before anything else, on the new VM, run `scripts/job_queue/prepare-clone.sh <worker_name>` and reboot. It sets the hostname, makes a new machine-id and SSH host keys, and grows `/` to fill the disk.

```bash
# on the Proxmox host
STORAGE=vm-storage bash new-worker-vm.sh <new_vmid> <worker_name>
# then, once its SSH port forward is set up, from your machine: copies your SSH key to it, runs prepare-clone.sh on
# it and reboots it. Asks for the template's password, then for sudo
bash scripts/job_queue/setup-clone.sh <ssh_port> <worker_name>
```

Do one clone at a time, up to its reboot: until then every clone has the template's machine-id, so they'd all get the same DHCP address.

Then give it a DHCP reservation and an SSH port forward, as for the other workers, and on the VM:

```bash
git clone https://github.com/djhmateer/hackathon-auto-archiver.git ~/auto-archiver
cd ~/auto-archiver
bash scripts/job_queue/install-worker.sh --coordinator-database <coordinator_ip> --pool <pool>
```

Run it as your normal user, not root. It is safe to run again. `--pool` is the group of workers it claims jobs for (see [Pools and organisations](#pools-and-organisations)): it adds the worker, by its hostname, to the `workers` table, or moves it if it's already there. It installs:

- Firefox, geckodriver and Chrome
- Docker, with the browsertrix-crawler and YouTube token containers
- Deno, ffmpeg, exiftool and tesseract
- Python 3.12 and the project

It then checks that it can reach Postgres. If that check fails and the worker is on a different subnet from the coordinator, add a `pg_hba.conf` line for it on the coordinator.

The script enables the `aa-worker-supervisor` service but doesn't start it. Then, in this order:

1. **Copy the secrets.** Add the worker's SSH port to `PORTS` in `scripts/job_queue/deploy-workers.sh` (and to the config-copy loop in `deploy-coordinator.sh`), commit, push and run `deploy-workers.sh`. It copies the sheet configs and the files in its `SECRETS` list (cookies, sessions and browser profile) to every worker, then starts the service. Do this before rebooting. The service starts by itself on boot, and without the configs every job fails in setup.
2. **Reboot** with `sudo reboot`. This applies the `docker` group membership and frees the 512 MB of memory that was reserved for crash dumps (the script removes `kdump-tools`).
3. **Check the log** with `j`, an alias for `journalctl -u aa-worker-supervisor -f`. Look for `Started worker <worker_name>, … daily reboot at 05:20`, followed by `Waiting for jobs: …`. The coordinator logs `Worker <worker_name> is up`.
4. **Add the worker to `update-os.sh`**, so OS updates reach it.


Notes:

- A worker runs one job at a time. To add capacity, add VMs.
- Workers reboot daily at 05:20 UK time. If a job is still running at that point, the reboot waits for it, for as long as its time limit (3 h, 12 h for a Google Drive folder). To change the time, edit `/etc/systemd/system/aa-worker-supervisor.service` and run `sudo systemctl daemon-reload`.

## Deploying updates

Deploy the coordinator first, because it applies any new migrations, and then the workers. Both scripts run from your own machine over SSH, and need key-based access and passwordless `sudo` on each VM. The host, SSH ports and remote repo path are set at the top of each script.

Before deploying, both scripts:

- refuse to run if there are uncommitted changes (including untracked files) or commits that haven't been pushed to `origin/main`, because the VMs pull from GitHub;
- copy the sheet configs listed in `CONFIGS` from your local `secrets/` to the coordinator and every worker. The coordinator writes cells using its copy's column names, and the workers archive with theirs, so a stale copy silently drops new columns. When you add a sheet, add its config to `CONFIGS` in **both** scripts.

**Adding a sheet.** Add its config to `CONFIGS` in both scripts, commit and push, then deploy the coordinator and the workers. At the end of its deploy, the coordinator runs `sync add` on `CONFIGS`: a config that isn't on the queue yet is registered and all its tabs are turned on, so new rows are queued within about 15 seconds. Every row with a URL and a blank status is queued at once. A config already on the queue is left as it is, even if its tabs are off (eg after `sync disable`), so a deploy never turns a sheet back on.

`deploy-workers.sh` also copies the archiver's cookies, sessions and browser profile (its `SECRETS` list) to every worker, from your local `secrets/`, which is the master copy. It uses `rsync`, so only files that changed are sent. To add a file the archiver needs, add it to `SECRETS`. Service accounts (`secrets/service_account*.json`) go to the coordinator, which reads and writes the sheets: `deploy-coordinator.sh` copies any that changed. The one exception is `service_account_davemateer_gmail.json`, which is also in `SECRETS` because the workers' `gdrive_folder_extractor` reads Drive folders with it. If you deploy by hand, nothing is copied, so copy any files that have changed.

Both scripts install Python packages exactly as pinned in the committed `poetry.lock`. To update packages, run `poetry update` on your own machine, run the tests, then commit and push the lock file. Never run `poetry update` on a VM: it changes `poetry.lock` there, and the next deploy's `git pull` then fails.

### Coordinator

```bash
sudo systemctl stop aa-coordinator
bash scripts/job_queue/deploy-coordinator.sh                         # stop, pull, sync packages, back up, migrate, start
sudo systemctl start aa-coordinator
```

Before stopping the coordinator, it also copies the three alert email settings from your `.env` into the coordinator's `.env`, replacing any older copies. It keeps the coordinator's own `AA_DATABASE_URL`, and stops if any of the three is missing from your `.env`. It never prints their values.

It backs up the database before migrating, and adds the nightly backup and the [morning report](#morning-report) to the coordinator's crontab if they aren't there. See [Backups](#backups).

The script stops at the first step that fails, which leaves the coordinator stopped.

To deploy by hand, on the coordinator VM:

```bash
git pull origin main
poetry sync --only main                    # sync, not install, so removed packages are uninstalled
poetry run python -m auto_archiver.job_queue.migrate
sudo systemctl restart aa-coordinator
```

### Workers

```bash
bash scripts/job_queue/deploy-workers.sh
```

The script runs the same checks, then **stops every worker first, killing its running job** rather than waiting for it. Then it deploys one worker at a time and starts it. After the package sync, each worker puts its killed job back on the queue (`worker_supervisor --release`): the crawl container and the job's files are removed, the attempt is given back, and the job can be claimed at once. A killed job is retried as soon as a worker is back up, and only on one that's already deployed, as the others are still stopped. All the workers are down for the deploy, a few minutes.

The released job's row keeps its `Archive in progress (<worker>)` status until the job finishes, even if another worker picks it up. If the script fails after stopping a worker but before releasing its job, the job comes back the slow way: after its lease expires (5 minutes), cleanup requeues it 2 minutes later, and that uses up one of its attempts.

On each worker, after releasing the job, it also updates the Docker images:

- pulls `webrecorder/browsertrix-crawler:latest`, which the code runs untagged;
- pulls the `brainicism/bgutil-ytdlp-pot-provider` image whose tag matches the installed `bgutil-ytdlp-pot-provider` plugin (from `poetry.lock`), because the YouTube token server and the plugin must be the same version;
- runs `docker image prune -f`, which removes only untagged images, such as the browsertrix image a pull replaced (3.6 GB each);
- recreates the `bgutil-provider` container on that image, checks that the container is running it, and prints its `/ping` reply, which includes the version. A few `curl: (52)` or `(56)` lines before the reply are normal while the server starts.

To deploy by hand without killing the running job, on each worker VM:

```bash
sudo systemctl kill --kill-who=main -s SIGTERM aa-worker-supervisor   # finish the running job, then stop
systemctl status aa-worker-supervisor      # wait for "inactive (dead)"
git pull origin main
poetry sync --only main                    # sync, not install, so removed packages are uninstalled
sudo systemctl start aa-worker-supervisor
```

The Docker images aren't updated when you deploy by hand. To update them, follow the steps in `scripts/job_queue/deploy-workers.sh`.

## Pools and organisations

Workers are split into pools (`glan`, `hms`, `cir`), each a group of worker VMs. Every sheet belongs to an organisation, and every organisation to one pool. A worker claims jobs from the sheets of its own pool's organisations. A worker in a shared pool (`pools.shared`, set for `hms`) can also claim another pool's jobs while none of that pool's workers is idle. A worker is up or down: down means no heartbeat for 30 seconds (`WORKER_DOWN_SECONDS` in `db.py`). A down worker counts as busy, and a shared pool covers for it. The dashboard's Waiting section uses the same test (`IDLE_WORKER` in `db.py`). A shared worker gives its own pool's jobs no priority: the same order (fewest running jobs per sheet for its weight, then the oldest) applies to all of them. A pool that isn't shared never helps another.

- `pools` (`name`, `shared`): the pool names. Add one with `INSERT INTO pools (name) VALUES ('<pool>')`, and share one with `UPDATE pools SET shared = true WHERE name = '<pool>'`, no deploy needed. A shared pool's workers need every other pool's configs and Drive tokens, which `deploy-workers.sh` already copies to all workers.
- `organisations` (`id`, `name`, `pool`): who owns sheets, eg for a future dashboard each organisation logs in to.
- `sheets.organisation_id`: a sheet with none is never claimed. A new tab of a spreadsheet already in an organisation joins it. A new spreadsheet, added by `sync add` (eg in a deploy, which then logs a warning) or `register`, has none, so set it.
- `workers` (`name`, `pool`): each worker VM, by its hostname. A worker that isn't here claims nothing, and its supervisor logs a warning saying so.

The dashboard shows each worker's and each sheet's pool, in red if it has none, and the Waiting section says when a job is held because its sheet has no organisation or its pool has no worker. One job per site still applies across all pools, so a GLAN job on a site holds back an HMS job on the same site.

To set up an organisation and its sheets, and a worker, on the coordinator:

```bash
$Q "INSERT INTO organisations (name, pool) VALUES ('<organisation>', '<pool>')"
$Q "UPDATE sheets SET organisation_id = (SELECT id FROM organisations WHERE name = '<organisation>')
    WHERE spreadsheet_id = '<spreadsheet_id>'"
$Q "INSERT INTO workers (name, pool) VALUES ('<worker_hostname>', '<pool>')"
$Q "UPDATE workers SET pool = '<pool>' WHERE name = '<worker_hostname>'"   # to move a worker, no deploy needed
```

## Prioritising jobs

A sheet user can mark a row as urgent by typing `Priority` (any case) in its status column instead of leaving it blank, or in place of `Queued` while its job waits. The row then shows `Queued - priority`, and its job (`jobs.priority`) is claimed before every job that isn't a priority, while still waiting for its site's slot and its pool's workers. It keeps its priority through retries and site pauses. There's no way to take it off: delete the URL and paste it again. See [specs/priority.md](specs/priority.md).

Otherwise a worker claims from the tab with the fewest running jobs for its weight first, then the oldest job (lowest id). It skips a job whose site (`jobs.domain`) already has a job running, so no site runs more than one at a time, unless the site is in the `site_limits` table (`site`, `max_running`, `min_gap_seconds`):

- `drive.google.com` and `docs.google.com`: 100, more than there are workers, so no limit, as their jobs use no cookies. Each is its own site rather than `google.com` (`OWN_SITES` in `utils/url.py`), so `www.google.com` (eg Search and Maps) still runs one at a time.
- `instagram.com`: 3, so a long profile job doesn't hold back every post (2 until 7 Dec 2026, raised to clear bulk pastes faster). Each job's WACZ crawl uses the logged-in `profile.tar.gz`, so if crawls start coming back logged out, put it back to 2. And a gap of 180 seconds: no Instagram job starts within 3 minutes of the last one, so at most 480 a day. About 175 post page loads in a day got the account rate limited on 16 Dec 2026 (104 were fine), so a big paste can pass that: the `instagram_paused` alert is the guard, and the daily Instagram crawl count and 429s are worth watching. It was 900 seconds (15 minutes) until 18 Dec 2026 and 720 (12 minutes) until 22 Dec 2026; put it back to 720 if crawls start getting 429 again.
- `idf.il`: 1, with a gap of 600 seconds, added by hand on 26 Dec 2026 (no migration) after it blocked 17 of 22 jobs run back to back. Its jobs also run the WACZ crawl before anything else visits the page (`WACZ_FIRST_SITES` in `orchestrator.py`), as it blocked crawls that came seconds after another visit.
- `youtube.com`: 3, as it uses no cookies, only a PO token.
- `t.me`: 2. Every worker uses the same Telegram session, which is only safe while they all go out through the same IP, as Telegram revokes a session used from two IPs at once.

To change one, no deploy needed: `$Q "UPDATE site_limits SET max_running = 3 WHERE site = '<site>'"` (or `min_gap_seconds`, 0 for no gap), or `INSERT INTO site_limits` to add a site, and `DELETE` to put it back to one at a time with no gap. A job held back by its site's gap shows `site gap` on the dashboard.

A `max_running` of 0 pauses a site: none of its jobs are claimed, and the coordinator sets their rows to `Queued - <site> paused` (and back to `Queued` once resumed). A Facebook job whose WACZ crawl was logged out, or whose crawl screenshot shows Facebook's log in prompts (a `FACEBOOK PROBLEM` note), pauses `facebook.com` this way and raises an emailed `facebook_paused` alert. That job is saved as `blocked` with a blank status on its row, so sync queues the row again to wait with the rest. Refresh the crawl's login (`secrets/profile.tar.gz`), then resume with `$Q "UPDATE site_limits SET max_running = 1 WHERE site = 'facebook.com'"`: that job and the other queued Facebook rows then run by themselves. Facebook jobs take no Firefox screenshot (since 27 Dec 2026), only the crawl's, as Facebook kept ending the cookies' login.

An Instagram job whose WACZ crawl was rate limited (a `WACZ crawl blocked by site - HTTP 429 - please requeue` note) pauses `instagram.com` the same way, with an emailed `instagram_paused` alert, as more requests risk the crawl's account. Wait a day or so (a direct load of a `/p/` link in a browser logged in as the crawl's account shows whether it has lifted), then resume with `$Q "UPDATE site_limits SET max_running = 1 WHERE site = 'instagram.com'"`, which keeps its gap. Don't `DELETE` its row, which would drop the gap too. The paused job's worker log has the 429's response headers (`grep -A20 "HTTP 429 response headers"` in `1debug.log`), eg a `Retry-After` saying how long the limit lasts, if Instagram sends one. To keep them, Instagram crawls don't retry a 429 (`--rateLimitStatusCodes 503`).

So before killing anything, check what the jobs you want are waiting for. On the coordinator:

```bash
$Q "SELECT j.id, j.status, j.worker, s.worksheet, j.domain, j.attempts, j.available_at, now() - j.started_at AS running_for
    FROM jobs j JOIN sheets s ON s.id = j.sheet_id WHERE j.status IN ('queued', 'running') ORDER BY j.id"
```

If they're waiting for their site, killing a job on another worker doesn't help. They wait for the job running on that site, and only one of them can run at a time.

To kill the job that's in the way and put it back on the queue, on the worker running it (`jobs.worker`). These are the steps `deploy-workers.sh` takes:

```bash
sudo systemctl kill -s SIGKILL aa-worker-supervisor   # kill the supervisor and its running job
sudo systemctl stop aa-worker-supervisor              # after the kill, or Restart=on-failure starts it again
cd ~/auto-archiver && poetry run python -m auto_archiver.job_queue.worker_supervisor --release
sudo systemctl start aa-worker-supervisor
```

`--release` removes the crawl container and the job's files, and puts the job back on the queue without using up an attempt. The job starts again from scratch, so the time it had run is lost.

The released job keeps its old, lower id, so it can be claimed again before the jobs you wanted. It is only behind them while its tab has more jobs running than theirs. To keep it back for certain, run this on the coordinator between the `--release` and the `start`:

```bash
$Q "UPDATE jobs SET available_at = now() + interval '2 hours' WHERE id = <id>"
```

## Updating the OS

```bash
bash scripts/job_queue/update-os.sh
```

This upgrades the Ubuntu packages on the coordinator, then on each worker in turn, and reboots each VM. The upgrade includes Firefox, Chrome and Docker, which come from their own apt repos. Ubuntu's automatic updates don't cover those repos. It is kept separate from the deploys, so that a problem with new code and a problem with an OS update can be told apart. Run it every few weeks, when the queue is quiet.

For each VM, the script:

1. stops the service. On a worker, it first kills the running job, as `deploy-workers.sh` does;
2. runs `apt-get update` and `apt-get upgrade` without prompting. Edited config files are kept, and new dependencies such as a new kernel are installed, but nothing is removed;
3. reboots, then waits up to 5 minutes for the VM to come back. It checks that the boot id has changed, so that a VM that hasn't gone down yet isn't mistaken for one that's back;
4. waits for the service to start on its own, then prints the kernel version and the last log lines. On a worker it also prints the Firefox, Chrome, Docker and `bgutil-provider` versions; on the coordinator, the Postgres version.

The coordinator goes first. While it reboots, no jobs are claimed, and running jobs keep retrying their database writes for about 5 minutes, which is longer than a reboot takes. The script stops at the first step that fails, before it moves on to the next VM. It needs passwordless `sudo` for `apt-get`, as the deploys do for `systemctl`. It doesn't run `apt autoremove`, so old kernels build up in `/boot` over time.

## Turning a spreadsheet on and off

A spreadsheet's config can stay deployed and registered with its tabs off (`sheets.enabled`), eg `AA Dave Testing`. Sync doesn't open a spreadsheet with every tab off, and a tab that's off is never read.

To turn one on (the id is in `sheets.spreadsheet_id`):

```bash
poetry run python -m auto_archiver.job_queue.sync enable <spreadsheet_id>
```

All its tabs are turned on, and any allowed tab added later starts on. Its rows are picked up within 5 minutes: at once if the coordinator hasn't read it since it started, otherwise when its tabs are next due. Every row with a URL and a blank status is queued, so check first that no row still says `Archive in progress` from an earlier run: blank it to rerun it, or set it to a final status.

To turn one off:

```bash
poetry run python -m auto_archiver.job_queue.sync disable <spreadsheet_id>
```

It turns the spreadsheet's tabs off and cancels any queued jobs, which clears their status. Running jobs still finish and are written to the sheet; it reports how many are left, so run it again until it says `Nothing left to finish or write`.

## Stopping a worker

| Command | Effect on the running job |
|---|---|
| `sudo systemctl kill --kill-who=main -s SIGTERM aa-worker-supervisor` | Lets it finish, however long it takes, then stops |
| `sudo systemctl stop aa-worker-supervisor` | Lets it run for up to 15 minutes, then kills it. It is retried once its lease expires. |
| Ctrl-C (when running in a terminal) | Lets it finish, however long it takes, then stops |

## Monitoring

On the coordinator, `d` (or `poetry run python -m auto_archiver.job_queue.dashboard` from the repo) shows a dashboard that refreshes every 2 seconds until Ctrl+C. It only reads the database. It shows:

- the coordinator's heartbeat, CPU use, free disk, free memory and swap used; queue totals; jobs finished in the last hour and 24 hours, and how long the oldest queued job has waited; and the last backup;
- each worker's heartbeat, code (red if it differs from the coordinator's, so it missed a deploy), CPU use, free disk, free memory, swap used, today's done and failed, and its running job with the time this attempt has run. Under the job is its stage and how long it has been in it: the extractor, enricher or formatter running, `storing: media 51 of 300`, or for an Instagram profile a running count such as `instagram_api_extractor: posts 430, 455 of 1000 limit` (stories, posts, tagged posts and highlights all count towards the profile's limit). The archiver saves its stage to `jobs.stage` as it goes, and each new attempt starts with none. Workers send their code, CPU, disk, memory and swap with each heartbeat;
- each tab's queued, running, last 24 hours' done and failed, its rows, blank statuses and when sync last read it (red if a tab that's on hasn't been read for 8 minutes, as a quiet tab is read every 5), whether it's active (read every pass) or quiet, and the typical (median) and slowest gaps between its reads that ended in the last 20 minutes, slowest being the time since its last read if longer (from `sheet_reads`, which keeps an hour), and when its newest job was added, which keeps it active for 3 days;
- queued jobs that can't be claimed yet, and why;
- the 10 busiest sites in the last 24 hours, with done, failed, blocked and average time;
- files and GB stored in the last 24 hours, and any job with files that couldn't be stored;
- the last 5 failed or blocked jobs, and the last 5 finished, with the date and time each finished (UTC);
- unsent and recent alerts.

Green is fine, yellow is worth a look, red needs action.

Press `p` to show one pool at a time (each pool that has workers, eg cir, then glan, then hms), then all again. Every section then shows only that pool's workers, sheets, jobs, sites and storage, and the title names the pool. The Workers section also shows the shared pool's workers (hms), as they can work for any pool: one running another pool's job just says `busy`, with no job details, and its counts for today are only this pool's jobs. Alerts aren't linked to a pool, so the Alerts section and the unsent alerts count are left out. It's for a screenshot to send to a client without the other clients' data.

### Nightly Wayback retry

At 03:00 UTC, cron on the coordinator runs `job_queue/wayback_retry.py`. It sends Wayback's Save Page Now the URLs whose Wayback save failed in their job for a reason that may pass (IA unreachable, a 5xx, 429 or 401, or the save job failing other than for a missing page), on up to 3 nights, a minute apart and at most 100 a night, and logs to `~/reports/wayback_retry.log`. It only gets the Internet Archive a copy: the row and stored archive aren't changed, as they're hashed and timestamped. `deploy-coordinator.sh` adds the cron line. The dashboard (all pools only) and the morning report show when it last ran, what it did in the last 24 hours (accepted, failed again, given up) and how many URLs are still due; the report lists it as a problem if it hasn't run for over 26 hours.

`jobs.wayback_retries_left` is 1 to 3 while due, 0 once it has given up, and NULL otherwise. To see what's due, on the coordinator:

```bash
psql -h localhost -U <user> -d auto_archiver -c "SELECT wayback_retries_left, count(*) FROM jobs WHERE wayback_retries_left IS NOT NULL GROUP BY 1"
```

### Morning report

At 05:00 UTC, before the workers' 05:20 reboot, cron on the coordinator runs `job_queue/report.py` over the last 24 hours. `deploy-coordinator.sh` adds the cron line. The report lists the problems first: failed jobs, jobs killed at the time limit, sites that blocked the archiver, files that couldn't be stored, alerts raised or left unsent, a backlog, unsent sheet writes, paused or unread tabs, quiet workers, workers on different code, low disk, memory or swap, a missing backup, and a missed Wayback retry. Then come the totals per sheet, site (with median and p95 time), worker, and storage per client, plus jobs per hour and the day's alerts.

It's emailed with the alert settings, saved to `~/reports/report_<date>.txt`, and logged to `~/reports/report.log`. It holds aggregates and job ids only, never URLs. To run it by hand, on the coordinator:

```bash
poetry run python -m auto_archiver.job_queue.report --no-email      # print and save only
poetry run python -m auto_archiver.job_queue.report --hours 72      # a longer window, emailed
```

### Machine history

`scripts/job_queue/setup-sysstat.sh` sets sysstat to sample CPU, memory, swap, disk and pressure every minute, keeping 28 days, for the log analysis. The install scripts run it. On a VM installed before it existed, run it once by hand: `bash scripts/job_queue/setup-sysstat.sh`. To read it, for example: `sar -r` for memory, `sar -u` for CPU, `sar -q MEM` for memory pressure, or `sar -r -f /var/log/sysstat/sa08` for the 8th.

### Querying the database

For anything else, query the database:

```bash
export PGPASSWORD=<password>
Q="psql -h localhost -U <user> -d auto_archiver -c"

$Q "SELECT status, count(*) FROM jobs GROUP BY status"
$Q "SELECT id, row_number, status, attempts, worker, error FROM jobs ORDER BY id DESC LIMIT 20"
$Q "SELECT name, beat_at FROM heartbeats"
$Q "SELECT kind, message, created_at FROM admin_alerts ORDER BY id DESC LIMIT 20"
```

How long each step of a job took, from `job_stages`: one row per extractor, enricher, `storing` and formatter, for each attempt. A step with no `ended_at` is the one an attempt was killed or crashed in. A release gives its attempt number back, so a released attempt and the next one share a number.

```bash
$Q "SELECT attempt, step, started_at, ended_at - started_at AS took FROM job_stages WHERE job_id = <id> ORDER BY id"
$Q "SELECT step, count(*), avg(ended_at - started_at) AS average, max(ended_at - started_at) AS longest
    FROM job_stages WHERE started_at > now() - interval '1 day' GROUP BY step ORDER BY longest DESC"
```

The lowest memory available and disk free on its worker while each job ran, over all its attempts, saved by the supervisor with each heartbeat:

```bash
$Q "SELECT id, worker, domain, min_mem_available_bytes / 1048576 AS min_mem_mb, min_disk_free_bytes / 1073741824.0 AS min_disk_gb
    FROM jobs WHERE finished_at > now() - interval '1 day' ORDER BY min_mem_available_bytes LIMIT 10"
```

### Alerts

These alerts are emailed (see [Configuration](#configuration)): `site_blocked`, `sheet_paused`, `worker_paused`, `writer_discarded`, `reboot_failed`, `facebook_paused`, `instagram_paused` and `x_logged_out`. They're listed in `EMAIL_KINDS` in `job_queue/alerts.py`. `sheet_disagrees` is raised once a day per row for as long as the disagreement lasts, so it isn't emailed; it's counted in the morning report. Each email ends with the alert's kind; [Troubleshooting](#troubleshooting) says what to do for each one.

An `x_logged_out` alert means `x.com_cookies.txt` has no working login (yt-dlp asked X for a guest token), so yt-dlp and the Firefox screenshot are logged out. It's raised at most once a day until fixed. X isn't paused, as the WACZ crawl has its own login (`profile.tar.gz`). Export fresh cookies while logged in to X, save them as `secrets/x.com_cookies.txt`, and run `deploy-workers.sh`.

A `site_blocked` alert means a site in `EMAIL_WHEN_BLOCKED` (in `queue_feeder_db.py`, currently `idf.il`) blocked the crawler, and the status asks for a requeue (`... (WACZ crawl blocked by site - please requeue)`). These blocks usually lift within hours, so clear the row's status to archive it again. The coordinator emails each one once, with the sheet, row, URL and status, then sets its `sent_at`. If Postmark fails, it tries again 5 minutes later.

A `writer_discarded` alert means a job's result never reached the sheet, because its row's URL changed or its tab was deleted. The result is still in the `jobs` table. If the URL moved to another row, that row shows `Archive in progress` with no job and raises a `sheet_disagrees` alert. Clear its status to archive it again.

### Logs

| What | Where |
|---|---|
| Coordinator | `journalctl -u aa-coordinator -f` (alias `j` on the coordinator VM) |
| Worker supervisor | `journalctl -u aa-worker-supervisor -f` (alias `j` on each worker VM) |
| Archiver | `logs/` on the worker, e.g. `1debug.log`, and `hangs.log` for stack dumps of stalled rows. On a worker every `1debug.log` line has the job id after the level (e.g. `INFO     \| job 92 \| ...`), and the JSON logs (`3success.log` and the others) have a `job` key |
| Errors during a job's setup, and crashes | `logs/console/job_<id>.log` on the worker, one file per job with a header line for each attempt, kept 14 days |

The coordinator's log is the best single view of the system. It records each job as it is queued, claimed and finished, each worker coming up or going quiet, and every sheet write.

## Troubleshooting

**A queued job isn't being claimed.** Only one job per site runs at a time, unless its site is in `site_limits` (see [Prioritising jobs](#prioritising-jobs)). The coordinator logs each job held back for this reason once: `Not claimed yet: job <id> … waits for its site <domain>, as job <id> on worker <worker_name> is running it`. A job can also be waiting for a retry delay, or belong to a sheet that is paused or not enabled.

**A sheet has been paused.** After 3 setup failures in a row (the archiver exits before it starts work), the sheet is paused for 15 minutes and an alert is raised. The cause is usually a missing or broken config, or missing secrets on a worker. Check `logs/console/job_<id>.log` on the worker; the supervisor's error line names the file. The pause clears once a job from that sheet gets past setup.

**A worker has stopped claiming jobs.** If a worker has 3 quick failures in a row across different sheets, it stops claiming for 15 minutes and raises an alert, so that a broken VM can't empty the queue.

**A Vimeo job produced no video.** If a `vimeo.com` job finishes as `wacz: success`, the coordinator logs a warning: `Job <id> got no video from vimeo.com, only a WACZ of the page`. The sheet shows success, but Cloudflare is probably challenging the workers' IP address. Open a Vimeo video in a browser on the same network, pass the "Verify you are human" check, then clear the row's status so it runs again.

**A `writer_discarded` alert.** A job's result never reached the sheet, because its row's URL changed or its tab was deleted. See [Monitoring](#monitoring).

**A `reboot_failed` alert.** The worker couldn't run `sudo -n /sbin/reboot`. It carries on archiving and doesn't try again until the supervisor restarts. Check `/etc/sudoers.d/aa-reboot` on the worker (`install-worker.sh` writes it), then restart the supervisor or reboot the VM by hand.

**A row says `Queued` or `Archive in progress` but has no job.** Sync raises a `sheet_disagrees` alert, at most once a day per row. Usually the row was edited by hand, or the database was restored from an older backup. Clear the status to rerun the row.

## Manual archives

When the archiver can't capture a URL (e.g. it needs a VPN in another country), an investigator captures it by hand
and sends a folder of files plus a notes `.txt` with `Key: value` lines (`Target URL:`, `Description:`,
`Exhibit Reference:`, `Note:` ...). `scripts/manual.py` turns that folder into an archive report page:

```bash
python3 scripts/manual.py /mnt/t/glan/<entry_number> <ENTRY_NUMBER>
```

It copies (doesn't move) every file into `<folder>/output` with an unguessable 24-character name, like the S3
storage's random names, and writes `<random>.html`: the target URL, the reason for the manual capture, the video and
screenshot inline, each file with its size, SHA-256 and a download link, and the notes as written. Standard library
only; it touches no network. It refuses to run if `output` isn't empty, so delete it to rebuild.

Then:

1. Upload everything in `output/` to `<bucket>/<entry_number>/`, public-read like the archiver's own files. The
   links in the page are relative, so the files must sit in the same folder. Use the `glanprod` account: the default
   one gets `403 Access Denied`. Keep the `/*` and the trailing slash, or the files land in an `output/` subfolder:

   ```bash
   exo storage upload --use-account glanprod --acl public-read /mnt/t/glan/<entry_number>/output/* sos://<bucket>/<entry_number>/
   ```

   Check the page is `text/html` and the video `video/webm`, or they won't open in the browser:

   ```bash
   exo storage show --use-account glanprod sos://<bucket>/<entry_number>/<random>.html
   ```

2. Open `https://sos-ch-dk-2.exo.io/<bucket>/<entry_number>/<random>.html` and check the video and links work.
3. In the row, put that link in the archive column and a status such as `Manual archive`. Don't leave the status
   blank: sync queues every row with a blank status.

## Archive stats

Each job a worker finishes records statistics for reporting. Times are in UTC. Jobs finished before migration 003, or by a worker on older code, have no stats.

- **`jobs`**: as well as the sheet, row, folder, worker and timings, each job records:
  - `title` and `archive_url`
  - `extractor`, the one that succeeded (e.g. `vimeo`)
  - `posted_at`, when the original was posted
  - `cached`
  - `store_failures`, the number of files that failed to upload
  - `git_commit`, the worker's code version

  The archive took `finished_at - work_started_at`, and the job waited `started_at - added_at` in the queue.
- **`job_files`**: one row per stored file per attempt, so a retry's files are counted too. Each row has:
  - `role` (e.g. `browsertrix` or `metadata_json`; blank for the main media)
  - `key`, `url`, `mimetype` (`application/wacz` for a WACZ) and `bytes`
  - `hash`. Every file is hashed with the hash enricher's algorithm (e.g. `SHA3-512:…`), including files the enricher didn't cover, such as screenshots and WACZs.
  - `duration_seconds`

  `posted_at` and `duration_seconds` are empty when the extractor didn't find them.
- **`sheets.client`**: who the sheet is for. Set it by hand.

If the stats can't be worked out, the result is saved without them, and the archiver logs `Couldn't work out the archive's stats`.

```bash
$Q "UPDATE sheets SET client = '<client_name>' WHERE spreadsheet_id = '<spreadsheet_id>'"

# the last 20 archives: number of files, total size and time taken
$Q "SELECT j.id, j.row_number, j.folder, j.extractor, count(f.id) AS files,
           pg_size_pretty(sum(f.bytes)) AS size, j.finished_at - j.work_started_at AS took
    FROM jobs j LEFT JOIN job_files f ON f.job_id = j.id
    WHERE j.status = 'done' GROUP BY j.id ORDER BY j.id DESC LIMIT 20"

# storage by file type
$Q "SELECT mimetype, count(*), pg_size_pretty(sum(bytes)) FROM job_files GROUP BY mimetype ORDER BY sum(bytes) DESC"

# storage by client
$Q "SELECT s.client, count(DISTINCT j.id) AS archives, pg_size_pretty(sum(f.bytes)) AS size
    FROM job_files f JOIN jobs j ON j.id = f.job_id JOIN sheets s ON s.id = j.sheet_id GROUP BY s.client"
```

## Backups

`scripts/job_queue/backup-db.sh` dumps the queue database on the coordinator to `~/backups/auto_archiver_<yyyymmdd_hhmm>.dump` in UTC (e.g. `auto_archiver_20261116_0230.dump`), and deletes backups older than 7 days. Each run gets its own file, so a deploy's backup never replaces the nightly one. It runs nightly at 02:30 UTC from cron, and before each deploy migrates. Each run appends a line to `~/backups/backup.log`. It reads `AA_DATABASE_URL` from the repo's `.env`.

The backups are on the coordinator VM itself, so they cover mistakes or a bad migration, but not losing the VM.

To back up by hand, on the coordinator: `bash scripts/job_queue/backup-db.sh`

To restore one over the current database, stop the coordinator and the workers' supervisors first, then on the coordinator:

```bash
sudo systemctl stop aa-coordinator
pg_restore --clean --if-exists --no-owner -d "<AA_DATABASE_URL>" ~/backups/auto_archiver_<yyyymmdd_hhmm>.dump
sudo systemctl start aa-coordinator
```

## Schema migrations

Migrations are plain SQL files in `src/auto_archiver/job_queue/migrations/`, applied in filename order, each in its own transaction. To change the schema, add the next numbered file (e.g. `007_add_something.sql`) and run:

```bash
poetry run python -m auto_archiver.job_queue.migrate
```

Never edit a file that has already been applied: its checksum is recorded. The coordinator refuses to start in any of these cases:

- a migration is pending;
- an applied file has been edited;
- the database has a migration that the code doesn't.

## Reference: timings and limits

| Setting | Value | Defined in |
|---|---|---|
| Coordinator cycle (writer, cleanup) | 5 s | `coordinator.py` `CYCLE_SECONDS` |
| Sheet sync pass | every 15 s from the start of the last one; one that takes longer is followed by the next after the 5 s cycle sleep | `coordinator.py` `SYNC_SECONDS` |
| Tabs read each pass | those with a job added in the last 3 days (active); the rest (quiet) every 5 min | `sync.py` `ACTIVE_DAYS`, `QUIET_TAB_SECONDS` |
| Worker tick and heartbeat | 2 s | `worker_supervisor.py` `TICK_SECONDS` |
| Worker reported as quiet after | 30 s without a heartbeat | `coordinator.py` `WORKER_QUIET_SECONDS` |
| Lease length, and how often it's renewed | 5 min, renewed every 60 s | `db.py` `claim_job`, `worker_supervisor.py` `RENEW_SECONDS` |
| Requeue after a lease expires | 2 min grace, then claimable 2 min later | `db.py` `requeue_expired` |
| Attempts before a job fails | 3 | `db.py` `MAX_ATTEMPTS` |
| Setup failures before a sheet is paused | 3, then paused for 15 min | `db.py` `MAX_SETUP_FAILURES` |
| Job time limit | 3 h in the archiver (12 h for a Google Drive folder), with a 5 min later backstop in the supervisor | `stage.py` `ROW_KILL_SECONDS`, `DRIVE_FOLDER_KILL_SECONDS` |
| Daily reboot | 05:20 UK time; a running job delays it up to its time limit, then it's forced | service file `--reboot-at`, `worker_supervisor.py` `_reboot_due` |
