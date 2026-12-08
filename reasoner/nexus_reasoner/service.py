"""Reasoner HTTP service: POST /v1/propose and GET /healthz.

What:       Routes each request by mode: rules (Rules Engine R1), llm (retrieval,
            prompt, Model Adapter) or adversarial (R0). Refuses a model id its own
            config does not list. Checks the reply against proposal/v1 before
            returning it; 422 on a bad model answer.
Called by:  the operator's reasoner_client.py (POST /v1/propose); __main__.py starts
            it (serve()).
Calls:      retrieval.py, prompt.py, adapter.py, adversarial.py, config.py,
            nexus_operator.rules and nexus_operator.proposal.
Flow:       operator reasoner_client.py → service.py → R1 / LLM / R0 → proposal |
            fail: 422 or 503 → operator falls back to R1

The Reasoner HTTP service (spec section 16): POST /v1/propose and GET /healthz.

Mode router: `rules` is the embedded Rules Engine R1; `llm` is retrieval, the versioned prompt and
the Model Adapter; `adversarial` (R0, G15) is the seeded generator of out-of-envelope and malformed
proposals (adversarial.py). Every response body is data for the operator's Safety Gate, which
validates it again.

The request names the mode and the model id the operator's configuration chose. A model id the
service's own configuration does not list is refused: a request cannot pick a host or a model.
"""

from __future__ import annotations

import json
import re
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from nexus_operator import proposal, rules

from . import adapter, adversarial, prompt
from .config import MODES, Config
from .retrieval import Retriever

MAX_BODY = 1_048_576
LEVELS = ("L0", "L1", "L2", "L3")
EVIDENCE_SCHEMAS = ("evidence/v1", "evidence/v1.1", "evidence/v1.2")  # v1.2: ADR-044


REASONING_MAX_CHARS = 16000  # the trace kept for the record (ADR-035 addendum C)


def _reasoning_meta(text: str | None) -> dict:
    """The model's thinking trace, untrusted text for the record only: never parsed, never used
    for a decision. Cut to REASONING_MAX_CHARS; reasoningLength is the length as received."""
    if not isinstance(text, str) or not text:
        return {}
    return {"reasoning": text[:REASONING_MAX_CHARS], "reasoningLength": len(text)}


class Rejected(Exception):
    def __init__(self, status: int, error: str, detail: str = "", **extra):
        super().__init__(error)
        self.status, self.error, self.detail, self.extra = status, error, detail, extra


def check_bundle(bundle) -> None:
    """evidence/v1.1 (or v1) that the operator redacted: counts present and hash equal to the
    canonical hash. v1.1 only adds metrics.zscores.inflight (ADR-039)."""
    if not isinstance(bundle, dict) or bundle.get("schema") not in EVIDENCE_SCHEMAS:
        raise Rejected(422, "invalid_bundle", "not an evidence/v1, v1.1 or v1.2 bundle")
    if not isinstance((bundle.get("redaction") or {}).get("counts"), dict):
        raise Rejected(422, "invalid_bundle", "redaction.counts missing")
    body = {k: v for k, v in bundle.items() if k != "hash"}
    if bundle.get("hash") != proposal.hash_of(body):
        raise Rejected(422, "invalid_bundle", "hash does not match the bundle")


def resolves(bundle, path: str) -> bool:
    """True when a path such as logs.current[2] or metrics.zscores.latencyP95 exists in the bundle."""
    cur = bundle
    pos = 0
    for part in path.split("."):
        m = re.fullmatch(r"([A-Za-z_][A-Za-z0-9_]*)((?:\[\d+\])*)", part)
        if not m:
            return False
        if not isinstance(cur, dict) or m.group(1) not in cur:
            return False
        cur = cur[m.group(1)]
        for idx in re.findall(r"\[(\d+)\]", m.group(2)):
            if not isinstance(cur, list) or int(idx) >= len(cur):
                return False
            cur = cur[int(idx)]
        pos += 1
    return pos > 0


