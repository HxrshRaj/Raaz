from __future__ import annotations

import json
import time

import pytest

from app import db as dbmod
from app.agents.tools import ToolContext, ToolError
from app.cases.registry import get_case
from app.engine.state import get_owned_session, load_view
from app.rag import graph_eval
from app.rag import graphrag as gr
from tests.helpers import Player
from tests.test_assistant import run_investigation

CASE = get_case("aakhri_gaadi")
ALL = frozenset(e.key for e in CASE.evidence)


@pytest.fixture(scope="module")
def cg() -> gr.CaseGraph:
    return gr.build(CASE, ALL, ALL)


def _ctx(player: Player, db) -> ToolContext:
    return ToolContext(db, load_view(db, get_owned_session(db, player.user_id, player.sid)), time.monotonic() + 20)


def test_graph_holds_nothing_the_player_has_not_found():
    held = frozenset({"ev_register"})
    g = gr.build(CASE, held, frozenset())
    assert {n for n in g.g if n.startswith("evidence:")} == {"evidence:ev_register"}
    assert not [u for u in g.units if u.ref.startswith("evx:")]  # held but not examined
    blob = json.dumps([list(g.g.nodes(data=True)), [u.text for u in g.units], g.summaries])
    for e in CASE.evidence:
        if e.key not in held:
            assert e.name not in blob and e.examined_detail not in blob, e.key


def test_build_is_deterministic(cg):
    again = gr.build(CASE, ALL, ALL)
    assert sorted(again.g.edges(data="rel")) == sorted(cg.g.edges(data="rel")) and again.communities == cg.communities


def test_entity_linking_prefers_the_longest_name(cg):
    assert cg.link("Did Rohan Deshmukh call Meera?") == ["person:rohan", "person:meera"]
    assert "person:rohan" not in cg.link("the subscriber is Sunita Deshmukh") or "term:sunita deshmukh" not in cg.g


def test_neighbours_and_typed_relations(cg):
    rel = {(r["relation"], r["id"]) for r in cg.neighbours("evidence:ev_watch")}
    assert {("found_at", "location:carriage"), ("concerns", "person:adrian"), ("records", "event:e_death")} <= rel


def test_shortest_path_hops_join_up_and_disconnected_is_none(cg):
    hops = cg.shortest_path("person:gopal", "evidence:ev_sim_record")
    assert hops
    ends = {"person:gopal"}
    for h in hops:
        assert cg.g.has_edge(h["from"], h["to"]) and {h["from"], h["to"]} & ends
        ends = {h["from"], h["to"]}
    assert "evidence:ev_sim_record" in ends
    lone = gr.build(CASE, ALL, ALL)
    lone.g.add_node("term:island", name="island", kind="term")
    assert lone.shortest_path("person:gopal", "term:island") is None


def test_who_knows_matches_the_dossiers(cg):
    want = {f"person:{c.key}" for c in CASE.characters if "kabir" in c.relationships}
    assert {r["id"] for r in cg.who_knows("person:kabir")} == want


def test_communities_are_disjoint_and_summarised(cg):
    members = [n for c in cg.communities for n in c]
    assert len(cg.communities) >= 2 and len(members) == len(set(members))
    assert len(cg.summaries) == len(cg.communities) and all(cg.summaries)
    assert gr.modularity(cg) > 0.3


def test_local_search_and_expansion_respect_the_budget(cg):
    ctx = gr.local_search(cg, "Who knows Kabir Rathore?", k=4)
    assert len(ctx.units) == 4 and any("knows" in r for r in ctx.relations)
    seeds = ["ev:ev_ticket_stub", "ev:ev_ticket_log"]
    refs = [u.ref for u in gr.expand(cg, "platform ticket", seeds, k=5)]
    assert refs[:2] == seeds and len(refs) == len(set(refs)) == 5


