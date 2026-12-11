"""
Supervisor: one per worker VM. It claims one job at a time and runs the archiver as a child process.
See specs/queue-spec.md

It checks the job every few seconds. Nothing here needs Postgres to keep a job running: if it's unreachable, the job
carries on and its result waits for it to come back.

    python -m auto_archiver.job_queue.worker_supervisor [--reboot-at 05:20]
"""

import argparse
import ctypes
import glob
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from auto_archiver.job_queue import db
from auto_archiver.job_queue.stage import time_limit_seconds
from auto_archiver.utils.custom_logger import logger

TICK_SECONDS = 2
RENEW_SECONDS = 60
QUICK_FAILURE_SECONDS = 60
QUICK_FAILURES_TO_PAUSE = 3
PAUSE_SECONDS = 15 * 60
REBOOT_TIMEZONE = ZoneInfo("Europe/London")
ARCHIVER_PATH = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
# the archiver's console output, at ERROR: setup errors, which happen before its logs are set up, and crashes.
# Everything else is in 1debug.log. One file per job, eg logs/console/job_92.log, kept for CONSOLE_KEEP_DAYS
CONSOLE_DIR = os.path.join("logs", "console")
CONSOLE_KEEP_DAYS = 14


def console_log(worker_dir: str, job_id: int) -> str:
    return os.path.join(worker_dir, CONSOLE_DIR, f"job_{job_id}.log")


def last_error_line(path: str) -> str | None:
    """
    The last exception line of the latest attempt in a console log, eg "FileNotFoundError: ... 'secrets/token.json'",
    or None. Only the latest attempt's, as the log is appended, and a child that was killed may have printed none
    """
    error = None
    try:
        with open(path, errors="replace") as f:
            for line in f:
                if line.startswith("===== "):
                    error = None
                elif re.match(r"[\w.]+(Error|Exception): ", line):
                    error = line.strip()[:300]
    except OSError:
        return None
    return error


def prune_console_logs(worker_dir: str) -> None:
    """Deletes console logs older than CONSOLE_KEEP_DAYS"""
    folder = os.path.join(worker_dir, CONSOLE_DIR)
    cutoff = time.time() - CONSOLE_KEEP_DAYS * 24 * 60 * 60
    for path in glob.glob(os.path.join(folder, "job_*.log")):
        if os.path.getmtime(path) < cutoff:
            os.remove(path)


def run_docker(*args: str) -> str:
    """Docker's output, or "" if it isn't installed or fails, as there's often nothing to remove"""
    try:
        return subprocess.run(["docker", *args], capture_output=True, text=True, timeout=60).stdout
    except (OSError, subprocess.SubprocessError) as e:
        logger.debug(f"docker {args[0]} failed: {e}")
        return ""


def child_pids(worker_dir: str) -> list[int]:
    """
    Every process started for a job, found by the AA_WORKER_DIR they inherit. Browsers can leave their process group,
    and a child that outlived the supervisor has no parent to follow, but they all keep this
    """
    marker = f"AA_WORKER_DIR={worker_dir}".encode()
    pids = []
    for environ in glob.glob("/proc/[0-9]*/environ"):
        try:
            with open(environ, "rb") as f:
                if marker in f.read().split(b"\0"):
                    pids.append(int(environ.split("/")[2]))
        except (OSError, ValueError):
            continue  # gone, or not ours
    return pids


def kill_children(worker_dir: str) -> None:
    for pid in child_pids(worker_dir):
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass  # already gone


def _die_with_parent() -> None:
    """Runs in the child before it starts: it gets killed if the supervisor dies"""
    ctypes.CDLL(None).prctl(1, signal.SIGKILL)  # 1 is PR_SET_PDEATHSIG


