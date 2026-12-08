"""Reasoner entry point: loads the config and the baked runbook index, then serves
HTTP.

What:       Reads the config file, loads the BM25 index and checks its corpus hash,
            then starts the HTTP server. Exits 1 if the config or the index cannot
            be loaded.
Called by:  python -m nexus_reasoner, the ENTRYPOINT in reasoner/Dockerfile (the
            reasoner Deployment in reasoner/k8s).
Calls:      config.py (load), retrieval.py (Retriever.load), service.py (Reasoner,
            serve).
Flow:       container start → __main__.py → service.py serve | fail: exit 1, pod
            not ready

Entry point: load config and the baked index, then serve. Not ready (exit 1) if the index fails."""

import sys

from . import config
from .retrieval import Retriever
from .service import Reasoner, serve


def main() -> int:
    cfg = config.load()
    try:
        retriever = Retriever.load(cfg.index_path, cfg.score_floor)
    except (OSError, ValueError) as e:
        print(f"index not loaded: {e}", file=sys.stderr)
        return 1
    print(f"nexus-reasoner ready, corpus hash {retriever.corpus_hash}", file=sys.stderr)
    serve(Reasoner(cfg, retriever)).serve_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main())