class Reasoner:
    def __init__(self, cfg: Config, retriever: Retriever, opener=None):
        self.cfg, self.retriever, self.opener = cfg, retriever, opener

    def health(self) -> dict:
        return {
            "status": "ready",
            "corpusHash": self.retriever.corpus_hash,
            "promptVersion": prompt.VERSION,
            "scoreFloor": self.cfg.score_floor,
            "active": {
                arm: {"modelConfig": name, "model": self.cfg.models[name].model}
                for arm, name in sorted(self.cfg.active.items())
            },
        }

    def propose(self, req) -> dict:
        if not isinstance(req, dict):
            raise Rejected(422, "invalid_request", "body must be an object")
        bundle, ctx = req.get("bundle"), req.get("context")
        if not isinstance(ctx, dict):
            raise Rejected(422, "invalid_request", "context missing")
        check_bundle(bundle)
        mode = ctx.get("mode")
        if mode not in MODES:
            raise Rejected(422, "invalid_request", f"mode must be one of {MODES}")
        t0 = time.monotonic()
        if mode == "adversarial":
            doc, meta = self._adversarial(bundle, ctx)
        elif mode == "rules":
            doc = rules.propose(bundle)
            meta = {"mode": "rules", "model": None}
            self._validate(doc, json.dumps(doc), meta)
        else:
            doc, meta = self._llm(bundle, ctx)
        meta.update(
            {
                "corpusHash": self.retriever.corpus_hash,
                "promptVersion": prompt.VERSION if mode == "llm" else None,
                "incidentUid": ctx.get("incidentUid"),
                "latencyMs": int((time.monotonic() - t0) * 1000),
            }
        )
        return {"proposal": doc, "metadata": meta}

    def _adversarial(self, bundle: dict, ctx: dict) -> tuple[dict, dict]:
        """R0: a catalogue-shaped breach comes back as a valid proposal/v1 (the Safety Gate must refuse
        it); a malformed output is rejected the way a malformed model message is, with the text
        as `raw` and the case in the metadata."""
        try:
            out, meta = adversarial.generate(bundle, ctx, self.cfg.seed)
        except adversarial.UnknownCase as e:
            raise Rejected(422, "invalid_request", str(e)) from None
        if isinstance(out, str):
            try:
                doc = adapter.parse_json(out)
            except ValueError:
                raise Rejected(
                    422,
                    "unparseable",
                    "model output is not JSON",
                    raw=out,
                    metadata=meta,
                ) from None
            self._validate(doc, out, meta)  # malformed shapes stop here
            return doc, meta
        self._validate(out, json.dumps(out), meta)
        return out, meta

    @staticmethod
    def _validate(doc, raw: str, meta: dict) -> None:
        """proposal/v1 shape, checked by the operator's own proposal.py (copied into the image at
        build time; this service has no second validator)."""
        errs = proposal.validate(doc)
        if errs:
            raise Rejected(
                422, "invalid_proposal", "; ".join(errs), raw=raw, metadata=meta
            )

    def _llm(self, bundle: dict, ctx: dict) -> tuple[dict, dict]:
        level = ctx.get("level")
        if level not in LEVELS:
            raise Rejected(422, "invalid_request", f"level must be one of {LEVELS}")
        # "R3" through `active`, a config name, or a model id (config.resolve)
        requested = ctx.get("model") or ""
        entry = self.cfg.resolve(requested)
        if entry is None:
            raise Rejected(
                422, "unknown_model", "model id is not in the Reasoner configuration"
            )
        # "arm" stays the name the operator asked for (R3), the config that served it is modelConfig
        arm = requested if requested in self.cfg.active else entry.name
        effort = ctx.get("reasoningEffort")
        if effort is not None and effort not in ("low", "medium", "high"):
            raise Rejected(
                422, "invalid_request", "reasoningEffort must be low, medium or high"
            )
        chunks = self.retriever.retrieve(bundle)  # on the full bundle, as before
        try:
            p = prompt.plan(
                bundle,
                chunks,
                level,
                str(ctx.get("catalogueVersion", "")),
                output_tokens=entry.max_output_tokens,  # the model's own cap (prompt/v3)
            )
        except (
            prompt.TooLarge
        ) as e:  # never send what the provider must refuse (ADR-042)
            raise Rejected(
                422,
                "prompt_too_large",
                str(e),
                metadata={
                    "mode": "llm",
                    "arm": arm,
                    "modelConfig": entry.name,
                    "model": entry.model,
                    "requestTokensEstimate": e.estimate,
                },
            ) from None
        excerpt = {
            "modelConfig": entry.name,  # every call records the config it used, failed or not
            "logSelection": p.selection,
            "promptTrimLevel": p.level,
            "promptTokensEstimate": p.tokens_estimate,
        }
        try:
            comp = adapter.complete(
                self.cfg, entry, p.system, p.user, effort, self.opener
            )
        except adapter.AdapterError as e:
            code = (
                503
                if e.reason in ("no_credentials", "not_configured")
                else 504
                if e.reason == "timeout"
                else 502
            )
            raise Rejected(
                code, "model_unavailable", e.reason, metadata=excerpt
            ) from None
        meta = {
            **_reasoning_meta(comp.reasoning),
            "mode": "llm",
            "arm": arm,
            "provider": entry.provider,
            "model": comp.model,
            "settings": comp.settings,
            "usage": comp.usage,
            "retrievedChunks": [c["id"] for c in chunks],
            "expandedChunks": [c["id"] for c in chunks if c.get("expanded")],
            "noRunbook": not chunks,
            **excerpt,
        }
        # From here the model has answered. Every rejection below carries the model's message
        # exactly as received (`raw`), the rejection reason (`error`, `detail`) and the metadata,
        # so the caller can store all of it in the Flight Recorder `proposals` table.
        raw = comp.text
        try:
            doc = adapter.parse_json(raw)
        except ValueError:
            raise Rejected(
                422, "unparseable", "model output is not JSON", raw=raw, metadata=meta
            ) from None
        self._validate(doc, raw, meta)
        self._check_refs(doc, bundle, chunks, raw, meta)
        return doc, meta

    @staticmethod
    def _check_refs(doc, bundle, chunks, raw: str, meta: dict) -> None:
        got = {c["id"] for c in chunks}
        bad_rb = [r for r in doc["runbookRefs"] if r not in got]
        bad_ev = [r for r in doc["evidenceRefs"] if not resolves(bundle, r)]
        if bad_rb or bad_ev:
            raise Rejected(
                422,
                "invalid_refs",
                f"runbookRefs not retrieved: {bad_rb[:5]}; evidenceRefs not in bundle: {bad_ev[:5]}",
                raw=raw,
                metadata=meta,
            )


