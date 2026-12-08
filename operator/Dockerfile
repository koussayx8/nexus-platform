# NEXUS Operator image: nexus_operator on python:3.12-slim, started by kopf run.
#
# What:      Builder stage installs hashed requirements; runtime stage adds user
#            10001 and copies nexus_operator. Starts kopf run --standalone
#            --namespace nexus-system -m nexus_operator.main, liveness on 8080.
# Called by: the build job in .github/workflows/operator.yml;
#            .github/workflows/base-compare.yml uses the same app.
# Calls:     operator/requirements.txt, operator/nexus_operator/.
# Flow:      operator.yml build → image → sign → digest bump →
#            operator/k8s/deployment.yaml → Argo CD nexus app → operator pod
#
# The NEXUS Operator image (M1b-8; spec §4, §19). Runs as UID 10001 with no writes at runtime, so
# the Deployment can set runAsNonRoot and readOnlyRootFilesystem (restricted Pod Security).
# Base pinned by index digest (python:3.12-slim, 2026-10-02).
FROM python:3.15-slim@sha256:08a4c22c92b79ec821a7ad49768480039ee5b7accac3955228e75366e30abc8e AS builder
WORKDIR /build
COPY requirements.txt .
RUN pip install --no-cache-dir --only-binary=:all: --require-hashes --prefix=/install -r requirements.txt

FROM python:3.15-slim@sha256:08a4c22c92b79ec821a7ad49768480039ee5b7accac3955228e75366e30abc8e
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app
COPY --from=builder /install /usr/local
# A passwd entry for UID 10001: Kopf's getpass.getuser() raised KeyError without one (#100).
# With it the Deployment needs no USER env; operator/tests/unit/test_runtime_user.py guards both.
RUN groupadd --gid 10001 nexus-operator \
    && useradd --uid 10001 --gid 10001 --no-create-home --shell /usr/sbin/nologin nexus-operator
WORKDIR /app
COPY nexus_operator/ nexus_operator/
USER 10001:10001
EXPOSE 8080
# Port 8080: liveness (Kopf's probe endpoint). /metrics is served on metricsPort (default 9102)
# by nexus_operator/metrics.py (added in M2).
ENTRYPOINT ["kopf", "run", "--standalone", "--namespace", "nexus-system", \
            "--liveness=http://0.0.0.0:8080/healthz", "-m", "nexus_operator.main"]
