"""
Feeds the one job the supervisor claimed to the orchestrator, and saves its result to Postgres.

Opens a connection for each write rather than holding one for a row that can take hours, and retries a failed
connection, as the orchestrator swallows errors from done() and the archive would otherwise be lost.
"""

import hashlib
import os
import time
from datetime import datetime, timezone
from typing import Iterator

import psycopg

from auto_archiver.core import Database, Feeder, Metadata
from auto_archiver.job_queue import db, wayback_retry
from auto_archiver.modules.gsheet_feeder_db.gsheet_feeder_db import build_result_cells
from auto_archiver.utils.custom_logger import logger
from auto_archiver.utils.misc import calculate_file_hash
from auto_archiver.utils.url import sheet_url_hostname, site_for_hostname

# the hash enricher's algorithms, so a file it missed gets the same one
HASH_ALGORITHMS = {"SHA-256": hashlib.sha256, "SHA3-512": hashlib.sha3_512}
# types Python's mimetypes doesn't know
EXTRA_MIMETYPES = {".wacz": "application/wacz"}

# about 5 minutes, long enough for a Postgres restart
RETRY_DELAYS_SECONDS = (5, 15, 30, 60, 60, 60, 60)
# sites whose "please requeue" blocks are emailed (see job_queue/alerts.py), as a requeue usually gets through
EMAIL_WHEN_BLOCKED = {"idf.il"}


def job_outcome(item: Metadata) -> str:
    """
    What the archive achieved, for jobs.outcome (see migration 014), from the status and notes the sheet's status text
    is built from: success, partial (archived, with a known issue noted), blocked or nothing_archived
    """
    notes = item.get_status_notes()
    # the WACZ is of the page the site showed instead, eg a 404 or Instagram's page saying the post isn't available
    if any(note.startswith(("site returned HTTP", "Instagram says the page isn't available")) for note in notes):
        return "nothing_archived"
    if not item.is_success():
        # not 'screenshot blocked by site', as that's only the screenshot
        blocked = any(
            note.startswith(("WACZ crawl blocked", "blocked by")) or note == "aa IP blocked" for note in notes
        )
        return "blocked" if blocked else "nothing_archived"
    if notes or item.get_store_failures():
        return "partial"
    return "success"


def describe_result(item: Metadata, cells: dict, cached: bool) -> dict:
    """The job's result columns, as db.RESULT_COLUMNS: for the dashboard, and the nightly Wayback retry"""
    extractor = item.status.split(": success")[0] if ": success" in (item.status or "") else None
    return {
        "title": cells.get("title"),
        "archive_url": cells.get("archive"),
        "extractor": extractor,
        "posted_at": item.get_timestamp(iso=False),
        "cached": cached,
        "store_failures": len(item.get_store_failures()),
        # the URL the Wayback enricher's save failed for, for a reason that may pass, so job_queue/wayback_retry.py
        # tries it again
        "wayback_retry_url": item.get_context("wayback_retry"),
        "wayback_retries_left": wayback_retry.NIGHTS if item.get_context("wayback_retry") else None,
    }


def describe_files(item: Metadata) -> list[dict]:
    """
    Each stored file, as db.FILE_COLUMNS. Run in done(), while the files are still in the tmp dir. A file the hash
    enricher missed (eg a screenshot or WACZ, made after it) is hashed here, with the algorithm it used
    """
    all_media = item.get_all_media()
    used = {(m.get("hash") or "").split(":")[0] for m in all_media} & HASH_ALGORITHMS.keys()
    algorithm = "SHA3-512" if "SHA3-512" in used else "SHA-256"
    files = []
    for media in all_media:
        size, file_hash = None, media.get("hash")
        if media.filename and os.path.isfile(media.filename):
            size = os.path.getsize(media.filename)
            if not file_hash:
                file_hash = f"{algorithm}:{calculate_file_hash(media.filename, HASH_ALGORITHMS[algorithm])}"
        mimetype = None
        if media.filename:
            mimetype = media.mimetype or EXTRA_MIMETYPES.get(os.path.splitext(media.filename)[1].lower())
        try:
            duration = float(media.get("duration"))
        except (TypeError, ValueError):
            duration = None
        files.append(
            {
                "role": media.get("id") or "",
                "key": media.key,
                "url": media.urls[0] if media.urls else None,
                "mimetype": mimetype or None,
                "bytes": size,
                "hash": file_hash,
                "duration_seconds": duration,
            }
        )
    return files


