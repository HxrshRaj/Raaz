"""Ablation: vanilla hybrid RAG vs GraphRAG vs hybrid + graph expansion.

    python -m app.rag.graph_eval                            retrieval metrics only (seconds, no LLM)
    python -m app.rag.graph_eval --llm llama3.2:3b          also answers every question with a local Ollama model

Answers are graded by keyword groups written before any system was run: every group must have a match in the answer.
"""

from __future__ import annotations

import argparse
import json
import re
import time
from pathlib import Path
from typing import Any

import numpy as np
from sqlalchemy.orm import Session

from ..cases.registry import get_case
from . import graphrag as gr
from .evaluate import LABELLED
from .store import retrieve

OUT = Path(__file__).resolve().parents[2] / "evals" / "graphrag"
SYSTEMS = ("hybrid", "graphrag_local", "hybrid+graph")
K = 5

# Keyword groups for the 24 existing single-hop questions, same order as evaluate.LABELLED.
SINGLE_KEYS: list[list[str]] = [
    [r"lightning|surge"], [r"station|master|platform 1"], [r"platform"], [r"\bno\b|not|cannot|can't"], [r"key"],
    [r"stationmaster|cabinet"], [r"22:58|10:58"], [r"temperature|rigor|heart|watch|wearable"],
    [r"\bno\b|not|late|held|delay"], [r"4b|22:20|22:44"], [r"tanvi|sethi|kabir|rathore"], [r"woman|tanvi|sethi"],
    [r"cam-?7"], [r"kabir|rathore|22:4"], [r"04417|siding 4|10[:.]45"], [r"sunita"], [r"adrian|vale"],
    [r"rohan|deshmukh"], [r"11\.2|3\.1|meera"], [r"blunt|blow|22:30"], [r"armchair|raincoat|carriage|saloon|gate"],
    [r"paperweight|heavy"], [r"\bone\b|\b1\b|minute"], [r"tanvi|sethi"],
]


def _s(*refs: str) -> tuple[str, ...]:
    return refs


