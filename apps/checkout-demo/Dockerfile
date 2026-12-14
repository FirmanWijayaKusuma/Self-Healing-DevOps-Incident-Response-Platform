# Small image: Alpine Python, dependencies installed without caches, non-root user, no build tools left behind.
FROM python:3.14-alpine

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    CHECKOUT_DEMO_PORT=8090

WORKDIR /app
COPY pyproject.toml README.md ./
COPY src ./src
RUN pip install . \
    && adduser -D -H -u 10002 checkout

USER checkout
EXPOSE 8090

# No curl/wget needed: Python's urllib checks /healthz (503 while the "unhealthy" chaos switch is on).
HEALTHCHECK --interval=10s --timeout=3s --start-period=5s --retries=3 \
    CMD ["python", "-c", "import sys, urllib.request; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8090/healthz', timeout=2).status == 200 else 1)"]

# Exec form: python is PID 1 and receives SIGTERM from `docker stop` directly.
CMD ["python", "-m", "checkout_demo"]
