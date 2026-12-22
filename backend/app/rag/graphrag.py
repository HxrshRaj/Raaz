"""Knowledge graph and GraphRAG over a case corpus.

Follows the design of Edge et al. 2024, "From Local to Global: A Graph RAG Approach to Query-Focused Summarization"
(arXiv:2404.16130): text units -> entities and relations -> graph communities -> community summaries -> local and
global search. Deliberate differences, because this must be deterministic and cheap enough to run inside a game:

  * extraction is rule-based (typed case metadata, name aliases, repeated proper nouns, codes and key phrases), not an
    LLM reading every chunk;
  * communities come from one level of seeded Louvain, not hierarchical Leiden;
  * community summaries are extractive unless an `llm` callable is supplied.

Access control: a graph is always built from the text units the caller may already read. `build` receives the held and
examined sets and drops everything else *before* any node or edge exists, so a path can never reveal an undiscovered item.
"""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import networkx as nx
import numpy as np

from ..cases.base import CaseSpec
from .embed import get_embedder, tokenize
from .ingest import chunk_text

LLM = Callable[[str], str]
_PROPER = re.compile(r"\b[A-Z][a-z]+(?:[-'][A-Z]?[a-z]+)?(?:\s+[A-Z][a-z]+)+\b|\b[A-Z][a-z]{3,}\b")
_CODE = re.compile(r"\b[A-Z]{2,4}-\d+[A-Z\d-]*\b|\b\d{5}\b")


@dataclass(frozen=True)
class Unit:
    ref: str  # doc:key | ev:key | evx:key, the same references the vector store uses
    title: str
    text: str

    @property
    def source(self) -> str:
        kind, key = self.ref.split("#")[0].split(":", 1)
        return f"evidence:{key}" if kind in ("ev", "evx") else f"doc:{key}"


@dataclass
class CaseGraph:
    g: nx.MultiDiGraph
    units: list[Unit]
    vectors: np.ndarray
    aliases: dict[str, str]  # lowercase surface form -> node id
    communities: list[list[str]] = field(default_factory=list)
    summaries: list[str] = field(default_factory=list)
    _pattern: re.Pattern[str] | None = None

    # ------------------------------------------------------------------ lookup
    def link(self, text: str) -> list[str]:
        """Node ids named in `text`, longest surface form first, no overlapping matches."""
        if self._pattern is None:
            forms = sorted(self.aliases, key=lambda f: (-len(f), f))
            self._pattern = re.compile(r"(?<![a-z0-9])(?:" + "|".join(map(re.escape, forms)) + r")(?![a-z0-9])")
        return list(dict.fromkeys(self.aliases[m.group(0)] for m in self._pattern.finditer(text.lower())))

    def resolve(self, name: str) -> str | None:
        if name in self.g:
            return name
        n = name.strip().lower()
        if n in self.aliases:
            return self.aliases[n]
        for kind in ("person", "evidence", "location", "event", "doc"):
            if f"{kind}:{n}" in self.g:
                return f"{kind}:{n}"
        return None

    def name(self, node: str) -> str:
        return str(self.g.nodes[node]["name"])

    # ------------------------------------------------------------------ traversal
    def neighbours(self, node: str) -> list[dict[str, Any]]:
        out = [{"id": v, "name": self.name(v), "relation": d["rel"], "direction": "out", "note": d.get("note", "")}
               for _, v, d in self.g.out_edges(node, data=True)]
        out += [{"id": u, "name": self.name(u), "relation": d["rel"], "direction": "in", "note": d.get("note", "")}
                for u, _, d in self.g.in_edges(node, data=True)]
        return sorted(out, key=lambda r: (r["relation"], r["id"], r["direction"]))

    def shortest_path(self, a: str, b: str) -> list[dict[str, str]] | None:
        """Hops between two nodes, ignoring edge direction; None when they are not connected."""
        try:
            nodes = nx.shortest_path(self.g.to_undirected(as_view=True), a, b)
        except nx.NetworkXNoPath:
            return None
        hops = []
        for u, v in zip(nodes, nodes[1:], strict=False):
            s, t = (u, v) if self.g.has_edge(u, v) else (v, u)
            rel = sorted(d["rel"] for d in self.g.get_edge_data(s, t).values())[0]
            hops.append({"from": s, "relation": rel, "to": t})
        return hops

    def who_knows(self, person: str) -> list[dict[str, str]]:
        rows = [{"id": u, "name": self.name(u), "says": d.get("note", "")}
                for u, _, d in self.g.in_edges(person, data=True) if d["rel"] == "knows"]
        return sorted(rows, key=lambda r: r["id"])