# (question, support groups: one accepted ref from EACH group is needed, answer keyword groups)
MULTI_HOP: list[tuple[str, list[tuple[str, ...]], list[str]]] = [
    ("Whose brother texted Adrian from the number ending 04417?",
     [_s("ev:ev_sms_thread"), _s("ev:ev_sim_record", "evx:ev_sim_record")], [r"sunita"]),
    ("Which company did the director of Kaveri Holdings help found?",
     [_s("ev:ev_ledger_kaveri", "ev:ev_t_meera_kaveri"), _s("doc:doc_valecore_press", "ev:ev_bank_slip")], [r"valecore"]),
    ("Who bought the platform ticket whose stub was found in the carriage?",
     [_s("ev:ev_ticket_stub"), _s("ev:ev_ticket_log", "evx:ev_ticket_log")], [r"rohan"]),
    ("At what real time was ticket PT-0412 sold, given the station clock error?",
     [_s("ev:ev_ticket_log", "evx:ev_ticket_log", "evx:ev_ticket_stub"), _s("evx:ev_clock_slow", "ev:ev_clock_slow", "ev:ev_t_gopal_clock", "ev:ev_t_hari_clock")],
     [r"22:37|10:37"]),
    ("Where was the person who paid for tea at 22:58 supposed to be, according to their own statement?",
     [_s("ev:ev_upi_ledger", "evx:ev_upi_ledger"), _s("ev:ev_stmt_kabir_post")], [r"security room"]),
    ("Which key locked the carriage, and where was it found?",
     [_s("evx:ev_key", "evx:ev_door_lock"), _s("ev:ev_key")], [r"adrian|his own|a\.?v", r"drain"]),
    ("Why could the spare key not have been used to lock the saloon?",
     [_s("ev:ev_key_register", "evx:ev_key_register"), _s("ev:ev_door_lock", "evx:ev_door_lock", "doc:doc_lock_manual")],
     [r"21:05|return|hook|cabinet"]),
    ("Which piece of clothing links the saloon armchair to the siding gate?",
     [_s("ev:ev_button", "evx:ev_button"), _s("ev:ev_gate_thread", "evx:ev_gate_thread")], [r"raincoat|coat"]),
    ("Two witnesses saw the man in the olive raincoat. Who are they?",
     [_s("ev:ev_t_gopal_olive"), _s("ev:ev_t_tanvi_sighting")], [r"gopal", r"tanvi"]),
    ("Who drank tea in the saloon with Adrian, and who sold it?",
     [_s("ev:ev_tea_cups", "ev:ev_t_tanvi_admission"), _s("ev:ev_upi_ledger", "ev:ev_tea_cups", "evx:ev_tea_cups")], [r"tanvi", r"gopal"]),
    ("Who signed off a camera as OK while its cable was unplugged?",
     [_s("ev:ev_maint_log"), _s("ev:ev_cam7_cable", "evx:ev_cam7_cable", "ev:ev_t_kabir_cam")], [r"kabir|rathore"]),
    ("Who changed the departure time in the working register, and when did the train really leave by station time?",
     [_s("ev:ev_t_hari_admission", "ev:ev_register", "evx:ev_register"), _s("ev:ev_cctv_platform", "ev:ev_signal_memo", "ev:ev_t_hari_admission", "ev:ev_t_gopal_train")],
     [r"hari", r"22:4[45]|10:4[45]|quarter to eleven"]),
    ("Whose lab notebooks are attached to the patent that Adrian filed, and what job did they hold at Valecore?",
     [_s("ev:ev_patent", "evx:ev_patent"), _s("evx:ev_dismissal")], [r"rohan", r"cto|technology officer"]),
    ("What did the arguing voice accuse Adrian of, and whose notebooks support that claim?",
     [_s("ev:ev_t_kabir_voices"), _s("ev:ev_patent", "evx:ev_patent")], [r"st[eo]l|theft|chura", r"rohan"]),
    ("Which statement about a phone call is contradicted by Adrian's call log, and how long was the call really?",
     [_s("ev:ev_stmt_meera_call"), _s("ev:ev_call_log", "evx:ev_call_log", "ev:ev_t_meera_admission")], [r"meera", r"four|4"]),
    ("Which documents did Adrian give the journalist, and who controls that company?",
     [_s("ev:ev_t_tanvi_pendrive"), _s("ev:ev_ledger_kaveri", "ev:ev_t_meera_kaveri")], [r"kaveri", r"meera"]),
    ("What did the stationmaster receive money for, and which object on the siding does it explain?",
     [_s("ev:ev_siding_receipt", "evx:ev_siding_receipt"), _s("ev:ev_t_hari_bribe", "evx:ev_siding_receipt")], [r"stabl|berth|siding", r"saloon|carriage"]),
    ("Was the stationmaster on camera at the real time Adrian's heart was about to stop?",
     [_s("ev:ev_cctv_platform", "evx:ev_cctv_platform"), _s("ev:ev_watch", "evx:ev_watch")], [r"\byes\b|was (?:in frame|on camera)|22:57|10:57"]),
    ("Which threat in Rohan's email matches the text from the unsaved number?",
     [_s("ev:ev_threat_email", "evx:ev_threat_email"), _s("ev:ev_sms_thread")], [r"press"]),
    ("Which object killed Adrian and who admits picking it up?",
     [_s("ev:ev_paperweight", "evx:ev_paperweight"), _s("ev:ev_t_rohan_confession")], [r"paperweight", r"rohan"]),
]


def grade(answer: str, keys: list[str]) -> bool:
    return all(re.search(k, answer.lower()) for k in keys)