X_LOGGED_OUT_MESSAGE = (
    "X is logged out for yt-dlp and the Firefox screenshot\n\n"
    "x.com_cookies.txt has no working login. X jobs still run, as the WACZ crawl has its own login, but yt-dlp misses "
    "posts X only shows when logged in. Export fresh cookies to secrets/x.com_cookies.txt while logged in to X, then "
    "run deploy-workers.sh"
)


class QueueFeederDB(Feeder, Database):
    def _with_database(self, action):
        """Runs action(conn) with a new connection, retrying connection failures"""
        for delay in (*RETRY_DELAYS_SECONDS, None):
            try:
                with db.connect() as conn:
                    return action(conn)
            except psycopg.OperationalError as e:
                if delay is None:
                    raise
                logger.warning(f"Postgres is unreachable, trying again in {delay}s: {e}")
                time.sleep(delay)

    def __iter__(self) -> Iterator[Metadata]:
        job = self._with_database(lambda conn: db.get_job(conn, self.job_id))
        if job is None or str(job["lease_token"]) != str(self.lease_token) or job["status"] != "running":
            logger.warning(f"Job {self.job_id} is no longer ours, not archiving it")
            return
        # setup worked: from here a failure is the row's, not the config's or VM's
        if not self._with_database(lambda conn: db.mark_work_started(conn, self.job_id, self.lease_token)):
            logger.warning(f"Job {self.job_id} is no longer ours, not archiving it")
            return

        self.job = job
        self.row_description = f"row {job['row_number']} on {job['spreadsheet_id']} : {job['worksheet']}"
        item = Metadata().set_url(job["url"])
        if job["folder"]:
            item.set_context("folder", job["folder"])
        with logger.contextualize(worksheet=f"{job['spreadsheet_id']}:{job['worksheet']}", row=job["row_number"]):
            yield item

    def started(self, item: Metadata) -> None:
        # writes nothing, as the claim already added the status. The timings use this line
        logger.info("STARTED")
        logger.info(f" {self.row_description}")

    def _finish(
        self, status: str, cells: dict, error: str = None, result: dict = None, files: list = (), outcome: str = None
    ) -> None:
        saved = self._with_database(
            lambda conn: db.finish_job(
                conn, self.job_id, self.lease_token, status, cells, error, result, files, outcome
            )
        )
        if not saved:
            logger.warning(f"Job {self.job_id} is no longer ours, so this result wasn't saved")

    def failed(self, item: Metadata, reason: str) -> None:
        logger.error("FAILED")
        cells = {"status": f"Archive failed {reason}", "date": datetime.now(timezone.utc).isoformat()}
        self._finish("failed", cells, reason)

    def aborted(self, item: Metadata) -> None:
        logger.warning("ABORTED")

    def fetch(self, item: Metadata) -> bool:
        return False

    def done(self, item: Metadata, cached: bool = False) -> None:
        # the timings use this line, and the row line matches the feeder's
        logger.success(f"DONE {item.get_url()}")
        logger.success(f" {self.row_description}")
        if failures := item.get_store_failures():
            logger.warning(f"{len(failures)} file(s) couldn't be stored: {', '.join(failures)}")
        if item.get_context("x_logged_out"):
            # DM 29th Dec 26 - no pause, as the WACZ crawl has its own login and still captures the post. The message has
            # nothing about this job, so it's one alert a day until the cookies are refreshed
            self._with_database(lambda conn: db.add_alert_once(conn, "x_logged_out", X_LOGGED_OUT_MESSAGE))
        cells = build_result_cells(item, cached)
        try:
            result, files = describe_result(item, cells, cached), describe_files(item)
        except Exception as e:
            # the stats are extra: losing them mustn't lose the archive's result
            logger.error(f"Couldn't work out the archive's stats, saving the result without them: {e}")
            result, files = None, ()
        if pause := self._pause_reason(item):
            error = f"{self.job['domain']} paused: {cells['status']}"
            self._pause_site(*pause, error)
            # a blank status, so sync queues the row again, to wait with the rest until the site is resumed
            # DM 11th Dec 26 - or Priority for a priority job, so the new job is one too
            status = db.STATUS_PRIORITY if self.job.get("priority") else ""
            self._finish("done", {"status": status}, error=error, result=result, files=files, outcome="blocked")
            return
        self._finish("done", cells, result=result, files=files, outcome=job_outcome(item))
        self._alert_if_blocked(cells["status"])

    def _pause_reason(self, item: Metadata) -> tuple[str, str, str] | None:
        """Why this job's site should stop being claimed, as (alert kind, what happened, what to do), or None"""
        if any(note.startswith("FACEBOOK PROBLEM") for note in item.get_status_notes()):
            return "facebook_paused", "came back logged out", "Refresh the WACZ crawl's login (secrets/profile.tar.gz)"
        # more requests to a rate limited Instagram would put the WACZ crawl's logged in account at risk
        rate_limited = any("please requeue" in note for note in item.get_status_notes())
        if rate_limited and self.job["domain"] == "instagram.com":
            return "instagram_paused", "was rate limited", "Wait a day or so for the rate limit to lift"
        return None

    def _pause_site(self, kind: str, what_happened: str, what_to_do: str, reason: str) -> None:
        """
        DM 9th Dec 26 - a FACEBOOK PROBLEM note (the WACZ crawl was logged out, or its screenshot shows Facebook's log
        in prompts) means profile.tar.gz needs refreshing, and every Facebook job until then comes back logged out.
        DM 17th Dec 26 - and once Instagram rate limits the WACZ crawl's account, every post page gets a 429 until it
        lifts, and more requests risk the account.
        So stop claiming the site's jobs (site_limits 0) and email the admin, who resumes them by setting the limit
        back above 0. done() then clears the row's status, so it's queued again with the rest, which the
        coordinator marks as paused
        """
        site = self.job["domain"]
        tab = db.describe_tab(self.job["spreadsheet_name"], self.job["worksheet"])
        message = (
            f"{site} jobs paused: {tab} row {self.job['row_number']} {what_happened}\n\n"
            f"{what_to_do}, then resume with, on the coordinator:\n"
            f"    UPDATE site_limits SET max_running = 1 WHERE site = '{site}';\n"
            f"This row and the other queued {site} rows then run again by themselves, one at a time.\n\n"
            f"URL: {self.job['url']}\nJob: {self.job_id}, {reason}"
        )
        logger.warning(f"Pausing {site} jobs and clearing this row's status, as it {what_happened}")

        def pause(conn):
            with conn.transaction():
                db.pause_site(conn, site)
                db.add_alert(conn, kind, message)

        self._with_database(pause)

    def _alert_if_blocked(self, status: str) -> None:
        """
        DM 9th Nov 26 - an alert, which the coordinator emails, when a site in EMAIL_WHEN_BLOCKED blocked the archiver
        and the crawler asked for a requeue, as idf.il's blocks usually lift within hours
        """
        site = site_for_hostname(sheet_url_hostname(self.job["url"]))
        if site not in EMAIL_WHEN_BLOCKED or "please requeue" not in status:
            return
        tab = db.describe_tab(self.job["spreadsheet_name"], self.job["worksheet"])
        message = (
            f"{site} blocked {tab} row {self.job['row_number']}. Clear the row's status to archive it again\n\n"
            f"URL: {self.job['url']}\nStatus: {status}"
        )
        self._with_database(lambda conn: db.add_alert(conn, "site_blocked", message))
