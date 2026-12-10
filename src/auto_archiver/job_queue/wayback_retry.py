"""
DM 10th Dec 26 - sends the URLs whose Wayback save failed in their job, for a reason that may pass (see migration 023),
to Wayback's Save Page Now again. Run on the coordinator by cron at 03:00 UTC (deploy-coordinator.sh adds the line),
when the workers are quiet. Each URL is tried on up to NIGHTS nights.

Only gets the Internet Archive a copy: the job's sheet row and stored archive aren't changed, as they're hashed and
timestamped. The copy is found at web.archive.org/web/*/<url>. Success is IA accepting the save (a job_id), as in the
enricher when IA is slow.

A failure costs that URL a night. If it was IA's side (unreachable, a 5xx, 429 or 401) the run stops till the next
night; if IA only refused that URL (eg a 400, or a 200 without a job_id) the rest carry on. Sends the URL as the
enricher did (jobs.wayback_retry_url), with the Wayback settings (key, secret, if_not_archived_within) in the job's
own config. Records a heartbeat once it has finished, so a run that crashed shows as missed.

    poetry run python -m auto_archiver.job_queue.wayback_retry
"""

import time

import requests

from auto_archiver.core.config import read_yaml
from auto_archiver.job_queue import db
from auto_archiver.utils.custom_logger import logger

NIGHTS = 3
MAX_PER_NIGHT = 100  # about 100 minutes at PAUSE_SECONDS, done before the workers' 05:20 reboot
# between saves, as each stays an active Save Page Now session for at least ~30s, and IA refuses more than a few at
# once on the key the workers share too (error:user-session-limit, a 429, which would stop the run)
PAUSE_SECONDS = 60
SAVE_URL = "https://web.archive.org/save/"


def submit(url: str, settings: dict) -> tuple[str, bool]:
    """
    Sends url to Save Page Now. Returns ('', False) if IA accepted it, otherwise (what went wrong, whether it was IA's
    side, so the run should stop)
    """
    data = {"url": url}
    if settings.get("if_not_archived_within"):
        data["if_not_archived_within"] = settings["if_not_archived_within"]
    try:
        r = requests.post(
            SAVE_URL,
            headers={"Accept": "application/json", "Authorization": f"LOW {settings['key']}:{settings['secret']}"},
            data=data,
            timeout=60,
        )
    except requests.exceptions.RequestException as e:
        return str(e), True
    if r.status_code != 200:
        return f"HTTP {r.status_code}: {r.text[:200]}", r.status_code in (401, 429) or r.status_code >= 500
    try:
        body = r.json()
    except ValueError:
        return f"not JSON: {r.text[:200]}", True
    return ("", False) if body.get("job_id") else (str(body)[:200], False)


def wayback_settings(config: str) -> dict:
    return read_yaml(config).get("wayback_extractor_enricher") or {}


def resubmit(conn) -> None:
    jobs = db.get_wayback_retries(conn, MAX_PER_NIGHT)
    logger.info(f"{len(jobs)} URL(s) to send to Wayback again")
    for n, job in enumerate(jobs):
        settings = wayback_settings(job["config"])
        if not settings.get("key") or not settings.get("secret"):
            logger.warning(f"Not sending job {job['id']} to Wayback again: {job['config']} has no Wayback key")
            db.set_wayback_retries_left(conn, job["id"], 0)
            continue
        if n:
            time.sleep(PAUSE_SECONDS)
        problem, stop = submit(job["wayback_retry_url"], settings)
        if not problem:
            logger.info(f"Wayback accepted job {job['id']}'s URL")
            db.set_wayback_retries_left(conn, job["id"], None)
            continue
        left = job["wayback_retries_left"] - 1
        db.set_wayback_retries_left(conn, job["id"], left)
        logger.warning(
            f"Wayback failed again for job {job['id']} ({problem}), "
            f"{f'trying again on {left} more night(s)' if left else 'giving up'}"
            f"{'. Stopping for tonight' if stop else ''}"
        )
        if stop:
            break
    # last, so a run that crashed shows as missed in the morning report and dashboard
    db.beat(conn, "wayback-retry")


def main() -> None:
    with db.connect() as conn:
        resubmit(conn)


if __name__ == "__main__":
    main()
