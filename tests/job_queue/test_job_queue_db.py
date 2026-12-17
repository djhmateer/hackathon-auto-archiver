"""Tests for the job queue's SQL. The fixtures are in conftest.py"""

import threading
from uuid import uuid4

import psycopg
import pytest

from auto_archiver.job_queue import db


def add_sheet(conn, gid=1, weight=1, enabled=True) -> int:
    return conn.execute(
        """
        INSERT INTO sheets (spreadsheet_id, worksheet_gid, worksheet, config, weight, enabled)
        VALUES ('spreadsheet1', %s, 'tab1', 'secrets/orchestration-example.yaml', %s, %s) RETURNING id
        """,
        (gid, weight, enabled),
    ).fetchone()["id"]


def add_job(conn, sheet_id, row=2, domain=None) -> int | None:
    """Each row gets its own domain unless one is given, as only one job per domain runs at a time"""
    job_id = db.add_job(conn, sheet_id, row, f"https://example.com/post/{row}", domain or f"example{row}.com")
    if job_id is not None:
        make_available(conn, job_id)
    return job_id


def job(conn, job_id) -> dict:
    return conn.execute("SELECT * FROM jobs WHERE id = %s", (job_id,)).fetchone()


def sheet_writes(conn, job_id) -> list[dict]:
    return conn.execute("SELECT * FROM sheet_writes WHERE job_id = %s ORDER BY id", (job_id,)).fetchall()


def expire_lease(conn, job_id, ago="3 minutes") -> None:
    conn.execute("UPDATE jobs SET lease_until = now() - %s::interval WHERE id = %s", (ago, job_id))


def make_available(conn, job_id) -> None:
    # in the past, as the clock on WSL2 can step back ~150 ms, which makes a job just added look not yet available
    conn.execute("UPDATE jobs SET available_at = now() - interval '1 minute' WHERE id = %s", (job_id,))


# adding jobs


def test_add_job_queues_the_status_in_the_same_step(conn):
    job_id = add_job(conn, add_sheet(conn))
    entries = sheet_writes(conn, job_id)
    assert job(conn, job_id)["status"] == "queued"
    assert [(e["cells"], e["expected_status"]) for e in entries] == [({"status": "Queued"}, "")]


def test_row_can_only_have_one_active_job(conn):
    sheet = add_sheet(conn)
    first = add_job(conn, sheet)
    assert add_job(conn, sheet) is None
    assert len(sheet_writes(conn, first)) == 1

    claimed = db.claim_job(conn, "vm1")
    assert add_job(conn, sheet) is None, "a running job is active too"

    db.finish_job(conn, first, claimed["lease_token"], "done", {"status": "ok"})
    assert add_job(conn, sheet) is not None, "a finished row can be archived again"


def test_same_row_on_another_sheet_is_a_different_job(conn):
    assert add_job(conn, add_sheet(conn, gid=1)) is not None
    assert add_job(conn, add_sheet(conn, gid=2)) is not None


def test_weight_must_be_positive(conn):
    with pytest.raises(psycopg.errors.CheckViolation):
        add_sheet(conn, weight=0)


# claiming


def test_claim_returns_none_with_nothing_to_do(conn):
    assert db.claim_job(conn, "vm1") is None


def test_a_worker_only_claims_from_its_own_pool(conn):
    glan = conn.execute("INSERT INTO organisations (name, pool) VALUES ('Org G', 'glan') RETURNING id").fetchone()["id"]
    glan_sheet = add_sheet(conn, gid=2)
    conn.execute("UPDATE sheets SET organisation_id = %s WHERE id = %s", (glan, glan_sheet))
    glan_job = add_job(conn, glan_sheet)
    test_job = add_job(conn, add_sheet(conn, gid=1), row=3)
    conn.execute("INSERT INTO workers (name, pool) VALUES ('g1', 'glan')")

    assert db.claim_job(conn, "vm1")["id"] == test_job  # hms pool, so not the older glan job
    assert db.claim_job(conn, "vm2") is None
    assert db.claim_job(conn, "g1")["id"] == glan_job


def test_a_site_busy_in_another_pool_still_waits(conn):
    # one job per site across the whole server, so a glan job on a site holds back a test job on it
    glan = conn.execute("INSERT INTO organisations (name, pool) VALUES ('Org G', 'glan') RETURNING id").fetchone()["id"]
    glan_sheet = add_sheet(conn, gid=2)
    conn.execute("UPDATE sheets SET organisation_id = %s WHERE id = %s", (glan, glan_sheet))
    add_job(conn, glan_sheet, domain="site1.com")
    add_job(conn, add_sheet(conn, gid=1), row=3, domain="site1.com")
    conn.execute("INSERT INTO workers (name, pool) VALUES ('g1', 'glan')")

    assert db.claim_job(conn, "g1") is not None
    assert db.claim_job(conn, "vm1") is None


