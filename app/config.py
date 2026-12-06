import os
from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

class Settings(BaseSettings):
    OPENAI_API_KEY: str = os.getenv("OPENAI_API_KEY", "")
    OPENAI_MODEL: str = os.getenv("OPENAI_MODEL", "gpt-4o-mini")
    GROQ_MODEL: str = os.getenv("GROQ_MODEL", "openai/gpt-oss-120b")
    LANGCHAIN_TRACING_V2: str = os.getenv("LANGCHAIN_TRACING_V2", "false")
    LANGCHAIN_API_KEY: str = os.getenv("LANGCHAIN_API_KEY", "")
    LANGCHAIN_PROJECT: str = os.getenv("LANGCHAIN_PROJECT", "AIOpsAgent")
    DATABASE_URL: str = os.getenv(
        "DATABASE_URL",
        "postgresql://postgres:postgres@localhost:5432/operations_agent"
    )
    MAX_RETRIES: int = int(os.getenv("MAX_RETRIES", "2"))
    # Deterministic mock execution is for local tests only; keep it off by default.
    ALLOW_OFFLINE_MODE: bool = os.getenv("ALLOW_OFFLINE_MODE", "false").lower() in {"1", "true", "yes"}
    API_ACCESS_TOKEN: str = os.getenv("API_ACCESS_TOKEN", "")
    # Optional JSON object mapping bearer tokens to user IDs or {user_id, role} records.
    API_ACCESS_TOKENS: str = os.getenv("API_ACCESS_TOKENS", "")
    CORS_ORIGINS: str = os.getenv("CORS_ORIGINS", "http://localhost:8501,http://127.0.0.1:8501")
    LOG_LEVEL: str = "INFO"
    # Bound every provider call so a slow upstream cannot hold a request thread indefinitely.
    LLM_TIMEOUT_SECONDS: float = Field(default=30.0, gt=0)
    LLM_MAX_RETRIES: int = Field(default=1, ge=0)
    # SQLAlchemy pool for application sessions (PostgreSQL only).
    DB_POOL_SIZE: int = Field(default=5, ge=1)
    DB_MAX_OVERFLOW: int = Field(default=10, ge=0)
    # psycopg pool backing the LangGraph checkpointer (PostgreSQL only).
    CHECKPOINT_POOL_MAX_SIZE: int = Field(default=4, ge=1)

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

settings = Settings()
