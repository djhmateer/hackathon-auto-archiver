"""
All the SQL for the job queue. See specs/queue-spec.md

Only imports psycopg and the standard library, so the coordinator, supervisor and queue_feeder_db can all use it.
Every function takes an open connection from connect(), and anything that writes twice uses a transaction.
"""

from pathlib import Path
from datetime import datetime, timezone

import psycopg
from psycopg.conninfo import conninfo_to_dict
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

STATUS_QUEUED = "Queued"
# DM 11th Dec 26 - typed by a user instead of a blank status to have the row archived first (specs/priority.md)
STATUS_PRIORITY = "Priority"
STATUS_QUEUED_PRIORITY = f"{STATUS_QUEUED} - priority"
STATUS_IN_PROGRESS = "Archive in progress"
# any fixed number, for the advisory lock that makes claims take turns
CLAIM_LOCK = 4_242_001


def in_progress_status(worker: str) -> str:
    """What the sheet shows while a job runs, eg 'Archive in progress (vm1)'"""
    return f"{STATUS_IN_PROGRESS} ({worker})"


def is_in_progress(status: str) -> bool:
    """With or without the worker's name, as rows written before it was added have none"""
    return status == STATUS_IN_PROGRESS or status.startswith(f"{STATUS_IN_PROGRESS} (")


def is_priority(status: str) -> bool:
    """Priority in any case, eg 'priority ' as typed"""
    return (status or "").strip().lower() == STATUS_PRIORITY.lower()


def is_queued(status: str) -> bool:
    """Queued, or queued with a reason, eg 'Queued - facebook.com paused' (mark_paused_site_rows)"""
    return status == STATUS_QUEUED or status.startswith(f"{STATUS_QUEUED} - ")


ENV_FILE = Path(".env")  # in the repo root, which everything runs from
MAX_ATTEMPTS = 3
# setup failures in a row before a sheet is paused
MAX_SETUP_FAILURES = 3


def env_value(name: str, env_file: Path = ENV_FILE) -> str | None:
    """The value of a NAME=value line of the .env file, or None if there isn't one"""
    if env_file.exists():
        for line in env_file.read_text().splitlines():
            if line.startswith(f"{name}="):
                return line.split("=", 1)[1].strip().strip("'\"")
    return None


def database_url(env_file: Path = ENV_FILE) -> str:
    """The AA_DATABASE_URL line of the .env file"""
    if (url := env_value("AA_DATABASE_URL", env_file)) is not None:
        return url
    raise RuntimeError(f"No database set: add AA_DATABASE_URL=<connection string> to {env_file.absolute()}")


def get_last_cells(conn: psycopg.Connection, job_id: int) -> dict:
    """The cells of the job's last sheet update, eg its result"""
    row = conn.execute(
        "SELECT cells FROM sheet_writes WHERE job_id = %s ORDER BY id DESC LIMIT 1", (job_id,)
    ).fetchone()
    return row["cells"] if row else {}


def describe_tab(spreadsheet_name: str, tab_title: str) -> str:
    """eg Sheet 'AA Dave Testing' tab Sheet1. The name is empty until sync has read the spreadsheet"""
    return f"Sheet '{spreadsheet_name}' tab {tab_title}" if spreadsheet_name else f"tab {tab_title}"


def describe_config(config_path: str) -> str:
    """A config's name for logging, without its folder and .yaml, eg orchestration-aa-dave-testing"""
    return Path(config_path).stem


def describe_database(url: str = None) -> str:
    """user@host:port/dbname, without the password, for logging"""
    info = conninfo_to_dict(url or database_url())
    return f"{info.get('user', '')}@{info.get('host', 'localhost')}:{info.get('port', 5432)}/{info.get('dbname', '')}"


def connect(url: str = None) -> psycopg.Connection:
    """autocommit, so a single statement commits by itself and several use `with conn.transaction()`"""
    return psycopg.connect(url or database_url(), autocommit=True, row_factory=dict_row)


def add_alert(conn: psycopg.Connection, kind: str, message: str) -> None:
    conn.execute("INSERT INTO admin_alerts (kind, message) VALUES (%s, %s)", (kind, message))


def add_alert_once(conn: psycopg.Connection, kind: str, message: str) -> None:
    """For something checked every cycle: at most one alert a day for the same thing"""
    conn.execute(
        """
        INSERT INTO admin_alerts (kind, message)
        SELECT %(kind)s, %(message)s
        WHERE NOT EXISTS (
            SELECT 1 FROM admin_alerts WHERE kind = %(kind)s AND message = %(message)s
                AND created_at > now() - interval '1 day'
        )
        """,
        {"kind": kind, "message": message},
    )


def pause_site(conn: psycopg.Connection, site: str) -> None:
    """
    Stops new jobs for site (as jobs.domain) being claimed, by setting its site_limits to 0 running. Resumed by
    setting a limit above 0 (deleting its site_limits row would also drop its min_gap_seconds)
    """
    conn.execute(
        """
        INSERT INTO site_limits (site, max_running) VALUES (%s, 0)
        ON CONFLICT (site) DO UPDATE SET max_running = 0
        """,
        (site,),
    )


