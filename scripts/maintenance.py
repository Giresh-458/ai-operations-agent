"""Operational maintenance for task data.

  recover-stuck  Mark tasks left in an in-progress state (for example by a crash
                 or restart mid-request) as FAILED so operators can review them.
  expire-approvals
                 Reject tasks that have waited for an approval decision too long.
  purge          Delete finished tasks older than a retention period, with their
                 audit logs, idempotency keys, owners and LangGraph checkpoints.
  prune-rate-limits
                 Delete expired counters of the database rate limiter.
  schedule       Run the jobs above in a loop (used by the production Compose
                 "maintenance" service).

The task commands support --dry-run. Run them from a scheduler (cron, a
Kubernetes CronJob, `docker compose run --rm web python scripts/maintenance.py ...`)
or use `schedule`.
"""
import argparse
import json
import logging
import os
import signal
import sys
import time
from datetime import datetime, timedelta, timezone

sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.database import SessionLocal
from app.models.database_models import AuditLog, IdempotencyRecord, Task, TaskOwner, TaskSensitiveValue

IN_PROGRESS_STATUSES = ("PENDING", "VALIDATING", "RUNNING", "APPROVAL_IN_PROGRESS", "REJECTION_IN_PROGRESS")
FINISHED_STATUSES = ("COMPLETED", "FAILED", "REJECTED")
EXPIRY_MESSAGE = "Approval request expired without a decision; submit the request again if it is still needed."
RECOVERY_MESSAGE = (
    "Task was interrupted before it finished and was marked failed by maintenance. "
    "Inspect the audit log before retrying; an operation may already have been applied."
)


def _as_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def recover_stuck(older_than_minutes: int, dry_run: bool) -> list[int]:
    cutoff = datetime.now(timezone.utc) - timedelta(minutes=older_than_minutes)
    db = SessionLocal()
    try:
        rows = (
            db.query(Task.id, Task.status, Task.updated_at, Task.created_at)
            .filter(Task.status.in_(IN_PROGRESS_STATUSES))
            .all()
        )
        # Plain tuples: the observed status must not be refreshed by later commits.
        stale = [
            (task_id, status) for task_id, status, updated_at, created_at in rows
            if (_as_utc(updated_at) or _as_utc(created_at)) is not None
            and (_as_utc(updated_at) or _as_utc(created_at)) < cutoff
        ]
        if dry_run:
            return [task_id for task_id, _ in stale]
        recovered = []
        for task_id, observed_status in stale:
            # Match the observed status in the UPDATE so a task that moved on meanwhile is left alone.
            changed = (
                db.query(Task)
                .filter(Task.id == task_id, Task.status == observed_status)
                .update({Task.status: "FAILED", Task.result: json.dumps({"message": RECOVERY_MESSAGE})},
                        synchronize_session=False)
            )
            if changed:
                db.add(AuditLog(task_id=task_id, action="TASK_RECOVERED", status="SUCCESS",
                                details=f"Stale {observed_status} task marked FAILED by maintenance"))
                db.query(TaskSensitiveValue).filter(TaskSensitiveValue.task_id == task_id).delete(synchronize_session=False)
                recovered.append(task_id)
            db.commit()
        return recovered
    finally:
        db.close()


def expire_approvals(older_than_hours: int, dry_run: bool) -> list[int]:
    """Reject tasks left in WAITING_FOR_APPROVAL longer than the given age.

    No operation runs: the paused LangGraph checkpoint is simply never resumed
    (purge deletes it later), and the held sensitive values are deleted now.
    """
    cutoff = datetime.now(timezone.utc) - timedelta(hours=older_than_hours)
    db = SessionLocal()
    try:
        rows = (
            db.query(Task.id, Task.updated_at, Task.created_at)
            .filter(Task.status == "WAITING_FOR_APPROVAL")
            .all()
        )
        stale = [
            task_id for task_id, updated_at, created_at in rows
            if (_as_utc(updated_at) or _as_utc(created_at)) is not None
            and (_as_utc(updated_at) or _as_utc(created_at)) < cutoff
        ]
        if dry_run:
            return stale
        expired = []
        for task_id in stale:
            # The same atomic claim the approve/reject endpoints use, so a decision
            # made at this moment wins and the task is left alone.
            changed = (
                db.query(Task)
                .filter(Task.id == task_id, Task.status == "WAITING_FOR_APPROVAL")
                .update({Task.status: "REJECTED", Task.requires_human: "REJECTED",
                         Task.result: json.dumps({"message": EXPIRY_MESSAGE})},
                        synchronize_session=False)
            )
            if changed:
                db.add(AuditLog(task_id=task_id, action="APPROVAL_EXPIRED", status="SUCCESS",
                                details=f"No decision within {older_than_hours} hours; rejected by maintenance"))
                db.query(TaskSensitiveValue).filter(TaskSensitiveValue.task_id == task_id).delete(synchronize_session=False)
                expired.append(task_id)
            db.commit()
        return expired
    finally:
        db.close()


def prune_rate_limits() -> int:
    from app.rate_limit import database_rate_limiter
    return database_rate_limiter.prune()