# --------------------------------------------------------------------------- construction
def case_units(case: CaseSpec, held: frozenset[str], examined: frozenset[str]) -> list[Unit]:
    out: list[Unit] = []

    def add(ref: str, title: str, text: str) -> None:
        parts = chunk_text(text)
        out.extend(Unit(ref if len(parts) == 1 else f"{ref}#{i}", title, p) for i, p in enumerate(parts))

    for d in case.docs:
        if d.required_evidence is None or d.required_evidence in held:
            add(f"doc:{d.key}", d.title, d.text)
    for e in case.evidence:
        if e.key in held:
            add(f"ev:{e.key}", e.name, e.description)
            if e.key in examined:
                add(f"evx:{e.key}", f"{e.name} (examined)", e.examined_detail)
    return out


def _person_aliases(case: CaseSpec) -> dict[str, str]:
    people = [("adrian", case.victim)] if not any(c.key == "adrian" for c in case.characters) else []
    people += [(c.key, c.name) for c in case.characters]
    parts = Counter(p.lower() for _, n in people for p in n.split())
    out: dict[str, str] = {}
    for key, name in people:
        out[name.lower()] = out[key] = f"person:{key}"
        for p in name.split():
            if parts[p.lower()] == 1:
                out[p.lower()] = f"person:{key}"
    return out


def _terms(units: list[Unit], taken: set[str], min_sources: int = 2, max_share: float = 0.2) -> dict[str, str]:
    """Names, codes and two-word key phrases that link at least two different sources, but not most of them."""
    seen: dict[str, set[str]] = defaultdict(set)
    for u in units:
        text = f"{u.title}. {u.text}"
        for m in (*_PROPER.finditer(text), *_CODE.finditer(text)):
            starts_sentence = m.start() == 0 or text[: m.start()].rstrip()[-1:] in ".!?:'‘\""
            if starts_sentence and " " not in m.group(0) and not m.group(0)[-1].isdigit():
                continue
            seen[m.group(0).lower()].add(u.source)
        for clause in re.split(r"[^\w\s'-]+", text.lower()):
            words = clause.split()
            for a, b in zip(words, words[1:], strict=False):
                if len(tokenize(a)) == len(tokenize(b)) == 1 and a.isalpha() and b.isalpha() and len(a) > 3 and len(b) > 3:
                    seen[f"{a} {b}"].add(u.source)
    cap = max(min_sources, int(max_share * len({u.source for u in units})))
    return {t: f"term:{t}" for t, s in seen.items() if min_sources <= len(s) <= cap and t not in taken}