@pytest.mark.parametrize("site, claimed", [("t.me", [True, True, False]), ("drive.google.com", [True] * 3)])
def test_a_site_in_site_limits_runs_up_to_its_limit_at_once(conn, site, claimed):
    # the limits are the migrations': t.me 2, drive.google.com 100
    sheet_id = add_sheet(conn)
    for row in (2, 3, 4):
        add_job(conn, sheet_id, row=row, domain=site)

    assert [db.claim_job(conn, worker) is not None for worker in ("vm1", "vm2", "vm3")] == claimed


def test_a_site_with_a_gap_starts_no_job_within_it(conn):
    # instagram.com's migration gap is 15 minutes, and its limit of 3 leaves room for both at once
    sheet_id = add_sheet(conn)
    first = add_job(conn, sheet_id, row=2, domain="instagram.com")
    add_job(conn, sheet_id, row=3, domain="instagram.com")
    add_job(conn, sheet_id, row=4, domain="other.com")

    assert db.claim_job(conn, "vm1")["id"] == first
    assert db.claim_job(conn, "vm2")["domain"] == "other.com", "row 3 waits for the gap, other sites don't"
    assert db.claim_job(conn, "vm3") is None

    conn.execute("UPDATE jobs SET claimed_at = now() - interval '16 minutes' WHERE id = %s", (first,))
    assert db.claim_job(conn, "vm3")["row_number"] == 3


def test_a_retried_job_isnt_held_back_by_its_own_claim(conn):
    job_id = add_job(conn, add_sheet(conn), domain="instagram.com")
    db.claim_job(conn, "vm1")
    conn.execute("UPDATE jobs SET status = 'queued' WHERE id = %s", (job_id,))  # as a retry leaves it

    assert db.claim_job(conn, "vm1")["id"] == job_id


def test_a_job_claimed_again_after_a_deploy_starts_its_sites_gap_again(conn):
    # first started an hour ago, so only its new claim holds the next job back
    sheet_id = add_sheet(conn)
    first = add_job(conn, sheet_id, row=2, domain="instagram.com")
    db.claim_job(conn, "vm1")
    conn.execute(
        "UPDATE jobs SET started_at = now() - interval '1 hour', claimed_at = now() - interval '1 hour' WHERE id = %s",
        (first,),
    )
    db.release_worker_jobs(conn, "vm1")
    add_job(conn, sheet_id, row=3, domain="instagram.com")

    again = db.claim_job(conn, "vm1")
    assert again["id"] == first
    assert again["started_at"] < again["claimed_at"], "started_at stays the first start"
    assert db.claim_job(conn, "vm2") is None, "row 3 waits for the gap from the new claim"


def test_a_job_waiting_for_its_sites_limit_is_listed_once(conn):
    sheet_id = add_sheet(conn)
    first = add_job(conn, sheet_id, row=2, domain="t.me")
    add_job(conn, sheet_id, row=3, domain="t.me")
    db.claim_job(conn, "vm1")
    add_job(conn, sheet_id, row=4, domain="t.me")
    assert db.get_jobs_waiting_for_site(conn) == [], "one running, so room for another"

    db.claim_job(conn, "vm2")
    (waiting,) = db.get_jobs_waiting_for_site(conn)  # two running jobs block it, but it's one row
    assert waiting["row_number"] == 4 and waiting["busy_job_id"] == first


def add_cir_pool(conn, *workers, hms_shared=True) -> int:
    """A cir organisation's sheet, and the cir workers given, each with a fresh heartbeat"""
    cir = conn.execute("INSERT INTO organisations (name, pool) VALUES ('Org C', 'cir') RETURNING id").fetchone()["id"]
    cir_sheet = add_sheet(conn, gid=2)
    conn.execute("UPDATE sheets SET organisation_id = %s WHERE id = %s", (cir, cir_sheet))
    for name in workers:
        conn.execute("INSERT INTO workers (name, pool) VALUES (%s, 'cir')", (name,))
        db.beat(conn, f"worker-supervisor-{name}")
    conn.execute("UPDATE pools SET shared = %s WHERE name = 'hms'", (hms_shared,))
    return cir_sheet


