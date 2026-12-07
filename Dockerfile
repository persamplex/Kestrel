FROM debian:trixie-slim AS runtime

RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates chromium novnc python3 python3-venv tini \
    tigervnc-standalone-server tigervnc-tools websockify x11vnc xauth xvfb \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --uid 10001 --create-home --home-dir /data web2api \
    && chmod 0700 /data

ENV PATH="/opt/web2api/bin:$PATH" \
    HOME=/data \
    W2A_CHROME_PATH=/usr/bin/chromium \
    W2A_USER_DATA_DIR=/data/chrome-profile \
    W2A_REQUIRE_API_KEY=1 \
    W2A_LOGIN_WEB_HOST=0.0.0.0 \
    W2A_LOGIN_XVNC=1 \
    KESTREL_JSON_BRIDGE=1 \
    KESTREL_ASYNC_DRIVER_QUEUE=pool \
    PYTHONUNBUFFERED=1 \
    NO_PROXY=127.0.0.1,localhost

WORKDIR /app
COPY pyproject.toml README.md ./
COPY chatgpt_web2api ./chatgpt_web2api
RUN python3 -m venv /opt/web2api && pip install --no-cache-dir .

USER web2api
VOLUME ["/data"]
EXPOSE 8080 6080
HEALTHCHECK --interval=30s --timeout=8s --start-period=60s \
    CMD ["python", "-m", "chatgpt_web2api.container", "health"]
ENTRYPOINT ["/usr/bin/tini", "-g", "--", "python", "-m", "chatgpt_web2api.container"]