def start_child(job: dict, worker_dir: str, extra_args: tuple = ()) -> subprocess.Popen:
    args = [
        sys.executable,
        # a native crash prints its stack to the console log, instead of nothing
        "-X",
        "faulthandler",
        ARCHIVER_PATH,
        "--config",
        job["config"],
        "--feeders",
        "queue_feeder_db",
        "--databases",
        "queue_feeder_db",
        f"--queue_feeder_db.job_id={job['id']}",
        f"--queue_feeder_db.lease_token={job['lease_token']}",
        # the child's own hang dump and kill timer only run with these. The orchestrator requires a file but doesn't
        # use it: it writes 1debug.log and the others to logs/
        "--logging.each_level_in_separate_file=true",
        f"--logging.file={os.path.join(worker_dir, 'logs', 'archiver.log')}",
        # the console only, so the console log isn't a copy of 1debug.log. The log files keep their own levels
        "--logging.level=ERROR",
        *extra_args,
    ]
    env = {**os.environ, "AA_WORKER_DIR": worker_dir, "AA_JOB_ID": str(job["id"])}
    os.makedirs(os.path.join(worker_dir, CONSOLE_DIR), exist_ok=True)
    prune_console_logs(worker_dir)
    # appended, so a retry's output follows the earlier attempts'
    with open(console_log(worker_dir, job["id"]), "a") as output:
        output.write(
            f"===== job {job['id']} attempt {job['attempts']} started {datetime.now(timezone.utc):%Y-%m-%d %H:%M:%S} UTC\n"
        )
        output.flush()
        return subprocess.Popen(
            args, env=env, stdout=output, stderr=subprocess.STDOUT, preexec_fn=_die_with_parent, start_new_session=True
        )


def reboot_machine() -> bool:
    return subprocess.run(["sudo", "-n", "/sbin/reboot"]).returncode == 0


def boot_time() -> datetime:
    with open("/proc/stat") as f:
        for line in f:
            if line.startswith("btime"):
                return datetime.fromtimestamp(int(line.split()[1]), timezone.utc)
    raise RuntimeError("No boot time in /proc/stat")


def git_commit() -> str:
    """The commit this code is at, with +changes if tracked files have been edited, so the logs show what ran"""

    def git(*args: str) -> str:
        return subprocess.run(["git", *args], capture_output=True, text=True, timeout=10, cwd=ARCHIVER_PATH).stdout

    try:
        commit = git("rev-parse", "--short", "HEAD").strip()
        if not commit:
            return "unknown"
        # untracked files left out, as logs and tmp files would always count
        return commit + ("+changes" if git("status", "--porcelain", "--untracked-files=no").strip() else "")
    except (OSError, subprocess.SubprocessError):
        return "unknown"


_last_cpu = None  # (idle, total) from the previous cpu_percent()


def cpu_percent() -> float | None:
    """CPU use since the previous call, 0-100 across all cores, from /proc/stat. None the first time"""
    global _last_cpu
    with open("/proc/stat") as f:
        # cpu  user nice system idle iowait irq softirq steal ...
        ticks = [int(value) for value in f.readline().split()[1:9]]
    idle, total = ticks[3] + ticks[4], sum(ticks)
    last, _last_cpu = _last_cpu, (idle, total)
    if last is None or total == last[1]:
        return None
    return round(100 * (1 - (idle - last[0]) / (total - last[1])), 1)


def machine_stats(path: str) -> dict:
    """CPU use, free disk where path is, and memory and swap in bytes, for the heartbeat (db.STAT_COLUMNS)"""
    meminfo = {}
    with open("/proc/meminfo") as f:
        for line in f:
            name, value = line.split(":", 1)
            meminfo[name] = int(value.split()[0]) * 1024  # in kB
    return {
        "cpu_percent": cpu_percent(),
        "disk_free_bytes": shutil.disk_usage(path).free,
        "mem_available_bytes": meminfo["MemAvailable"],
        "mem_total_bytes": meminfo["MemTotal"],
        "swap_used_bytes": meminfo["SwapTotal"] - meminfo["SwapFree"],
    }


def describe_duration(seconds: float) -> str:
    minutes, seconds = divmod(int(seconds), 60)
    return f"{minutes}m {seconds}s"


def describe_job(job: dict) -> str:
    return (
        f"job {job['id']} {db.describe_tab(job['spreadsheet_name'], job['worksheet'])} row {job['row_number']} "
        f"folder '{job['folder']}' {job['url']}"
    )


@dataclass
class RunningJob:
    job: dict
    process: object
    started: float
    renewed: float
    kill_reason: str = None  # the supervisor killed it for this, so it's a final failure
    stolen: bool = False  # another worker has the job, so its state isn't ours to touch


