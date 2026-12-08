# sample-api image: FastAPI app on python:3.12-slim, run by uvicorn on port 8000.
#
# What:      Builder stage installs hashed requirements; runtime stage copies them
#            and main.py, runs as user nexus, and starts uvicorn main:app on 8000
#            with a /health HEALTHCHECK.
# Called by: the build job in .github/workflows/ci.yml (multi-arch, pushed to ghcr.io
#            on main); .github/workflows/base-compare.yml uses the same app.
# Calls:     apps/sample-api/requirements.txt, apps/sample-api/main.py.
# Flow:      ci.yml build → image → cosign sign → digest bump →
#            overlays/dev|prod → Argo CD → sample-api pods
#
# Build stage
# Base pinned by index digest (python:3.12-slim; linux/amd64 and linux/arm64, ADR-030), the same
# digest as operator/Dockerfile. Dependabot's docker ecosystem proposes bumps.
FROM python:3.15-slim@sha256:08a4c22c92b79ec821a7ad49768480039ee5b7accac3955228e75366e30abc8e AS builder
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir --only-binary=:all: --require-hashes --prefix=/install -r requirements.txt

# Production stage
FROM python:3.15-slim@sha256:08a4c22c92b79ec821a7ad49768480039ee5b7accac3955228e75366e30abc8e
RUN groupadd -r nexus && useradd -r -g nexus -s /bin/false nexus
WORKDIR /app
COPY --from=builder /install /usr/local
COPY main.py .
RUN chown -R nexus:nexus /app
USER nexus
EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://localhost:8000/health')" || exit 1

CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000"]
