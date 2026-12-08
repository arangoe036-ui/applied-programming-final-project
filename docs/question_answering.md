# Question answering (Person B)

```
crux ask data/bramblecote/seed7 "Who is the most overloaded person on Lighthouse?"
crux ask data/bramblecote/seed7 "What's holding Riverbed up the most?" --format markdown
crux ask data/bramblecote/seed7 "Which customers keep reporting the same problem?" --format json
crux ask data/bramblecote/seed7            # interactive
crux serve data/bramblecote/seed7          # web UI: http://127.0.0.1:8765
```

The web UI (`crux/qa/web.py`, `crux/qa/static/index.html`) uses only the standard library and listens on
127.0.0.1 only. It shows the answer, how the question was read, the result table, the SQL, the definitions,
the checks and the sources. Clicking a source opens the original record from `sources/` with its cleaning
and matching.

```python
from crux.qa import Engine
ans = Engine("data/bramblecote/seed7/pipeline/crux.duckdb").ask("Which team is understaffed?")
print(ans.answer_text, ans.sql, ans.citations[:3])
```

## How a question is answered

```
question ─▶ dictionary + time parser ─▶ planner ─▶ query checker ─▶ DuckDB (read-only) ─▶ answer + citations
              names, nicknames,          template first,  SELECT only, 8 tables,    rows          source rows,
              codenames, terms,          Claude fallback  no wall clock, binds,                   definitions,
              "last quarter"                              values exist                            warnings
```

| Part | File | What it does |
|---|---|---|
| Company dictionary | `configs/dictionary/bramblecote.yaml`, `crux/qa/dictionary.py` | Business terms (definition + SQL, copied from `verify.py` so gold answers and CruX agree), value words ("P1", "Won't Do", "Solved"), and words for data that does not exist (salary, revenue, CSAT). Names come from the DB and from `sources/docs/org_handbook.yaml` (nicknames, codenames). Single words that are also ordinary English ("Pocket", "Atlas", "reporting") only count as names when capitalised. Two people with the same name stay ambiguous: both IDs are kept |
| Time parser | `crux/qa/timeparse.py` | Calendar meaning relative to the as-of date: `last quarter` = Q3 2025, `last 90 days` = 2025-10-03..12-31, `since the cutover`, `between Aug 11 and Sep 1` (both days included) |
| Template planner | `crux/qa/templates.py` | Deterministic intents: overloaded, recurring issues, ticket spike, understaffed team, delay causes, project/team delay rate, lookups (manager, owner, account manager), resolution time, hours, and a general count / list / top-N / breakdown / threshold builder. Each plan also has `evidence_sql` that returns the source rows |
| LLM planner | `crux/qa/planner.py` | Claude (`claude-opus-5-5`, structured output) gets the schema + dictionary and returns SQL, evidence SQL, terms used and assumptions. Used only when the template planner can't read the question and an Anthropic credential exists (`--llm auto`, the default). If the checker rejects its SQL, the error goes back once for a repair. `pip install -e ".[llm]"` |
| Coverage guard | `crux/qa/coverage.py` | Stops the general count/list planner from answering a question it only half understood: a ranking word with nothing to rank by ("the biggest customer"), or unknown words in a plan that used nothing else from the question, gets a refusal that names the word instead of a confident wrong number |
| Query checker | `crux/qa/checker.py` | Blocks anything that is not one SELECT over the 8 contract tables (including SHOW / DESCRIBE / SUMMARIZE and CTEs named after hidden objects), uses the wall clock, or names a missing column. Attack tests: `tests/test_checker_adversarial.py`. Warns on empty results, all-NULL columns and filters on values that never occur |
| Answer | `crux/qa/answer.py`, `crux/qa/engine.py` | See `docs/contracts/answer_format.md` |
| Citations | `crux/qa/trace.py` | Follows each cited row back to the original file and shows its cleaning and matching (`crux ask ... --verify`, `crux trace`) |

## Results (seed 7, `crux.duckdb`, template planner only, no LLM)

`crux score data/bramblecote/seed7 --questions <file>` (see `crux/score.py`). Gold answers come from the answer key.

| Question set | Written by | First (blind) score | After tuning |
|---|---|---|---|
| `bramblecote_v1.yaml` (85): odd ids used as dev, even ids held out | agent blind to the code | even half 30/42 (71%) | 85/85 |
| `bramblecote_v2_holdout.yaml` (40) | 2nd agent, blind to the code and v1 | **29/40 (72.5%)** | 39/40 |
| `bramblecote_v3_final.yaml` (60) | 3rd agent, blind to the code and every earlier set | **45/60 (75.0%)** | 58/60 |

**Report the blind scores: 72.5% → 75.0% on fresh question sets.** Those are the honest estimate for unseen
phrasings. Each set was scored blind once and then used to fix *general* gaps, so the "after tuning"
column is not an estimate of accuracy on new questions. A blind v4 set would be needed to measure the gain.

On v3 (final planner), every answered question has citations, and all 2,045 cited rows were found in the
original source files (`crux/qa/trace.py`). The two v3 misses left are compound questions ("how many are
overdue, and how many of those are on Falcon?") that need two numbers; that's what the Claude fallback is for.

`tests/test_qa.py` keeps a floor on v1 and v2 (≥ 90%) to catch regressions.

## Known limits
- The template planner reads one intent per question. "X and also Y" answers X only.
- `answer_text` is built from the result rows, not written by a model, so it is plain but never makes up a number.
