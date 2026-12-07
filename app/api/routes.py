import json
import logging
import re
from fastapi import APIRouter, Depends, HTTPException, Header, Query, Request
from langgraph.types import Command
from sqlalchemy import func
from sqlalchemy.orm import Session
from sqlalchemy.exc import IntegrityError
import hashlib
from app.database import get_db
from app.schemas.schemas import TaskRequest, TaskResponse, TaskListResponse, ProviderValidationRequest, ApprovalRequest
from app.models.database_models import Task, AuditLog, IdempotencyRecord, TaskOwner
from app.agent.graph import agent_app
from app.agent.state import AgentState
from app.agent.nodes import (
    clear_runtime_api_key,
    clear_runtime_request,
    clear_task_sensitive_values,
    is_valid_key,
    log_audit,
    server_api_key,
    set_runtime_api_key,
    set_runtime_deadline,
    set_runtime_request,
)
from app.config import settings
from app.security import contains_sensitive_pii, redact_sensitive_text

router = APIRouter()
logger = logging.getLogger(__name__)

# Statuses a failed graph run must not overwrite: the outcome is already recorded.
# WAITING_FOR_APPROVAL is deliberately absent: a successful pause returns normally,
# so an exception means the approval checkpoint may not exist and must not be offered.
_SETTLED_STATUSES = {"COMPLETED", "FAILED", "REJECTED"}


def _is_admin(request: Request) -> bool:
    return bool(getattr(request.state, "is_admin", False))


def _assert_task_access(db: Session, task_id: int, request: Request) -> None:
    """Scoped identities see only their own tasks; admins see every task."""
    if not getattr(request.state, "enforce_task_ownership", False) or _is_admin(request):
        return
    owner = db.query(TaskOwner).filter(
        TaskOwner.task_id == task_id,
        TaskOwner.owner_id == request.state.actor_id,
    ).first()
    if owner is None:
        # Return 404 rather than disclose whether another user's task exists.
        raise HTTPException(status_code=404, detail="Task not found")


def _assert_can_approve(db: Session, task_id: int, request: Request) -> None:
    """Approval needs an admin identity other than the task's creator (separation of duties)."""
    _assert_task_access(db, task_id, request)
    if not _is_admin(request):
        raise HTTPException(status_code=403, detail="Approving tasks requires an admin API identity.")
    if settings.ALLOW_SELF_APPROVAL:
        return
    owner = db.query(TaskOwner).filter(TaskOwner.task_id == task_id).first()
    if owner is None or owner.owner_id == request.state.actor_id:
        # A task without a recorded creator cannot be shown to have a separate approver.
        raise HTTPException(
            status_code=403,
            detail="A different identity from the task's creator must approve it.",
        )


def _task_response(task: Task) -> TaskResponse:
    return TaskResponse(
        task_id=task.id,
        status=task.status,
        intent=task.intent,
        selected_tool=task.intent,
        parameters=json.loads(task.parameters) if task.parameters else {},
        result=json.loads(task.result) if task.result else None,
        requires_human=task.requires_human,
    )


def _mark_failed_after_exception(db: Session, task_id: int, in_progress_status: str | None, message: str) -> None:
    """Record a failed run without claiming that nothing happened."""
    db.rollback()
    db.expire_all()
    task = db.query(Task).filter(Task.id == task_id).first()
    if task is None:
        return
    should_fail = (
        task.status == in_progress_status if in_progress_status else task.status not in _SETTLED_STATUSES
    )
    if should_fail:
        task.status = "FAILED"
        task.result = json.dumps({"message": message})
        db.commit()
    if task.status in _SETTLED_STATUSES:
        clear_task_sensitive_values(db, task_id)


@router.get("/health")
def health_check():
    return {"status": "ok"}

@router.post("/validate_provider")
def validate_provider(req: ProviderValidationRequest):
    if not req.provider:
        raise HTTPException(status_code=400, detail="Provider not selected")
    if not req.api_key:
        raise HTTPException(status_code=400, detail="API key is required")
    if req.provider not in {"OpenAI", "Groq"}:
        raise HTTPException(status_code=400, detail="Unsupported provider")
    provider_key = req.api_key.strip()
    if not is_valid_key(provider_key):
        raise HTTPException(status_code=400, detail="A valid provider API key is required.")

    try:
        from langchain_openai import ChatOpenAI

        if req.provider == "OpenAI":
            llm = ChatOpenAI(model=settings.OPENAI_MODEL, api_key=provider_key, max_retries=0, timeout=settings.LLM_TIMEOUT_SECONDS)
            llm.invoke("Hello")
            return {"message": "OpenAI connected successfully.", "model": settings.OPENAI_MODEL}
        elif req.provider == "Groq":
            llm = ChatOpenAI(
                model=settings.GROQ_MODEL,
                api_key=provider_key,
                base_url="https://api.groq.com/openai/v1",
                max_retries=0,
                timeout=settings.LLM_TIMEOUT_SECONDS,
            )
            llm.invoke("Hello")
            return {"message": "Groq connected successfully.", "model": settings.GROQ_MODEL}
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(status_code=401, detail="Provider connection failed; verify the provider and key.")

