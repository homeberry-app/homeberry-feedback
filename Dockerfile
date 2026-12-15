FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY service.py enrollment.py apple-app-attest-root.pem entrypoint.sh ./
RUN chmod 0755 /app/entrypoint.sh \
    && mkdir -p /data /run/feedback \
    && chmod 0700 /data /run/feedback

ENV PORT=8796
EXPOSE 8796

ENTRYPOINT ["/app/entrypoint.sh"]
