"""The nightly Wayback retry. Save Page Now and the config are mocked: nothing is sent"""

import pytest
import requests

from auto_archiver.job_queue import db, wayback_retry


@pytest.fixture(autouse=True)
def wayback_key(mocker):
    mocker.patch("time.sleep")
    return mocker.patch.object(wayback_retry, "wayback_settings", return_value={"key": "k", "secret": "s"})


def add_sheet(conn, config="secrets/orchestration-example.yaml") -> int:
    return conn.execute(
        """
        INSERT INTO sheets (spreadsheet_id, worksheet_gid, worksheet, config, enabled)
        VALUES ('spreadsheet1', 1, 'tab1', %s, true) RETURNING id
        """,
        (config,),
    ).fetchone()["id"]


def finished_job(conn, sheet_id, row, retries_left) -> int:
    """A done job, flagged for a Wayback retry of its cleaned URL unless retries_left is None"""
    job_id = db.add_job(conn, sheet_id, row, f"https://site1.com/post/{row}?utm_source=x", "site1.com")
    conn.execute("UPDATE jobs SET available_at = now() - interval '1 minute' WHERE id = %s", (job_id,))
    job = db.claim_job(conn, "glanworker1")
    result = {"wayback_retry_url": f"https://site1.com/post/{row}", "wayback_retries_left": retries_left}
    if retries_left is None:
        result = {}
    db.finish_job(conn, job["id"], job["lease_token"], "done", {"status": "ok"}, result=result)
    return job["id"]


def retries_left(conn, job_id):
    return db.get_job(conn, job_id)["wayback_retries_left"]


def save_page_now(mocker, *responses):
    """Mocks the POSTs to Save Page Now, one (status, json) per call"""
    mocks = []
    for status, body in responses:
        response = mocker.Mock(status_code=status, text=str(body))
        response.json.return_value = body
        mocks.append(response)
    return mocker.patch("requests.post", side_effect=mocks)


def test_only_flagged_jobs_are_sent_and_taken_ones_are_cleared(conn, mocker):
    sheet_id = add_sheet(conn)
    flagged = finished_job(conn, sheet_id, 2, 3)
    unflagged = finished_job(conn, sheet_id, 3, None)
    post = save_page_now(mocker, (200, {"job_id": "spn2-1"}))
    wayback_retry.resubmit(conn)
    assert post.call_count == 1
    assert post.call_args.kwargs["data"] == {"url": "https://site1.com/post/2"}
    assert post.call_args.kwargs["headers"]["Authorization"] == "LOW k:s"
    assert retries_left(conn, flagged) is None
    assert retries_left(conn, unflagged) is None


def test_a_failure_counts_down_and_stops_for_the_night(conn, mocker):
    sheet_id = add_sheet(conn)
    first, second = finished_job(conn, sheet_id, 2, 3), finished_job(conn, sheet_id, 3, 3)
    post = save_page_now(mocker, (503, {"error": "offline"}))
    wayback_retry.resubmit(conn)
    assert post.call_count == 1
    assert (retries_left(conn, first), retries_left(conn, second)) == (2, 3)


def test_the_last_night_gives_up(conn, mocker):
    job_id = finished_job(conn, add_sheet(conn), 2, 1)
    save_page_now(mocker, (429, {"status": "error", "status_ext": "error:user-session-limit"}))
    wayback_retry.resubmit(conn)
    assert retries_left(conn, job_id) == 0


def test_a_url_ia_refuses_counts_down_and_the_rest_carry_on(conn, mocker):
    sheet_id = add_sheet(conn)
    refused, second = finished_job(conn, sheet_id, 2, 3), finished_job(conn, sheet_id, 3, 3)
    post = save_page_now(
        mocker, (200, {"status": "error", "status_ext": "error:too-many-daily-captures"}), (200, {"job_id": "spn2-1"})
    )
    wayback_retry.resubmit(conn)
    assert post.call_count == 2
    assert (retries_left(conn, refused), retries_left(conn, second)) == (2, None)


def test_a_400_is_about_the_url_so_the_rest_carry_on(conn, mocker):
    sheet_id = add_sheet(conn)
    refused, second = finished_job(conn, sheet_id, 2, 3), finished_job(conn, sheet_id, 3, 3)
    post = save_page_now(mocker, (400, {"message": "bad url"}), (200, {"job_id": "spn2-1"}))
    wayback_retry.resubmit(conn)
    assert post.call_count == 2
    assert (retries_left(conn, refused), retries_left(conn, second)) == (2, None)


def test_a_run_that_crashes_records_no_heartbeat(conn, mocker, wayback_key):
    finished_job(conn, add_sheet(conn), 2, 3)
    # eg a config that isn't valid YAML (a missing one reads as empty, so its jobs are given up as having no key)
    wayback_key.side_effect = ValueError("not valid YAML")
    with pytest.raises(ValueError):
        wayback_retry.resubmit(conn)
    assert db.get_wayback_retry_summary(conn, 24)["seconds_ago"] is None


def test_a_night_with_nothing_due_still_records_the_run(conn):
    wayback_retry.resubmit(conn)
    assert db.get_wayback_retry_summary(conn, 24)["seconds_ago"] is not None


def test_if_not_archived_within_comes_from_the_config(conn, mocker, wayback_key):
    wayback_key.return_value = {"key": "k", "secret": "s", "if_not_archived_within": "1d"}
    finished_job(conn, add_sheet(conn), 2, 3)
    post = save_page_now(mocker, (200, {"job_id": "spn2-1"}))
    wayback_retry.resubmit(conn)
    assert post.call_args.kwargs["data"]["if_not_archived_within"] == "1d"


def test_a_connection_error_is_a_failure(conn, mocker):
    job_id = finished_job(conn, add_sheet(conn), 2, 3)
    mocker.patch("requests.post", side_effect=requests.exceptions.ConnectionError("unreachable"))
    wayback_retry.resubmit(conn)
    assert retries_left(conn, job_id) == 2


def test_a_config_without_a_wayback_key_is_given_up(conn, mocker, wayback_key):
    wayback_key.return_value = {}
    job_id = finished_job(conn, add_sheet(conn), 2, 3)
    post = save_page_now(mocker)
    wayback_retry.resubmit(conn)
    assert post.call_count == 0
    assert retries_left(conn, job_id) == 0


def test_the_summary_counts_what_the_run_did(conn, mocker):
    sheet_id = add_sheet(conn)
    assert db.get_wayback_retry_summary(conn, 24)["seconds_ago"] is None
    finished_job(conn, sheet_id, 2, 3)  # accepted
    finished_job(conn, sheet_id, 3, 1)  # refused on its last night, so given up
    finished_job(conn, sheet_id, 4, 3)  # IA down, so 2 nights left, and the run stops
    finished_job(conn, sheet_id, 5, 3)  # not tried, still due
    save_page_now(mocker, (200, {"job_id": "spn2-1"}), (200, {"status": "error"}), (503, {}))
    wayback_retry.resubmit(conn)
    summary = db.get_wayback_retry_summary(conn, 24)
    assert summary["seconds_ago"] is not None
    assert (summary["accepted"], summary["failed"], summary["given_up"], summary["due"]) == (1, 1, 1, 2)