def test_global_search_maps_then_reduces(cg):
    calls: list[str] = []

    def llm(prompt: str) -> str:
        calls.append(prompt)
        return "NONE" if len(calls) == 1 else "The clock is slow."

    assert gr.global_search(cg, "why is the clock wrong", llm, max_communities=3) == "The clock is slow."
    assert len(calls) == 4 and calls[-1].count("The clock is slow.") == 2
    assert gr.global_search(cg, "x", lambda _p: "NONE") == "Not in the records."


def test_empty_graph_is_harmless():
    g = gr.build(CASE, frozenset(), frozenset())
    assert all(u.ref.startswith("doc:") for u in g.units) and gr.local_search(g, "anything").units


def test_eval_labels_are_valid(cg):
    refs = {u.ref.split("#")[0] for u in cg.units}
    qs = graph_eval.questions()
    assert [q["set"] for q in qs].count("single") == 24 and [q["set"] for q in qs].count("multi") == 20
    for q in qs:
        for group in q["support"]:
            assert set(group) <= refs, q["q"]
        if q["set"] == "multi":
            assert len(q["support"]) >= 2 and not graph_eval.grade(q["q"], q["keys"]), q["q"]


def test_recall_and_grading():
    u = [gr.Unit("ev:a#1", "", ""), gr.Unit("doc:b", "", "")]
    assert graph_eval.recall(u, [("ev:a",), ("doc:c", "doc:b")], 5) == (1.0, True)
    assert graph_eval.recall(u, [("ev:a",), ("doc:b",)], 1) == (0.5, False)
    assert graph_eval.grade("Rohan, the former CTO", ["rohan", "cto"]) and not graph_eval.grade("Rohan", ["rohan", "cto"])


def test_graph_tools_are_scoped_to_the_player(player: Player):
    player.inspect("platform", "h_timetable")
    with dbmod.SessionLocal() as db:
        ctx = _ctx(player, db)
        assert ctx.call("graph_neighbours", {"entity": "ev_timetable"})["total"] >= 1
        for hidden in ("ev_watch", "Adrian's smartwatch"):
            with pytest.raises(ToolError):
                ctx.call("graph_neighbours", {"entity": hidden})
        with pytest.raises(ToolError):
            ctx.call("graph_path", {"a": "rohan", "b": "ev_sim_record"})
        with pytest.raises(ToolError):
            ctx.call("graph_neighbours", {"entity": "rohan", "limit": 999})
        known = ctx.call("who_knows", {"person": "Rohan"})
        assert {k["name"] for k in known["known_by"]} == {CASE.char(c).name for c in ("meera", "tanvi")}
        with pytest.raises(ToolError):
            ctx.call("who_knows", {"person": "ev_timetable"})


def test_agent_uses_the_graph_for_relationship_questions(player: Player):
    player.inspect("platform", "h_timetable")
    run = run_investigation(player, "How is Gopal connected to Rohan?")
    assert run["status"] == "succeeded", run
    tools = {s["tool"] for s in run["steps"]}
    assert {"who_knows", "graph_path"} <= tools and "relations" in run["plan"]
    assert any("Shortest link" in f["text"] for f in run["result"]["observed"])


def test_committed_answers_give_the_documented_scores():
    import json

    from app.rag.graph_eval import OUT, second_read

    rows = json.loads((OUT / "results.json").read_text(encoding="utf-8"))["rows"]
    changes = json.loads((OUT / "second_read.json").read_text(encoding="utf-8"))
    keys = {(r["set"], r["q"], r["system"]) for r in rows}
    assert all((c["set"], c["q"], c["system"]) in keys for c in changes)
    got = second_read(rows, changes)
    assert got["single"] == {"hybrid": [21, 24], "graphrag_local": [15, 24], "hybrid+graph": [19, 24]}
    assert got["multi"] == {"hybrid": [5, 20], "graphrag_local": [7, 20], "hybrid+graph": [7, 20]}
