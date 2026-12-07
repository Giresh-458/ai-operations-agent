"""Single definition of how knowledge articles are embedded.

Seeding and backfilling must embed the same text, or stored vectors are not
comparable with each other.
"""
from langchain_openai import OpenAIEmbeddings
from app.config import settings

EMBEDDING_DIMENSIONS = 1536


def article_embedding_text(title: str | None, content: str | None) -> str:
    return f"{title or ''}\n{content or ''}".strip()


def build_embedder(api_key: str) -> OpenAIEmbeddings:
    return OpenAIEmbeddings(
        api_key=api_key,
        max_retries=settings.LLM_MAX_RETRIES,
        request_timeout=settings.LLM_TIMEOUT_SECONDS,
    )