def run_schedule(interval_minutes: int, stuck_minutes: int, approval_expiry_hours: int,
                 retention_days: int, iterations: int | None = None, sleep=time.sleep) -> None:
    """Run the maintenance jobs every interval; purge at most once a day.

    A failing job is logged and retried on the next pass instead of stopping the loop.
    """
    log = logging.getLogger("maintenance")
    last_purge = None
    count = 0
    while iterations is None or count < iterations:
        jobs = [("recover-stuck", lambda: recover_stuck(stuck_minutes, dry_run=False)),
                ("prune-rate-limits", prune_rate_limits)]
        if approval_expiry_hours > 0:
            jobs.append(("expire-approvals", lambda: expire_approvals(approval_expiry_hours, dry_run=False)))
        now = time.monotonic()
        if retention_days > 0 and (last_purge is None or now - last_purge >= 86400):
            jobs.append(("purge", lambda: purge(retention_days, dry_run=False)))
            last_purge = now
        for name, job in jobs:
            try:
                result = job()
                affected = len(result) if isinstance(result, list) else result
                log.info("%s: %s item(s)", name, affected)
            except Exception:
                log.exception("%s failed; it will run again on the next pass", name)
        count += 1
        if iterations is None or count < iterations:
            sleep(interval_minutes * 60)


def purge(older_than_days: int, dry_run: bool, batch_size: int = 500) -> list[int]:
    cutoff = datetime.now(timezone.utc) - timedelta(days=older_than_days)
    db = SessionLocal()
    purged: list[int] = []
    try:
        task_ids = [
            row[0] for row in db.query(Task.id)
            .filter(Task.status.in_(FINISHED_STATUSES), Task.created_at < cutoff)
            .order_by(Task.id)
            .all()
        ]
        if dry_run:
            return task_ids
        # Imported here so --dry-run does not need a checkpointer connection.
        from app.agent.graph import _checkpointer
        for start in range(0, len(task_ids), batch_size):
            batch = task_ids[start:start + batch_size]
            for task_id in batch:
                _checkpointer.delete_thread(str(task_id))
            for model in (AuditLog, IdempotencyRecord, TaskOwner, TaskSensitiveValue):
                db.query(model).filter(model.task_id.in_(batch)).delete(synchronize_session=False)
            db.query(Task).filter(Task.id.in_(batch)).delete(synchronize_session=False)
            db.commit()
            purged.extend(batch)
        return purged
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Task data maintenance.")
    commands = parser.add_subparsers(dest="command", required=True)
    recover = commands.add_parser("recover-stuck", help="mark stale in-progress tasks as FAILED")
    recover.add_argument("--older-than-minutes", type=int, default=30)
    recover.add_argument("--dry-run", action="store_true")
    purge_cmd = commands.add_parser("purge", help="delete finished tasks older than a retention period")
    purge_cmd.add_argument("--older-than-days", type=int, required=True)
    purge_cmd.add_argument("--dry-run", action="store_true")
    expire = commands.add_parser("expire-approvals", help="reject tasks waiting too long for approval")
    expire.add_argument("--older-than-hours", type=int, required=True)
    expire.add_argument("--dry-run", action="store_true")
    commands.add_parser("prune-rate-limits", help="delete expired rate-limit counters")
    schedule = commands.add_parser("schedule", help="run the maintenance jobs in a loop")
    schedule.add_argument("--interval-minutes", type=int, default=15)
    schedule.add_argument("--stuck-minutes", type=int, default=30)
    schedule.add_argument("--approval-expiry-hours", type=int, default=72, help="0 disables expiry")
    schedule.add_argument("--retention-days", type=int, default=90, help="0 disables purging")
    args = parser.parse_args(argv)

    if args.command == "schedule":
        if args.interval_minutes < 1 or args.stuck_minutes < 1:
            parser.error("--interval-minutes and --stuck-minutes must be at least 1")
        if args.approval_expiry_hours < 0 or args.retention_days < 0:
            parser.error("--approval-expiry-hours and --retention-days cannot be negative")
        logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s [%(name)s] %(message)s")
        # Exit cleanly on "docker compose stop"; an interrupted job's open
        # transaction is rolled back and the job runs again on the next start.
        signal.signal(signal.SIGTERM, lambda signum, frame: sys.exit(0))
        run_schedule(args.interval_minutes, args.stuck_minutes, args.approval_expiry_hours, args.retention_days)
        return 0
    if args.command == "prune-rate-limits":
        print(f"Removed {prune_rate_limits()} expired rate-limit counter(s).")
        return 0

    if args.command == "recover-stuck":
        if args.older_than_minutes < 1:
            parser.error("--older-than-minutes must be at least 1")
        ids = recover_stuck(args.older_than_minutes, args.dry_run)
        verb = "Would recover" if args.dry_run else "Recovered"
    elif args.command == "expire-approvals":
        if args.older_than_hours < 1:
            parser.error("--older-than-hours must be at least 1")
        ids = expire_approvals(args.older_than_hours, args.dry_run)
        verb = "Would expire" if args.dry_run else "Expired"
    else:
        if args.older_than_days < 1:
            parser.error("--older-than-days must be at least 1")
        ids = purge(args.older_than_days, args.dry_run)
        verb = "Would purge" if args.dry_run else "Purged"
    print(f"{verb} {len(ids)} task(s){': ' + ', '.join(map(str, ids)) if ids else '.'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
