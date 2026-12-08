"""Reads the admin-owned ConfigMap nexus-operator-config into one Config object.

What:       Parses and checks every operator setting: poll and reconcile periods,
            alertmanagerURL, prometheusURL, Reasoner settings, approvalTTL, breaker
            epoch, Flight Recorder connection keys and the metrics port. A bad or
            missing value raises ConfigError and the operator does not start.
Called by:  main.py (start(): config.parse(), at startup).
Reads:      ConfigMap nexus-system/nexus-operator-config (template:
            platform/bootstrap-templates/nexus-operator-config.yaml).
Flow:       main.py start → config.parse() → Config | fail: ConfigError, no start

nexus-operator-config: the admin-owned ConfigMap the operator reads at startup (ADR-019).

Defaults exist only where the spec freezes the value: the 10 s poll and the 5 s reconcile (§4,
runtime settings) and the 20 s Detected timeout (§7). alertmanagerURL has no frozen value, so it
is required. The act-path keys are read here: advisoryChecks (on by default, §4), breakerEpoch
(Unix seconds; 0 counts from the start — ASSUMPTION: §4 gives no unit) and prometheusURL (the
Verifier's metrics source; empty means the Verifier cannot measure, so no repair verifies).
The Writer's keys (recorderHost, recorderPort, recorderDatabase, recorderUser,
recorderPasswordFile; ADR-031) say where the Flight Recorder DB is and which mounted file holds the
nexus_writer password; the password is never a ConfigMap value. metricsPort is the /metrics port.
The Reasoner Client reads reasonerEndpoint (empty: off), reasonerMode, reasonerModel,
reasonerEffort and reasonerTimeoutSeconds (default 30, at most 300; the Diagnosing timeout is it
plus 30 s). approvalTTL (default 15m, at most 15m: K5 refuses a longer expiresAt) is how long
an Incident waits in AwaitingApproval and the longest approval the operator accepts (§7, §9
stage 8). A change takes effect at the next operator start.
"""

import dataclasses
import re
import urllib.parse

CONFIGMAP = "nexus-operator-config"


class ConfigError(ValueError):
    """The ConfigMap is missing or holds a value the operator cannot use."""


@dataclasses.dataclass(frozen=True)
class Config:
    alertmanager_url: str
    alert_poll_s: int = 10
    reconcile_s: int = 5
    detected_timeout_s: int = 20
    advisory_checks: bool = True
    breaker_epoch: int = 0
    prometheus_url: str = ""
    recorder_host: str = (
        ""  # empty: no Writer is configured, so every mutation is blocked
    )
    recorder_port: int = 5432
    recorder_database: str = "nexus_recorder"
    recorder_user: str = "nexus_writer"
    recorder_password_file: str = "/var/run/nexus/flight-recorder-writer/password"
    metrics_port: int = 9102
    reasoner_endpoint: str = (
        ""  # empty: the Reasoner Client is off, Diagnosing is R1 only
    )
    reasoner_mode: str = "llm"  # rules | llm | adversarial (the Reasoner's own modes)
    reasoner_model: str = ""
    reasoner_effort: str | None = None
    # reasonerTimeoutSeconds: the Reasoner's budget for one proposal, its one provider retry
    # included (ADR-035 addendum 2026-11-20); the client waits REASONER_CLIENT_MARGIN_S more and
    # Diagnosing ends at it + DIAGNOSING_MARGIN_S. Set it to the active model's timeoutSeconds.
    reasoner_timeout_s: int = 30
    approval_ttl_s: int = 900  # approvalTTL; §7 fixes 15 min as the ceiling

    @property
    def reasoner_client_timeout_s(self) -> int:
        return self.reasoner_timeout_s + REASONER_CLIENT_MARGIN_S

    @property
    def diagnosing_timeout_s(self) -> int:
        return self.reasoner_timeout_s + DIAGNOSING_MARGIN_S


def _seconds(data: dict, key: str, default: int) -> int:
    raw = data.get(key)
    if raw is None:
        return default
    try:
        value = int(str(raw).strip())
    except ValueError:
        raise ConfigError(f"{key} is not an integer: {raw!r}") from None
    if not 1 <= value <= 3600:
        raise ConfigError(f"{key} is out of range [1, 3600]: {value}")
    return value


def _port(data: dict, key: str, default: int) -> int:
    raw = data.get(key)
    if raw is None or str(raw).strip() == "":
        return default
    try:
        value = int(str(raw).strip())
    except ValueError:
        raise ConfigError(f"{key} is not an integer: {raw!r}") from None
    if not 1 <= value <= 65535:
        raise ConfigError(f"{key} is out of range [1, 65535]: {value}")
    return value


APPROVAL_TTL_MAX_S = 900
REASONER_TIMEOUT_MAX_S = 300  # the upper bound (owner, 2026-11-20; was 180)
REASONER_CLIENT_MARGIN_S = (
    5  # the Reasoner's own work and the transport around the model call
)
DIAGNOSING_MARGIN_S = 30  # 30 s + 30 s = the 60 s Diagnosing timeout of ADR-034