@router.post("/tasks", response_model=TaskResponse)
def create_task(req: TaskRequest, request: Request, db: Session = Depends(get_db), idempotency_key: str | None = Header(default=None, alias="Idempotency-Key")):
    req_text = req.get_request_text().strip()
    if not req_text:
        raise HTTPException(status_code=422, detail="Request text must not be empty.")
    if len(req_text) > 4000:
        raise HTTPException(status_code=422, detail="Request text must be at most 4000 characters.")
    if req.provider not in {"OpenAI", "Groq"}:
        raise HTTPException(status_code=422, detail="Provider must be OpenAI or Groq.")

    provider_key = req.api_key.strip() if isinstance(req.api_key, str) else None
    if req.api_key is not None and not is_valid_key(provider_key or ""):
        raise HTTPException(status_code=422, detail="A valid provider API key is required.")
    active_key = provider_key or server_api_key(req.provider)
    if not is_valid_key(active_key) and not settings.ALLOW_OFFLINE_MODE:
        raise HTTPException(
            status_code=503,
            detail="A provider API key is required; deterministic offline mode is disabled.",
        )

    actor_id = getattr(request.state, "actor_id", "operator")
    request_hash = hashlib.sha256(
        json.dumps({"request": req_text, "provider": req.provider, "actor_id": actor_id}, sort_keys=True).encode("utf-8")
    ).hexdigest()
    if idempotency_key is not None:
        idempotency_key = idempotency_key.strip()
        if not re.fullmatch(r"[A-Za-z0-9._:-]{8,128}", idempotency_key):
            raise HTTPException(status_code=422, detail="Idempotency-Key must be 8-128 safe ASCII characters.")
        existing = db.query(IdempotencyRecord).filter(IdempotencyRecord.key == idempotency_key).first()
        if existing:
            if existing.request_hash != request_hash:
                raise HTTPException(status_code=409, detail="Idempotency-Key was already used for a different request.")
            existing_task = db.query(Task).filter(Task.id == existing.task_id).first()
            if existing_task is None:
                raise HTTPException(status_code=409, detail="Idempotency record is incomplete; inspect task recovery logs.")
            _assert_task_access(db, existing_task.id, request)
            return _task_response(existing_task)

    task = Task(user_request=redact_sensitive_text(req_text), status="PENDING")
    db.add(task)
    try:
        db.flush()
        # Always record the creator: ownership scoping and the separate-approver
        # rule both depend on it.
        db.add(TaskOwner(task_id=task.id, owner_id=actor_id))
        if idempotency_key is not None:
            db.add(IdempotencyRecord(key=idempotency_key, request_hash=request_hash, task_id=task.id))
        db.commit()
    except IntegrityError:
        db.rollback()
        if idempotency_key is not None:
            existing = db.query(IdempotencyRecord).filter(IdempotencyRecord.key == idempotency_key).first()
            if existing and existing.request_hash == request_hash:
                existing_task = db.query(Task).filter(Task.id == existing.task_id).first()
                if existing_task is not None:
                    _assert_task_access(db, existing_task.id, request)
                    return _task_response(existing_task)
            if existing:
                raise HTTPException(status_code=409, detail="Idempotency-Key was already used for a different request.")
        raise
    db.refresh(task)
    log_audit(db, task.id, "TASK_CREATED", "SUCCESS", f"created by {actor_id}")

    # Block high-confidence PII before it enters a checkpoint or model prompt.
    if contains_sensitive_pii(req_text):
        result = {
            "message": "Security Guardrail Triggered: Request contains sensitive PII (Credit Card or SSN)."
        }
        task.status = "FAILED"
        task.result = json.dumps(result)
        db.commit()
        log_audit(db, task.id, "GUARDRAIL_CHECK", "FAILED", "Sensitive PII detected before checkpointing")
        return TaskResponse(
            task_id=task.id,
            status=task.status,
            intent=None,
            selected_tool=None,
            parameters={},
            result=result,
            requires_human=None,
        )

    # The graph runs synchronously so the response carries the outcome (or the
    # WAITING_FOR_APPROVAL pause) without the client polling.
    state: AgentState = {
        "task_id": task.id,
        "user_request": redact_sensitive_text(req_text),
        "provider": req.provider,
        "intent": None,
        "parameters": None,
        "validation_result": None,
        "validation_message": None,
        "selected_tool": None,
        "tool_result": None,
        "status": "PENDING",
        "retry_count": 0,
        "requires_human": None,
        "final_response": None
    }

    set_runtime_api_key(task.id, provider_key)
    set_runtime_request(task.id, req_text)
    set_runtime_deadline(task.id, settings.TASK_DEADLINE_SECONDS)
    try:
        result_state = agent_app.invoke(
            state, config={"configurable": {"thread_id": str(task.id)}}
        )
    except Exception as exc:
        logger.exception("Agent workflow failed for task %s", task.id)
        # A tool may already have committed before the failure, so do not
        # claim that nothing happened; direct the operator to the audit log.
        _mark_failed_after_exception(
            db,
            task.id,
            None,
            "Task processing failed unexpectedly. Inspect the audit log before retrying; "
            "an operation may already have been applied.",
        )
        raise HTTPException(
            status_code=500,
            detail="Task processing failed; inspect task status and audit log.",
        ) from exc
    finally:
        clear_runtime_api_key(task.id)
        clear_runtime_request(task.id)

    db.commit()
    db.refresh(task)

    res = {}
    if task.result:
        res = json.loads(task.result)
        if "message" not in res and result_state.get("final_response"):
            res["message"] = result_state.get("final_response")
    if not res and result_state.get("final_response"):
        res = {"message": result_state.get("final_response")}

    params = json.loads(task.parameters) if task.parameters else {}
    return TaskResponse(
        task_id=task.id,
        status=task.status,
        intent=task.intent,
        selected_tool=result_state.get("selected_tool"),
        parameters=params,
        result=res,
        requires_human=task.requires_human
    )

