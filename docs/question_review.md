# Review of the benchmark question sets (Person A)

Work plan, week 5: *"Review B's first 50 test questions."* Person B wrote the questions and their gold SQL;
Person A, who made the data, reviewed them and did not write any.

**Reviewed:** 2026-11-15 by Person A (Esteban), AI-assisted. **Scope:** all 185 questions:
`bramblecote_v1.yaml` (85), `bramblecote_v2_holdout.yaml` (40), `bramblecote_v3_final.yaml` (60).

## How

1. **Automated checks on every question:**
   - the gold SQL passes the query checker and runs on both `truth.duckdb` and `crux.duckdb`;
   - it returns rows and its `key_columns` exist;
   - a scalar answer is one row, and top-1 and ranked answers have no tie at the top;
   - no question text is repeated.

   `tests/test_checker_adversarial.py::test_every_gold_query_passes_the_checker` keeps the first check
   running.
2. **Question-by-question reading:** each gold query was read against the wording, the company
   dictionary (`configs/dictionary/bramblecote.yaml`), the schema contract and the handbook, without
   looking at the question-answering code. Every suspicion was tested by running the other reading on
   `truth.duckdb`.

Severity:
- **wrong:** the gold answer is incorrect.
- **two readings:** the gold answer is defensible, but a reasonable reader could get another answer.
- **minor:** a grading or wording detail.

## Result

- **0 gold answers are wrong.** All 185 gold queries pass the checker and run on both databases.
- **10 questions can be read two ways** and **13 have minor issues**, and v3's header lacks a conventions
  block. The tables below list them.
- **7 of v3's 60 questions repeat earlier wording exactly:**
  - f011 = q010, f006 = q013, f004 = q015, f017 = q016, f034 = q046, f027 = q056 (from v1);
  - f005 = h002 (from v2).

  v3 was meant to be unseen, so its blind score (45/60) slightly overstates performance on new
  questions. The report notes this.

## What changed in the question files

No v3 gold answer was changed, so every v3 score stands.

| Question | Change | Why |
|---|---|---|
| q043 (v1) | Gold no longer adds an `unknown` region group | Follows the breakdown rule agreed in `docs/contracts/answer_format.md` (leave out missing groups, warn). v1 went from 84/85 to 85/85, and `docs/ablation.md` was re-scored |
| q059, q068 (v1) | Note added | The two readings / the tie are now written down |
| f017 (v3) | Note corrected | The 21 inactive rows are employees who left, not merged duplicates |
| f029, f045, f054 (v3) | Note added | The other reading and its answer are now written down |

The other findings are recommendations for Person B, as the author of the questions.

## Findings

### v1 (85 questions: 78 fine)

| Id | Severity | Finding | Suggested fix |
|---|---|---|---|
| q059 | two readings | Says "tickets **resolved** since the cutover" but splits on `created_at`. Created: after 77.9 h, before 59.1 h. Resolved: after 79.8 h, before 56.5 h. *Note added.* | Reword to "created since the cutover" |
| q037 | two readings | The top project for Q4 hours depends on whether the week of Mon 2025-09-29 counts (3 of its 5 workdays are in October). Without it: OSP 991.8 vs FAL 964.3. With it: FAL 1064.8 vs OSP 1043.8 | Reword to "in weeks starting October 1 or later", or accept {OSP, FAL} |
| q077 | two readings | "How many tickets did the August incident **generate**" reads as the excess over normal volume (about 323). Gold counts every conduit/integration ticket in the window (376) | Reword to "How many Conduit integration tickets were created between Aug 11 and Sep 1?" |
| q068 | minor | scope_change and waiting_on_customer tie at 22 (positions 4–5). The grader's fallback accepts either order. *Note added.* | None |
| q026 | minor | "Open tasks for **each** team" returns only the 6 teams that have any. The 11 teams with 0 are left out | LEFT JOIN from `teams`, or note that zero rows are optional |
| q073 | minor | Asks "which customers" but is keyed on (customer, category, component): 30 rows, 23 customers | Key on `customer_id`, or reword to "…and about what?" |
| q076 | minor | Keyed on one exact week (2025-08-18), but the note says any week in mid/late August is correct. Sunday-start weeks give 08-17 | Grade on the range 2025-08-11 to 2025-08-31 |

### v2 (40 questions: 35 fine)

| Id | Severity | Finding | Suggested fix |
|---|---|---|---|
| h033 | two readings | "Biggest spike": the most tickets (week of 08-18, 172) or the biggest jump (week of 08-11, +138). The two weeks are 3% apart | Reword to "Which week had the most Conduit tickets?" |
| h035 | two readings | Leaves out customers with 0 tickets in H1 (63 customers). Read literally, 0 then 22 qualifies (107 customers). The note says so, but the question doesn't | "Among customers with at least one ticket in the first half, …" |
| h036 | two readings | Applies the overloaded rule literally, so in teams with a median of 1 anyone with 2 open tasks counts. PM, QA and IT qualify only because of this | Keep the rule; say it in the note |
| h015 | two readings | Ranks by delay **rate**. Ranking by the **number** of delayed tasks differs from position 4 down. The top 3 agree | Reword to "by delay rate", or grade only the top 3 |
| h003 | minor | A "who" question keyed on `full_name`. The data has 3 pairs of people who share a name (not this one) | Key on `employee_id` |

### v3 (60 questions: 49 fine)

| Id | Severity | Finding | Suggested fix |
|---|---|---|---|
| f054 | two readings | The share is over all 110 delayed Falcon tasks: 51/110 = 0.46. The dictionary's `delay_cause` counts only tasks with a blocker note: 51/67 = 0.76. *Note added.* CruX misses this question either way (it is a two-part question) | Align with the dictionary, or reword to "…of all of them" |
| f029 | two readings | "Billing tickets": category `billing` (0.78 days) or component Tally, whose handbook name is also Billing (0.90 days). *Note added.* | Reword to "billing-category tickets" |
| f045 | two readings | 19 people meet the 1.25× rule, 11 of them by a single task. The 8 planted cases are E0037, E0054, E0087, E0141, E0158, E0235, E0289 and E0290. *Note added.* | Reword to "under our 1.25× team-median rule" |
| f040 | minor | Counts tasks done by people who have since left (excluding them swaps ranks 4 and 5) | Say so in the note |
| f052 | minor | DES and MKTG tie at exactly 1/3 for ranks 4–5; `team_id` breaks the tie | Note the tie |
| f023 | minor | No unit in the question; gold answers in hours | "…in hours…" |
| f035, f054 | minor | One "share" is a percent (39.50), the other a fraction (0.46) | One unit across the set |
| f003, f009 | minor | "Who" questions keyed on `full_name` | Key on `employee_id` |
| f017 | minor | The note called inactive employees "merged persons". *Corrected.* | None |
| f031 | minor | The key is a made-up label (`after_cutover`), and alphabetical order lists "after" before "before" | Grade on `n` in time order |
| header | minor | v3 has no conventions block like v1's. "Last 30 days" = Dec 2–31 is only in a note (Dec 1–31 gives 860 instead of 824) | Copy v1's header and add "last 30 days" |

## For the next question set

- Key "who" questions on `employee_id`, because the data plants people who share a name.
- Give every rate one unit (percent or fraction) and name it in the question.
- Put window and tie rules in the file header, as v1 does.
- Write the reading the gold SQL takes into the question itself, not only into `notes`: the system
  being tested never sees the notes.
- Check new questions against earlier sets for repeats.