def mark_paused_site_rows(conn: psycopg.Connection) -> int:
    """
    Run each coordinator cycle. A queued job on a paused site (pause_site) gets eg 'Queued - facebook.com paused' on
    its row, and once the site is resumed, Queued again (Queued - priority for a priority job). Returns how many rows it
    changed
    """
    return conn.execute(
        """
        INSERT INTO sheet_writes (job_id, cells)
        SELECT id, jsonb_build_object('status', wanted) FROM (
            SELECT j.id,
                CASE WHEN l.max_running = 0 THEN %(queued)s || ' - ' || j.domain || ' paused'
                     WHEN j.priority THEN %(queued_priority)s ELSE %(queued)s END AS wanted,
                (SELECT cells->>'status' FROM sheet_writes w WHERE w.job_id = j.id AND w.cells ? 'status'
                 ORDER BY w.id DESC LIMIT 1) AS shown
            FROM jobs j LEFT JOIN site_limits l ON l.site = j.domain
            WHERE j.status = 'queued'
        ) queued
        WHERE shown LIKE %(queued)s || '%%' AND shown <> wanted
        """,
        {"queued": STATUS_QUEUED, "queued_priority": STATUS_QUEUED_PRIORITY},
    ).rowcount


def get_unsent_alerts(conn: psycopg.Connection, kinds: tuple) -> list[dict]:
    return conn.execute(
        "SELECT * FROM admin_alerts WHERE sent_at IS NULL AND kind = ANY(%s) ORDER BY id", (list(kinds),)
    ).fetchall()


def mark_alert_sent(conn: psycopg.Connection, alert_id: int) -> None:
    conn.execute("UPDATE admin_alerts SET sent_at = now() WHERE id = %s", (alert_id,))


def now(conn: psycopg.Connection):
    """The database's time, so all the comparisons use one clock"""
    return conn.execute("SELECT now() AS now").fetchone()["now"]


# what a worker sends with its heartbeat, from machine_stats() in worker_supervisor.py
STAT_COLUMNS = ("cpu_percent", "disk_free_bytes", "mem_available_bytes", "mem_total_bytes", "swap_used_bytes")


def beat(conn: psycopg.Connection, name: str, git_commit: str = None, stats: dict = None) -> None:
    stats = stats or {}
    conn.execute(
        f"""
        INSERT INTO heartbeats (name, git_commit, {", ".join(STAT_COLUMNS)})
        VALUES (%s, %s, {", ".join(["%s"] * len(STAT_COLUMNS))})
        ON CONFLICT (name) DO UPDATE SET beat_at = now(), git_commit = EXCLUDED.git_commit,
            {", ".join(f"{column} = EXCLUDED.{column}" for column in STAT_COLUMNS)}
        """,
        (name, git_commit, *(stats.get(column) for column in STAT_COLUMNS)),
    )


def save_tab(
    conn: psycopg.Connection,
    spreadsheet_id: str,
    gid: int,
    title: str,
    config: str,
    update_config: bool = False,
    spreadsheet_name: str = "",
) -> None:
    """
    Adds a tab, off until the spreadsheet is enabled. A tab added to a spreadsheet with a tab on starts on, so a new
    allowed tab is read without a command. A known tab only gets its current title, and its config when registering:
    sync can't change it, or a tab allowed by two configs would swap between them every cycle
    """
    conn.execute(
        """
        INSERT INTO sheets (spreadsheet_id, worksheet_gid, worksheet, config, enabled, spreadsheet_name)
        VALUES (%(id)s, %(gid)s, %(title)s, %(config)s,
                EXISTS (SELECT 1 FROM sheets WHERE spreadsheet_id = %(id)s AND enabled), %(name)s)
        ON CONFLICT (spreadsheet_id, worksheet_gid) DO UPDATE SET worksheet = EXCLUDED.worksheet,
            config = CASE WHEN %(update_config)s THEN EXCLUDED.config ELSE sheets.config END,
            spreadsheet_name = CASE WHEN %(name)s = '' THEN sheets.spreadsheet_name ELSE %(name)s END
        """,
        {
            "id": spreadsheet_id,
            "gid": gid,
            "title": title,
            "config": config,
            "update_config": update_config,
            "name": spreadsheet_name,
        },
    )
    # a new tab belongs to its spreadsheet's organisation, or its jobs would never be claimed
    conn.execute(
        """
        UPDATE sheets SET organisation_id = (SELECT max(organisation_id) FROM sheets WHERE spreadsheet_id = %(id)s)
        WHERE spreadsheet_id = %(id)s AND organisation_id IS NULL
        """,
        {"id": spreadsheet_id},
    )


def save_tab_read(conn: psycopg.Connection, sheet_id: int, url_rows: int, blank_rows: int) -> None:
    """What sync found in the tab just now, for the dashboard, and when, keeping the last hour of reads"""
    conn.execute(
        "UPDATE sheets SET last_read_at = now(), url_rows = %s, blank_rows = %s, read_error = NULL WHERE id = %s",
        (url_rows, blank_rows, sheet_id),
    )
    conn.execute("INSERT INTO sheet_reads (sheet_id) VALUES (%s)", (sheet_id,))
    conn.execute("DELETE FROM sheet_reads WHERE sheet_id = %s AND read_at < now() - interval '1 hour'", (sheet_id,))