def test_a_shared_pool_helps_when_every_worker_of_the_other_pool_is_busy(conn):
    cir_sheet = add_cir_pool(conn, "c1")
    add_job(conn, cir_sheet, row=2)
    db.claim_job(conn, "c1")  # c1 now busy
    waiting = add_job(conn, cir_sheet, row=3)

    assert db.claim_job(conn, "vm1")["id"] == waiting  # vm1 is hms


def test_a_shared_pool_leaves_the_job_to_an_idle_worker_of_its_pool(conn):
    cir_sheet = add_cir_pool(conn, "c1", "c2")
    add_job(conn, cir_sheet, row=2)
    db.claim_job(conn, "c1")  # c1 busy, c2 idle
    add_job(conn, cir_sheet, row=3)

    assert db.claim_job(conn, "vm1") is None
    assert db.claim_job(conn, "c2") is not None


def test_a_worker_with_no_recent_heartbeat_counts_as_busy(conn):
    cir_sheet = add_cir_pool(conn, "c1")
    conn.execute("UPDATE heartbeats SET beat_at = now() - interval '1 minute'")  # c1 down
    job = add_job(conn, cir_sheet)

    assert db.claim_job(conn, "vm1")["id"] == job


def test_a_pool_that_isnt_shared_never_helps(conn):
    cir_sheet = add_cir_pool(conn, "c1", hms_shared=False)
    conn.execute("UPDATE heartbeats SET beat_at = now() - interval '1 minute'")
    add_job(conn, cir_sheet)

    assert db.claim_job(conn, "vm1") is None


def test_a_shared_worker_takes_the_oldest_job_not_its_own_pools_first(conn):
    cir_sheet = add_cir_pool(conn)  # no cir worker, so none is idle
    cir_job = add_job(conn, cir_sheet, row=2)
    add_job(conn, add_sheet(conn, gid=1), row=3)  # hms, newer

    assert db.claim_job(conn, "vm1")["id"] == cir_job


def test_a_new_tab_gets_its_spreadsheets_organisation(conn):
    org = conn.execute("INSERT INTO organisations (name, pool) VALUES ('Org G', 'glan') RETURNING id").fetchone()["id"]
    # the tests' default organisation would hide a tab added with none
    conn.execute("ALTER TABLE sheets ALTER COLUMN organisation_id DROP DEFAULT")
    try:
        db.save_tab(conn, "spreadsheet1", 1, "Tab 1", "config.yaml")
        db.save_tab(conn, "other", 1, "Tab 1", "other.yaml")
        conn.execute("UPDATE sheets SET organisation_id = %s WHERE spreadsheet_id = 'spreadsheet1'", (org,))
        db.save_tab(conn, "spreadsheet1", 2, "Tab 2", "config.yaml")
        db.save_tab(conn, "other", 2, "Tab 2", "other.yaml")
    finally:
        conn.execute("ALTER TABLE sheets ALTER COLUMN organisation_id SET DEFAULT 1")
    rows = conn.execute("SELECT spreadsheet_id, worksheet_gid, organisation_id FROM sheets ORDER BY id").fetchall()
    assert [(r["spreadsheet_id"], r["worksheet_gid"], r["organisation_id"]) for r in rows] == [
        ("spreadsheet1", 1, org),
        ("other", 1, None),
        ("spreadsheet1", 2, org),
        ("other", 2, None),  # a spreadsheet with no organisation still has none
    ]


def test_a_worker_with_no_pool_claims_nothing(conn):
    add_job(conn, add_sheet(conn))
    assert db.worker_pool(conn, "new-vm") is None
    assert db.claim_job(conn, "new-vm") is None


def test_a_sheet_with_no_organisation_is_never_claimed(conn):
    sheet_id = add_sheet(conn)
    conn.execute("UPDATE sheets SET organisation_id = NULL WHERE id = %s", (sheet_id,))
    add_job(conn, sheet_id)
    assert db.claim_job(conn, "vm1") is None


def test_claim_sets_the_lease_and_returns_the_config(conn):
    job_id = add_job(conn, add_sheet(conn))
    claimed = db.claim_job(conn, "vm1")
    assert claimed["id"] == job_id
    assert claimed["status"] == "running"
    assert claimed["worker"] == "vm1"
    assert claimed["attempts"] == 1
    assert claimed["config"] == "secrets/orchestration-example.yaml"
    assert claimed["lease_token"] is not None
    assert claimed["started_at"] is not None


def test_claim_adds_the_in_progress_status(conn):
    job_id = add_job(conn, add_sheet(conn))
    db.claim_job(conn, "vm1")
    entry = sheet_writes(conn, job_id)[-1]
    assert entry["cells"] == {"status": "Archive in progress (vm1)"}
    assert entry["expected_status"] == "Queued"


