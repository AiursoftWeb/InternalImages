FROM hub.aiursoft.com/aiursoft/internalimages/anduinos-internal:latest
RUN apt-get update && apt-get install -y --no-install-recommends \
      python3 python3-pip ca-certificates curl bzip2 tar \
    && pip3 install --break-system-packages --no-cache-dir sherpa-onnx numpy \
    && install -d -m 0755 /opt/matcha-tts \
    && curl -fsSL "https://github.com/k2-fsa/sherpa-onnx/releases/download/tts-models/matcha-icefall-zh-en.tar.bz2" \
       | tar -xj -C /opt/matcha-tts \
    && curl -fsSL -o /opt/matcha-tts/vocos-16khz-univ.onnx \
       "https://github.com/k2-fsa/sherpa-onnx/releases/download/vocoder-models/vocos-16khz-univ.onnx" \
    && chmod -R a+rX /opt/matcha-tts \
    && apt-get purge -y python3-pip bzip2 \
    && rm -rf /var/lib/apt/lists/*
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    LOCAL_TTS_MODEL_DIR=/opt/matcha-tts/matcha-icefall-zh-en \
    LOCAL_TTS_VOCODER=/opt/matcha-tts/vocos-16khz-univ.onnx \
    LOCAL_TTS_VOICE_NAME=matcha-zh-en \
    LOCAL_TTS_THREADS=4 \
    LOCAL_TTS_SPEED=1.08
RUN install -d -m 0755 /app
WORKDIR /app
COPY --chmod=644 main.py ./
USER 1654:1654
EXPOSE 10400
HEALTHCHECK --interval=30s --timeout=10s --start-period=20s --retries=3 CMD ["python3", "main.py", "--healthcheck"]
ENTRYPOINT ["python3", "main.py"]