def save_tab_error(conn: psycopg.Connection, sheet_id: int, error: str) -> None:
    """Why sync couldn't read the tab, for the dashboard. The next good read clears it"""
    conn.execute("UPDATE sheets SET read_error = %s WHERE id = %s", (error, sheet_id))


def remove_unused_tab(conn: psycopg.Connection, sheet_id: int) -> bool:
    """Removes a tab that has never had a job, eg one its config no longer allows. False if it has jobs, so is kept"""
    return (
        conn.execute(
            "DELETE FROM sheets WHERE id = %(id)s AND NOT EXISTS (SELECT 1 FROM jobs WHERE sheet_id = %(id)s)",
            {"id": sheet_id},
        ).rowcount
        == 1
    )


def enable_spreadsheet(conn: psycopg.Connection, spreadsheet_id: str) -> int:
    """Turns on all of a spreadsheet's tabs, so sync reads them. Returns how many tabs it has"""
    return conn.execute("UPDATE sheets SET enabled = true WHERE spreadsheet_id = %s", (spreadsheet_id,)).rowcount


def disable_spreadsheet(conn: psycopg.Connection, spreadsheet_id: str) -> tuple[int, int, int]:
    """
    Turns off all of a spreadsheet's tabs, so sync stops reading them, then cancels their waiting jobs, which clears
    their status. Its config stays registered, so `enable` turns it back on. Safe to run again. Returns (cancelled,
    still running, sheet writes still to do): running jobs still finish and are written to the sheet
    """
    conn.execute("UPDATE sheets SET enabled = false WHERE spreadsheet_id = %s", (spreadsheet_id,))
    queued = conn.execute(
        """
        SELECT j.id FROM jobs j JOIN sheets s ON s.id = j.sheet_id
        WHERE s.spreadsheet_id = %s AND j.status = 'queued' ORDER BY j.id
        """,
        (spreadsheet_id,),
    ).fetchall()
    cancelled = sum(cancel_job(conn, job["id"]) for job in queued)
    running = conn.execute(
        """
        SELECT count(*) AS n FROM jobs j JOIN sheets s ON s.id = j.sheet_id
        WHERE s.spreadsheet_id = %s AND j.status = 'running'
        """,
        (spreadsheet_id,),
    ).fetchone()["n"]
    unwritten = conn.execute(
        """
        SELECT count(*) AS n FROM sheet_writes w JOIN jobs j ON j.id = w.job_id JOIN sheets s ON s.id = j.sheet_id
        WHERE s.spreadsheet_id = %s AND w.written_at IS NULL AND w.discarded_at IS NULL
        """,
        (spreadsheet_id,),
    ).fetchone()["n"]
    return cancelled, running, unwritten


def get_sheets(conn: psycopg.Connection) -> list[dict]:
    return conn.execute("SELECT * FROM sheets ORDER BY id").fetchall()


def get_recently_active_sheet_ids(conn: psycopg.Connection, days: int) -> set[int]:
    """Tabs with a job created in the last days, eg a new row or a cleared status"""
    rows = conn.execute(
        "SELECT DISTINCT sheet_id FROM jobs WHERE added_at > now() - make_interval(days => %s)", (days,)
    ).fetchall()
    return {row["sheet_id"] for row in rows}


def get_queue_summary(conn: psycopg.Connection, email_kinds: tuple) -> dict:
    """unsent_alerts counts only the kinds that are emailed: the others, eg sheet_disagrees, are never sent"""
    return conn.execute(
        """
        SELECT
            (SELECT count(*) FROM jobs WHERE status = 'queued') AS queued,
            (SELECT count(*) FROM jobs WHERE status = 'running') AS running,
            (SELECT count(*) FROM sheet_writes WHERE written_at IS NULL AND discarded_at IS NULL) AS unwritten,
            (SELECT count(*) FROM admin_alerts WHERE sent_at IS NULL AND kind = ANY(%s)) AS unsent_alerts
        """,
        (list(email_kinds),),
    ).fetchone()


def get_worker_heartbeats(conn: psycopg.Connection) -> list[dict]:
    """Each worker supervisor's name, how many seconds ago it last beat, and what it sent with the beat"""
    return conn.execute(
        f"""
        SELECT substr(h.name, length('worker-supervisor-') + 1) AS worker, w.pool, p.shared,
            extract(epoch FROM now() - h.beat_at)::int AS seconds_ago, h.git_commit,
            {", ".join(f"h.{column}" for column in STAT_COLUMNS)}
        FROM heartbeats h LEFT JOIN workers w ON w.name = substr(h.name, length('worker-supervisor-') + 1)
            LEFT JOIN pools p ON p.name = w.pool
        WHERE h.name LIKE 'worker-supervisor-%' ORDER BY w.pool, h.name
        """
    ).fetchall()


def get_jobs_after(conn: psycopg.Connection, job_id: int) -> list[dict]:
    return conn.execute(
        """
        SELECT j.*, s.worksheet, s.config, s.spreadsheet_name FROM jobs j JOIN sheets s ON s.id = j.sheet_id
        WHERE j.id > %s ORDER BY j.id
        """,
        (job_id,),
    ).fetchall()