class WorkerSupervisor:
    def __init__(
        self,
        worker: str,
        reboot_at: str = None,
        start=start_child,
        kill=kill_children,
        reboot=reboot_machine,
        get_boot_time=boot_time,
        clock=time.monotonic,
        wall_clock=lambda: datetime.now(timezone.utc),
    ):
        self.worker = worker
        self.dir = os.getcwd()
        self.running = None
        self.reboot_at = reboot_at
        self.start = start
        self.kill = kill
        self.reboot = reboot
        self.get_boot_time = get_boot_time
        self.clock = clock
        self.wall_clock = wall_clock
        self.draining = False
        self.reboot_failed = False
        self.paused_until = 0
        self.pause_alerted = False
        self.quick_failures = []  # the sheet of each quick failure in a row
        self.idle_logged = None  # the last "Waiting for jobs" line, so it's only logged again when it changes
        self.git_commit = None  # read once in run(), and saved with each claim

    def clear_leftovers(self) -> None:
        """At startup: a child and crawls from a supervisor that died. Its job comes back when the lease expires"""
        self.kill(self.dir)
        shutil.rmtree(os.path.join(self.dir, "tmp"), ignore_errors=True)
        for container in run_docker("ps", "-aq", "--filter", "name=^aa-job-").split():
            run_docker("rm", "-f", container)

    def is_idle(self) -> bool:
        return self.running is None

    def _kill_child(self) -> None:
        self.running.process.kill()
        self.kill(self.dir)
        run_docker("rm", "-f", f"aa-job-{self.running.job['id']}")

    def check_time_limits(self) -> None:
        """
        Needs no Postgres, so the limit holds during an outage. The job's failure is saved once the child's gone. If
        cleanup requeues it first, after a long outage, it gets one more attempt instead of failing. That's acceptable
        """
        running = self.running
        if running is None or running.kill_reason is not None:
            return
        limit = time_limit_seconds(running.job["url"])
        if self.clock() - running.started > limit:
            logger.error(f"Job {running.job['id']} hit the time limit, killing it")
            running.kill_reason = f"- still running after {limit // 60} minutes, killed"
            self._kill_child()

    def _record_quick_failure(self, sheet_id: int, conn) -> None:
        """
        Otherwise a broken VM fails jobs in seconds, claims more than healthy VMs and empties the queue. Only across
        more than one sheet, as one sheet's bad config is handled by pausing that sheet
        """
        self.quick_failures.append(sheet_id)
        recent = self.quick_failures[-QUICK_FAILURES_TO_PAUSE:]
        if len(recent) == QUICK_FAILURES_TO_PAUSE and len(set(recent)) > 1:
            logger.error(
                f"{QUICK_FAILURES_TO_PAUSE} quick failures in a row, not claiming for {PAUSE_SECONDS // 60} min"
            )
            self.paused_until = self.clock() + PAUSE_SECONDS
            self.quick_failures = []
            if not self.pause_alerted:
                db.add_alert(conn, "worker_paused", f"Worker {self.worker} paused after repeated quick failures")
                self.pause_alerted = True

    def _child_exited(self, conn) -> None:
        """Works out what happened and saves it. If Postgres fails, the next tick does this again"""
        running = self.running
        job, ran_for = running.job, self.clock() - running.started
        current = None if running.stolen else db.get_job(conn, job["id"])
        ours = current is not None and current["lease_token"] == job["lease_token"]

        if running.stolen or not ours:
            logger.warning(f"Job {job['id']} now belongs to another worker, leaving it alone")
        elif current["status"] == "done":
            logger.info(f"Finished job {job['id']}: done in {describe_duration(ran_for)}")
            self.quick_failures, self.pause_alerted = [], False
        elif current["status"] == "failed":
            logger.warning(f"Finished job {job['id']}: failed in {describe_duration(ran_for)} {current['error']}")
            self._record_failure(conn, job, ran_for)
        elif running.kill_reason:
            self._fail(conn, job, running.kill_reason)
            self.quick_failures = []
        elif current["work_started_at"] is None:
            # negative is the signal that killed it. It may have had no chance to log anything
            code = running.process.poll()
            logger.error(
                f"Job {job['id']} exited during setup with code {code}, see {console_log(self.dir, job['id'])}"
            )
            error = last_error_line(console_log(self.dir, job["id"])) or f"exited with code {code}"
            db.release_setup_failure(conn, job["id"], job["lease_token"], error)
            self._record_quick_failure(job["sheet_id"], conn)
        else:
            logger.error(f"Job {job['id']} exited without saving a result")
            self._fail(conn, job, "- the archiver stopped unexpectedly - please rerun")
            self._record_failure(conn, job, ran_for)

        self.kill(self.dir)
        run_docker("rm", "-f", f"aa-job-{job['id']}")
        shutil.rmtree(os.path.join(self.dir, "tmp"), ignore_errors=True)
        self.running = None

    def _record_failure(self, conn, job: dict, ran_for: float) -> None:
        if ran_for < QUICK_FAILURE_SECONDS:
            self._record_quick_failure(job["sheet_id"], conn)
        else:
            self.quick_failures = []

    def _fail(self, conn, job: dict, reason: str) -> None:
        cells = {"status": f"Archive failed {reason}", "date": datetime.now(timezone.utc).isoformat()}
        db.finish_job(conn, job["id"], job["lease_token"], "failed", cells, reason)

    def _check_running(self, conn) -> None:
        running = self.running
        if running.process.poll() is not None:
            self._child_exited(conn)
        elif not running.kill_reason and self.clock() - running.renewed >= RENEW_SECONDS:
            # a connection error raises and leaves the job running: only a changed token means it's been taken
            if db.renew_lease(conn, running.job["id"], running.job["lease_token"]):
                running.renewed = self.clock()
            elif db.get_job(conn, running.job["id"])["lease_token"] == running.job["lease_token"]:
                # still ours but no longer running: the child has saved its result and is exiting
                running.renewed = self.clock()
            else:
                logger.warning(f"Job {running.job['id']} was taken by another worker, killing the child")
                running.stolen = True
                running.kill_reason = "taken by another worker"
                self._kill_child()

    def _reboot_due(self) -> tuple[bool, bool]:
        """
        (due, forced), as the cron scripts did: the first idle moment after reboot_at, at most once a day. A running
        job delays it for as long as its time limit (3 h, 12 h for a Drive folder), so the reboot never cuts it short;
        it's only forced if the job is still going after that, ie the time limit's kill didn't work
        """
        if not self.reboot_at or self.reboot_failed:
            return False, False
        now = self.wall_clock()
        hour, minute = map(int, self.reboot_at.split(":"))
        target = now.astimezone(REBOOT_TIMEZONE).replace(hour=hour, minute=minute, second=0, microsecond=0)
        due = now >= target and self.get_boot_time() < target
        running = self.running
        over_limit = running is not None and self.clock() - running.started > time_limit_seconds(running.job["url"])
        return due, due and over_limit

    def _reboot_if_due(self, conn) -> bool:
        """True if a reboot is due, so nothing new should be claimed"""
        due, forced = self._reboot_due()
        if not due:
            return False
        if self.is_idle() or forced:
            logger.info(f"Daily reboot{' FORCED' if forced and not self.is_idle() else ''}")
            if not self.reboot():
                # archiving matters more than the reboot
                logger.error("Daily reboot failed, carrying on archiving")
                self.reboot_failed = True
                db.add_alert(conn, "reboot_failed", f"Worker {self.worker} couldn't do its daily reboot")
                return False
        return True

    def _claim(self, conn) -> None:
        job = db.claim_job(conn, self.worker, self.git_commit)
        if job is None and db.worker_pool(conn, self.worker) is None:
            message = (
                f"Worker {self.worker} isn't in a pool, so it claims nothing. On the coordinator: "
                f"INSERT INTO workers (name, pool) VALUES ('{self.worker}', '<pool>')"
            )
            if message != self.idle_logged:
                logger.warning(message)
                self.idle_logged = message
            return
        if job is None:
            counts = db.count_active_jobs(conn)
            # queued jobs it can't claim are another pool's, or waiting for their site, a retry, or a paused or
            # disabled sheet
            why = (
                " (another pool's, or waiting for their site to be free, a retry, or a paused or disabled sheet)"
                if counts["queued"]
                else ""
            )
            message = (
                f"Waiting for jobs: none to claim. On all workers {counts['queued']} queued{why}, "
                f"{counts['running']} running"
            )
            if message != self.idle_logged:
                logger.info(message)
                self.idle_logged = message
            return
        run_docker("rm", "-f", f"aa-job-{job['id']}")  # a retry reuses the name
        try:
            process = self.start(job, self.dir)
        except Exception as e:
            # nothing is running it, so don't leave it waiting for its lease to expire
            db.release_setup_failure(conn, job["id"], job["lease_token"], f"could not start: {e}")
            raise
        self.running = RunningJob(job, process, self.clock(), self.clock())
        self.idle_logged = None  # so going idle again after this job is logged
        logger.info(
            f"Started {describe_job(job)}, attempt {job['attempts']}, config {db.describe_config(job['config'])}"
        )

    def tick(self, conn) -> None:
        if self.running is not None:
            self._check_running(conn)
        rebooting = self._reboot_if_due(conn)
        if self.draining or rebooting or self.clock() < self.paused_until:
            return
        if self.running is None:
            self._claim(conn)

    def log_draining(self) -> None:
        logger.info("Finishing the running job, then stopping")
        if self.running is not None:
            logger.info(f"Finishing {describe_job(self.running.job)}")

    def run(self) -> None:
        self.clear_leftovers()
        self.git_commit = git_commit()
        logger.info(
            f"Started worker {self.worker}, pid {os.getpid()}, code {self.git_commit}, database {db.describe_database()}, "
            f"in {self.dir}, checking every {TICK_SECONDS}s, daily reboot at {self.reboot_at or 'never'}. "
            f"Archiver logs in {os.path.join(self.dir, 'logs')}: 1debug.log, and {CONSOLE_DIR}/job_<id>.log for console output: "
            "setup errors and crashes"
        )

        def drain(signum, frame):
            self.draining = True  # logged in the loop, as loguru can raise if a signal interrupts a log call

        signal.signal(signal.SIGTERM, drain)
        signal.signal(signal.SIGINT, drain)

        drain_logged = False
        while not (self.draining and self.is_idle()):
            if self.draining and not drain_logged:
                self.log_draining()
                drain_logged = True
            self.check_time_limits()
            try:
                # a new connection each time, so a Postgres restart only loses a few ticks
                with db.connect() as conn:
                    self.tick(conn)
                    stats = machine_stats(self.dir)
                    db.beat(conn, f"worker-supervisor-{self.worker}", self.git_commit, stats)
                    if self.running is not None:
                        db.record_peaks(conn, self.running.job["id"], self.worker, stats)
            except Exception as e:
                logger.error(f"Supervisor tick failed, jobs carry on running: {e}")
            time.sleep(TICK_SECONDS)
        logger.info("Stopped")