@router.get("/tasks", response_model=list[TaskListResponse])
def get_tasks(
    request: Request,
    db: Session = Depends(get_db),
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
):
    query = db.query(Task)
    if getattr(request.state, "enforce_task_ownership", False) and not _is_admin(request):
        query = query.join(TaskOwner, TaskOwner.task_id == Task.id).filter(TaskOwner.owner_id == request.state.actor_id)
    tasks = query.order_by(Task.id.desc()).offset(offset).limit(limit).all()
    return [TaskListResponse(id=t.id, request=t.user_request or "", intent=t.intent, status=t.status) for t in tasks]

@router.get("/tasks/{task_id}", response_model=TaskResponse)
def get_task(task_id: int, request: Request, db: Session = Depends(get_db)):
    task = db.query(Task).filter(Task.id == task_id).first()
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")
    _assert_task_access(db, task_id, request)
    return _task_response(task)

@router.get("/tasks/{task_id}/logs")
@router.get("/tasks/{task_id}/audit")
def get_task_logs(task_id: int, request: Request, db: Session = Depends(get_db)):
    _assert_task_access(db, task_id, request)
    logs = db.query(AuditLog).filter(AuditLog.task_id == task_id).order_by(AuditLog.id.asc()).all()
    return [
        {
            "action": l.action,
            "status": l.status,
            "details": l.details,
            "created_at": l.created_at.isoformat() if l.created_at else None
        }
        for l in logs
    ]