def get_wayback_retries(conn: psycopg.Connection, limit: int) -> list[dict]:
    """Jobs whose URL is due to go to Wayback again (job_queue/wayback_retry.py), oldest first"""
    return conn.execute(
        """
        SELECT j.id, j.wayback_retry_url, j.wayback_retries_left, s.config FROM jobs j JOIN sheets s ON s.id = j.sheet_id
        WHERE j.wayback_retries_left > 0 ORDER BY j.id LIMIT %s
        """,
        (limit,),
    ).fetchall()


def set_wayback_retries_left(conn: psycopg.Connection, job_id: int, left: int | None) -> None:
    """After the nightly Wayback retry tried the job: NULL once IA accepted it, 0 once it gave up"""
    conn.execute(
        "UPDATE jobs SET wayback_retries_left = %s, wayback_retried_at = now() WHERE id = %s", (left, job_id)
    )


def get_wayback_retry_summary(conn: psycopg.Connection, hours: int) -> dict:
    """When the nightly Wayback retry last ran (seconds_ago, None if never), what it did in the last hours, and how
    many URLs are still due"""
    return conn.execute(
        """
        SELECT (SELECT extract(epoch FROM now() - beat_at)::int FROM heartbeats WHERE name = 'wayback-retry')
                AS seconds_ago,
            count(*) FILTER (WHERE wayback_retries_left IS NULL) AS accepted,
            count(*) FILTER (WHERE wayback_retries_left > 0) AS failed,
            count(*) FILTER (WHERE wayback_retries_left = 0) AS given_up,
            (SELECT count(*) FROM jobs WHERE wayback_retries_left > 0) AS due
        FROM jobs WHERE wayback_retried_at > now() - %s * interval '1 hour'
        """,
        (hours,),
    ).fetchone()


def get_running_jobs(conn: psycopg.Connection) -> list[dict]:
    return conn.execute(
        """
        SELECT j.*, s.worksheet, s.config, s.spreadsheet_name, o.pool
        FROM jobs j JOIN sheets s ON s.id = j.sheet_id LEFT JOIN organisations o ON o.id = s.organisation_id
        WHERE j.status = 'running' ORDER BY j.id
        """
    ).fetchall()


# the job j's site has room for it: fewer of its jobs running than its limit, which is 1 unless the site is in
# site_limits. For a query with the job as j, so claim_job, the coordinator and the dashboard agree
SITE_HAS_ROOM = """
    (SELECT count(*) FROM jobs other WHERE other.domain = j.domain AND other.status = 'running')
        < COALESCE((SELECT max_running FROM site_limits WHERE site = j.domain), 1)
"""

# DM 17th Dec 26 - no other job of the site claimed within its site_limits.min_gap_seconds, eg Instagram's 3 minutes,
# so its account's requests are spread out. claimed_at rather than started_at, so a job claimed again (after a deploy
# or a lost worker) counts too
SITE_GAP_PASSED = """
    NOT EXISTS (
        SELECT 1 FROM site_limits l JOIN jobs prev ON prev.domain = l.site
        WHERE l.site = j.domain AND l.min_gap_seconds > 0 AND prev.id <> j.id
            AND prev.claimed_at > now() - make_interval(secs => l.min_gap_seconds)
    )
"""


def get_jobs_waiting_for_site(conn: psycopg.Connection) -> list[dict]:
    """
    Queued jobs that could be claimed now, except that their site is running its limit of jobs. With each, the first
    of those running jobs, so one row per queued job
    """
    return conn.execute(
        f"""
        SELECT DISTINCT ON (j.id) j.*, s.worksheet, s.config, s.spreadsheet_name,
            busy.id AS busy_job_id, busy.worker AS busy_worker
        FROM jobs j JOIN sheets s ON s.id = j.sheet_id
        JOIN jobs busy ON busy.domain = j.domain AND busy.status = 'running'
        WHERE j.status = 'queued' AND j.available_at <= now() AND s.enabled
            AND (s.paused_until IS NULL OR s.paused_until <= now()) AND NOT {SITE_HAS_ROOM}
        ORDER BY j.id, busy.id
        """
    ).fetchall()


def add_job(
    conn: psycopg.Connection,
    sheet_id: int,
    row_number: int,
    url: str,
    domain: str,
    folder: str = "",
    priority: bool = False,
) -> int | None:
    """
    Adds a job and its Queued status (Queued - priority for a priority job). Returns the job id, or None if the row
    already has an active job
    """
    with conn.transaction():
        job = conn.execute(
            """
            INSERT INTO jobs (sheet_id, row_number, url, domain, folder, priority)
            VALUES (%s, %s, %s, %s, %s, %s)
            ON CONFLICT (sheet_id, row_number) WHERE status IN ('queued', 'running') DO NOTHING
            RETURNING id
            """,
            (sheet_id, row_number, url, domain, folder, priority),
        ).fetchone()
        if job is None:
            return None
        conn.execute(
            "INSERT INTO sheet_writes (job_id, cells, expected_status) VALUES (%s, %s, '')",
            (job["id"], Jsonb({"status": STATUS_QUEUED_PRIORITY if priority else STATUS_QUEUED})),
        )
    return job["id"]


