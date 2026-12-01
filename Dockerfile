FROM python:3.12-slim

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY service.py enrollment.py apple-app-attest-root.pem entrypoint.sh ./
RUN chmod +x /app/entrypoint.sh && mkdir -p /data

ENV PORT=8796
EXPOSE 8796
ENTRYPOINT ["/app/entrypoint.sh"]
