"""Turn time phrases into a half-open date window [start, end) relative to the as-of date.

Calendar meaning, relative to the as-of date (2025-12-31 for Bramblecote):
- "this month/quarter/year"  -> the one that contains the as-of date
- "last month/quarter/week"  -> the previous calendar one (as of 2025-12-31: November, Q3)
- "last N days/weeks/months" -> the N days/weeks/months ending on the as-of date (inclusive)
- "Q3", "in August", "H1", "in 2025", "since July", "before the cutover", "after the cutover"
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, timedelta

MONTHS = {m: i for i, m in enumerate(
    ["january", "february", "march", "april", "may", "june", "july", "august", "september", "october",
     "november", "december"], 1)}
MONTHS.update({m[:3]: i for m, i in list(MONTHS.items())})
MONTHS["sept"] = 9
ORD = {"first": 1, "1st": 1, "second": 2, "2nd": 2, "third": 3, "3rd": 3, "fourth": 4, "4th": 4, "last": 4}
NUM = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9,
       "ten": 10, "twelve": 12, "a": 1, "thirty": 30, "sixty": 60, "ninety": 90}
MONTH_RE = "|".join(sorted(MONTHS, key=len, reverse=True))


@dataclass
class Window:
    start: date | None
    end: date | None          # exclusive
    text: str                 # the phrase that matched
    meaning: str              # human-readable interpretation

    def sql(self, col: str, is_date: bool = False) -> str:
        parts = []
        if self.start:
            parts.append(f"{col} >= DATE '{self.start}'" if is_date else f"{col} >= TIMESTAMP '{self.start}'")
        if self.end:
            parts.append(f"{col} < DATE '{self.end}'" if is_date else f"{col} < TIMESTAMP '{self.end}'")
        return " AND ".join(parts) if parts else "TRUE"


def _month(y: int, m: int) -> tuple[date, date]:
    s = date(y, m, 1)
    e = date(y + (m == 12), m % 12 + 1, 1)
    return s, e


def _quarter(y: int, q: int) -> tuple[date, date]:
    s = date(y, 3 * q - 2, 1)
    e = date(y + (q == 4), (3 * q) % 12 + 1, 1)
    return s, e


def _shift_month(d: date, n: int) -> date:
    m = d.month - 1 + n
    y = d.year + m // 12
    m = m % 12 + 1
    day = min(d.day, [31, 29 if y % 4 == 0 and (y % 100 or y % 400 == 0) else 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31][m - 1])
    return date(y, m, day)


def parse(question: str, as_of: date, cutover: date | None = None) -> Window | None:
    q = question.lower().replace("’", "'")
    y = as_of.year
    end_incl = as_of + timedelta(days=1)

    def year_after(pos: int) -> int:
        m = re.match(r"\s*(?:of\s+)?(20\d\d)", q[pos:])
        return int(m.group(1)) if m else y

    # last / past N days|weeks|months
    m = re.search(r"\b(?:last|past|previous|trailing)\s+(\d+|" + "|".join(NUM) + r")\s+(day|week|month)s?\b", q)
    if m:
        n = int(m.group(1)) if m.group(1).isdigit() else NUM[m.group(1)]
        unit = m.group(2)
        start = (end_incl - timedelta(days=n) if unit == "day" else end_incl - timedelta(weeks=n)
                 if unit == "week" else _shift_month(end_incl, -n))
        return Window(start, end_incl, m.group(0), f"{start} to {as_of} (the {n} {unit}s ending on the as-of date)")

    # explicit dates: "between Aug 11 and Sep 1", "from 2025-08-11 to 2025-09-01", "since Aug 11", "on Aug 11"
    day = r"(?:(" + MONTH_RE + r")\.?\s+(\d{1,2})(?:st|nd|rd|th)?(?:,?\s+(20\d\d))?|(20\d\d)-(\d\d)-(\d\d))"

    def _d(g) -> date:
        if g[3]:
            return date(int(g[3]), int(g[4]), int(g[5]))
        return date(int(g[2]) if g[2] else y, MONTHS[g[0]], int(g[1]))
    m = re.search(r"\b(?:between|from)\s+" + day + r"\s+(?:and|to|until|through|-)\s+" + day, q)
    if m:
        g = m.groups()
        s_, e_ = _d(g[:6]), _d(g[6:])
        return Window(s_, e_ + timedelta(days=1), m.group(0), f"{s_} to {e_} (both days included)")
    m = re.search(r"\b(since|after|from|before|until|on)\s+" + day, q)
    if m:
        dd = _d(m.groups()[1:])
        w = m.group(1)
        if w in ("before", "until"):
            return Window(None, dd + timedelta(days=1) if w == "until" else dd, m.group(0), f"{'up to' if w == 'until' else 'before'} {dd}")
        if w == "on":
            return Window(dd, dd + timedelta(days=1), m.group(0), f"on {dd}")
        s_ = dd + timedelta(days=1) if w == "after" else dd
        return Window(s_, end_incl, m.group(0), f"{s_} to {as_of}")

    # the future, relative to the as-of date: "next week", "next month", "next 30 days"
    m = re.search(r"\b(next|coming|upcoming)\s+(\d+\s+)?(day|week|month)s?\b", q)
    if m:
        n = int(m.group(2)) if m.group(2) else 1
        if m.group(3) == "week" and not m.group(2):
            monday = as_of + timedelta(days=7 - as_of.weekday())
            return Window(monday, monday + timedelta(days=7), m.group(0), f"{monday} to {monday + timedelta(days=6)} (the week after the as-of date)")
        if m.group(3) == "month" and not m.group(2):
            s_, e_ = _month(*(lambda d: (d.year, d.month))(_shift_month(date(as_of.year, as_of.month, 1), 1)))
            return Window(s_, e_, m.group(0), f"{s_:%B %Y} (the month after the as-of date)")
        days = n * (7 if m.group(3) == "week" else 30 if m.group(3) == "month" else 1)
        return Window(end_incl, end_incl + timedelta(days=days), m.group(0), f"{end_incl} to {end_incl + timedelta(days=days - 1)}")

    # cutover
    if cutover and re.search(r"\b(cutover|cut-over|switch(ed)? (help ?desk|tools?)|migration to supporthub|new help ?desk|supporthub)\b", q):
        if re.search(r"\b(before|prior to|until|old help ?desk|helpdeskly)\b", q):
            return Window(None, cutover, "before the cutover", f"before {cutover} (help desk cutover)")
        if re.search(r"\b(after|since|following|post)\b", q) or "new help" in q or "supporthub" in q:
            return Window(cutover, end_incl, "after the cutover", f"{cutover} to {as_of} (since the help desk cutover)")

    # quarters
    m = re.search(r"\bq([1-4])\b", q) or re.search(r"\b(first|second|third|fourth|1st|2nd|3rd|4th)\s+quarter\b", q)
    if m:
        qn = int(m.group(1)) if m.group(1).isdigit() else ORD[m.group(1)]
        s, e = _quarter(year_after(m.end()), qn)
        return Window(s, e, m.group(0), f"Q{qn} {s.year} ({s} to {e - timedelta(days=1)})")
    m = re.search(r"\b(last|previous|this|current)\s+quarter\b", q)
    if m:
        cur = (as_of.month - 1) // 3 + 1
        qy, qn = (y, cur) if m.group(1) in ("this", "current") else ((y, cur - 1) if cur > 1 else (y - 1, 4))
        s, e = _quarter(qy, qn)
        return Window(s, e, m.group(0), f"Q{qn} {qy} ({s} to {e - timedelta(days=1)}) - the {m.group(1)} calendar quarter")

    # halves
    m = re.search(r"\b(h1|h2|first half|second half)\b", q)
    if m:
        first = m.group(1) in ("h1", "first half")
        yy = year_after(m.end())
        s, e = (date(yy, 1, 1), date(yy, 7, 1)) if first else (date(yy, 7, 1), date(yy + 1, 1, 1))
        return Window(s, e, m.group(0), f"{'first' if first else 'second'} half of {yy}")

    # since / after / before <month>
    m = re.search(r"\b(since|after|from|starting)\s+(?:the\s+(?:start|beginning)\s+of\s+)?(" + MONTH_RE + r")\b", q)
    if m:
        s, _ = _month(year_after(m.end()), MONTHS[m.group(2)])
        if m.group(1) == "after":
            s = _month(s.year, s.month)[1]
        return Window(s, end_incl, m.group(0), f"{s} to {as_of}")
    m = re.search(r"\b(before|until|prior to)\s+(" + MONTH_RE + r")\b", q)
    if m:
        s, _ = _month(year_after(m.end()), MONTHS[m.group(2)])
        return Window(None, s, m.group(0), f"before {s}")

    # between month and month
    m = re.search(r"\bbetween\s+(" + MONTH_RE + r")\s+and\s+(" + MONTH_RE + r")\b", q)
    if m:
        s, _ = _month(y, MONTHS[m.group(1)])
        _, e = _month(y, MONTHS[m.group(2)])
        return Window(s, e, m.group(0), f"{s} to {e - timedelta(days=1)}")

    # this / last month|week|year
    m = re.search(r"\b(last|previous|this|current)\s+(month|week|year)\b", q)
    if m:
        this = m.group(1) in ("this", "current")
        unit = m.group(2)
        if unit == "month":
            s, e = _month(y, as_of.month) if this else _month(*(lambda d: (d.year, d.month))(_shift_month(date(y, as_of.month, 1), -1)))
        elif unit == "week":
            monday = as_of - timedelta(days=as_of.weekday())
            s, e = (monday, monday + timedelta(days=7)) if this else (monday - timedelta(days=7), monday)
        else:
            s, e = (date(y, 1, 1), date(y + 1, 1, 1)) if this else (date(y - 1, 1, 1), date(y, 1, 1))
        return Window(s, e, m.group(0), f"{s} to {e - timedelta(days=1)} - the {m.group(1)} calendar {unit}")

    # in <month> [year]
    m = re.search(r"\b(?:in|during|for|of|over)\s+(" + MONTH_RE + r")\b(?!\s+\d{1,2}\b)", q) or \
        re.search(r"\b(" + "|".join(k for k in MONTHS if len(k) > 3) + r")\b(?!\s+\d{1,2}\b)", q)
    if m and not re.search(r"\bmay\b", m.group(0)) or (m and re.search(r"\b(in|during)\s+may\b", q)):
        s, e = _month(year_after(m.end()), MONTHS[m.group(1)])
        return Window(s, e, m.group(0), f"{s:%B %Y}")

    # explicit year
    m = re.search(r"\b(?:in|during|for)\s+(20\d\d)\b", q) or re.search(r"\b(this year|year to date|ytd)\b", q)
    if m:
        yy = int(m.group(1)) if m.group(1).isdigit() else y
        return Window(date(yy, 1, 1), date(yy + 1, 1, 1), m.group(0), f"calendar year {yy}")
    return None