def raise_priority(conn: psycopg.Connection, job_id: int) -> bool:
    """
    Makes a queued job a priority one, for a row whose status was changed to Priority while it waited, and writes
    Queued - priority back. Does nothing to a job that's running, finished or already a priority one: returns whether
    it changed it
    """
    with conn.transaction():
        # the row lock waits for a claim in progress, which then makes it running
        raised = conn.execute(
            "UPDATE jobs SET priority = true WHERE id = %s AND status = 'queued' AND NOT priority RETURNING id",
            (job_id,),
        ).fetchone()
        if raised:
            conn.execute(
                "INSERT INTO sheet_writes (job_id, cells) VALUES (%s, %s)",
                (job_id, Jsonb({"status": STATUS_QUEUED_PRIORITY})),
            )
    return raised is not None


def add_rejected_job(conn: psycopg.Connection, sheet_id: int, row_number: int, url: str, message: str) -> None:
    """A row that failed the checks: never runs, but every sheet write has a job"""
    with conn.transaction():
        job = conn.execute(
            """
            INSERT INTO jobs (sheet_id, row_number, url, domain, status, finished_at, error)
            VALUES (%s, %s, %s, '', 'rejected', now(), %s) RETURNING id
            """,
            (sheet_id, row_number, url, message),
        ).fetchone()
        conn.execute(
            "INSERT INTO sheet_writes (job_id, cells, expected_status) VALUES (%s, %s, '')",
            (job["id"], Jsonb({"status": message})),
        )


def cancel_job(conn: psycopg.Connection, job_id: int) -> bool:
    """Cancels a queued job and clears its status. False if a worker claimed it first, so it carries on"""
    with conn.transaction():
        result = conn.execute(
            "UPDATE jobs SET status = 'cancelled', finished_at = now() WHERE id = %s AND status = 'queued'",
            (job_id,),
        )
        if result.rowcount != 1:
            return False
        # a job requeued after being claimed has the in progress status on its row by now
        claimed = conn.execute(
            "SELECT 1 FROM sheet_writes WHERE job_id = %s AND expected_status = %s", (job_id, STATUS_QUEUED)
        ).fetchone()
        # skips the URL check, which fails by definition when the URL has changed
        conn.execute(
            "INSERT INTO sheet_writes (job_id, cells, expected_status, skip_url_check) VALUES (%s, %s, %s, true)",
            (job_id, Jsonb({"status": ""}), STATUS_IN_PROGRESS if claimed else STATUS_QUEUED),
        )
    return True


def get_row_states(conn: psycopg.Connection, sheet_id: int, snapshot_at) -> list[dict]:
    """What sync needs to know about a sheet's rows. Rows with nothing active or recent aren't returned"""
    return conn.execute(
        """
        SELECT j.row_number,
            max(j.id) FILTER (WHERE j.status IN ('queued', 'running')) AS job_id,
            max(j.status) FILTER (WHERE j.status IN ('queued', 'running')) AS job_status,
            max(j.url) FILTER (WHERE j.status IN ('queued', 'running')) AS job_url,
            COALESCE(bool_or(w.id IS NOT NULL AND w.written_at IS NULL AND w.discarded_at IS NULL), false)
                AS has_unwritten,
            COALESCE(bool_or(w.written_at >= %(snapshot_at)s), false) AS written_since_snapshot
        FROM jobs j LEFT JOIN sheet_writes w ON w.job_id = j.id
        WHERE j.sheet_id = %(sheet_id)s AND (
            j.status IN ('queued', 'running')
            OR (w.id IS NOT NULL AND w.written_at IS NULL AND w.discarded_at IS NULL)
            OR w.written_at >= %(snapshot_at)s
        )
        GROUP BY j.row_number
        """,
        {"sheet_id": sheet_id, "snapshot_at": snapshot_at},
    ).fetchall()


def get_next_sheet_writes(conn: psycopg.Connection) -> list[dict]:
    """The latest unwritten entry of each job, as it has the row's current status. Earlier ones aren't needed"""
    return conn.execute(
        """
        SELECT * FROM (
            SELECT DISTINCT ON (w.job_id) w.id, w.job_id, w.cells, w.skip_url_check,
                j.row_number, j.url, s.id AS sheet_id, s.spreadsheet_id, s.worksheet_gid, s.config
            FROM sheet_writes w JOIN jobs j ON j.id = w.job_id JOIN sheets s ON s.id = j.sheet_id
            WHERE w.written_at IS NULL AND w.discarded_at IS NULL
            ORDER BY w.job_id, w.id DESC
        ) latest_entries
        ORDER BY id
        """
    ).fetchall()


def mark_written(conn: psycopg.Connection, write_ids: list[int]) -> None:
    """
    Marks each entry written, with its job's earlier unwritten entries, which it replaced on the sheet.
    Only once the sheet has been updated, as sync rule 1 relies on that
    """
    conn.execute(
        """
        UPDATE sheet_writes w SET written_at = now()
        FROM sheet_writes latest
        WHERE latest.id = ANY(%s) AND w.job_id = latest.job_id AND w.id <= latest.id
            AND w.written_at IS NULL AND w.discarded_at IS NULL
        """,
        (write_ids,),
    )


