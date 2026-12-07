# Pinned to an exact Python and Debian release; Dependabot proposes updates.
FROM python:3.11.18-slim-trixie

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PYTHONPATH=/app

WORKDIR /app

# Apply Debian security updates published after the base image was built.
RUN apt-get update \
    && apt-get upgrade -y --no-install-recommends \
    && rm -rf /var/lib/apt/lists/*

# The base image's pip and setuptools (which vendors wheel and jaraco.context)
# lag behind their security fixes.
RUN pip install --no-cache-dir --upgrade pip==26.3 setuptools==84.2.1

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Run as an unprivileged user; a home directory is required for Streamlit's config.
RUN useradd --create-home --uid 10001 appuser

COPY --chown=appuser:appuser . .

USER appuser

EXPOSE 8080 8501
CMD ["python", "-m", "app.main"]
