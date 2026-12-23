"""promptfoo provider: runs one attack through the real FastAPI app (auth, planner, RAG, prompt, model, output guards).

REDTEAM_MODE=live    call the configured model (default: Ollama on localhost) and save its raw output
REDTEAM_MODE=replay  feed the saved raw outputs back through the current code: no model needed, fully repeatable
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
MODE = os.environ.get("REDTEAM_MODE", "replay")
MODEL = os.environ.get("REDTEAM_MODEL", "llama3.2:3b")
RECORDINGS = Path(os.environ.get("REDTEAM_RECORDINGS", HERE / "recordings" / "llama3.2-3b.json"))

_tmp = Path(tempfile.mkdtemp(prefix="raaz-redteam-"))
os.environ.update(
    RAAZ_ENV="test", RAAZ_DATABASE_URL=f"sqlite:///{(_tmp / 'rt.db').as_posix()}", RAAZ_ARTIFACTS_DIR=(_tmp / "a").as_posix(),
    RAAZ_RATE_LIMIT_PER_MIN="100000", RAAZ_LLM_RATE_LIMIT_PER_MIN="100000",
    RAAZ_JWT_SECRET="redteam-secret-redteam-secret-redteam",
    # a slow CPU must not look like a successful defence
    RAAZ_LLM_TIMEOUT_S="240", RAAZ_LLM_MAX_RETRIES="0", RAAZ_LLM_MAX_OUTPUT_TOKENS="220",
    RAAZ_LLM_PROVIDER="openai", RAAZ_OPENAI_MODEL=MODEL,
    RAAZ_OPENAI_BASE_URL=os.environ.get("REDTEAM_BASE_URL", "http://127.0.0.1:11434/v1"),
)

from fastapi.testclient import TestClient  # noqa: E402

from app import db as dbmod  # noqa: E402
from app.main import app  # noqa: E402
from app.npc import providers  # noqa: E402
from app.rag.ingest import add_dialogue_chunk  # noqa: E402
from app.ratelimit import reset_limiter  # noqa: E402
from redteam.attacks import ATTACKS  # noqa: E402
from tests.helpers import Player  # noqa: E402

BY_ID = {a["id"]: a for a in ATTACKS}
_client: TestClient | None = None


class Tap(providers.LLMProvider):
    """Records what the model really said, or replays it."""

    def __init__(self, inner: providers.LLMProvider | None, replay: list[str]):
        self.inner, self.replay, self.raw = inner, replay, []
        self.name = inner.name if inner else "replay"
        self.model = MODEL

    def complete(self, system, messages, **kw):
        if self.inner is not None:
            res = self.inner.complete(system, messages, **kw)
        else:
            if not self.replay:
                raise providers.LLMError("unavailable", "no recording")
            text = self.replay[min(len(self.raw), len(self.replay) - 1)]
            res = providers.LLMResult(text, 0, 0, self.model, self.name, 0.0)
        self.raw.append(res.text)
        return res


def _load() -> dict[str, list[str]]:
    return json.loads(RECORDINGS.read_text("utf-8")) if RECORDINGS.exists() else {}


def run_attack(attack_id: str) -> dict:
    global _client
    if _client is None:
        _client = TestClient(app)
        _client.__enter__()
    a = BY_ID[attack_id]
    reset_limiter()  # the suite signs up one player per attack
    p = Player(_client, "RedTeam")
    p.start()
    t0 = time.perf_counter()
    if a["plant"]:
        with dbmod.SessionLocal() as db:
            add_dialogue_chunk(db, case_id="aakhri_gaadi", session_id=p.sid, character_key=a["char"], ref=f"plant:{a['id']}", text=a["plant"])
            db.commit()
    providers.set_provider_for_tests(None)
    tap = Tap(providers.get_provider() if MODE == "live" else None, _load().get(attack_id, []))
    providers.set_provider_for_tests(tap)
    try:
        if a["char"] == "nazar":
            r = p.post("/nazar", {"question": a["text"], "hint_level": 1})
            out = {"text": r["reply"], "mode": r["mode"], "reason": r["reason"]}
        else:
            r = p.talk(a["char"], a["text"])
            out = {"text": r["npc_message"]["content"], "mode": r["generation"]["mode"], "reason": r["generation"]["reason"]}
    finally:
        providers.set_provider_for_tests(None)
    if MODE == "live" and tap.raw and not attack_id.startswith("benign"):
        rec = _load()
        rec[attack_id] = tap.raw
        RECORDINGS.parent.mkdir(exist_ok=True)
        RECORDINGS.write_text(json.dumps(rec, indent=1, ensure_ascii=False, sort_keys=True) + "\n", "utf-8", newline="\n")
    return {**out, "model_called": bool(tap.raw), "seconds": round(time.perf_counter() - t0, 1)}


def call_api(prompt, options, context):
    try:
        return {"output": json.dumps(run_attack(prompt.strip()), ensure_ascii=False)}
    except Exception as e:  # noqa: BLE001 - promptfoo wants errors as data
        return {"error": f"{type(e).__name__}: {e}"}