def discard_job_writes(conn: psycopg.Connection, job_id: int, message: str) -> None:
    """Drops a job's unwritten entries, when they can't go to the sheet, and raises an alert"""
    with conn.transaction():
        conn.execute(
            "UPDATE sheet_writes SET discarded_at = now() WHERE job_id = %s AND written_at IS NULL "
            "AND discarded_at IS NULL",
            (job_id,),
        )
        add_alert(conn, "writer_discarded", message)


def worker_pool(conn: psycopg.Connection, worker: str) -> str | None:
    """The worker's pool, or None if it isn't in the workers table, so claims nothing"""
    row = conn.execute("SELECT pool FROM workers WHERE name = %s", (worker,)).fetchone()
    return row["pool"] if row else None


def count_active_jobs(conn: psycopg.Connection) -> dict:
    """How many jobs are queued and running, on every worker"""
    rows = conn.execute(
        "SELECT status, count(*) AS n FROM jobs WHERE status IN ('queued', 'running') GROUP BY status"
    ).fetchall()
    return {"queued": 0, "running": 0, **{row["status"]: row["n"] for row in rows}}


# a worker with no heartbeat for this long is down, so a shared pool's workers cover for it
WORKER_DOWN_SECONDS = 30

# an idle worker of the organisation o's pool: up (a heartbeat in the last WORKER_DOWN_SECONDS) and running nothing.
# For a query with the organisation as o and a down_seconds parameter, so claim_job and the dashboard agree
IDLE_WORKER = """
    SELECT 1 FROM workers idle JOIN heartbeats h ON h.name = 'worker-supervisor-' || idle.name
    WHERE idle.pool = o.pool AND h.beat_at > now() - make_interval(secs => %(down_seconds)s)
        AND NOT EXISTS (SELECT 1 FROM jobs r WHERE r.worker = idle.name AND r.status = 'running')
"""


def claim_job(conn: psycopg.Connection, worker: str, git_commit: str = None) -> dict | None:
    """
    Claims the next job, or returns None if there isn't one. Only from sheets whose organisation is in this worker's
    pool (the workers table). Priority jobs go first (specs/priority.md), then the sheet with the fewest running jobs
    for its weight, then the oldest job.

    A worker in a shared pool (pools.shared, eg hms) can also claim another pool's jobs when none of that pool's
    workers is idle (IDLE_WORKER). A worker that's down counts as busy. Its own pool's jobs get no priority over the
    others: the same order applies to all of them.

    Skips a job whose domain (its site, eg vimeo.com) already has a job running, so no site gets more than one at a
    time, except the sites in site_limits (SITE_HAS_ROOM), or whose site had a job claimed within its minimum gap
    (SITE_GAP_PASSED). The lock makes claims take turns, or two workers could each see the site free and both claim it.

    Only the job's first claim adds the in progress status. That's found from its sheet writes rather than attempts, because
    a setup failure gives its attempt back.
    """
    with conn.transaction():
        # released at the end of the transaction. The UPDATE after it sees any claim committed while it waited
        conn.execute("SELECT pg_advisory_xact_lock(%s)", (CLAIM_LOCK,))
        job = conn.execute(
            f"""
            UPDATE jobs SET status = 'running', worker = %(worker)s, git_commit = %(git_commit)s, attempts = attempts + 1,
                started_at = COALESCE(started_at, now()), claimed_at = now(), work_started_at = NULL,
                stage = NULL, stage_at = NULL,
                lease_token = gen_random_uuid(), lease_until = now() + interval '5 minutes'
            FROM sheets sheet
            WHERE sheet.id = jobs.sheet_id AND jobs.id = (
                SELECT j.id FROM jobs j JOIN sheets s ON s.id = j.sheet_id
                WHERE j.status = 'queued' AND j.available_at <= now() AND s.enabled
                    AND (s.paused_until IS NULL OR s.paused_until <= now())
                    AND {SITE_HAS_ROOM} AND {SITE_GAP_PASSED}
                    AND s.organisation_id IN (
                        SELECT o.id FROM organisations o
                        JOIN workers me ON me.name = %(worker)s JOIN pools p ON p.name = me.pool
                        WHERE o.pool = me.pool OR (p.shared AND NOT EXISTS ({IDLE_WORKER}))
                    )
                ORDER BY j.priority DESC,
                    (SELECT count(*) FROM jobs r WHERE r.sheet_id = j.sheet_id
                     AND r.status = 'running')::float / s.weight,
                    j.id
                FOR UPDATE OF j SKIP LOCKED LIMIT 1
            )
            RETURNING jobs.*, sheet.config, sheet.worksheet, sheet.spreadsheet_name
            """,
            {"worker": worker, "git_commit": git_commit, "down_seconds": WORKER_DOWN_SECONDS},
        ).fetchone()
        if job is None:
            return None
        conn.execute(
            """
            INSERT INTO sheet_writes (job_id, cells, expected_status)
            SELECT %(id)s, %(cells)s, %(queued)s
            WHERE NOT EXISTS (SELECT 1 FROM sheet_writes WHERE job_id = %(id)s AND expected_status = %(queued)s)
            """,
            {"id": job["id"], "cells": Jsonb({"status": in_progress_status(worker)}), "queued": STATUS_QUEUED},
        )
    return job