@router.post("/tasks/{task_id}/approve")
def approve_task(task_id: int, request: Request, req: ApprovalRequest | None = None, db: Session = Depends(get_db)):
    if db.query(Task.id).filter(Task.id == task_id).first() is None:
        raise HTTPException(status_code=404, detail="Task not found")
    _assert_can_approve(db, task_id, request)
    if req and req.api_key and not is_valid_key(req.api_key.strip()):
        raise HTTPException(status_code=422, detail="A valid provider API key is required.")

    # Atomically claim the waiting task so concurrent/double approvals cannot
    # resume the same checkpoint and execute the side effect twice.
    claimed = (
        db.query(Task)
        .filter(Task.id == task_id, Task.status == "WAITING_FOR_APPROVAL")
        .update({Task.status: "APPROVAL_IN_PROGRESS"}, synchronize_session=False)
    )
    db.commit()
    if claimed != 1:
        raise HTTPException(status_code=409, detail="Task is not waiting for approval or has already been handled")
    log_audit(db, task_id, "APPROVAL_DECISION", "SUCCESS", f"approved by {request.state.actor_id}")
    try:
        if req and req.api_key:
            # The initial request clears process-local credentials after pausing.
            # Restore the user-supplied key only for this resume, never checkpoint it.
            set_runtime_api_key(task_id, req.api_key.strip())
        agent_app.invoke(
            Command(resume="approved"),
            config={"configurable": {"thread_id": str(task_id)}},
        )
    except Exception as exc:
        logger.exception("Approval resumption failed for task %s", task_id)
        # Do not reset to WAITING: the operation may already have committed.
        _mark_failed_after_exception(
            db, task_id, "APPROVAL_IN_PROGRESS",
            "Approval resumption failed. Inspect the audit log before manual recovery.",
        )
        raise HTTPException(status_code=500, detail="Approval processing failed; inspect task status and audit log.") from exc
    finally:
        clear_runtime_api_key(task_id)
    db.expire_all()
    task = db.query(Task).filter(Task.id == task_id).first()
    if task is None:
        raise HTTPException(status_code=404, detail="Task not found")
    return _task_response(task)


@router.post("/tasks/{task_id}/reject")
def reject_task(task_id: int, request: Request, db: Session = Depends(get_db)):
    # The creator may withdraw their own request and admins may reject any task;
    # rejecting has no side effect, so it does not need a separate identity.
    if db.query(Task.id).filter(Task.id == task_id).first() is None:
        raise HTTPException(status_code=404, detail="Task not found")
    _assert_task_access(db, task_id, request)
    # Same atomic claim as approval; each task can receive only one decision.
    claimed = (
        db.query(Task)
        .filter(Task.id == task_id, Task.status == "WAITING_FOR_APPROVAL")
        .update({Task.status: "REJECTION_IN_PROGRESS"}, synchronize_session=False)
    )
    db.commit()
    if claimed != 1:
        raise HTTPException(status_code=409, detail="Task is not waiting for approval or has already been handled")
    log_audit(db, task_id, "APPROVAL_DECISION", "SUCCESS", f"rejected by {request.state.actor_id}")
    try:
        agent_app.invoke(
            Command(resume="rejected"),
            config={"configurable": {"thread_id": str(task_id)}},
        )
    except Exception as exc:
        logger.exception("Rejection resumption failed for task %s", task_id)
        _mark_failed_after_exception(
            db, task_id, "REJECTION_IN_PROGRESS", "Rejection resumption failed; inspect the audit log.",
        )
        raise HTTPException(status_code=500, detail="Rejection processing failed; inspect task status and audit log.") from exc
    db.expire_all()
    task = db.query(Task).filter(Task.id == task_id).first()
    if task is None:
        raise HTTPException(status_code=404, detail="Task not found")
    return _task_response(task)


@router.get('/database')
def get_database_state(
    request: Request,
    db: Session = Depends(get_db),
    limit: int = Query(default=100, ge=1, le=500),
):
    if getattr(request.state, "enforce_task_ownership", False) and not _is_admin(request):
        raise HTTPException(status_code=403, detail="Database explorer requires an admin API identity.")
    from app.models.database_models import Customer, Order, SupportTicket, Notification

    def newest(model):
        return db.query(model).order_by(model.id.desc()).limit(limit).all()

    customers = newest(Customer)
    orders = newest(Order)
    tickets = newest(SupportTicket)
    notifications = newest(Notification)
    return {
        # Totals cover every row; each list holds at most `limit` newest rows.
        'counts': {
            'customers': db.query(func.count(Customer.id)).scalar(),
            'orders': db.query(func.count(Order.id)).scalar(),
            'tickets': db.query(func.count(SupportTicket.id)).scalar(),
            'notifications': db.query(func.count(Notification.id)).scalar(),
        },
        'limit': limit,
        'customers': [{'id': c.id, 'name': c.name} for c in customers],
        'orders': [{'id': o.id, 'customer_id': o.customer_id, 'status': o.status} for o in orders],
        # Ticket issue text can contain user-provided personal data; redact common
        # identifiers before exposing it in the explorer.
        'tickets': [
            {
                'id': t.id,
                'customer_id': t.customer_id,
                'issue': redact_sensitive_text(t.issue or ""),
                'priority': t.priority,
                'status': t.status,
            }
            for t in tickets
        ],
        # Do not expose customer emails or notification bodies in the explorer.
        'notifications': [{'id': n.id, 'customer_id': n.customer_id, 'status': n.status} for n in notifications]
    }
