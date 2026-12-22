FROM hub.aiursoft.com/aiursoft/internalimages/anduinos-internal:latest

RUN apt-get update && apt-get install -y --no-install-recommends \
      python3 python3-venv ffmpeg ca-certificates curl bzip2 tar \
    && python3 -m venv /opt/venv \
    && /opt/venv/bin/pip install --no-cache-dir --upgrade pip \
    && /opt/venv/bin/pip install --no-cache-dir sherpa-onnx numpy edge-tts \
    && install -d -m 0755 /opt/matcha-tts \
    && curl -fsSL "https://github.com/k2-fsa/sherpa-onnx/releases/download/tts-models/matcha-icefall-zh-en.tar.bz2" \
       | tar -xj -C /opt/matcha-tts \
    && curl -fsSL -o /opt/matcha-tts/vocos-16khz-univ.onnx \
       "https://github.com/k2-fsa/sherpa-onnx/releases/download/vocoder-models/vocos-16khz-univ.onnx" \
    && chmod -R a+rX /opt/matcha-tts \
    && apt-get purge -y bzip2 \
    && rm -rf /var/lib/apt/lists/*

ENV PATH="/opt/venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    LOCAL_TTS_MODEL_DIR=/opt/matcha-tts/matcha-icefall-zh-en \
    LOCAL_TTS_VOCODER=/opt/matcha-tts/vocos-16khz-univ.onnx \
    LOCAL_TTS_VOICE_NAME=matcha-zh-en \
    LOCAL_TTS_THREADS=4 \
    LOCAL_TTS_SPEED=1.08 \
    EDGE_TTS_ENABLED=true \
    EDGE_TTS_VOICE_NAME=edge-xiaoyi \
    EDGE_TTS_MS_VOICE=zh-CN-XiaoyiNeural \
    EDGE_TTS_RATE=+6% \
    EDGE_TTS_FIRST_CHUNK_TIMEOUT_SECONDS=4.0 \
    EDGE_TTS_TOTAL_TIMEOUT_SECONDS=10.0 \
    EDGE_TTS_COOLDOWN_SECONDS=14400

RUN install -d -m 0755 /app
WORKDIR /app
COPY --chmod=644 main.py ./

USER 1654:1654
EXPOSE 10400

HEALTHCHECK --interval=30s --timeout=10s --start-period=20s --retries=3 CMD ["python3", "main.py", "--healthcheck"]

ENTRYPOINT ["python3", "main.py"]
