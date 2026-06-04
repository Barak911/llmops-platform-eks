# Multi-stage build. Final image ~700 MB (most of it the embedding model weights).
# Smaller than vLLM's ~9 GB but still hefty because of torch — that's the cost of
# CPU-side embeddings. Optimizing further would mean ONNX-converting the model.

FROM python:3.12-slim AS builder

WORKDIR /build

RUN pip install --no-cache-dir uv

COPY pyproject.toml ./
COPY src/ ./src/

# Install into a venv we can copy whole.
RUN uv venv /opt/venv && \
    VIRTUAL_ENV=/opt/venv uv pip install --no-cache .


FROM python:3.12-slim

# Non-root user (the *-non_root pattern we already learned from LiteLLM)
RUN groupadd --gid 1000 app && \
    useradd --uid 1000 --gid app --shell /bin/bash --create-home app

# Runtime libs only — no compiler chain
RUN apt-get update && \
    apt-get install -y --no-install-recommends ca-certificates && \
    apt-get clean && \
    rm -rf /var/lib/apt/lists/*

COPY --from=builder /opt/venv /opt/venv
COPY --chown=app:app src/ /app/src/

ENV PATH="/opt/venv/bin:$PATH" \
    PYTHONPATH="/app/src" \
    PYTHONUNBUFFERED=1 \
    # Pre-download model weights at build time so the first request isn't slow.
    # Override at runtime via PROXY_EMBEDDING_MODEL if needed.
    HF_HOME=/home/app/.cache/huggingface

USER app
WORKDIR /app

# Pre-pull the default embedding model into the image layer so cold starts
# don't need network access. Retry: unauthenticated HF pulls get rate-limited
# (HTTP 429) on shared CI runners.
RUN for i in 1 2 3 4 5; do \
      python -c "from sentence_transformers import SentenceTransformer; SentenceTransformer('sentence-transformers/all-MiniLM-L6-v2')" && break; \
      echo "model pull attempt $i failed, retrying in 20s..."; sleep 20; \
    done

EXPOSE 8080

ENTRYPOINT ["uvicorn", "semantic_cache_proxy.main:app", "--host", "0.0.0.0", "--port", "8080"]
