FROM ghcr.io/astral-sh/uv:python3.13-bookworm-slim

WORKDIR /app
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy

COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-dev --no-install-project
COPY README.md LICENSE ./
COPY src ./src
RUN uv sync --locked --no-dev

# Run as an unprivileged user that owns only the data directory.
RUN useradd --system --uid 10001 --no-create-home --shell /usr/sbin/nologin relay \
    && mkdir -p /data && chown relay:relay /data && chmod 700 /data
USER relay

ENV ETR_DB_PATH=/data/relay.db
VOLUME /data
EXPOSE 8795 8796
CMD ["/app/.venv/bin/etranslation-relay"]
