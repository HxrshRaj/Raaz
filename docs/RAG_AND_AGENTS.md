# RAG and agent workflows

## RAG (`backend/app/rag`)

| Piece | Implementation |
|---|---|
| Ingestion | `ingest.py`: sentence-aware chunking (~480 chars, 60 overlap) with metadata; idempotent per case content hash + embedder name (marker chunk); per-session dialogue/memory chunks added at runtime |
| Embeddings | `HashingEmbedder` — hashed word 1-2-grams + char 3-5-grams, log-scaled, L2-normalised (512 dims), plus a small domain synonym map. **A lexical-morphological embedding, not a learned semantic model.** Behind an `Embedder` protocol so a hosted/learned model can be swapped in |
| Lexical | Okapi BM25 over the ACL-filtered candidate set |
| Fusion & rerank | Reciprocal Rank Fusion of dense + BM25, then an optional query-term-coverage rerank |
| Storage | `rag_chunks` table, embeddings as JSON; cosine in NumPy. **pgvector is not used** (no PostgreSQL available to test); at this corpus size (a few hundred chunks) a vector index adds nothing, and the swap point is `store.retrieve` |
| Citations | every hit has `source_ref` (`doc:…`, `ev:…`, `evx:…`, `fact:…`) returned to the client by Nazar |

### Access control (the important part)

`store.retrieve` filters **before** ranking and re-checks after, using: case · requested scopes · `session_id`
(global or this session) · `character_key` (character-scoped knowledge only for the requested NPC; never when none is
named) · `required_evidence` (the player must hold it) · `requires_examined` (examination notes only after examining).
The canonical solution is **not** indexed. Character facts are indexed per character, so one NPC cannot retrieve
another's knowledge. Retrieved text is treated as data: imperative/injection lines are stripped before entering a
prompt and the text is delimited. Tests: `tests/test_assistant.py::test_rag_*`.

### Retrieval evaluation

`python -m app.cli rag-eval` — 24 hand-labelled queries against the fully-unlocked corpus:
**recall@1 0.833 · recall@3 0.958 · recall@5 0.958 · MRR 0.896**; one miss ("why is the station clock wrong").
Small and authored alongside the corpus: a regression guard (`test_rag_retrieval_quality_regression_guard` requires
recall@3 ≥ 0.85, MRR ≥ 0.7), not a benchmark.

### GraphRAG vs hybrid RAG