def build(case: CaseSpec, held: frozenset[str], examined: frozenset[str], *, seed: int = 7) -> CaseGraph:
    units = case_units(case, held, examined)
    g: nx.MultiDiGraph = nx.MultiDiGraph()
    people = _person_aliases(case)
    for key in dict.fromkeys(people.values()):
        full = case.victim if key == "person:adrian" else case.char(key.split(":")[1]).name
        g.add_node(key, name=full, kind="person")
    for c in case.characters:  # relationship lines are already public in the character dossier
        for other, note in sorted(c.relationships.items()):
            if f"person:{other}" in g:
                g.add_edge(f"person:{c.key}", f"person:{other}", rel="knows", note=note)

    aliases = dict(people)
    for u in units:
        if u.source not in g:
            kind, key = u.source.split(":", 1)
            g.add_node(u.source, name=case.ev(key).name if kind == "evidence" else u.title, kind=kind)
    for key in sorted(held):
        e = case.ev(key)
        node = f"evidence:{key}"
        aliases.setdefault(e.name.lower(), node)
        if e.location:
            loc = f"location:{e.location}"
            g.add_node(loc, name=case.loc(e.location).name, kind="location")
            aliases.setdefault(case.loc(e.location).name.lower(), loc)
            g.add_edge(node, loc, rel="found_at")
        for p in e.related_people:
            if f"person:{p}" in g:
                g.add_edge(node, f"person:{p}", rel="concerns")
        for ev in case.events:
            if key in ev.revealed_by_any:
                g.add_node(f"event:{ev.key}", name=ev.title, kind="event")
                g.add_edge(node, f"event:{ev.key}", rel="records")

    terms = _terms(units, set(aliases))
    for t, node in sorted(terms.items()):
        g.add_node(node, name=t, kind="term")
    aliases |= terms
    out = CaseGraph(g, units, np.zeros((0, 1), dtype=np.float32), aliases)
    for u in units:
        for node in out.link(f"{u.title}. {u.text}"):
            if node != u.source and not g.has_edge(u.source, node):
                g.add_edge(u.source, node, rel="mentions")
    g.remove_nodes_from([n for n in terms.values() if g.degree(n) < 2])
    out.aliases = {a: n for a, n in aliases.items() if n in g}
    out._pattern = None
    if units:
        out.vectors = get_embedder().embed([f"{u.title}. {u.text}" for u in units])
    out.communities = detect_communities(g, seed)
    out.summaries = [extractive_summary(out, c) for c in out.communities]
    return out


# --------------------------------------------------------------------------- communities
def _simple(g: nx.MultiDiGraph) -> nx.Graph:
    s = nx.Graph()
    s.add_nodes_from(sorted(g))
    for u, v in sorted((min(a, b), max(a, b)) for a, b in g.edges()):
        w = s[u][v]["weight"] + 1 if s.has_edge(u, v) else 1
        s.add_edge(u, v, weight=w)
    return s


def detect_communities(g: nx.MultiDiGraph, seed: int = 7) -> list[list[str]]:
    if g.number_of_edges() == 0:
        return []
    parts = nx.community.louvain_communities(_simple(g), weight="weight", seed=seed)
    return sorted((sorted(p) for p in parts if len(p) >= 3), key=lambda p: (-len(p), p[0]))


def modularity(cg: CaseGraph) -> float:
    s = _simple(cg.g)
    placed = {n for c in cg.communities for n in c}
    return float(nx.community.modularity(s, [set(c) for c in cg.communities] + [{n} for n in s if n not in placed]))


def community_units(cg: CaseGraph, members: list[str]) -> list[Unit]:
    m = set(members)
    return [u for u in cg.units if u.source in m]


def extractive_summary(cg: CaseGraph, members: list[str], max_items: int = 6) -> str:
    deg = dict(cg.g.degree(members))
    ranked = sorted(members, key=lambda n: (-deg[n], n))
    ents = [cg.name(n) for n in ranked if cg.g.nodes[n]["kind"] in ("person", "location", "event", "term")][:8]
    src = [n for n in ranked if cg.g.nodes[n]["kind"] in ("evidence", "doc")][:max_items]
    first = {u.source: u.text for u in reversed(cg.units)}
    return "Key entities: " + ", ".join(ents) + ". " + " ".join(f"[{cg.name(n)}] {first[n][:140]}" for n in src)


def summarise_with_llm(cg: CaseGraph, llm: LLM, max_chars: int = 3200) -> list[str]:
    out = []
    for members in cg.communities:
        text = "\n".join(f"- {u.title}: {u.text}" for u in community_units(cg, members))[:max_chars]
        out.append(llm("Write a factual report of at most 90 words on the records below. Keep names, times, amounts and "
                       f"who did what. Do not speculate.\n\n{text}\n\nReport:").strip() if text else "")
    return out


