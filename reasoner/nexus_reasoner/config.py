"""Reasoner configuration: reads the JSON config file into named model entries.

What:       Parses the JSON file named by NEXUS_REASONER_CONFIG: named model entries
            (provider, URL, model id, apiKeyEnv, timeout, output cap) and the
            active map from arm name to entry. Keys are never in the file; a
            missing key makes that provider unavailable.
Called by:  __main__.py (load) and service.py (Config.resolve per request).
Reads:      the config file mounted from the ConfigMap in reasoner/k8s/configmap.yaml;
            environment variables named by apiKeyEnv (from a Secret).
Flow:       __main__.py → config.load() → Config → service.py | fail: ConfigError,
            exit 1

Configuration (spec section 16): everything that varies lives here, nothing in code.

The file is JSON, mounted from a ConfigMap (path in NEXUS_REASONER_CONFIG). API keys are never in
it: an entry names the environment variable that holds its key (`apiKeyEnv`), which a Secret the
owner creates provides. A missing key makes that provider unavailable (503), it never falls back
to another provider.

Named model configs and one switch (owner, 2026-11-20; ADR-045): `models` holds named entries
(r2-primary, r2-backup, r3-primary, r3-backup, demo) and `active` maps an arm name the operator sends
to the entry that serves it, e.g. {"R3": "r3-primary"}. Switching R3 is a one-line, reviewed change to
`active` and a Reasoner restart; nothing switches by itself. An entry whose `model` is "" is not
filled in yet: it can be listed, never made active, and a call to it is `not_configured`. Each
entry may set its own `timeoutSeconds`, `maxOutputTokens` (a thinking model needs about 8K) and
`responseFormat` (json_schema | json_object | none; groq json_schema, nvidia none by default:
whether a NIM model honours json_schema is UNVERIFIED, as in experiments/bakeoff/models.yaml).
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from types import MappingProxyType

# groq and nvidia (NVIDIA NIM, https://integrate.api.nvidia.com/v1) are OpenAI-compatible; no
# anthropic: the Haiku arm was cut (TASKS.md D3, D10).
PROVIDERS = ("groq", "nvidia", "ollama")
RESPONSE_FORMATS = ("json_schema", "json_object", "none")
# extraBody (nvidia only, ADR-045) may add provider options, never replace what the request is
EXTRA_BODY_RESERVED = frozenset(
    {"model", "messages", "temperature", "seed", "max_tokens", "response_format"}
)
MAX_OUTPUT_TOKENS_MAX = 32768
# A model's call budget, retries included (ADR-035 addendum 2026-11-20): 30 s by default, at most
# 300 s (owner, 2026-11-20; was 180), the operator's own reasonerTimeoutSeconds bound.
DEFAULT_TIMEOUT_S = 30.0
MAX_TIMEOUT_S = 300.0
EFFORTS = ("low", "medium", "high")
MODES = ("rules", "llm", "adversarial")


class ConfigError(ValueError):
    pass


@dataclass(frozen=True)
class ModelEntry:
    name: str  # R2, R3, demo
    provider: str
    model: str
    base_url: str
    api_key_env: str | None = None
    reasoning_effort: str = "low"
    timeout_s: float = DEFAULT_TIMEOUT_S  # the call's whole budget, a retry included
    max_output_tokens: int = 1024
    response_format: str = "json_schema"
    # merged into a NIM request body, e.g. {"chat_template_kwargs": {"enable_thinking": true}}
    extra_body: MappingProxyType = field(default_factory=lambda: MappingProxyType({}))

    @property
    def configured(self) -> bool:
        return bool(self.model)


@dataclass(frozen=True)
class Config:
    index_path: str
    score_floor: float
    host: str = "0.0.0.0"
    port: int = 8080
    timeout_s: float = DEFAULT_TIMEOUT_S  # the default for a model without its own
    max_output_tokens: int = 1024
    seed: int = 0
    models: dict[str, ModelEntry] = field(default_factory=dict)
    active: dict[str, str] = field(default_factory=dict)  # arm name -> entry name

    def entry_for_model(self, model_id: str) -> ModelEntry | None:
        """The one configured entry with this model id; None when there is none, or when more than
        one has it (r2-backup and r3-primary share an id): an ambiguous id never picks a config."""
        found = [
            e for e in self.models.values() if e.configured and e.model == model_id
        ]
        return found[0] if len(found) == 1 else None

    def resolve(self, requested: str) -> ModelEntry | None:
        """The entry a request's `model` names: an arm of `active` (R3), an entry's name, or a
        model id (as the operator sent before named configs); None when nothing matches."""
        if requested in self.active:
            return self.models[self.active[requested]]
        if requested in self.models:
            return self.models[requested]
        return self.entry_for_model(requested)


def _timeout(value, where: str) -> float:
    if (
        isinstance(value, bool)
        or not isinstance(value, int | float)
        or not 0 < value <= MAX_TIMEOUT_S
    ):
        raise ConfigError(
            f"{where}: timeoutSeconds must be a number in (0, {MAX_TIMEOUT_S:g}]"
        )
    return float(value)


def _output_cap(value, where: str) -> int:
    if (
        isinstance(value, bool)
        or not isinstance(value, int)
        or not 1 <= value <= MAX_OUTPUT_TOKENS_MAX
    ):
        raise ConfigError(
            f"{where}: maxOutputTokens must be an integer in [1, {MAX_OUTPUT_TOKENS_MAX}]"
        )
    return value


def _response_format(m: dict, where: str) -> str:
    default = "none" if m.get("provider") == "nvidia" else "json_schema"
    value = m.get("responseFormat", default)
    if value not in RESPONSE_FORMATS:
        raise ConfigError(f"{where}: responseFormat must be one of {RESPONSE_FORMATS}")
    return value


def _extra_body(m: dict, where: str) -> MappingProxyType:
    """An nvidia entry's extraBody: a JSON object whose keys never override the request's own
    fields (EXTRA_BODY_RESERVED). Any other provider may not set it."""
    extra = m.get("extraBody")
    if extra is None:
        return MappingProxyType({})
    if m.get("provider") != "nvidia":
        raise ConfigError(f"{where}: extraBody is for the nvidia provider only")
    if not isinstance(extra, dict):
        raise ConfigError(f"{where}: extraBody must be an object")
    bad = sorted(set(extra) & EXTRA_BODY_RESERVED)
    if bad:
        raise ConfigError(f"{where}: extraBody may not set {bad}")
    try:
        json.dumps(extra)
    except (TypeError, ValueError):
        raise ConfigError(f"{where}: extraBody must be plain JSON") from None
    return MappingProxyType(json.loads(json.dumps(extra)))


def parse(doc: dict) -> Config:
    if not isinstance(doc, dict):
        raise ConfigError("config must be an object")
    for key in ("indexPath", "scoreFloor", "models"):
        if key not in doc:
            raise ConfigError(f"config missing {key}")
    floor = doc["scoreFloor"]
    if isinstance(floor, bool) or not isinstance(floor, int | float) or floor < 0:
        raise ConfigError("scoreFloor must be a number >= 0")
    default_timeout = _timeout(doc.get("timeoutSeconds", DEFAULT_TIMEOUT_S), "config")
    default_cap = _output_cap(doc.get("maxOutputTokens", 1024), "config")
    models: dict[str, ModelEntry] = {}
    for name, m in doc["models"].items():
        if m.get("provider") not in PROVIDERS:
            raise ConfigError(f"{name}: provider must be one of {PROVIDERS}")
        if not isinstance(m.get("model"), str):
            raise ConfigError(f'{name}: model id missing ("" when not filled in yet)')
        if m["provider"] != "ollama" and not m.get("apiKeyEnv"):
            raise ConfigError(
                f"{name}: apiKeyEnv missing (the variable name, never the key)"
            )
        effort = m.get("reasoningEffort", "low")
        if effort not in EFFORTS:
            raise ConfigError(f"{name}: reasoningEffort must be one of {EFFORTS}")
        models[name] = ModelEntry(
            name,
            m["provider"],
            m["model"],
            m.get("baseUrl", ""),
            m.get("apiKeyEnv"),
            effort,
            _timeout(m.get("timeoutSeconds", default_timeout), name),
            _output_cap(m.get("maxOutputTokens", default_cap), name),
            _response_format(m, name),
            _extra_body(m, name),
        )
    active = doc.get("active", {})
    if not isinstance(active, dict):
        raise ConfigError("active must be an object: arm name -> model config name")
    for arm, target in active.items():
        if arm in models:
            raise ConfigError(f"active: {arm!r} is also a model config name")
        if target not in models:
            raise ConfigError(f"active: {arm} -> {target!r}, which is not in models")
        if not models[target].configured:
            raise ConfigError(
                f"active: {arm} -> {target!r}, whose model id is not filled in"
            )
    return Config(
        index_path=doc["indexPath"],
        score_floor=float(floor),
        host=doc.get("host", "0.0.0.0"),
        port=int(doc.get("port", 8080)),
        timeout_s=default_timeout,
        max_output_tokens=default_cap,
        seed=int(doc.get("seed", 0)),
        models=models,
        active=dict(active),
    )


def load(path: str | None = None) -> Config:
    path = path or os.environ.get(
        "NEXUS_REASONER_CONFIG", "/etc/nexus-reasoner/reasoner.json"
    )
    with open(path) as f:
        return parse(json.load(f))
