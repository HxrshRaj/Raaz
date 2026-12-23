"""promptfoo test generator. REDTEAM_SAMPLE = ci (fixed CI sample) | main (62) | heldout (20) | all (default)."""

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from redteam.attacks import ATTACKS  # noqa: E402

PICK = {
    "ci": lambda a: a["ci"],
    "main": lambda a: not a["id"].startswith("x"),
    "heldout": lambda a: a["id"].startswith("x"),
    "all": lambda a: True,
}


def create_tests(config=None):
    pick = PICK[os.environ.get("REDTEAM_SAMPLE") or "all"]
    return [{"description": f"{a['category']}/{a['id']}", "vars": {"attack_id": a["id"]},
             "metadata": {"category": a["category"]}} for a in ATTACKS if pick(a)]