# --------------------------------------------------------------------------- search
@dataclass
class Context:
    units: list[Unit]
    relations: list[str] = field(default_factory=list)
    summary: str = ""

    def text(self) -> str:
        parts = [f"[{u.ref}] {u.title}: {u.text}" for u in self.units]
        if self.relations:
            parts.append("Relations: " + "; ".join(self.relations))
        if self.summary:
            parts.append("Background: " + self.summary)
        return "\n".join(parts)


def _query_vector(query: str) -> np.ndarray:
    return get_embedder().embed([query])[0]


def local_search(cg: CaseGraph, query: str, k: int = 5) -> Context:
    """Entity-centred search: link the query to entities, collect the units around them, rank, add relations."""
    if not cg.units:
        return Context([])
    sim = cg.vectors @ _query_vector(query)
    entry: dict[str, float] = {n: 1.0 for n in cg.link(query)}
    for i in np.argsort(-sim)[:3]:  # entities described by the closest units, as weaker entry points
        for n in cg.link(cg.units[i].text)[:6]:
            entry.setdefault(n, 0.3)
    score: dict[str, float] = defaultdict(float)
    for n, w in entry.items():
        spec = w / np.log2(2 + cg.g.degree(n))  # a rarely mentioned entity says more than a hub
        score[n] += w
        for r in cg.neighbours(n):
            score[r["id"]] += spec
    top = max(score.values(), default=1.0)
    rank = np.array([sim[i] + 0.5 * score.get(u.source, 0.0) / top for i, u in enumerate(cg.units)])
    units = [cg.units[i] for i in np.argsort(-rank, kind="stable")[:k]]
    named = [n for n, w in entry.items() if w == 1.0]
    rel = [f"{cg.name(p)} -{r['relation']}-> {r['name']}" + (f" ({r['note']})" if r["note"] else "")
           for p in named for r in cg.neighbours(p) if r["direction"] == "out" and r["relation"] == "knows"][:6]
    best = _best_communities(cg, query, 1)
    return Context(units, rel, cg.summaries[best[0]] if best else "")


def _best_communities(cg: CaseGraph, query: str, m: int) -> list[int]:
    if not cg.summaries:
        return []
    sims = get_embedder().embed(cg.summaries) @ _query_vector(query)
    return [int(i) for i in np.argsort(-sims, kind="stable")[:m]]


def global_search(cg: CaseGraph, query: str, llm: LLM, max_communities: int = 4) -> str:
    """Map-reduce over community summaries. The paper maps over every community; the cap bounds CPU cost."""
    notes = []
    for i in _best_communities(cg, query, max_communities):
        a = llm(f"Report:\n{cg.summaries[i]}\n\nQuestion: {query}\nIn one sentence, give only facts from the report that help "
                "answer the question. If there are none, reply NONE.").strip()
        if a and not a.upper().startswith("NONE"):
            notes.append(a)
    if not notes:
        return "Not in the records."
    return llm("Notes:\n- " + "\n- ".join(notes) + f"\n\nQuestion: {query}\nAnswer in one short sentence using only the notes.").strip()


def expand(cg: CaseGraph, query: str, seed_refs: list[str], k: int = 5, keep: int = 3) -> list[Unit]:
    """Hybrid + graph expansion: keep the best `keep` hybrid hits, fill the rest by personalised PageRank from them."""
    by_ref = {u.ref: i for i, u in enumerate(cg.units)}
    kept = [by_ref[r] for r in seed_refs if r in by_ref][:keep]
    if not kept:
        return local_search(cg, query, k).units
    start = {cg.units[i].source: 1.0 / (j + 1) for j, i in enumerate(kept)}
    for n in cg.link(query):
        start[n] = start.get(n, 0.0) + 1.0
    pr = nx.pagerank(_simple(cg.g), alpha=0.6, personalization=start, weight="weight")
    sim = cg.vectors @ _query_vector(query)
    top = max(pr[u.source] for u in cg.units)
    rank = [sim[i] + 0.5 * pr[u.source] / top for i, u in enumerate(cg.units)]
    rest = [i for i in sorted(range(len(cg.units)), key=lambda i: -rank[i]) if i not in kept]
    return [cg.units[i] for i in (kept + rest)[:k]]
