from sqlalchemy import BigInteger, Column, Integer, String, DateTime, ForeignKey, Text
from sqlalchemy.sql import func
from pgvector.sqlalchemy import Vector
from app.database import Base

class KnowledgeArticle(Base):
    __tablename__ = "knowledge_articles"
    id = Column(Integer, primary_key=True, index=True)
    title = Column(String)
    content = Column(Text)
    embedding = Column(Vector(1536))
    created_at = Column(DateTime(timezone=True), server_default=func.now())

class Customer(Base):
    __tablename__ = "customers"
    id = Column(Integer, primary_key=True, index=True)
    name = Column(String, index=True)
    email = Column(String, unique=True, index=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

class Order(Base):
    __tablename__ = "orders"
    id = Column(Integer, primary_key=True, index=True)
    customer_id = Column(Integer, ForeignKey("customers.id"))
    status = Column(String)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

class SupportTicket(Base):
    __tablename__ = "support_tickets"
    id = Column(Integer, primary_key=True, index=True)
    customer_id = Column(Integer, ForeignKey("customers.id"))
    issue = Column(Text)
    priority = Column(String)
    status = Column(String, default="OPEN")
    created_at = Column(DateTime(timezone=True), server_default=func.now())

class Notification(Base):
    __tablename__ = "notifications"
    id = Column(Integer, primary_key=True, index=True)
    customer_id = Column(Integer, ForeignKey("customers.id"))
    message = Column(Text)
    status = Column(String, default="SENT")
    created_at = Column(DateTime(timezone=True), server_default=func.now())

class Task(Base):
    __tablename__ = "tasks"
    id = Column(Integer, primary_key=True, index=True)
    user_request = Column(Text)
    intent = Column(String, nullable=True)
    parameters = Column(Text, nullable=True)
    status = Column(String, default="PENDING")
    result = Column(Text, nullable=True)
    retry_count = Column(Integer, default=0)
    requires_human = Column(String, nullable=True) # e.g. "WAITING", "APPROVED", "REJECTED"
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), onupdate=func.now())

class AuditLog(Base):
    __tablename__ = "audit_logs"
    id = Column(Integer, primary_key=True, index=True)
    task_id = Column(Integer, ForeignKey("tasks.id"))
    action = Column(String)
    status = Column(String)
    details = Column(Text, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())


class IdempotencyRecord(Base):
    """Maps a client idempotency key to one task and request fingerprint."""
    __tablename__ = "idempotency_records"
    key = Column(String(128), primary_key=True)
    request_hash = Column(String(64), nullable=False)
    task_id = Column(Integer, ForeignKey("tasks.id"), nullable=False, unique=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class TaskOwner(Base):
    """Associates a task with the identity that created it when scoped tokens are enabled."""
    __tablename__ = "task_owners"
    task_id = Column(Integer, ForeignKey("tasks.id"), primary_key=True)
    owner_id = Column(String(128), nullable=False, index=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class RateLimitCounter(Base):
    """Requests per identity, bucket and one-minute window, for the shared rate limiter."""
    __tablename__ = "rate_limit_counters"
    identity = Column(String(64), primary_key=True)  # SHA-256 of the actor id
    bucket = Column(String(32), primary_key=True)
    window_start = Column(BigInteger, primary_key=True)  # Unix minute
    count = Column(Integer, nullable=False)


class TaskSensitiveValue(Base):
    """A sensitive parameter (such as a new email address) held only while its task
    waits for a human decision, so an approval can complete in any process.
    Rows are deleted as soon as the task reaches a final state."""
    __tablename__ = "task_sensitive_values"
    task_id = Column(Integer, ForeignKey("tasks.id"), primary_key=True)
    name = Column(String(64), primary_key=True)
    value = Column(Text, nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