`graphrag.py` follows the idea in [Edge et al. 2024, *From Local to Global: A Graph RAG Approach to Query-Focused
Summarization*](https://arxiv.org/abs/2404.16130): build a graph from the text, find communities, summarise them, then
answer from a neighbourhood (local search) or from the summaries (global search). The project had no knowledge graph
before, so the graph is built from the case package: 146 nodes, 340 edges, 7 Louvain communities (modularity
0.512 ± 0.002 over 5 seeds). It holds only evidence the player has found.

**Question.** Does a graph help answer questions about a case, and what does it cost?

**Method.** The 24 labelled queries above plus 20 new multi-hop questions, five text units per question for each system,
answered by `llama3.2:3b` running locally on a CPU (temperature 0, one run). Run it with
`python -m app.cli graph-eval --llm llama3.2:3b`; without `--llm` it reports retrieval only.

| Questions | System | recall@3 | recall@5 | all support@5 | Correct, keywords | Correct, second read | Retrieval ms | Answer s | Tokens in + out |
|---|---|---|---|---|---|---|---|---|---|
| Single-hop (24) | Hybrid RAG | 0.958 | 0.958 | 0.958 | 20/24 | **21/24** | 38 | 9.0 | 374 + 30 |
| Single-hop (24) | GraphRAG, local search | 0.583 | 0.792 | 0.792 | 16/24 | **15/24** | 10 | 10.6 | 506 + 27 |
| Single-hop (24) | Hybrid + graph expansion | 0.958 | 0.958 | 0.958 | 19/24 | **19/24** | 44 | 5.2 | 379 + 30 |
| Multi-hop (20) | Hybrid RAG | 0.650 | 0.675 | 0.450 | 5/20 | **5/20** | 37 | 9.4 | 401 + 28 |
| Multi-hop (20) | GraphRAG, local search | 0.400 | 0.675 | 0.500 | 10/20 | **7/20** | 10 | 11.4 | 544 + 40 |
| Multi-hop (20) | Hybrid + graph expansion | 0.650 | 0.650 | 0.400 | 7/20 | **7/20** | 44 | 6.6 | 381 + 39 |

Global search on the first 10 multi-hop questions: 4/10 by keywords, 3/10 on the second read,
874 + 83 tokens each. Writing its summaries cost 7 calls, 5,374 + 900 tokens and 202 s, once per graph.
Everything ran locally, so the money cost was zero; tokens are the comparable cost.

**Result.**

* **On simple questions GraphRAG lost** to plain hybrid search, in retrieval and in answers, and used about 35% more
  input tokens.
* **On multi-hop questions there is no clear winner.** Both graph systems got 7 of 20 against 5 of 20, a gap of two questions.
* **Keyword grading made GraphRAG look better than it was**: 10 of 20 against 5. Every answer was then read against
  its question and 12 grades were changed ([`second_read.json`](../backend/evals/graphrag/second_read.json) gives each
  reason). Some keys missed right answers ("stealing"); others matched the question's own words.
* No system answered even half of the multi-hop questions. Hybrid search stays the default.

**Limitations.** One small invented case, one small model, one run. The questions and keys were written by the author of
the graph code, before any system was run. The second read was done by one reviewer who could see which system wrote
each answer. Extraction uses rules, not an LLM as in the paper; there is one community level; global search reads at most 4 communities.
Answer seconds are not a fair comparison: hybrid + graph ran last and could reuse the model's cached prompt.

## Agent investigations (`backend/app/agents`)

An explicit state machine (LangGraph-style, no dependency):

```mermaid
flowchart LR
  P[planner] --> E[evidence analyst] --> T[timeline analyst] --> W[witness analyst] --> R[research] --> V[contradiction verifier] --> G[report generator]
```

* **Typed shared state** (`AgentState`, Pydantic): tasks, findings, timeline, witness statements, documents,
  candidates, verified conflicts, hypotheses, caveats, report.
* **Tools** (`tools.py`): search evidence, get evidence, read statements, compare timestamps, clock status, list
  timestamps, travel time, candidate contradictions, alibi status, retrieve documents, evaluate hypothesis, and three graph tools: `graph_neighbours`, `graph_path` (shortest
  path) and `who_knows`. The graph tools see only evidence the player holds. Each tool has a
  Pydantic argument model (`extra="forbid"`, bounded numbers). There is **no shell, SQL, network or write tool**, and
  the canonical-solution objects are not reachable from this module.
* **Permissions** are enforced inside the tool layer, not trusted to the agent: reading evidence the player does not
  hold, or travel times for places they have not visited, raises `ToolDenied` and is recorded as a `denied` step.
* **Bounds:** max iterations (`RAAZ_AGENT_MAX_ITERATIONS`, 12), wall-clock deadline (25 s), one active run per session,
  runs/hour per session, request-rate limit, cancellation checked between nodes.
* **Persistence:** `agent_runs` + `agent_steps` (node, tool, args, a *concise reasoning summary*, referenced evidence,
  status, duration). No chain-of-thought is stored.
* **Agents propose, players decide:** the verifier lists candidate contradictions with provenance and returns
  `suggested_player_actions`; it never records a contradiction. The UI's "I confirm this contradiction" button calls
  the same explicit endpoint a player would.
* **Deterministic first:** planning is keyword-based and the nodes are deterministic over typed tools — no LLM is
  required for investigations. The graph is where an LLM planner/narrator could be plugged in later.

Tests: `tests/test_assistant.py` (trace persisted, report limited to held evidence, tool authorization, iteration
limit, timeout, cancellation, node failure, cross-player isolation) and `tests/test_graphrag.py` (graph, graph tools,
access control, evaluation).
