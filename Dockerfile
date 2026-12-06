# Stage 1: Build React dashboard
FROM node:22-alpine AS ui-builder
WORKDIR /app/dashboard
COPY dashboard/package.json dashboard/package-lock.json ./
RUN npm ci --ignore-scripts
COPY dashboard/ ./
RUN npm run build

# Stage 2: Lean Python runtime
FROM python:3.12-slim
WORKDIR /app
COPY --from=ghcr.io/astral-sh/uv:0.6.14 /uv /usr/local/bin/uv
COPY pyproject.toml uv.lock README.md LICENSE ./
COPY backend/ ./backend/
COPY --from=ui-builder /app/dashboard/dist ./dashboard/dist
RUN uv sync --frozen --no-dev \
    && groupadd --system splitch \
    && useradd --system --gid splitch --create-home splitch \
    && mkdir -p /data/state /data/skills /data/mcp_servers /data/models \
    && chown -R splitch:splitch /app /data

ENV SPLITCH_DATA_DIR=/data/state \
    SPLITCH_SKILLS_DIR=/data/skills \
    SPLITCH_MCP_SCRIPTS_DIR=/data/mcp_servers \
    SPLITCH_STORAGE_PATH=/data/models

USER splitch
EXPOSE 8080 8090
HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD python3 -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/api/auth/status', timeout=3)" || exit 1
ENTRYPOINT ["uv", "run", "--no-sync", "splitch"]
CMD ["router", "--host", "0.0.0.0", "--port", "8080"]