def _reasoner_timeout(data: dict) -> int:
    raw = data.get("reasonerTimeoutSeconds")
    if raw is None or str(raw).strip() == "":
        return 30
    try:
        value = int(str(raw).strip())
    except ValueError:
        raise ConfigError(
            f"reasonerTimeoutSeconds is not an integer: {raw!r}"
        ) from None
    if not 1 <= value <= REASONER_TIMEOUT_MAX_S:
        raise ConfigError(
            f"reasonerTimeoutSeconds is out of range [1, {REASONER_TIMEOUT_MAX_S}]: {value}"
        )
    return value


_DURATION = re.compile(r"(\d+)([sm])")


def _ttl(data: dict) -> int:
    raw = str(data.get("approvalTTL") or "15m").strip()
    m = _DURATION.fullmatch(raw)
    if not m:
        raise ConfigError(f"approvalTTL is not a duration like 90s or 15m: {raw!r}")
    value = int(m.group(1)) * (60 if m.group(2) == "m" else 1)
    if not 1 <= value <= APPROVAL_TTL_MAX_S:
        raise ConfigError(f"approvalTTL is out of range [1s, 15m]: {raw!r}")
    return value


def parse(configmap: dict | None) -> Config:
    if configmap is None:
        raise ConfigError(f"ConfigMap {CONFIGMAP} not found")
    data = configmap.get("data") or {}
    url = str(data.get("alertmanagerURL") or "").strip().rstrip("/")
    parts = urllib.parse.urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ConfigError(f"alertmanagerURL is not an http(s) URL: {url!r}")
    if parts.query or parts.fragment or parts.username or parts.password:
        raise ConfigError("alertmanagerURL carries a query, fragment or credentials")
    advisory = str(data.get("advisoryChecks") or "on").strip().lower()
    if advisory not in ("on", "off"):
        raise ConfigError(f"advisoryChecks is not on or off: {advisory!r}")
    try:
        epoch = int(str(data.get("breakerEpoch") or "0").strip())
    except ValueError:
        raise ConfigError(
            f"breakerEpoch is not an integer: {data.get('breakerEpoch')!r}"
        ) from None
    if epoch < 0:
        raise ConfigError(f"breakerEpoch is negative: {epoch}")
    prom = str(data.get("prometheusURL") or "").strip().rstrip("/")
    if prom:
        pp = urllib.parse.urlsplit(prom)
        if pp.scheme not in ("http", "https") or not pp.hostname or pp.username:
            raise ConfigError(f"prometheusURL is not an http(s) URL: {prom!r}")
    host = str(data.get("recorderHost") or "").strip()
    if host and not re.fullmatch(r"[A-Za-z0-9]([A-Za-z0-9.-]*[A-Za-z0-9])?", host):
        raise ConfigError(f"recorderHost is not a host name: {host!r}")
    port = _port(data, "recorderPort", 5432)
    pw_file = str(data.get("recorderPasswordFile") or "").strip()
    if pw_file and not pw_file.startswith("/"):
        raise ConfigError(f"recorderPasswordFile is not an absolute path: {pw_file!r}")
    reasoner = str(data.get("reasonerEndpoint") or "").strip().rstrip("/")
    if reasoner:
        rp = urllib.parse.urlsplit(reasoner)
        if (
            rp.scheme not in ("http", "https")
            or not rp.hostname
            or rp.username
            or rp.query
        ):
            raise ConfigError(f"reasonerEndpoint is not an http(s) URL: {reasoner!r}")
    mode = str(data.get("reasonerMode") or "llm").strip()
    if mode not in ("rules", "llm", "adversarial"):
        raise ConfigError(f"reasonerMode is not rules, llm or adversarial: {mode!r}")
    model = str(data.get("reasonerModel") or "").strip()
    if reasoner and mode == "llm" and not model:
        raise ConfigError("reasonerModel is required for reasonerMode llm")
    effort = str(data.get("reasonerEffort") or "").strip() or None
    if effort not in (None, "low", "medium", "high"):
        raise ConfigError(f"reasonerEffort is not low, medium or high: {effort!r}")
    return Config(
        alertmanager_url=url,
        reasoner_endpoint=reasoner,
        reasoner_mode=mode,
        reasoner_model=model,
        reasoner_effort=effort,
        reasoner_timeout_s=_reasoner_timeout(data),
        approval_ttl_s=_ttl(data),
        recorder_host=host,
        recorder_port=port,
        recorder_database=str(data.get("recorderDatabase") or "nexus_recorder").strip(),
        recorder_user=str(data.get("recorderUser") or "nexus_writer").strip(),
        recorder_password_file=pw_file or Config.recorder_password_file,
        metrics_port=_port(data, "metricsPort", 9102),
        advisory_checks=advisory == "on",
        breaker_epoch=epoch,
        prometheus_url=prom,
        alert_poll_s=_seconds(data, "alertPollSeconds", 10),
        reconcile_s=_seconds(data, "reconcileSeconds", 5),
        detected_timeout_s=_seconds(data, "detectedTimeoutSeconds", 20),
    )