def second_read(rows: list[dict[str, Any]], changes: list[dict[str, Any]]) -> dict[str, dict[str, list[int]]]:
    """[right, asked] per set and system after the corrections in second_read.json; the keyword grades stay in results.json."""
    fixed = {(c["set"], c["q"], c["system"]): c["correct"] for c in changes}
    out: dict[str, dict[str, list[int]]] = {}
    for r in rows:
        n = out.setdefault(r["set"], {}).setdefault(r["system"], [0, 0])
        n[0] += int(fixed.get((r["set"], r["q"], r["system"]), r["correct"]))
        n[1] += 1
    return out


def questions() -> list[dict[str, Any]]:
    out = [{"set": "single", "q": q, "support": [acc], "keys": k} for (q, acc), k in zip(LABELLED, SINGLE_KEYS, strict=True)]
    return out + [{"set": "multi", "q": q, "support": s, "keys": k} for q, s, k in MULTI_HOP]


def contexts(db: Session, cg: gr.CaseGraph, case_id: str, held: frozenset[str], q: str, k: int = K) -> dict[str, tuple[gr.Context, float]]:
    """Context and retrieval milliseconds for each system, with the same budget of k text units."""
    out = {}
    t0 = time.perf_counter()
    hits = retrieve(db, case_id=case_id, query=q, scopes=("case_doc", "evidence"), held=held, examined=held, k=k)
    hy = (time.perf_counter() - t0) * 1000
    out["hybrid"] = (gr.Context([gr.Unit(h.source_ref, h.title, h.text) for h in hits]), hy)
    t0 = time.perf_counter()
    out["graphrag_local"] = (gr.local_search(cg, q, k), (time.perf_counter() - t0) * 1000)
    t0 = time.perf_counter()
    out["hybrid+graph"] = (gr.Context(gr.expand(cg, q, [h.source_ref for h in hits], k)), hy + (time.perf_counter() - t0) * 1000)
    return out


def recall(units: list[gr.Unit], support: list[tuple[str, ...]], k: int) -> tuple[float, bool]:
    """(share of support groups covered, all covered) in the top k."""
    refs = {u.ref.split("#")[0] for u in units[:k]}
    got = [bool(refs & set(g)) for g in support]
    return sum(got) / len(got), all(got)


class Ollama:
    """Counts the tokens and seconds the local server reports."""

    def __init__(self, model: str, url: str = "http://127.0.0.1:11434") -> None:
        self.model, self.url = model, url
        self.reset()

    def reset(self) -> None:
        self.calls = self.prompt_tokens = self.output_tokens = 0
        self.seconds = 0.0

    def __call__(self, prompt: str, max_tokens: int = 160) -> str:
        import httpx

        r = httpx.post(f"{self.url}/api/chat", timeout=600, json={
            "model": self.model, "stream": False, "think": False, "messages": [{"role": "user", "content": prompt}],
            "options": {"temperature": 0, "seed": 0, "num_predict": max_tokens, "num_ctx": 4096}})
        r.raise_for_status()
        d = r.json()
        self.calls += 1
        self.prompt_tokens += d.get("prompt_eval_count", 0)
        self.output_tokens += d.get("eval_count", 0)
        self.seconds += (d["total_duration"] - d.get("load_duration", 0)) / 1e9
        return str(d["message"]["content"])


PROMPT = ("Records:\n{ctx}\n\nQuestion: {q}\nAnswer in one or two short sentences using only the records. "
          "If the records do not contain the answer, say so.")


