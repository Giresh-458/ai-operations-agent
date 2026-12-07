"""Generate OpenAI embeddings for knowledge articles.

Run explicitly after setting OPENAI_API_KEY; this makes API calls and may incur cost.
By default only articles without a vector are embedded. Pass --all to re-embed every
article, for example to replace vectors created before the embedding text was unified.
"""
import argparse
import os
import sys

sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.config import settings
from app.database import SessionLocal
from app.embeddings import EMBEDDING_DIMENSIONS, article_embedding_text, build_embedder
from app.models.database_models import KnowledgeArticle
from app.agent.nodes import is_valid_key


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Generate OpenAI embeddings for knowledge articles.")
    parser.add_argument("--all", action="store_true", help="re-embed every article, not only those without a vector")
    args = parser.parse_args(argv)

    if not is_valid_key(settings.OPENAI_API_KEY):
        print("OPENAI_API_KEY is required to backfill semantic embeddings.", file=sys.stderr)
        return 2
    db = SessionLocal()
    try:
        query = db.query(KnowledgeArticle)
        if not args.all:
            query = query.filter(KnowledgeArticle.embedding.is_(None))
        articles = query.order_by(KnowledgeArticle.id).all()
        if not articles:
            print("No knowledge articles need embeddings.")
            return 0
        embedder = build_embedder(settings.OPENAI_API_KEY)
        vectors = embedder.embed_documents([article_embedding_text(row.title, row.content) for row in articles])
        if any(len(vector) != EMBEDDING_DIMENSIONS for vector in vectors):
            raise ValueError("Embedding model returned an unexpected vector dimension; no rows were updated.")
        for article, vector in zip(articles, vectors):
            article.embedding = vector
        db.commit()
        print(f"Embedded {len(articles)} knowledge articles.")
        return 0
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


if __name__ == "__main__":
    raise SystemExit(main())
