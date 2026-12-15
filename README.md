# CruX

CruX answers business questions over messy company data, and shows its work.

Questions like *who is overloaded right now?* or *why is project Falcon late?* sound simple, but the data
behind them usually lives in half a dozen systems that don't agree on names, IDs, date formats or even units.
CruX reads the raw exports from all of them, cleans them, figures out which records belong to the same
person, customer, task or ticket, and loads the result into one DuckDB database. You can then ask questions
in plain English. Every answer comes with the SQL that produced it, the definitions it used, and the original
file rows it was built from.

![The CruX web interface answering a question](docs/img/web-ui.png)

Final project for Applied Programming and Data Processing for AI, by Esteban Arango Moreno and
Muhammad Ayan Shabbir. The report is in [`docs/report/CruX_Final_Report.pdf`](docs/report/CruX_Final_Report.pdf)
and the slides are in [`docs/CruX final presentation.pptx`](docs/CruX%20final%20presentation.pptx).

## Quick start

You need Python 3.11 or newer.

```bash
git clone https://github.com/arangoe036-ui/applied-programming-final-project.git
cd applied-programming-final-project
python -m venv .venv
source .venv/bin/activate          # on Windows: .venv\Scripts\activate
pip install -e ".[dev]"

crux run --seed 7                  # generate the data, run the pipeline, evaluate, score (about 15 seconds)
```

That last command does everything end to end and prints something like this:

```
[1/4] generate
  35/35 checks passed
[2/4] ingest
  161,612 values cleaned, 96,560/96,564 mentions linked, originals unchanged: True (4.7 s)
[3/4] evaluate
  entity matching F1 0.9999, cells equal to truth 100.00%, planted-fact checks 35/35
[4/4] score
  QA accuracy 58/60 = 96.7% (questions/bramblecote_v3_final.yaml); cited rows found in original files 2045/2045
```

Then ask it something:

```bash
crux ask data/bramblecote/seed7 "Who is the most overloaded person on Lighthouse?"
```

which prints (shortened a little):

```
James Hernandez (E0037), with 29 open tasks. Next is Luiz Gustavo Cirino (E0087), with 17 open tasks.

employee_id  full_name            team_id  open_tasks  team_median  load_ratio
E0037        James Hernandez      APPS     29          2.00         14.50
E0087        Luiz Gustavo Cirino  APPS     17          2.00         8.50

Definitions: overloaded: An active employee whose open tasks at the as-of date are more than 1.25 times
the median open tasks of the active members of the same team.

Sources: 46 rows, e.g. tasks FAL-0195 <- hr_db/tasks row FAL-0195
```

"Lighthouse" is the nickname of the Applications team, which CruX picks up from the company handbook.
Add `--sql` to print the query, or `--verify` to reread every cited row from the original files. If you ask
about something the data doesn't cover, such as revenue, CruX says so instead of guessing.

To use the browser interface instead, run `crux serve data/bramblecote/seed7` and open
http://127.0.0.1:8765.

## Commands

| Command | What it does |
|---|---|
| `crux run --seed 7` | Everything below in order: generate, ingest, evaluate, score |
| `crux generate --seed 7` | Builds the fictional company: messy `sources/` plus the hidden `ground_truth/` |
| `crux ingest data/bramblecote/seed7` | Runs the pipeline and writes `pipeline/crux.duckdb` |
| `crux evaluate data/bramblecote/seed7` | Scores the pipeline against the answer key |
| `crux ask data/bramblecote/seed7 "..."` | Answers one question (or starts an interactive prompt) |
| `crux score data/bramblecote/seed7 --questions FILE` | Grades a whole question set end to end |
| `crux serve data/bramblecote/seed7` | Local web interface |
| `crux trace DATA SOURCE TABLE ROW` | Shows one source row as it was, with every change made to it |

`crux generate --noise 2` makes the data much messier, and `crux ingest --ablate cleaning` swaps in a naive
cleaner, which is how we ran the ablation study. If something goes wrong, for example a folder that doesn't
exist or running `evaluate` before `ingest`, you get a one line message saying what to do. Set `CRUX_DEBUG=1`
to see the full traceback.

## How it works

```
company config + seed ──> generator ──> sources/  ──> read ─> clean ─> match ─> unify ──> crux.duckdb
                                   └──> ground_truth/  (only crux evaluate and crux score look at this)

question ──> dictionary + time parser ──> planner ──> checker ──> crux.duckdb (read only) ──> answer + citations
```

**The data.** Real company data is private and has no answer key, so we wrote a generator for a made up
software company, Bramblecote Software. From one seed it creates a year of data: 300 employees, 2,000 tasks,
about 48,500 weekly timesheet rows, 450 customers and 10,000 support tickets. It writes them out the way real
systems would: a SQLite HR database, Excel timesheets from Boston with "Last, First" names, CSV timesheets
from London with day first dates and minutes, two help desks in different time zones and formats, a CRM, and a
handbook of team nicknames. It also hides answers in the data (8 overloaded employees, a vendor delaying
project Falcon, an understaffed team, recurring customer issues, a ticket spike after an August release) and
keeps the clean version separately so everything can be scored.

