FROM hub.aiursoft.com/aiursoft/internalimages/anduinos-internal:latest

RUN apt-get update && apt-get install -y --no-install-recommends \
      python3 python3-venv ffmpeg ca-certificates \
    && python3 -m venv /opt/venv \
    && /opt/venv/bin/pip install --no-cache-dir --upgrade pip \
    && /opt/venv/bin/pip install --no-cache-dir aioesphomeapi webrtcvad-wheels aiohttp \
    && rm -rf /var/lib/apt/lists/*

ENV PATH="/opt/venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    HTTP_HOST=0.0.0.0 \
    HTTP_PORT=10401

RUN install -d -m 0755 /app
WORKDIR /app
COPY --chmod=644 gateway.py ./

USER 1654:1654
EXPOSE 10401

HEALTHCHECK --interval=30s --timeout=10s --start-period=15s --retries=3 \
  CMD ["python3", "gateway.py", "--healthcheck"]

ENTRYPOINT ["python3", "gateway.py"]
