FROM python:3.13-slim-bookworm
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    BOARD_DB=/data/board.sqlite3 \
    BOARD_HOST=0.0.0.0 \
    BOARD_PORT=8765

WORKDIR /app
RUN groupadd --gid 10001 board \
    && useradd --uid 10001 --gid 10001 --no-create-home --shell /usr/sbin/nologin board \
    && mkdir -p /data \
    && chown board:board /data
COPY --chown=10001:10001 board ./board
COPY --chown=10001:10001 web ./web
COPY --chown=10001:10001 boardctl.py LICENSE VERSION ./
COPY --chown=10001:10001 scripts/restore_db.py scripts/supervisor.py scripts/run_board.py ./scripts/

USER 10001:10001
VOLUME ["/data"]
EXPOSE 8765
HEALTHCHECK --interval=10s --timeout=3s --start-period=10s --retries=5 CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8765/health', timeout=2).close()"]
CMD ["python", "scripts/run_board.py"]