def get_job(conn: psycopg.Connection, job_id: int) -> dict | None:
    return conn.execute(
        """
        SELECT j.*, s.spreadsheet_id, s.worksheet, s.config, s.spreadsheet_name
        FROM jobs j JOIN sheets s ON s.id = j.sheet_id
        WHERE j.id = %s
        """,
        (job_id,),
    ).fetchone()


def renew_lease(conn: psycopg.Connection, job_id: int, lease_token: str) -> bool:
    """
    False means another worker has the job, so kill the child. Doesn't check lease_until, so a supervisor can still
    renew after a Postgres restart if cleanup hasn't taken the job. Connection errors are left to raise
    """
    result = conn.execute(
        """
        UPDATE jobs SET lease_until = now() + interval '5 minutes'
        WHERE id = %s AND lease_token = %s AND status = 'running'
        """,
        (job_id, lease_token),
    )
    return result.rowcount == 1


def mark_work_started(conn: psycopg.Connection, job_id: int, lease_token: str) -> bool:
    """This attempt got past setup, which also proves the sheet's config works"""
    with conn.transaction():
        job = conn.execute(
            """
            UPDATE jobs SET work_started_at = now()
            WHERE id = %s AND lease_token = %s AND status = 'running'
            RETURNING sheet_id
            """,
            (job_id, lease_token),
        ).fetchone()
        if job is None:
            return False
        conn.execute(
            "UPDATE sheets SET setup_failures = 0, paused_until = NULL, setup_error = NULL WHERE id = %s",
            (job["sheet_id"],),
        )
    return True


RESULT_COLUMNS = (
    "title",
    "archive_url",
    "extractor",
    "posted_at",
    "cached",
    "store_failures",
    "wayback_retry_url",
    "wayback_retries_left",
)
FILE_COLUMNS = ("role", "key", "url", "mimetype", "bytes", "hash", "duration_seconds")


def start_stage(conn: psycopg.Connection, job_id: int, step: str, stage: str) -> None:
    """
    A running job's archiver has moved on to the next step: ends this attempt's previous step in job_stages and starts
    this one. stage is what the dashboard shows, the step with any progress, eg 'storing: media 1 of 300'
    """
    with conn.transaction():
        job = conn.execute(
            "UPDATE jobs SET stage = %s, stage_at = now() WHERE id = %s AND status = 'running' RETURNING attempts",
            (stage, job_id),
        ).fetchone()
        if job is None:
            return
        end_stages(conn, job_id)
        conn.execute(
            "INSERT INTO job_stages (job_id, attempt, step) VALUES (%s, %s, %s)", (job_id, job["attempts"], step)
        )


def set_stage_progress(conn: psycopg.Connection, job_id: int, stage: str) -> None:
    """The same step, further on, eg 'storing: media 51 of 300'. Its start time stays the same"""
    conn.execute("UPDATE jobs SET stage = %s WHERE id = %s AND status = 'running'", (stage, job_id))


def set_stage_result(conn: psycopg.Connection, job_id: int, step: str, result: str, detail: str) -> None:
    """What the running job's current step achieved, eg ('blocked', 'blocked by site - HTTP 403'). See migration 015"""
    conn.execute(
        """
        UPDATE job_stages SET result = %s, detail = %s
        WHERE id = (
            SELECT max(s.id) FROM job_stages s JOIN jobs j ON j.id = s.job_id
            WHERE s.job_id = %s AND s.step = %s AND s.ended_at IS NULL AND j.status = 'running'
        )
        """,
        (result, detail, job_id, step),
    )


def end_stages(conn: psycopg.Connection, job_id: int) -> None:
    """
    Ends this attempt's open step. Only steps since this attempt started work, as a released attempt gives its attempt
    number back, and the step it was killed in stays open
    """
    conn.execute(
        """
        UPDATE job_stages SET ended_at = now()
        WHERE job_id = %(id)s AND ended_at IS NULL
            AND started_at >= (SELECT work_started_at FROM jobs WHERE id = %(id)s)
        """,
        {"id": job_id},
    )


def record_peaks(conn: psycopg.Connection, job_id: int, worker: str, stats: dict) -> None:
    """Keeps the job's lowest memory available and disk free, from the worker's machine_stats(). LEAST skips NULLs"""
    conn.execute(
        """
        UPDATE jobs SET min_mem_available_bytes = LEAST(min_mem_available_bytes, %s),
            min_disk_free_bytes = LEAST(min_disk_free_bytes, %s)
        WHERE id = %s AND worker = %s
        """,
        (stats["mem_available_bytes"], stats["disk_free_bytes"], job_id, worker),
    )


