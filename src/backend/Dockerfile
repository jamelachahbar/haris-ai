# Multi-stage build for optimized container image
# Stage 1: Builder - Install dependencies
FROM cgr.dev/chainguard/wolfi-base:latest AS base

RUN apk upgrade --no-cache && apk add --no-cache \
    python-3.12 \
    bash \
    ffmpeg \
    unixodbc \
    libstdc++ \
    libgcc \
    libgomp \
    openssl-3.6-libcrypto \
    openssl-3.6-libssl

RUN python3.12 -c "import ctypes, sqlite3, ssl; ctypes.CDLL('libodbc.so.2')" && ffmpeg -version

FROM base AS builder

# Install uv for fast package installation (pinned to avoid breaking changes)
COPY --from=ghcr.io/astral-sh/uv:0.11.13 /uv /usr/local/bin/uv

# Install build dependencies
RUN apk add --no-cache build-base python-3.12-dev unixodbc-dev

# Set working directory for build
WORKDIR /build

# Copy project files for installation
COPY pyproject.toml uv.lock ./

ENV UV_PROJECT_ENVIRONMENT=/opt/venv
RUN uv sync --python python3.12 --frozen --no-dev --no-install-project

COPY . ./

RUN python3.12 verify_packaged_skills.py

# Stage 2: Runtime - Minimal final image
FROM base AS runtime

ENV PATH="/opt/venv/bin:$PATH"
ENV PYTHONUNBUFFERED=1
ENV PYTHONDONTWRITEBYTECODE=1
ENV MPLCONFIGDIR=/tmp/matplotlib
ENV XDG_CACHE_HOME=/tmp/.cache

# Copy the virtual environment from builder
COPY --from=builder /opt/venv /opt/venv

# Copy application code
WORKDIR /app
COPY --from=builder --chown=65534:65534 /build/ /app/

# Create static and private export directories with proper permissions
RUN mkdir -p /app/static /app/private/downloads /tmp/matplotlib /tmp/.cache /tmp/.haris && \
    chown -R 65534:65534 /app/static /app/private /tmp/matplotlib /tmp/.cache /tmp/.haris

# Run as non-root user for security
USER 65534:65534

EXPOSE 8000

# Use exec form for proper signal handling
CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000"]