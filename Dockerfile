FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY service.py enrollment.py apple-app-attest-root.pem entrypoint.sh ./
RUN groupadd --system feedback \
    && useradd --system --gid feedback --home-dir /nonexistent --shell /usr/sbin/nologin feedback \
    && chmod 0755 /app/entrypoint.sh \
    && mkdir -p /data /run/feedback \
    && chown feedback:feedback /data /run/feedback \
    && chmod 0700 /data /run/feedback

# Mount persistent storage at /data at runtime (Docker -v / Railway Volumes);
# omit Dockerfile VOLUME because Railway rejects it during validation.
USER feedback

ENV PORT=8796
EXPOSE 8796
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD ["python3", "-c", "import os, urllib.request; urllib.request.urlopen(f'http://127.0.0.1:{os.environ.get(\"PORT\", \"8796\")}/healthz', timeout=3)"]
ENTRYPOINT ["/app/entrypoint.sh"]