**The pipeline.** Four steps, each saving its own copy so you can follow any value back to where it came from.
*Read* loads every file as is and tags each row with its file and row number. *Clean* standardizes dates,
time zones, units, IDs and labels, and logs every change with the rule that made it. *Match* links every name,
email and ID to one real person or customer, using exact keys first, then nicknames and fuzzy matching. When
two people share a name and nothing else tells them apart, the row is left unlinked and sent to a review
queue rather than guessed. *Unify* writes the eight clean tables to DuckDB. The original files are hashed
before and after each run to prove they are never modified.

**The answers.** A company dictionary defines each business term once, with its SQL, so "overloaded" always
means the same thing. A rule based planner turns the question into SQL, and an optional Claude planner handles
questions the rules can't read. Every query has to pass a checker first: a single SELECT over the clean tables,
on a read only connection.

More detail is in [`docs/data_generator.md`](docs/data_generator.md), [`docs/pipeline.md`](docs/pipeline.md)
and [`docs/question_answering.md`](docs/question_answering.md).

## Results

All on seed 7 at the default noise level.

| | |
|---|---|
| Entity matching F1, over 96,558 name and ID mentions | 0.9999 (3 wrong, 4 left unlinked) |
| Duplicate people and customer accounts found | 6 of 6 and 14 of 14, no wrong merges |
| Planted-fact checks passing on the cleaned database | 35 of 35 |
| Question accuracy on 60 unseen questions, scored once before tuning | 75% |
| Cited rows found in the original files | 2,045 of 2,045 |
| Question accuracy with naive cleaning / naive matching | 52.9% / 78.8% (full pipeline: 100%) |

The 96.7% printed by `crux run` is the score on the final question set *after* we used it to fix gaps, so the
honest number for unseen questions is the blind 75%. The full write up of the ablation is in
[`docs/ablation.md`](docs/ablation.md), and our review of all 185 benchmark questions is in
[`docs/question_review.md`](docs/question_review.md).

## Docker

If you'd rather not install anything locally:

```bash
docker build -t crux .
docker run --rm -v "$PWD/data:/app/data" crux run --seed 7
docker run --rm -v "$PWD/data:/app/data" crux ask data/bramblecote/seed7 "Which team is understaffed?"
docker run --rm -p 8765:8765 -v "$PWD/data:/app/data" crux serve data/bramblecote/seed7 --host 0.0.0.0 --no-browser
```

The image installs the exact versions in `requirements-lock.txt`, the same ones we tested with.

## Project layout

```
crux/
  __init__.py        package version
  cli.py             the `crux` command
  schema.py          the eight table schema shared by every part of the project
  score.py           grades a question set against the answer key
  generator/         the synthetic company: world.py, sources.py, truth.py, verify.py
  pipeline/          readers.py, clean.py, match.py, unify.py, evaluate.py, ablate.py, run.py
  qa/                dictionary.py, timeparse.py, planner.py, checker.py, engine.py, answer.py, trace.py, web.py
configs/
  companies/         what the generator builds (everything company specific is here)
  pipeline/          how the pipeline reads and cleans that company's files
  dictionary/        business terms with their definitions and SQL
questions/           three benchmark question sets with gold SQL (85, 40 and 60 questions)
tests/               the pytest suite
docs/                report, slides, design notes, contracts, ablation study, question review
Dockerfile           container build
requirements-lock.txt  pinned dependency versions
```

The generated `data/` folder is not committed; `crux run` rebuilds it in about 15 seconds.

## Tests

```bash
crux generate --seed 7 && crux ingest data/bramblecote/seed7    # the tests read this data
pytest
```

There are 490 tests covering the generator, every pipeline step, the ablation, question answering, the query
checker (75 attack queries that try to get around its rules, plus normal ones that must still run), the benchmark questions and the command line.
Two of them only run when the optional Claude planner is installed. GitHub Actions runs the whole suite on
Ubuntu and Windows for every push and pull request.

## Limitations

We wrote both the generator and the pipeline, so the matching scores show that CruX handles the mess we
designed, not that it would handle any real company's data as well. The benchmark questions were written by
AI agents that never saw our code, which avoids overfitting but isn't the same as questions from real managers.
The rule based planner understands one intent per question; compound questions rely on the Claude planner,
which we haven't measured against the live API. And we've only tried one company so far.

## Authors

- **Esteban Arango Moreno** built the data generator, the ingestion pipeline (reading, cleaning, matching,
  unifying), the evaluation and scoring, the citation checks and the ablation study, and reviewed the
  benchmark questions.
- **Muhammad Ayan Shabbir** built the question answering side: the company dictionary, time parser, planners,
  query checker, answer format and the web interface, and organized the benchmark question sets.

We designed the shared schema together and reviewed each other's pull requests.
