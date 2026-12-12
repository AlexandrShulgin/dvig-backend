FROM docker.io/astral/uv:0.12.3 AS uv

FROM alpine:3.22 AS geoipupdate

ARG GEOIPUPDATE_VERSION=7.1.1
ARG TARGETARCH

RUN apk add --no-cache ca-certificates tar wget \
    && case "${TARGETARCH:-$(uname -m)}" in \
        amd64|x86_64) GEOIPUPDATE_ARCH=amd64 ;; \
        arm64|aarch64) GEOIPUPDATE_ARCH=arm64 ;; \
        *) echo "Unsupported architecture: ${TARGETARCH:-$(uname -m)}" >&2; exit 1 ;; \
    esac \
    && wget -nv -O /tmp/geoipupdate.tar.gz \
        "https://github.com/maxmind/geoipupdate/releases/download/v${GEOIPUPDATE_VERSION}/geoipupdate_${GEOIPUPDATE_VERSION}_linux_${GEOIPUPDATE_ARCH}.tar.gz" \
    && mkdir -p /tmp/geoipupdate \
    && tar -xzf /tmp/geoipupdate.tar.gz -C /tmp/geoipupdate --strip-components=1 \
    && install -m 0755 /tmp/geoipupdate/geoipupdate /usr/local/bin/geoipupdate


FROM python:3.14-slim AS builder-base

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONFAULTHANDLER=1 \
    PYTHONHASHSEED=random \
    UV_LINK_MODE=copy \
    UV_PROJECT_ENVIRONMENT=/opt/venv \
    UV_PYTHON_DOWNLOADS=0 \
    PATH="/opt/venv/bin:$PATH"

WORKDIR /app

COPY --from=uv /uv /uvx /bin/

RUN --mount=type=cache,id=apt-cache-builder,target=/var/cache/apt,sharing=locked \
    --mount=type=cache,id=apt-lists-builder,target=/var/lib/apt/lists,sharing=locked \
    apt-get update \
    && apt-get install -y --no-install-recommends \
        build-essential \
        libpq-dev

COPY pyproject.toml uv.lock ./

FROM builder-base AS deps-prod

ENV UV_COMPILE_BYTECODE=1

RUN --mount=type=cache,id=uv-cache,target=/root/.cache/uv,sharing=locked \
    uv sync --frozen --no-dev --no-install-project


FROM builder-base AS deps-dev

RUN --mount=type=cache,id=uv-cache,target=/root/.cache/uv,sharing=locked \
    uv sync --frozen --no-install-project


FROM python:3.14-slim AS runtime-base

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONFAULTHANDLER=1 \
    PYTHONHASHSEED=random \
    PATH="/opt/venv/bin:$PATH"

WORKDIR /app

RUN --mount=type=cache,id=apt-cache-runtime,target=/var/cache/apt,sharing=locked \
    --mount=type=cache,id=apt-lists-runtime,target=/var/lib/apt/lists,sharing=locked \
    apt-get update \
    && apt-get install -y --no-install-recommends \
        ca-certificates \
        curl \
        gnupg \
        lsb-release \
    && curl -fsSL -o /tmp/postgresql.asc https://www.postgresql.org/media/keys/ACCC4CF8.asc \
    && gpg --dearmor -o /usr/share/keyrings/postgresql-archive-keyring.gpg /tmp/postgresql.asc \
    && rm /tmp/postgresql.asc \
    && echo "deb [signed-by=/usr/share/keyrings/postgresql-archive-keyring.gpg] http://apt.postgresql.org/pub/repos/apt $(lsb_release -cs)-pgdg main" \
        > /etc/apt/sources.list.d/pgdg.list \
    && apt-get update \
    && apt-get install -y --no-install-recommends \
        ffmpeg \
        gettext \
        libpq5 \
        gdal-bin \
        postgresql-client-18 \
    && apt-get purge -y --auto-remove \
        curl \
        gnupg \
        lsb-release \
    && mkdir -p \
        /app \
        /app/scripts \
        /docker \
        /var/log/dvig \
        /app/staticfiles \
        /app/media \
        /app/.cache/geoip \
    && useradd --create-home --shell /usr/sbin/nologin appuser \
    && rm -rf \
        /usr/share/doc/* \
        /usr/share/man/* \
        /usr/share/locale/* \
        /usr/share/groff/* \
        /usr/share/info/* \
        /usr/share/lintian/* \
        /var/cache/debconf/* \
        /var/log/*.log

COPY --from=geoipupdate /usr/local/bin/geoipupdate /usr/local/bin/geoipupdate

EXPOSE 8000 8001 5555


FROM runtime-base AS prod

COPY --from=deps-prod --chown=appuser:appuser /opt/venv /opt/venv

COPY --chown=appuser:appuser app /app
COPY --chown=appuser:appuser docker /docker
COPY --chown=appuser:appuser scripts/wait_for_db.py /app/scripts/wait_for_db.py

RUN chown -R appuser:appuser \
        /var/log/dvig \
        /app/staticfiles \
        /app/media \
        /app/.cache

USER appuser

CMD ["sh", "/docker/run-gunicorn.sh"]


FROM runtime-base AS dev

COPY --from=deps-dev --chown=appuser:appuser /opt/venv /opt/venv

COPY --chown=appuser:appuser app /app
COPY --chown=appuser:appuser docker /docker
COPY --chown=appuser:appuser scripts /app/scripts
COPY --chown=appuser:appuser tests /tests
COPY --chown=appuser:appuser loadtests /loadtests
COPY --chown=appuser:appuser pyproject.toml /pyproject.toml

RUN chown -R appuser:appuser \
        /var/log/dvig \
        /app/staticfiles \
        /app/media \
        /app/.cache

USER appuser

CMD ["sh", "/docker/run-gunicorn.sh"]
