# Demo script (about 8 minutes)

Run everything from the repo root with the venv active. Rebuild the data first (≈1 minute) so nothing is stale:

```
crux generate --seed 7 && crux ingest data/bramblecote/seed7
```

Use a large terminal font. Each step says what to run and what to point at.

## 1. The problem (1 min, slides)
A company's answers are spread across an HR database, two timesheet tools, a CRM and two help desks.
The names don't match ("Smith, Jon" vs "Jonathan Smith"), the formats don't match (minutes vs hours,
local time vs UTC), and records are duplicated. A manager asks "who is overloaded?" and nobody can answer
with evidence.

## 2. The mess (1 min)
```
head -5 data/bramblecote/seed7/sources/timesheets/london/2025-07_clockwise.csv
python -c "import json;print(json.load(open('data/bramblecote/seed7/sources/tickets/supporthub_v2/page_001.json'))[0])"
```
Point at: names only (no IDs), minutes, epoch milliseconds, codenames ("Canvas") instead of codes.

## 3. The pipeline (1.5 min)
```
crux ingest data/bramblecote/seed7
crux evaluate data/bramblecote/seed7
```
Point at: originals unchanged (hash-checked), 96k mentions linked, F1 0.9999, 35/35 planted facts.
Open `data/bramblecote/seed7/pipeline/README.md` and show the merge log with one HR duplicate.

## 4. Asking questions (3 min)
Use the web UI: `crux serve data/bramblecote/seed7`, then click the example chips. The same questions also work in the terminal:
```
crux ask data/bramblecote/seed7 "Who is the most overloaded person on Lighthouse?"
crux ask data/bramblecote/seed7 "What's holding Riverbed up the most?"
crux ask data/bramblecote/seed7 "Which team has the worst delay rate, and what's the leading blocker behind its delayed tasks?"
crux ask data/bramblecote/seed7 "Which customers keep reporting the same problem?"
crux ask data/bramblecote/seed7 "When was the incident spike on Conduit?"
crux ask data/bramblecote/seed7 "What is the average salary on Riverbed?"
```
Point at:
- the nicknames: "Lighthouse" became APPS and "Riverbed" became DATA;
- the definition printed with every answer;
- the refusal on salary, where CruX says the data doesn't exist instead of guessing.

## 5. Proof (1 min)
In the UI, ask the question below, open **Sources** and click the first row. Or in the terminal:
```
crux ask data/bramblecote/seed7 "How many hours did Bedrock log last quarter?" --sql --verify
```
Point at the SQL, then at the cited row as it is in the **original** London CSV: minutes (900) became
hours (15), and "Trude Schottin" was matched to E0001. Every citation is found in the original files.

## 6. Does it work? (1 min, slides)
```
crux score data/bramblecote/seed7 --questions questions/bramblecote_v3_final.yaml
```
Show the held-out accuracy (written blind, scored once), and the ablation table (`docs/ablation.md`):
without cleaning and matching, the same questions give wrong answers.

## 7. Limits (30 s)
Synthetic data, and the same team wrote the generator and the pipeline. The rule-based planner handles one
intent per question, and the Claude fallback hasn't been measured on the API. See the report.

## Backup if something breaks
- No data: run the rebuild line at the top.
- Port or screen problems: `crux ask ... --format markdown > answer.md` and open the file.
- A question fails live: use `crux ask data/bramblecote/seed7` interactive mode with one of the questions above.
