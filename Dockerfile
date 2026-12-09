FROM python:3.12-slim
WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
# Run as an unprivileged user that can write only the data directory (uploads); the code stays root-owned.
RUN useradd --system --uid 10001 --home-dir /nonexistent --shell /usr/sbin/nologin wcg \
    && mkdir -p /app/data/uploads && chown -R wcg:wcg /app/data && chmod -R 700 /app/data
COPY --chown=root:root . .
USER wcg
EXPOSE 8000 8001
# --proxy-headers: take the client IP from the TLS proxy in front (set FORWARDED_ALLOW_IPS to its address).
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--proxy-headers", "--no-server-header"]