def test_claim_skips_disabled_sheets(conn):
    add_job(conn, add_sheet(conn, enabled=False))
    assert db.claim_job(conn, "vm1") is None


def test_claim_skips_jobs_not_yet_available(conn):
    job_id = add_job(conn, add_sheet(conn))
    conn.execute("UPDATE jobs SET available_at = now() + interval '1 minute' WHERE id = %s", (job_id,))
    assert db.claim_job(conn, "vm1") is None


def test_claim_skips_paused_sheets_until_the_pause_ends(conn):
    sheet = add_sheet(conn)
    add_job(conn, sheet)
    conn.execute("UPDATE sheets SET paused_until = now() + interval '1 minute' WHERE id = %s", (sheet,))
    assert db.claim_job(conn, "vm1") is None
    conn.execute("UPDATE sheets SET paused_until = now() - interval '1 minute' WHERE id = %s", (sheet,))
    assert db.claim_job(conn, "vm1") is not None


def test_oldest_job_goes_first(conn):
    sheet = add_sheet(conn)
    first, second = add_job(conn, sheet, row=2), add_job(conn, sheet, row=3)
    assert db.claim_job(conn, "vm1")["id"] == first
    assert db.claim_job(conn, "vm1")["id"] == second


def add_priority_job(conn, sheet_id, row, domain=None) -> int:
    job_id = db.add_job(
        conn, sheet_id, row, f"https://example.com/post/{row}", domain or f"example{row}.com", priority=True
    )
    make_available(conn, job_id)
    return job_id


def test_a_priority_job_is_queued_as_one(conn):
    job_id = add_priority_job(conn, add_sheet(conn), 2)
    assert job(conn, job_id)["priority"]
    assert [w["cells"] for w in sheet_writes(conn, job_id)] == [{"status": "Queued - priority"}]


def test_a_priority_job_goes_ahead_of_older_jobs_and_quieter_sheets(conn):
    busy, quiet = add_sheet(conn, gid=1), add_sheet(conn, gid=2)
    add_job(conn, busy, row=2)
    db.claim_job(conn, "vm1")
    quiet_job = add_job(conn, quiet, row=3)
    urgent = add_priority_job(conn, busy, 4)
    assert db.claim_job(conn, "vm2")["id"] == urgent
    assert db.claim_job(conn, "vm3")["id"] == quiet_job


def test_a_priority_job_still_waits_for_its_site(conn):
    sheet = add_sheet(conn)
    running = add_job(conn, sheet, row=2, domain="vimeo.com")
    assert db.claim_job(conn, "vm1")["id"] == running
    add_priority_job(conn, sheet, 3, domain="vimeo.com")
    other = add_job(conn, sheet, row=4)
    assert db.claim_job(conn, "vm2")["id"] == other


def test_raising_a_queued_job_puts_it_first_and_says_so(conn):
    sheet = add_sheet(conn)
    add_job(conn, sheet, row=2)
    later = add_job(conn, sheet, row=3)
    assert db.raise_priority(conn, later) is True
    assert db.raise_priority(conn, later) is False, "already a priority job"
    assert [w["cells"]["status"] for w in sheet_writes(conn, later)] == ["Queued", "Queued - priority"]
    assert db.claim_job(conn, "vm1")["id"] == later


def test_a_running_job_is_not_raised(conn):
    job_id = add_job(conn, add_sheet(conn))
    db.claim_job(conn, "vm1")
    assert db.raise_priority(conn, job_id) is False
    assert not job(conn, job_id)["priority"]


def test_sheet_with_no_running_jobs_goes_ahead_of_a_backlog(conn):
    busy, quiet = add_sheet(conn, gid=1), add_sheet(conn, gid=2)
    busy_jobs = [add_job(conn, busy, row=row) for row in range(2, 5)]
    quiet_job = add_job(conn, quiet, domain="quiet.example")
    assert db.claim_job(conn, "vm1")["id"] == busy_jobs[0]
    assert db.claim_job(conn, "vm1")["id"] == quiet_job


def test_weight_gives_a_sheet_a_bigger_share(conn):
    heavy, light = add_sheet(conn, gid=1, weight=2), add_sheet(conn, gid=2, weight=1)
    heavy_jobs = [add_job(conn, heavy, row=row) for row in range(2, 5)]
    light_job = add_job(conn, light, domain="light.example")
    assert db.claim_job(conn, "vm1")["id"] == heavy_jobs[0]
    # heavy is at 1/2 and light at 0/1, so light goes next
    assert db.claim_job(conn, "vm1")["id"] == light_job
    # heavy is at 1/2 with nothing left on light
    assert db.claim_job(conn, "vm1")["id"] == heavy_jobs[1]