def finish_job(
    conn: psycopg.Connection,
    job_id: int,
    lease_token: str,
    status: str,
    cells: dict,
    error: str = None,
    result: dict = None,
    files: list[dict] = (),
    outcome: str = None,
) -> bool:
    """
    Saves the result of a job, with status 'done' or 'failed', and its sheet update. result has the RESULT_COLUMNS
    and each of files the FILE_COLUMNS, for the dashboard. outcome is what a done job achieved (see migration 014),
    and is always 'failed' for a failed one. False means this worker no longer has the job, and nothing was saved
    """
    result = result or {}
    if status == "failed":
        outcome = "failed"
    with conn.transaction():
        job = conn.execute(
            f"""
            UPDATE jobs SET status = %s, finished_at = now(), lease_until = NULL, error = %s, outcome = %s,
                {", ".join(f"{column} = %s" for column in RESULT_COLUMNS)}
            WHERE id = %s AND lease_token = %s AND status = 'running'
            RETURNING attempts
            """,
            (status, error, outcome, *(result.get(column) for column in RESULT_COLUMNS), job_id, lease_token),
        ).fetchone()
        if job is None:
            return False
        conn.execute(
            "INSERT INTO sheet_writes (job_id, cells, expected_status) VALUES (%s, %s, %s)",
            (job_id, Jsonb(cells), STATUS_IN_PROGRESS),
        )
        end_stages(conn, job_id)
        for file in files:
            conn.execute(
                f"""
                INSERT INTO job_files (job_id, attempt, {", ".join(FILE_COLUMNS)})
                VALUES (%s, %s, {", ".join(["%s"] * len(FILE_COLUMNS))})
                """,
                (job_id, job["attempts"], *(file.get(column) for column in FILE_COLUMNS)),
            )
    return True


def release_worker_jobs(conn: psycopg.Connection, worker: str) -> list[dict]:
    """
    For a deploy, once the worker's supervisor and job are killed: its running jobs go straight back to the queue,
    with their attempt given back, as the job didn't fail. Returns the jobs released
    """
    return conn.execute(
        """
        UPDATE jobs SET status = 'queued', attempts = greatest(attempts - 1, 0), available_at = now(),
            worker = NULL, lease_token = NULL, lease_until = NULL, work_started_at = NULL
        WHERE status = 'running' AND worker = %s
        RETURNING id, row_number, domain
        """,
        (worker,),
    ).fetchall()


def release_setup_failure(conn: psycopg.Connection, job_id: int, lease_token: str, error: str) -> bool:
    """
    The child exited before work started, so the fault is in a config or VM rather than the row: requeue the job and
    give back its attempt. A sheet is paused at MAX_SETUP_FAILURES with one alert, and while it stays broken each
    further failure pauses it again with no new alert. error (eg the exception line) is saved for the dashboard.
    False means this worker no longer has the job, and nothing was changed
    """
    with conn.transaction():
        job = conn.execute(
            """
            UPDATE jobs SET status = 'queued', attempts = attempts - 1,
                available_at = now() + interval '15 minutes',
                worker = NULL, lease_token = NULL, lease_until = NULL
            WHERE id = %s AND lease_token = %s AND status = 'running' AND work_started_at IS NULL
            RETURNING sheet_id
            """,
            (job_id, lease_token),
        ).fetchone()
        if job is None:
            return False
        sheet = conn.execute(
            """
            UPDATE sheets SET setup_failures = setup_failures + 1, setup_error = %s,
                paused_until = CASE WHEN setup_failures + 1 >= %s THEN now() + interval '15 minutes'
                                    ELSE paused_until END
            WHERE id = %s
            RETURNING id, setup_failures
            """,
            (error, MAX_SETUP_FAILURES, job["sheet_id"]),
        ).fetchone()
        if sheet["setup_failures"] == MAX_SETUP_FAILURES:
            add_alert(conn, "sheet_paused", f"Sheet {sheet['id']} paused after {MAX_SETUP_FAILURES} setup failures")
    return True


def requeue_expired(conn: psycopg.Connection) -> tuple[int, int]:
    """
    Cleanup: requeues running jobs whose lease expired over 2 minutes ago, and fails them after MAX_ATTEMPTS.
    The 2 minutes let supervisors renew after a Postgres restart. Returns (requeued, failed)
    """
    reason = f"lost its worker {MAX_ATTEMPTS} times - please rerun"
    cells = {"status": f"Archive failed - {reason}", "date": datetime.now(timezone.utc).isoformat()}
    with conn.transaction():
        failed = conn.execute(
            """
            WITH failed AS (
                UPDATE jobs SET status = 'failed', outcome = 'failed', finished_at = now(), lease_until = NULL,
                    error = %s
                WHERE status = 'running' AND lease_until < now() - interval '2 minutes' AND attempts >= %s
                RETURNING id
            )
            INSERT INTO sheet_writes (job_id, cells, expected_status)
            SELECT id, %s, %s FROM failed
            """,
            (reason, MAX_ATTEMPTS, Jsonb(cells), STATUS_IN_PROGRESS),
        ).rowcount
        requeued = conn.execute(
            """
            UPDATE jobs SET status = 'queued', available_at = now() + interval '2 minutes',
                worker = NULL, lease_token = NULL, lease_until = NULL
            WHERE status = 'running' AND lease_until < now() - interval '2 minutes'
            """
        ).rowcount
    return requeued, failed