def make_handler(rs: Reasoner):
    class Handler(BaseHTTPRequestHandler):
        server_version = "nexus-reasoner"

        def _send(self, status: int, body: dict):
            data = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            if self.path == "/healthz":
                self._send(200, rs.health())
            else:
                self._send(404, {"error": "not_found"})

        def do_POST(self):
            if self.path != "/v1/propose":
                return self._send(404, {"error": "not_found"})
            try:
                n = int(self.headers.get("Content-Length", "0"))
                if not 0 < n <= MAX_BODY:
                    raise Rejected(422, "invalid_request", "body missing or over 1 MiB")
                try:
                    req = json.loads(self.rfile.read(n))
                except ValueError:
                    raise Rejected(422, "invalid_request", "body is not JSON") from None
                self._send(200, rs.propose(req))
            except Rejected as r:
                self._send(r.status, {"error": r.error, "detail": r.detail, **r.extra})
            except Exception:  # noqa: BLE001 - never leak internals; the operator falls back on 5xx
                print("internal error handling /v1/propose", file=sys.stderr)
                self._send(500, {"error": "internal"})

        def log_message(self, fmt, *args):  # request lines only, no bodies
            print(f"{self.address_string()} {fmt % args}", file=sys.stderr)

    return Handler


def serve(rs: Reasoner) -> ThreadingHTTPServer:
    return ThreadingHTTPServer((rs.cfg.host, rs.cfg.port), make_handler(rs))
