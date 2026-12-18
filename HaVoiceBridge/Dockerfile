FROM hub.aiursoft.com/aiursoft/internalimages/anduinos-internal:latest
RUN apt-get update && apt-get install -y --no-install-recommends python3 python3-websockets ca-certificates \
    && rm -rf /var/lib/apt/lists/*
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
RUN install -d -m 0755 /app
WORKDIR /app
COPY --chmod=644 main.py ./
USER 1654:1654
HEALTHCHECK --interval=30s --timeout=10s --start-period=30s --retries=3 CMD ["python3", "main.py", "--healthcheck"]
ENTRYPOINT ["python3", "main.py"]
