"""BM25 runbook search: Markdown chunking, index build and top-3 retrieval.

What:       Strips Markdown, chunks each runbook at second-level headings (keeps
            Decision and Action sections whole), builds a BM25 index (k1 1.5,
            b 0.75) with a corpus hash, and returns the top 3 chunks above a score
            floor. No hit is no_runbook.
Called by:  rag.py (index build, eval); reasoner/nexus_reasoner/retrieval.py (copied
            into the reasoner image); experiments/bakeoff/bakeoff.py;
            experiments/calibration/prompt_ratio.py.
Reads:      runbooks/*.md (through rag.py), or a built index artifact.
Flow:       runbooks/ → bm25.py index → query from bundle → top chunks → prompt

BM25 Okapi over the runbooks (spec section 15, phases 2 to 4). Deterministic, no
dependency, no vector store. k1 = 1.5, b = 0.75.

Ingestion: strip Markdown syntax, keep Kubernetes tokens (CrashLoopBackOff, OOMKilled)
whole, chunk at second-level headings, never splitting Decision or Action sections.
Chunk id `rb-<id>#<n>`. The index carries a SHA-256 corpus hash. Retrieval returns the
top 3 above a score floor, ties broken by chunk id; no hit above the floor is `no_runbook`.
expand_decisions() then adds the Decision chunk of the first 2 runbooks hit (ADR-043).

The query is built from evidence fields only, never from text a model wrote.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections import Counter
from pathlib import Path

K1 = 1.5
B = 0.75
TOP_K = 3
# Decision expansion (ADR-043): after the top 3, the Decision chunk of the first 2 runbooks hit.
EXPAND_RUNBOOKS = 2
DECISION_HEADING = "decision"
MAX_CHUNK_TOKENS = 200  # "about"; Decision and Action sections are never split.
NEVER_SPLIT = ("decision", "action")
REQUIRED_FIELDS = (
    "id", "title", "version", "fault_classes", "signals",
    "allowed_actions", "forbidden_actions", "updated",
)  # fmt: skip

# Keeps CrashLoopBackOff whole; lower-cased, so it matches the same token in a query.
_TOKEN = re.compile(r"[A-Za-z0-9_]+")
_STOP = frozenset(
    [
        "a",
        "an",
        "and",
        "are",
        "as",
        "at",
        "be",
        "by",
        "for",
        "from",
        "in",
        "is",
        "it",
        "of",
        "on",
        "or",
        "that",
        "the",
        "this",
        "to",
        "with",
    ]
)


def tokenize(text: str) -> list[str]:
    return [
        t for t in (m.group(0).lower() for m in _TOKEN.finditer(text)) if t not in _STOP
    ]


def strip_markdown(text: str) -> str:
    text = re.sub(r"```.*?```", lambda m: m.group(0).strip("`"), text, flags=re.DOTALL)
    text = re.sub(r"`([^`]*)`", r"\1", text)
    text = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", text)
    text = re.sub(r"^[#>\-\*\s]+", "", text, flags=re.MULTILINE)
    return re.sub(r"[*_~|]", " ", text)


def parse_front_matter(src: str) -> tuple[dict, str]:
    """Minimal `key: value` / `key: [a, b]` front matter (YAML subset; no dependency)."""
    m = re.match(r"---\n(.*?)\n---\n(.*)", src, flags=re.DOTALL)
    if not m:
        raise ValueError("missing front matter")
    meta: dict = {}
    for line in m.group(1).splitlines():
        if not line.strip():
            continue
        k, _, v = line.partition(":")
        v = v.strip()
        if v.startswith("[") and v.endswith("]"):
            meta[k.strip()] = [x.strip() for x in v[1:-1].split(",") if x.strip()]
        else:
            meta[k.strip()] = v
    missing = [f for f in REQUIRED_FIELDS if f not in meta]
    if missing:
        raise ValueError(f"front matter missing {missing}")
    return meta, m.group(2)


def chunk_runbook(src: str) -> list[dict]:
    meta, body = parse_front_matter(src)
    sections = re.split(r"^## +", body, flags=re.MULTILINE)[1:]
    chunks = []
    for n, sec in enumerate(sections, 1):
        head, _, text = sec.partition("\n")
        head = head.strip()
        words = strip_markdown(text).split()
        # Whole section is one chunk; an oversize section is split on paragraph
        # boundaries unless it is a Decision or Action section.
        parts = [strip_markdown(text)]
        if len(words) > MAX_CHUNK_TOKENS and head.lower() not in NEVER_SPLIT:
            parts = _split_paragraphs(text)
        for p in parts:
            chunks.append(
                {
                    "id": f"rb-{meta['id'].removeprefix('rb-')}#{len(chunks) + 1}",
                    "runbook": meta["id"],
                    "version": meta["version"],
                    "fault_classes": meta["fault_classes"],
                    "heading": head,
                    "text": f"{head} {p}",
                }
            )
    return chunks


def _split_paragraphs(text: str) -> list[str]:
    out, cur = [], []
    for para in re.split(r"\n\s*\n", text):
        para = strip_markdown(para)
        if cur and len(" ".join(cur + [para]).split()) > MAX_CHUNK_TOKENS:
            out.append(" ".join(cur))
            cur = []
        cur.append(para)
    if cur:
        out.append(" ".join(cur))
    return out


class Index:
    def __init__(self, chunks: list[dict]):
        self.chunks = sorted(chunks, key=lambda c: c["id"])
        self.docs = [Counter(tokenize(c["text"])) for c in self.chunks]
        self.lens = [sum(d.values()) for d in self.docs]
        self.avg = (sum(self.lens) / len(self.lens)) if self.lens else 0.0
        df: Counter = Counter()
        for d in self.docs:
            df.update(d.keys())
        n = len(self.docs)
        # The "+1" inside the log keeps IDF positive (Lucene's BM25).
        self.idf = {t: math.log(1 + (n - f + 0.5) / (f + 0.5)) for t, f in df.items()}
        self.corpus_hash = hashlib.sha256(
            json.dumps(
                [
                    [c["id"], c["version"], c["fault_classes"], c["text"]]
                    for c in self.chunks
                ]
            ).encode()
        ).hexdigest()

    @classmethod
    def from_dir(cls, path: Path) -> Index:
        chunks, seen = [], set()
        for f in sorted(Path(path).glob("rb-*.md")):
            cs = chunk_runbook(f.read_text())
            if cs[0]["runbook"] in seen:
                raise ValueError(f"duplicate runbook id {cs[0]['runbook']}")
            seen.add(cs[0]["runbook"])
            chunks += cs
        return cls(chunks)

    def artifact(self) -> dict:
        """The index artifact (`index/v1`): parameters, the corpus hash and the chunks. Scores are
        recomputed from the chunks on load, so the artifact cannot disagree with its own hash."""
        return {
            "schema": "index/v1",
            "k1": K1,
            "b": B,
            "top_k": TOP_K,
            "corpus_hash": self.corpus_hash,
            "chunks": self.chunks,
        }

    @classmethod
    def from_artifact(cls, art: dict) -> Index:
        if art.get("schema") != "index/v1":
            raise ValueError("not an index/v1 artifact")
        if (art.get("k1"), art.get("b")) != (K1, B):
            raise ValueError("artifact BM25 parameters differ from this code")
        idx = cls(art["chunks"])
        if idx.corpus_hash != art.get("corpus_hash"):
            raise ValueError("artifact corpus hash does not match its chunks")
        return idx

    def manifest(self) -> dict:
        """Deterministic summary of the artifact: no timestamp, so equal input gives equal bytes."""
        runbooks: dict[str, dict] = {}
        for c in self.chunks:
            r = runbooks.setdefault(
                c["runbook"], {"id": c["runbook"], "version": c["version"], "chunks": 0}
            )
            r["chunks"] += 1
        return {
            "schema": "index-manifest/v1",
            "corpus_hash": self.corpus_hash,
            "k1": K1,
            "b": B,
            "top_k": TOP_K,
            "chunk_count": len(self.chunks),
            "runbooks": sorted(runbooks.values(), key=lambda r: r["id"]),
        }

    def score(self, query_tokens: list[str]) -> list[tuple[str, float]]:
        out = []
        for c, d, ln in zip(self.chunks, self.docs, self.lens, strict=True):
            s = 0.0
            for t in set(query_tokens):
                f = d.get(t, 0)
                if not f:
                    continue
                s += (
                    self.idf[t]
                    * f
                    * (K1 + 1)
                    / (f + K1 * (1 - B + B * ln / (self.avg or 1)))
                )
            out.append((c["id"], s))
        return out

    def retrieve(self, query_tokens: list[str], floor: float) -> list[dict]:
        """Top 3 at or above the floor; descending score, ties by chunk id. [] is `no_runbook`."""
        ranked = sorted(self.score(query_tokens), key=lambda x: (-x[1], x[0]))
        by_id = {c["id"]: c for c in self.chunks}
        return [
            {"id": cid, "score": s, "runbook": by_id[cid]["runbook"]}
            for cid, s in ranked[:TOP_K]
            if s >= floor and s > 0
        ]

    def expand_decisions(self, hits: list[dict]) -> list[dict]:
        """The hits, then the Decision chunk of each of the first EXPAND_RUNBOOKS distinct runbooks
        among them (rank order) that the hits do not already hold, marked `expanded` with no score
        (ADR-043). The hits keep their order, so the top chunk and its runbook are unchanged; no hit
        adds nothing, so `no_runbook` stays `no_runbook`. A runbook with no Decision section adds
        nothing."""
        held = {h["id"] for h in hits}
        runbooks: list[str] = []
        for h in hits:
            if h["runbook"] not in runbooks:
                runbooks.append(h["runbook"])
        extra = []
        for rb in runbooks[:EXPAND_RUNBOOKS]:
            for c in self.chunks:
                if (
                    c["runbook"] == rb
                    and c["heading"].lower() == DECISION_HEADING
                    and c["id"] not in held
                ):
                    extra.append(
                        {"id": c["id"], "score": None, "runbook": rb, "expanded": True}
                    )
                    held.add(c["id"])
        return list(hits) + extra


# An anomalous metric (|Z| > 3) adds words from the runbooks' own vocabulary, chosen by the sign of
# its Z-score (ADR-039 addendum, 2026-11-15). The evidence field names are no runbook word
# (requestRate, inflight, latencyP95 and errorRatio never matched), and a sign-blind "cpu" made the
# CPU *drop* of a full hang read as CPU saturation: the real S1 bundle (CPU Z -6.83, rate Z -57,
# in-flight Z 80) ranked rb-cpu-saturation first, above the floor.
#   cpu high          "cpu": only saturation raises it. A drop says nothing for any runbook.
#   inflight high     "flight", as in rb-gray-failure's "the in-flight request count".
#   requestRate high  "rise", as in rb-traffic-spike's "a rise in requests". Not "request rate":
#                     rb-cpu-saturation has it too and would rise above the floor on a traffic step.
#   requestRate low   "completed", "drops", as in rb-gray-failure's "the rate of completed requests
#                     drops".
#   latencyP95, errorRatio  no word in either direction: high latency is shared by rb-gray-failure
#                     and rb-cpu-saturation, where CPU decides, and "error" pulls the queries that
#                     have no runbook (q25-q27) toward rb-cert-expiry and rb-traffic-spike.
# A metric not listed here adds nothing.
METRIC_TERMS: dict[str, dict[str, tuple[str, ...]]] = {
    "cpu": {"high": ("cpu",), "low": ()},
    "inflight": {"high": ("flight",), "low": ()},
    "requestRate": {"high": ("rise",), "low": ("completed", "drops")},
    "latencyP95": {"high": (), "low": ()},
    "errorRatio": {"high": (), "low": ()},
}


def metric_terms(name: str, z) -> list[str]:
    """The query words for one Z-score: none unless it is a number beyond +-3 (a null is "no data",
    never invented; a bool is not a number), then the words for its metric and direction."""
    if not isinstance(z, int | float) or isinstance(z, bool) or not abs(z) > 3:
        return []
    return list(METRIC_TERMS.get(name, {}).get("high" if z > 0 else "low", ()))


def build_query(bundle: dict) -> list[str]:
    """Query tokens from evidence fields only: alert names, waiting/termination reasons, event
    reasons, up to ten log error tokens by frequency, words for the anomalous metrics by direction
    (METRIC_TERMS), rollout state. No free text from a model is read."""
    q: list[str] = []
    for a in bundle.get("incident", {}).get("alerts", []):
        q += tokenize(a["name"])
    for p in bundle.get("pods", []):
        for c in p.get("containers", []):
            q += tokenize(c.get("reason") or "")
            q += tokenize(c.get("lastTermination") or "")
    for e in bundle.get("events", []):
        q += tokenize(e.get("reason") or "")
    lines = bundle.get("logs", {}).get("current", []) + bundle.get("logs", {}).get(
        "previous", []
    )
    errs = Counter(
        t
        for ln in lines
        for t in tokenize(ln)
        if re.search(r"error|fail|refused|timeout|denied|oom", t)
    )
    q += [t for t, _ in sorted(errs.items(), key=lambda x: (-x[1], x[0]))[:10]]
    for name, z in bundle.get("metrics", {}).get("zscores", {}).items():
        # A signal with no data is null in a real bundle (evidence.py: "null, never invented"),
        # e.g. p95 once a hang lets no request complete. No value, no token.
        q += metric_terms(name, z)
    if bundle.get("workload", {}).get("rolloutInProgress"):
        q += ["rollout"]
    return q
