"""Operational maintenance for task data.

  recover-stuck  Mark tasks left in an in-progress state (for example by a crash
                 or restart mid-request) as FAILED so operators can review them.
  purge          Delete finished tasks older than a retention period, with their
                 audit logs, idempotency keys, owners and LangGraph checkpoints.

Both commands support --dry-run. Run them from a scheduler (cron, a Kubernetes
CronJob, or `docker compose run --rm web python scripts/maintenance.py ...`).
"""
import argparse
import json
import os
import sys
from datetime import datetime, timedelta, timezone

sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.database import SessionLocal
from app.models.database_models import AuditLog, IdempotencyRecord, Task, TaskOwner, TaskSensitiveValue

IN_PROGRESS_STATUSES = ("PENDING", "VALIDATING", "RUNNING", "APPROVAL_IN_PROGRESS", "REJECTION_IN_PROGRESS")
FINISHED_STATUSES = ("COMPLETED", "FAILED", "REJECTED")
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
    args = parser.parse_args(argv)

    if args.command == "recover-stuck":
        if args.older_than_minutes < 1:
            parser.error("--older-than-minutes must be at least 1")
        ids = recover_stuck(args.older_than_minutes, args.dry_run)
        verb = "Would recover" if args.dry_run else "Recovered"
    else:
        if args.older_than_days < 1:
            parser.error("--older-than-days must be at least 1")
        ids = purge(args.older_than_days, args.dry_run)
        verb = "Would purge" if args.dry_run else "Purged"
    print(f"{verb} {len(ids)} task(s){': ' + ', '.join(map(str, ids)) if ids else '.'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