def test_only_one_job_per_domain_runs_at_a_time(conn):
    sheet = add_sheet(conn)
    first = add_job(conn, sheet, row=2, domain="vimeo.com")
    second = add_job(conn, sheet, row=3, domain="vimeo.com")
    other = add_job(conn, sheet, row=4, domain="youtube.com")
    assert db.claim_job(conn, "vm1")["id"] == first
    assert db.claim_job(conn, "vm2")["id"] == other, "skips the second vimeo.com job"
    assert db.claim_job(conn, "vm3") is None

    token = job(conn, first)["lease_token"]
    db.finish_job(conn, first, token, "done", {"status": "ok"})
    assert db.claim_job(conn, "vm3")["id"] == second


def test_workers_claiming_at_once_never_run_two_jobs_for_one_domain(conn, database_url):
    sheet = add_sheet(conn)
    for row in range(2, 12):
        add_job(conn, sheet, row=row, domain="vimeo.com")
    workers = 8
    start = threading.Barrier(workers)
    claimed, errors = [], []

    def claim_once(name):
        try:
            with db.connect(database_url) as worker_conn:
                start.wait()
                if found := db.claim_job(worker_conn, name):
                    claimed.append(found["id"])
        except Exception as e:
            errors.append(e)

    threads = [threading.Thread(target=claim_once, args=(f"vm{i}",)) for i in range(workers)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert errors == []
    assert len(claimed) == 1


def test_workers_claiming_at_once_never_get_the_same_job(conn, database_url):
    sheet = add_sheet(conn)
    job_ids = {add_job(conn, sheet, row=row) for row in range(2, 42)}
    workers = 8
    start = threading.Barrier(workers)
    claimed = []
    errors = []

    def claim_until_empty(name):
        try:
            with db.connect(database_url) as worker_conn:
                start.wait()
                while found := db.claim_job(worker_conn, name):
                    claimed.append(found["id"])
        except Exception as e:
            errors.append(e)

    threads = [threading.Thread(target=claim_until_empty, args=(f"vm{i}",)) for i in range(workers)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert errors == []
    assert sorted(claimed) == sorted(job_ids)
    for job_id in job_ids:
        assert len(sheet_writes(conn, job_id)) == 2, "one Queued and one in progress entry"


# leases


def test_renew_extends_the_lease(conn):
    job_id = add_job(conn, add_sheet(conn))
    claimed = db.claim_job(conn, "vm1")
    expire_lease(conn, job_id, ago="1 minute")
    assert db.renew_lease(conn, job_id, claimed["lease_token"]) is True
    still_valid = conn.execute("SELECT lease_until > now() AS ok FROM jobs WHERE id = %s", (job_id,)).fetchone()
    assert still_valid["ok"]


def test_renew_accepts_the_token_as_a_string(conn):
    job_id = add_job(conn, add_sheet(conn))
    claimed = db.claim_job(conn, "vm1")
    assert db.renew_lease(conn, job_id, str(claimed["lease_token"])) is True


def test_renew_fails_with_the_wrong_token(conn):
    job_id = add_job(conn, add_sheet(conn))
    db.claim_job(conn, "vm1")
    assert db.renew_lease(conn, job_id, uuid4()) is False


def test_replaced_worker_cannot_renew_or_save(conn):
    job_id = add_job(conn, add_sheet(conn))
    old = db.claim_job(conn, "vm1")
    expire_lease(conn, job_id)
    db.requeue_expired(conn)
    make_available(conn, job_id)
    new = db.claim_job(conn, "vm2")
    entries_before = len(sheet_writes(conn, job_id))

    assert db.renew_lease(conn, job_id, old["lease_token"]) is False
    assert db.finish_job(conn, job_id, old["lease_token"], "done", {"status": "old"}) is False
    assert db.release_setup_failure(conn, job_id, old["lease_token"], "ValueError: bad config") is False
    assert db.mark_work_started(conn, job_id, old["lease_token"]) is False

    now = job(conn, job_id)
    assert now["status"] == "running"
    assert now["worker"] == "vm2"
    assert now["lease_token"] == new["lease_token"]
    assert now["work_started_at"] is None
    assert len(sheet_writes(conn, job_id)) == entries_before


# finishing


def test_finish_saves_the_job_and_its_sheet_update_together(conn):
    job_id = add_job(conn, add_sheet(conn))
    claimed = db.claim_job(conn, "vm1")
    assert db.finish_job(conn, job_id, claimed["lease_token"], "done", {"status": "ok", "title": "A title"}) is True

    finished = job(conn, job_id)
    assert finished["status"] == "done"
    assert finished["finished_at"] is not None
    entry = sheet_writes(conn, job_id)[-1]
    assert entry["cells"] == {"status": "ok", "title": "A title"}
    assert entry["expected_status"] == "Archive in progress"


def test_finish_can_record_a_failure(conn):
    job_id = add_job(conn, add_sheet(conn))
    claimed = db.claim_job(conn, "vm1")
    assert db.finish_job(conn, job_id, claimed["lease_token"], "failed", {"status": "failed"}, error="killed") is True
    assert (job(conn, job_id)["status"], job(conn, job_id)["outcome"]) == ("failed", "failed")
    assert job(conn, job_id)["error"] == "killed"


def test_finish_only_counts_once(conn):
    job_id = add_job(conn, add_sheet(conn))
    token = db.claim_job(conn, "vm1")["lease_token"]
    assert db.finish_job(conn, job_id, token, "done", {"status": "ok"}) is True
    assert db.finish_job(conn, job_id, token, "failed", {"status": "failed"}) is False
    assert job(conn, job_id)["status"] == "done"


def test_finish_rolls_back_the_job_if_the_sheet_update_fails(conn):
    job_id = add_job(conn, add_sheet(conn))
    token = db.claim_job(conn, "vm1")["lease_token"]
    entries_before = len(sheet_writes(conn, job_id))
    with pytest.raises(TypeError):
        db.finish_job(conn, job_id, token, "done", {"not json": object()})
    assert job(conn, job_id)["status"] == "running"
    assert len(sheet_writes(conn, job_id)) == entries_before


# cleanup


def test_cleanup_leaves_live_leases_alone(conn):
    job_id = add_job(conn, add_sheet(conn))
    db.claim_job(conn, "vm1")
    assert db.requeue_expired(conn) == (0, 0)
    assert job(conn, job_id)["status"] == "running"


def test_cleanup_waits_for_the_grace_period(conn):
    job_id = add_job(conn, add_sheet(conn))
    db.claim_job(conn, "vm1")
    expire_lease(conn, job_id, ago="1 minute")
    assert db.requeue_expired(conn) == (0, 0)
    assert job(conn, job_id)["status"] == "running"


def test_cleanup_requeues_with_a_delay(conn):
    job_id = add_job(conn, add_sheet(conn))
    db.claim_job(conn, "vm1")
    expire_lease(conn, job_id)
    assert db.requeue_expired(conn) == (1, 0)

    requeued = job(conn, job_id)
    assert requeued["status"] == "queued"
    assert requeued["lease_token"] is None
    assert requeued["worker"] is None
    assert requeued["attempts"] == 1
    assert db.claim_job(conn, "vm2") is None, "still in its delay"


def test_retry_keeps_the_first_start_time_and_adds_no_status(conn):
    job_id = add_job(conn, add_sheet(conn))
    first = db.claim_job(conn, "vm1")
    db.mark_work_started(conn, job_id, first["lease_token"])
    expire_lease(conn, job_id)
    db.requeue_expired(conn)
    make_available(conn, job_id)
    entries_before = len(sheet_writes(conn, job_id))

    second = db.claim_job(conn, "vm2")
    assert second["attempts"] == 2
    assert second["started_at"] == first["started_at"]
    assert second["work_started_at"] is None
    assert second["lease_token"] != first["lease_token"]
    assert len(sheet_writes(conn, job_id)) == entries_before


def test_cleanup_fails_the_job_after_three_attempts(conn):
    job_id = add_job(conn, add_sheet(conn))
    for attempt in range(1, 4):
        make_available(conn, job_id)
        assert db.claim_job(conn, "vm1")["attempts"] == attempt
        expire_lease(conn, job_id)
        assert db.requeue_expired(conn) == ((0, 1) if attempt == 3 else (1, 0))

    failed = job(conn, job_id)
    assert (failed["status"], failed["outcome"]) == ("failed", "failed")
    assert failed["finished_at"] is not None
    entry = sheet_writes(conn, job_id)[-1]
    assert entry["cells"]["status"] == "Archive failed - lost its worker 3 times - please rerun"
    assert entry["expected_status"] == "Archive in progress"


# setup failures


def test_setup_failure_gives_back_the_attempt_with_a_delay(conn):
    job_id = add_job(conn, add_sheet(conn))
    token = db.claim_job(conn, "vm1")["lease_token"]
    assert db.release_setup_failure(conn, job_id, token, "ValueError: bad config") is True

    released = job(conn, job_id)
    assert released["status"] == "queued"
    assert released["attempts"] == 0
    assert released["lease_token"] is None
    assert db.claim_job(conn, "vm1") is None, "still in its delay"


def test_reclaim_after_setup_failure_adds_no_second_in_progress(conn):
    job_id = add_job(conn, add_sheet(conn))
    token = db.claim_job(conn, "vm1")["lease_token"]
    db.release_setup_failure(conn, job_id, token, "ValueError: bad config")
    make_available(conn, job_id)
    assert db.claim_job(conn, "vm1")["attempts"] == 1
    statuses = [e["cells"]["status"] for e in sheet_writes(conn, job_id)]
    assert statuses == ["Queued", "Archive in progress (vm1)"]


def test_setup_failure_is_refused_once_work_has_started(conn):
    job_id = add_job(conn, add_sheet(conn))
    token = db.claim_job(conn, "vm1")["lease_token"]
    assert db.mark_work_started(conn, job_id, token) is True
    assert db.release_setup_failure(conn, job_id, token, "ValueError: bad config") is False
    assert job(conn, job_id)["status"] == "running"


def fail_setup(conn, job_id):
    make_available(conn, job_id)
    conn.execute("UPDATE sheets SET paused_until = NULL")
    token = db.claim_job(conn, "vm1")["lease_token"]
    db.release_setup_failure(conn, job_id, token, "ValueError: bad config")


def alerts(conn) -> list[dict]:
    return conn.execute("SELECT * FROM admin_alerts").fetchall()


def sheet_row(conn, sheet_id) -> dict:
    return conn.execute("SELECT * FROM sheets WHERE id = %s", (sheet_id,)).fetchone()


def test_sheet_pauses_at_three_setup_failures_with_one_alert(conn):
    sheet = add_sheet(conn)
    job_id = add_job(conn, sheet)

    fail_setup(conn, job_id)
    fail_setup(conn, job_id)
    assert sheet_row(conn, sheet)["paused_until"] is None
    assert alerts(conn) == []

    fail_setup(conn, job_id)
    assert sheet_row(conn, sheet)["paused_until"] is not None
    assert sheet_row(conn, sheet)["setup_error"] == "ValueError: bad config"
    assert [a["kind"] for a in alerts(conn)] == ["sheet_paused"]

    # still broken: paused again by each failure, with no more alerts
    fail_setup(conn, job_id)
    assert sheet_row(conn, sheet)["paused_until"] is not None
    assert len(alerts(conn)) == 1


def test_paused_sheet_does_not_stop_other_sheets(conn):
    broken, healthy = add_sheet(conn, gid=1), add_sheet(conn, gid=2)
    job_id = add_job(conn, broken)
    for _ in range(3):
        fail_setup(conn, job_id)
    make_available(conn, job_id)
    healthy_job = add_job(conn, healthy)
    assert db.claim_job(conn, "vm1")["id"] == healthy_job


def test_getting_past_setup_clears_the_failures(conn):
    sheet = add_sheet(conn)
    job_id = add_job(conn, sheet)
    for _ in range(3):
        fail_setup(conn, job_id)

    make_available(conn, job_id)
    conn.execute("UPDATE sheets SET paused_until = NULL")
    token = db.claim_job(conn, "vm1")["lease_token"]
    assert db.mark_work_started(conn, job_id, token) is True

    assert job(conn, job_id)["work_started_at"] is not None
    row = sheet_row(conn, sheet)
    assert row["setup_failures"] == 0
    assert row["paused_until"] is None
    assert row["setup_error"] is None


# the connection string


def test_database_url_comes_from_the_env_file(tmp_path):
    env_file = tmp_path / "some.env"
    env_file.write_text('OTHER=1\nAA_DATABASE_URL="postgresql://user:pass@host:5432/db?a=b"\n')
    assert db.database_url(env_file) == "postgresql://user:pass@host:5432/db?a=b"


def test_an_environment_variable_is_ignored(monkeypatch, tmp_path):
    monkeypatch.setenv("AA_DATABASE_URL", "postgresql://from-environment")
    env_file = tmp_path / "some.env"
    env_file.write_text("AA_DATABASE_URL=postgresql://from-file\n")
    assert db.database_url(env_file) == "postgresql://from-file"


def test_no_env_file_says_what_to_do(tmp_path):
    with pytest.raises(RuntimeError, match="add AA_DATABASE_URL"):
        db.database_url(tmp_path / "missing.env")


def test_describe_database_leaves_out_the_password():
    described = db.describe_database("postgresql://user1:secret@203.0.113.7:5433/db1")
    assert described == "user1@203.0.113.7:5433/db1"


def test_claim_saves_the_workers_git_commit(conn):
    add_job(conn, add_sheet(conn))
    assert db.claim_job(conn, "vm1", "abc1234")["git_commit"] == "abc1234"


def test_a_retry_keeps_each_attempts_files(conn):
    job_id = add_job(conn, add_sheet(conn))
    files = [{"role": "", "key": "folder1/video.mp4", "bytes": 1000}]
    for _ in range(2):
        claimed = db.claim_job(conn, "vm1")
        db.finish_job(conn, job_id, claimed["lease_token"], "done", {"status": "ok"}, files=files)
        conn.execute("UPDATE jobs SET status = 'queued' WHERE id = %s", (job_id,))
    rows = conn.execute("SELECT attempt, bytes FROM job_files WHERE job_id = %s ORDER BY id", (job_id,)).fetchall()
    assert [(r["attempt"], r["bytes"]) for r in rows] == [(1, 1000), (2, 1000)]


def test_a_heartbeat_saves_the_workers_code_and_machine(conn):
    stats = {
        "cpu_percent": 5.5,
        "disk_free_bytes": 1,
        "mem_available_bytes": 2,
        "mem_total_bytes": 3,
        "swap_used_bytes": 4,
    }
    db.beat(conn, "worker-supervisor-vm1", "abc1234", stats)
    db.beat(conn, "worker-supervisor-vm1", "def5678", stats)
    (beat,) = db.get_worker_heartbeats(conn)
    assert beat["git_commit"] == "def5678"
    assert {column: beat[column] for column in db.STAT_COLUMNS} == stats


def test_a_deploy_releases_only_that_workers_running_jobs_with_their_attempt_back(conn):
    sheet_id = add_sheet(conn)
    mine = add_job(conn, sheet_id, row=2)
    other = add_job(conn, sheet_id, row=3)
    db.claim_job(conn, "vm1")
    db.claim_job(conn, "vm2")
    released = db.release_worker_jobs(conn, "vm1")
    assert [job["id"] for job in released] == [mine]
    current = job(conn, mine)
    assert (current["status"], current["attempts"], current["worker"], current["lease_token"]) == (
        "queued",
        0,
        None,
        None,
    )
    assert db.claim_job(conn, "vm2")["id"] == mine  # straight away, no retry delay
    assert job(conn, other)["status"] == "running"


# pausing a site


def statuses(conn, job_id) -> list[str]:
    return [w["cells"]["status"] for w in sheet_writes(conn, job_id)]


def test_a_paused_sites_queued_rows_say_so_until_it_is_resumed(conn):
    sheet_id = add_sheet(conn)
    paused = add_job(conn, sheet_id, 2, "facebook.com")
    other = add_job(conn, sheet_id, 3, "example3.com")
    db.pause_site(conn, "facebook.com")
    assert db.mark_paused_site_rows(conn) == 1
    assert db.mark_paused_site_rows(conn) == 0, "nothing more to write while it stays paused"
    assert statuses(conn, paused) == ["Queued", "Queued - facebook.com paused"]
    assert statuses(conn, other) == ["Queued"]

    conn.execute("DELETE FROM site_limits WHERE site = 'facebook.com'")
    assert db.mark_paused_site_rows(conn) == 1
    assert statuses(conn, paused) == ["Queued", "Queued - facebook.com paused", "Queued"]


def test_a_paused_sites_priority_row_goes_back_to_queued_priority(conn):
    job_id = db.add_job(conn, add_sheet(conn), 2, "https://facebook.com/post/2", "facebook.com", priority=True)
    assert db.mark_paused_site_rows(conn) == 0, "Queued - priority is what an unpaused priority job shows"
    db.pause_site(conn, "facebook.com")
    db.mark_paused_site_rows(conn)
    conn.execute("DELETE FROM site_limits WHERE site = 'facebook.com'")
    db.mark_paused_site_rows(conn)
    assert statuses(conn, job_id) == ["Queued - priority", "Queued - facebook.com paused", "Queued - priority"]
    assert job(conn, job_id)["priority"]


def test_a_paused_sites_row_already_showing_in_progress_is_left_alone(conn):
    # eg a job requeued after its worker was lost
    job_id = add_job(conn, add_sheet(conn), 2, "facebook.com")
    db.claim_job(conn, "vm1")
    conn.execute("UPDATE jobs SET status = 'queued' WHERE id = %s", (job_id,))
    db.pause_site(conn, "facebook.com")
    assert db.mark_paused_site_rows(conn) == 0