def reboot_time(value: str) -> str:
    """Checked at startup, as a bad value would stop every tick before it could claim"""
    datetime.strptime(value, "%H:%M")
    return value


def main() -> None:
    parser = argparse.ArgumentParser(description="Runs archiver jobs from the job queue")
    parser.add_argument("--worker", default=socket.gethostname(), help="this VM's name")
    parser.add_argument(
        "--reboot-at", type=reboot_time, help="UK time for the daily reboot, eg 05:20. No reboots if left out"
    )
    parser.add_argument(
        "--release",
        action="store_true",
        help="for a deploy, with the supervisor stopped: clear this worker's leftovers and put its jobs back on the "
        "queue, without using up an attempt, then exit",
    )
    args = parser.parse_args()
    if args.release:
        release(args.worker)
        return
    WorkerSupervisor(args.worker, reboot_at=args.reboot_at).run()


def release(worker: str) -> None:
    """Run by deploy-workers.sh once the supervisor is stopped, so the job retries as soon as a worker is back"""
    # first, so a crawl can't carry on and nothing is left from the killed job
    WorkerSupervisor(worker).clear_leftovers()
    with db.connect() as conn:
        released = db.release_worker_jobs(conn, worker)
    for job in released:
        logger.info(f"Released job {job['id']} (row {job['row_number']}, {job['domain']}) back to the queue")
    if not released:
        logger.info(f"Worker {worker} had no running job")


if __name__ == "__main__":
    main()