def run(db: Session, llm: Ollama | None = None, global_n: int = 10, case_id: str = "aakhri_gaadi") -> dict[str, Any]:
    case = get_case(case_id)
    held = frozenset(e.key for e in case.evidence)
    t0 = time.perf_counter()
    cg = gr.build(case, held, held)
    build_ms = (time.perf_counter() - t0) * 1000
    kinds: dict[str, int] = {}
    for _, d in cg.g.nodes(data=True):
        kinds[d["kind"]] = kinds.get(d["kind"], 0) + 1
    mods = [gr.modularity(gr.build(case, held, held, seed=s)) for s in range(5)]
    out: dict[str, Any] = {"k": K, "graph": {"nodes": cg.g.number_of_nodes(), "edges": cg.g.number_of_edges(), "node_kinds": kinds,
        "text_units": len(cg.units), "communities": [len(c) for c in cg.communities], "build_ms": round(build_ms, 1),
        "modularity_5_seeds": {"mean": round(float(np.mean(mods)), 3), "std": round(float(np.std(mods, ddof=1)), 3)}}}
    if llm:
        llm.reset()
        cg.summaries = gr.summarise_with_llm(cg, llm)
        out["index_cost"] = {"llm_calls": llm.calls, "prompt_tokens": llm.prompt_tokens, "output_tokens": llm.output_tokens,
                             "seconds": round(llm.seconds, 1), "summaries": cg.summaries}
    rows = []
    qs = questions()
    contexts(db, cg, case_id, held, "warm up")
    for item in qs:
        for name, (ctx, ms) in contexts(db, cg, case_id, held, item["q"]).items():
            r3, r5 = recall(ctx.units, item["support"], 3), recall(ctx.units, item["support"], K)
            row = {"set": item["set"], "q": item["q"], "system": name, "recall@3": r3[0], "recall@5": r5[0],
                   "all_support@5": float(r5[1]), "retrieval_ms": ms, "refs": [u.ref for u in ctx.units]}
            if llm:
                llm.reset()
                ans = llm(PROMPT.format(ctx=ctx.text(), q=item["q"]), 80)
                row |= {"answer": ans, "correct": float(grade(ans, item["keys"])), "prompt_tokens": llm.prompt_tokens,
                        "output_tokens": llm.output_tokens, "llm_seconds": llm.seconds}
            rows.append(row)
        if llm:
            print(f"[{len(rows)}/{len(qs) * len(SYSTEMS)}] {item['q'][:60]}: "
                  + " ".join(str(int(r["correct"])) for r in rows[-3:]), flush=True)
    if llm:
        for item in [i for i in qs if i["set"] == "multi"][:global_n]:
            llm.reset()
            ans = gr.global_search(cg, item["q"], lambda p: llm(p, 80))
            rows.append({"set": "multi_first_n", "q": item["q"], "system": "graphrag_global", "answer": ans,
                         "correct": float(grade(ans, item["keys"])), "prompt_tokens": llm.prompt_tokens,
                         "output_tokens": llm.output_tokens, "llm_seconds": llm.seconds})
        first = {i["q"] for i in [i for i in qs if i["set"] == "multi"][:global_n]}
        out["same_subset_as_global"] = {s: float(np.mean([r["correct"] for r in rows if r["system"] == s and r["q"] in first]))
                                        for s in SYSTEMS}
        out["model"] = llm.model
    out["summary"] = summarise(rows)
    out["rows"] = rows
    return out


def summarise(rows: list[dict[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key in dict.fromkeys((r["set"], r["system"]) for r in rows):
        rs = [r for r in rows if (r["set"], r["system"]) == key]
        cols = [c for c, v in rs[0].items() if isinstance(v, (int, float))]
        out.setdefault(key[0], {})[key[1]] = {"n": len(rs)} | {c: round(float(np.mean([r[c] for r in rs])), 3) for c in cols}
    return out


def main() -> None:  # pragma: no cover
    from ..db import SessionLocal
    from ..main import init_database

    ap = argparse.ArgumentParser()
    ap.add_argument("--llm", help="Ollama model name; omit for retrieval metrics only")
    a = ap.parse_args()
    init_database()
    with SessionLocal() as db:
        res = run(db, Ollama(a.llm) if a.llm else None)
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / ("results.json" if a.llm else "retrieval.json")).write_text(json.dumps(res, indent=1, ensure_ascii=False), encoding="utf-8")
    print(json.dumps({"graph": res["graph"], "summary": res["summary"], "subset": res.get("same_subset_as_global")}, indent=1))


if __name__ == "__main__":  # pragma: no cover
    main()
