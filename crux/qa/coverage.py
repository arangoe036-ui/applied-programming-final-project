"""Did the planner understand the whole question? A guard against confident wrong answers.

The general count / list / breakdown planner works from the nouns it knows ("customer", "tickets").
On its own it would answer "Who is our most valuable customer?" by listing all 450 customers, silently
ignoring "valuable". This module finds the words a plan did not account for:

- every word must be known: a name or code from the dictionary, a business term, a value word, a
  time phrase, a table or grouping noun, or ordinary filler ("the", "right now", "show me");
- a ranking word ("biggest", "best", "newest") needs something to rank by. If the plan has no
  grouping, nothing in the data says what "biggest" means.

If a word is left over, CruX says which one instead of answering.
"""
from __future__ import annotations

import re

from .dictionary import Dictionary

FILLER = set("""
a an the of for in on at to and or but not no nor if then so as by per with without from into onto over under
between during since until till before after about around across through within via than
is are was were be been being am do does did done have has had having get gets got getting
can could would should will shall may might must let lets please
i me my we us our ours you your they them their it its he she him her his hers this that these those
there here who whom whose what which when where why how
show list give tell find see know want need display return get pull bring look
all any every each both either neither some none only just also still already yet even ever really
exactly roughly approximately almost nearly around overall whole entire total totals company companies
now currently current right today tonight moment present date far
many much more most less least number numbers count counts amount quantity
average avg mean median typical typically usually sum overall
share percent percentage percentages proportion fraction ratio rate rates
rank ranked ranking rankings sort sorted order ordered breakdown break broken split group grouped compare compared
versus vs top bottom first last next previous
yes okay ok hey hi hello thanks thank
one ones someone anyone anybody everyone everybody people person thing things stuff
work works working worked workers handle handles handled handling deal deals dealing
make makes made making take takes took taking have open opened opening raise raised raising file filed filing
submit submitted come came coming in out up down
do don't doesn't didn't isn't aren't wasn't weren't
across between among under above below
period periods time times so-far there's what's who's which's where's how's it's that's
log logs put puts gone go goes went sit sits sitting sat marked mark ended end ends ending generate generates generated
soaked soak blown blow held hold holds like look looks level levels part parts area areas type types kind kinds
different distinct against target targets cutover switchover help desk old big pile piles half twice five ten three two-way
whole lot lots kept keep keeps seem seems seen got going into onto toward towards along
""".split())

# Ranking words: fine with a grouping ("which team has the MOST open tasks"), meaningless without one.
SUPERLATIVE = re.compile(r"\b(most|least|highest|lowest|biggest|largest|smallest|best|worst|top|fewest|greatest|"
                         r"busiest|newest|oldest|latest|earliest|longest|shortest|strongest|weakest|"
                         r"\w+iest|\w{3,}est)\b")
NOT_SUPERLATIVE = {"est", "interest", "rest", "test", "latest", "request", "requests", "honest", "forest", "contest",
                   "suggest", "digest", "guest", "manifest", "harvest", "protest", "invest", "quest", "west", "best"}


def _known_tokens(d: Dictionary) -> set[str]:
    cache = getattr(d, "_coverage_tokens", None)
    if cache is not None:
        return cache
    toks: set[str] = set()
    for alias, _kind, _value, _cs in d._aliases:
        toks.update(re.findall(r"[a-z0-9']+", alias.lower()))
    for t in d.terms.values():
        for s in t.synonyms:
            toks.update(re.findall(r"[a-z0-9']+", s.lower()))
        toks.update(t.key.split("_"))
    for words in d.not_in_data.values():
        for w in words:
            toks.update(re.findall(r"[a-z0-9']+", w.lower()))
    for kind in ("task_type",):
        toks.update(d.labels.get(kind, {}))
    d._coverage_tokens = toks
    return toks


def leftover_words(question: str, d: Dictionary, mentions, window, patterns: list[str]) -> list[str]:
    """Words in the question that nothing accounts for (lower case, in order)."""
    text = question.replace("’", "'")
    spans = [(m.start, m.end) for m in mentions]
    low = text.lower()
    if window is not None and window.text:
        i = low.find(window.text.lower())
        if i >= 0:
            spans.append((i, i + len(window.text)))
    known = _known_tokens(d)
    vocab = re.compile(r"(?:" + "|".join(patterns) + r")")
    out = []
    for m in re.finditer(r"[A-Za-z][A-Za-z'-]*", text):
        if any(s <= m.start() < e for s, e in spans):
            continue
        w = m.group(0).lower().strip("'")
        if w.endswith("'s"):
            w = w[:-2]
        if not w or w in FILLER or w in known or w.isdigit() or SUPERLATIVE.fullmatch(w):
            continue
        if vocab.fullmatch(w):
            continue
        if w.endswith("s") and (w[:-1] in known or w[:-1] in FILLER or vocab.fullmatch(w[:-1])):
            continue
        out.append(w)
    return out


def superlatives(question: str) -> list[str]:
    q = re.sub(r"\bat (least|most)\b", " ", question.lower())
    return [w for w in SUPERLATIVE.findall(q) if w not in NOT_SUPERLATIVE or w == "best"]
