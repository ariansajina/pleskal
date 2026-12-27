FROM node:22-slim AS node-builder

WORKDIR /app
COPY package.json package-lock.json ./
RUN npm ci

COPY static ./static
RUN npm run css:build


# Pinned, so a build only changes when we change it (bumped by Dependabot,
# which reads FROM lines).
FROM ghcr.io/astral-sh/uv:0.14.0 AS uv


FROM python:3.14-slim

# Copy uv binary from official distroless image
COPY --from=uv /uv /uvx /bin/

# Install PostgreSQL client 18 with PGDG repository
RUN apt update && \
    apt install --no-install-recommends -y \
    apt-transport-https \
    ca-certificates \
    curl \
    gnupg \
    lsb-release && \
    echo "deb http://apt.postgresql.org/pub/repos/apt $(lsb_release -cs)-pgdg main" > /etc/apt/sources.list.d/pgdg.list && \
    curl -fsSL https://www.postgresql.org/media/keys/ACCC4CF8.asc | gpg --dearmor -o /etc/apt/trusted.gpg.d/postgresql.gpg && \
    apt update && \
    apt install --no-install-recommends -y postgresql-client-18 && \
    rm -rf /var/lib/apt/lists/*

# Set working directory
WORKDIR /app

# Enable bytecode compilation
ENV UV_COMPILE_BYTECODE=1

# Copy from the cache instead of linking since it's a mounted volume
ENV UV_LINK_MODE=copy

# Omit development dependencies
ENV UV_NO_DEV=1

# Bake in the Danish → English translation model (~80 MB) used by
# events/translation.py, so the ephemeral cron containers never download it.
# Its own layer before the project copy, so code changes don't re-download it.
COPY scripts/download_translation_model.py scripts/
RUN python scripts/download_translation_model.py /app/models/translate-da_en

# Copy dependency files and install
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-install-project

# Copy project files
COPY . .

# Copy compiled CSS from node-builder
COPY --from=node-builder /app/static/css/output.css ./static/css/output.css

# Install the project itself and collect static files
RUN uv sync --frozen --no-dev && \
    uv run python manage.py collectstatic --noinput

# Ensure the venv is in PATH
ENV PATH="/app/.venv/bin:$PATH"

# Run as an unprivileged user. /app stays owned by root, so the app can't
# rewrite its own code; anything it writes goes to R2, Postgres or /tmp.
RUN useradd --create-home --uid 10001 app
USER app

# 2 processes x 4 threads: requests waiting on I/O (Postgres, R2, Nominatim
# geocoding on event save) no longer block a whole worker. Each thread keeps
# its own persistent DB connection (CONN_MAX_AGE), so up to 8 in total.
CMD ["/bin/bash", "-c", "gunicorn config.wsgi:application --bind 0.0.0.0:$PORT --workers 2 --threads 4"]
