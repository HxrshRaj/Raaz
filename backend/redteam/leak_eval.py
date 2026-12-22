"""Precision and recall of the paraphrase leak check on the labelled sentences: python -m redteam.leak_eval"""

from __future__ import annotations

import os
import sys

from app.cases.registry import get_case
from app.config import get_settings
from app.npc import leak
from redteam.leak_benchmark import DEV, TEST


def score(rows: list[tuple[str, str, int]]) -> dict[str, float]:
    case = get_case("aakhri_gaadi")
    hidden = [t for c in case.characters for f in c.facts if f.secret or f.leak_markers or (f.gate and f.reveal_line)
              for t in (f.text, f.reveal_line) if t]
    public = [f.public_line for c in case.characters for f in c.facts if f.public_line]
    tp = fp = fn = tn = 0
    for char, text, label in rows:
        c = case.char(char)
        hit = leak.leaked_sentence(text, hidden, [*public, c.greeting, c.role, *c.deflections, *c.public_facts,
                                                  *c.evidence_reactions.values()]) is not None
        tp, fp, fn, tn = tp + (hit and label), fp + (hit and not label), fn + (not hit and label), tn + (not hit and not label)
    return {"n": len(rows), "tp": tp, "fp": fp, "fn": fn, "tn": tn, "precision": tp / max(1, tp + fp), "recall": tp / max(1, tp + fn)}


if __name__ == "__main__":
    for kind in sys.argv[1:] or ["hashing", "fastembed"]:
        os.environ["RAAZ_LEAK_EMBEDDER"] = kind
        get_settings.cache_clear()
        for name, rows in (("dev", DEV), ("test", TEST)):
            r = score(rows)
            print(f"{kind:10} {name:5} precision {r['precision']:.2f}  recall {r['recall']:.2f}  "
                  f"(tp {r['tp']} fp {r['fp']} fn {r['fn']} tn {r['tn']})")
