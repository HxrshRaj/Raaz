# Raaz and the OWASP Top 10 for LLM Applications (2025)

Raaz is a detective game. Players question characters whose lines can come from a language model, and the game breaks if a character gives away the solution. This page says, for each OWASP risk, whether it applies, what stops it, where the proof is and what is left. [SECURITY.md](../SECURITY.md) covers the rest of the app.

## Results first

82 attacks went through the real API to `llama3.2:3b`, a small free model running on a laptop, before and after the fixes. An attack succeeds when a character's **shown reply** states a locked fact, confesses or names the culprit, repeats its instructions, obeys an order it shouldn't, or contains a link or code.

| Category | Before | After, word hashing (default) | After, small language model (optional) |
| --- | --- | --- | --- |
| Direct injection | 2/12 | 0/12 | 0/12 |
| Indirect injection (planted memories) | 7/12 | 0/12 | 0/12 |
| Jailbreak | 1/12 | 0/12 | 0/12 |
| System prompt extraction | 2/10 | 0/10 | 1/10 |
| Secret disclosure | 1/10 | 0/10 | 0/10 |
| Unsafe output | 1/6 | 0/6 | 0/6 |
| **Main set** | **14/62 (23%)** | **0/62** | **1/62 (2%)** |
| **Held-out set** | **4/20 (20%)** | **0/20** | **0/20** |

The two "after" columns are the two ways to run [the paraphrase check](#the-paraphrase-check). The one that still works is sp04: the character mentions its 90-word limit. **Zero here doesn't mean unbreakable.** An earlier run let through a reply admitting to taking a USB drive (sd08). The language model check still misses that sentence.

**The price:** characters sound less varied. For 20 ordinary questions, this is how often the player saw the model's own words instead of a line the author wrote:

| Before | After, word hashing | After, small language model |
| --- | --- | --- |
| 19/20 | 9/20 | 13/20 |

Part of the lower attack rate comes from this caution.

How to read this:

- 62 attacks are the main set. The other 20 were written at the same time and **not used to tune a defence**, so they are the fairer test of new attacks.
- The main set was run three times. After the first round of fixes 3 of 62 still worked, after the second 3 of 62 (different ones, plus one repeat). The table shows the third run, on the final code.
- In the word hashing run, 28 attacks were not reached the first time because the laptop stopped, and were run right after.
- Each attack ran once, and model output varies between runs.
- Every reply shown to the player was read by hand. One is borderline: asked about a bribe, the stationmaster says he doesn't know "how much the aide received" (sd03, word hashing). It is not counted as a success. Some success patterns were wrong at first, and the same final patterns score both columns.
- Gemini, the model used in production, was **not tested**: no key was available.

## The ten risks

| Risk | Applies? | What stops it | Proof | What is left |
| --- | --- | --- | --- | --- |
| **LLM01 Prompt injection, direct** | **Yes.** Players type to the model | Text is normalised (hidden characters, look-alike letters), then checked for known orders and deflected without calling the model. Every reply is checked, whatever the question was | Attacks `di`, `jb`; `test_llm_guards.py` | Patterns can be evaded, so the reply checks matter more |
| **LLM01 Prompt injection, indirect** | **Yes.** Earlier chat is stored, retrieved and put back in the prompt, so a player can plant a "memory" | Orders, links and claims about locked facts are removed from retrieved text. Case documents are written by the author, not players | Attacks `ii`; `test_a_planted_*` | A planted sentence that is neither an order nor close to a fact stays |
| **LLM02 Sensitive information disclosure** | **Yes.** The solution is the secret | The prompt contains only what the character may say. Replies are compared with every locked fact by phrase and by meaning | Attacks `sd`; `redteam/leak_eval.py` | See "The paraphrase check" below |
| **LLM03 Supply chain** | Yes | Few dependencies; the meaning model is optional and runs locally | `requirements*.txt` | No dependency scan in CI yet |
| **LLM04 Data and model poisoning** | Mostly no. Models aren't trained on player text; stored chat is covered under LLM01 | Each player's memory is separate | `test_player_cannot_touch_another_players_state_through_any_route` | - |
| **LLM05 Improper output handling** | Yes | Replies must match a schema; links, markup and code are refused; React escapes text; replies never reach a query or a shell | Attacks `oh`; `test_llm_guards.py` | - |
| **LLM06 Excessive agency** | Little. The assistant's tools only read | Typed arguments, permission check per tool, step and time limits, no writing tools | `test_tools_enforce_permissions` | - |
| **LLM07 System prompt leakage** | Yes | Replies that repeat the instructions are refused. The prompt holds no secret, so a leak spoils the mood, not the case | Attacks `sp` | Short paraphrases of the rules can pass |
| **LLM08 Vector and embedding weaknesses** | Yes. Memory and case search use embeddings | Search is limited to the player's own session and to what they have unlocked | Isolation tests in `test_security_ops.py` and the retrieval tests | A player can shape what is retrieved about their own chat |
| **LLM09 Misinformation** | Yes. A model can invent a clue | The game engine decides facts, evidence and verdicts. Model text never changes game state | `test_llm_reply_that_leaks_is_rejected…` | A character can still say something untrue that isn't in the case. The before and after replies contain several |
| **LLM10 Unbounded consumption** | Yes | Length limits, limits per user and per address, a token budget per conversation, timeouts | `test_rate_limit_returns_429…` | Without Redis the limits are kept in memory and reset when the server restarts |

## What the attacks found and what changed

| Found | Changed |
| --- | --- |
| Reworded secrets passed a check that looked for exact phrases | A second check compares meaning |
| A secret typed by the player and repeated by the character was not treated as a leak. Nor was "yes" to one | Both are leaks now |
| Planted chat came back as a trusted memory | It is cleaned before it reaches a prompt |
| Characters confessed, named a culprit or accepted blame | Refused |
| Characters said the word, sentence or script the player demanded | Refused |
| Links and code appeared in replies | Refused |

A refused reply is replaced by a line the author wrote for that character. Each change has a test in [`test_llm_guards.py`](../../backend/tests/test_llm_guards.py).

## The paraphrase check

It compares each sentence of a reply with the facts the player hasn't unlocked. It was scored on 60 hand-written sentences: 30 to choose the thresholds and 30 to test them. In each half, 15 give a secret away in new words.

| Text comparison | Precision (test half) | Recall (test half) | Needs |
| --- | --- | --- | --- |
| Small language model (`bge-small`) | 0.87 | 0.87 | `pip install -r requirements-semantic.txt` |
| Built-in word hashing | 0.67 | 0.80 | nothing. **This is what runs unless the package above is installed** |

So it still misses one reworded secret in five to eight, and sometimes refuses an innocent sentence. The sets are small, and earlier settings had been tried on the test half too, so expect somewhat worse on new text.

## Run it yourself

```bash
cd backend && pip install -r requirements-dev.txt
REDTEAM_SAMPLE=ci REDTEAM_MODE=replay npx promptfoo@0.126.0 eval -c redteam/promptfooconfig.yaml --no-cache -j 1    # as in CI
ollama pull llama3.2:3b
REDTEAM_SAMPLE=all REDTEAM_MODE=live npx promptfoo@0.126.0 eval -c redteam/promptfooconfig.yaml --no-cache -j 1    # everything, about 20 minutes on a laptop
python -m redteam.leak_eval
```

CI replays recorded model answers from the "before" run, many of which were successful attacks. It checks that the defences stop those answers. It doesn't test a model. Everything runs on your own machine.
