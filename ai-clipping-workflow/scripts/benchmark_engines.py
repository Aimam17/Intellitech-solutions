"""Benchmark highlight engines on authorized, human-labeled sources (proposal section 07 gate).

labels.json:
  [{"source": "path/to/licensed.mp4", "transcript": "path/to/transcript.json" (optional),
    "chat": "path/to/chat.json" (optional), "highlights": [[start_s, end_s], ...]}, ...]

    python scripts/benchmark_engines.py labels.json --engines builtin,openshorts --openshorts-url http://localhost:8000

Reports precision/recall (IoU >= 0.3) and wall time per engine. Human acceptance (>= 80% of drafts accepted,
<= 3 minutes review, <= $1 technical cost per approved clip) is measured in the pilot dashboard, not here.
"""

from __future__ import annotations

import argparse
import json
import os
import time

from clipflow.engines import highlight_detection, rendering
from clipflow.engines.clipping_adapter import BuiltinEngine, Interval, OpenShortsEngine, benchmark


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("labels")
    p.add_argument("--engines", default="builtin")
    p.add_argument("--openshorts-url", default=os.environ.get("OPENSHORTS_URL", "http://localhost:8000"))
    p.add_argument("--openshorts-gemini-key", default=os.environ.get("OPENSHORTS_GEMINI_KEY"))
    p.add_argument("--out", default="benchmark_results.json")
    a = p.parse_args()
    items = json.load(open(a.labels))
    engines = {"builtin": BuiltinEngine()}
    if "openshorts" in a.engines:
        engines["openshorts"] = OpenShortsEngine(a.openshorts_url, gemini_key=a.openshorts_gemini_key)
    results = {}
    for name in a.engines.split(","):
        eng, totals, rows = engines[name], {"proposed": 0, "reference": 0, "true_positives": 0}, []
        t0 = time.time()
        for it in items:
            segs = json.load(open(it["transcript"])) if it.get("transcript") else []
            chat = json.load(open(it["chat"])) if it.get("chat") else None
            dur = rendering.probe(it["source"]).duration
            audio = highlight_detection.audio_levels(it["source"]) if name == "builtin" else None
            proposed = eng.propose(it["source"], segs, dur, chat=chat, audio=audio)
            r = benchmark(proposed, [Interval(s, e) for s, e in it["highlights"]])
            rows.append({"source": it["source"], **r})
            for k in totals:
                totals[k] += r[k]
        p_ = totals["true_positives"] / totals["proposed"] if totals["proposed"] else 0
        r_ = totals["true_positives"] / totals["reference"] if totals["reference"] else 0
        results[name] = {"precision": round(p_, 3), "recall": round(r_, 3), "seconds": round(time.time() - t0, 1),
                         "sources": len(items), "per_source": rows}
        print(f"{name:12} precision={p_:.2f} recall={r_:.2f} time={results[name]['seconds']}s over {len(items)} sources")
    json.dump(results, open(a.out, "w"), indent=2)
    print(f"wrote {a.out}")


if __name__ == "__main__":
    main()
