"""Text, ID, date and number parsers used by the cleaning step.

Every parser returns (value, rule): `rule` is None when the raw value was already in the
canonical form, otherwise a short name for what was changed. The cleaning step logs every
non-None rule to 2_clean/changes.csv.
"""
from __future__ import annotations

import re
import unicodedata
from datetime import date, datetime

_FOLD = str.maketrans({"ł": "l", "Ł": "L", "ß": "ss", "ø": "o", "Ø": "O", "đ": "d", "Đ": "D",
                       "æ": "ae", "Æ": "AE", "œ": "oe", "Œ": "OE", "ı": "i"})


def fold(s: str) -> str:
    """Drop accents: 'Gonçalves' -> 'Goncalves'."""
    s = s.translate(_FOLD)
    return "".join(c for c in unicodedata.normalize("NFKD", s) if not unicodedata.combining(c))


def person_key(s: str) -> str:
    """Comparison key for a person name: no accents, lower case, letters only, single spaces."""
    s = fold(s).lower().replace("'", "").replace("’", "")
    return " ".join(re.sub(r"[^a-z]+", " ", s).split())


def slug(s: str) -> str:
    return re.sub(r"[^a-z]", "", fold(s).lower())


def label_key(s) -> str:
    return " ".join(str(s).strip().lower().split())


COMPANY_SUFFIXES = {"inc", "llc", "ltd", "plc", "gmbh", "sa", "corp", "corporation", "co", "group",
                    "limited", "incorporated", "company"}


def company_key(s: str) -> str:
    """'Yates, Elliott & Williams Inc.' -> 'yates elliott and williams inc'."""
    s = fold(s).lower().replace("&", " and ")
    return " ".join(re.sub(r"[^a-z0-9]+", " ", s).split())


def company_core(key: str) -> str:
    """Company key without a trailing legal suffix: 'hill inc' -> 'hill'."""
    toks = key.split()
    while len(toks) > 1 and toks[-1] in COMPANY_SUFFIXES:
        toks = toks[:-1]
    return " ".join(toks)


def split_name(raw: str, order: str) -> tuple[str, str] | None:
    """'Smith, Jon' (last_first) -> ('Jon', 'Smith'). first_last names are not split (ambiguous)."""
    if order == "last_first" and "," in raw:
        last, first = raw.split(",", 1)
        return first.strip(), last.strip()
    return None


def name_key(raw: str, order: str) -> str:
    parts = split_name(raw, order)
    return person_key(f"{parts[0]} {parts[1]}" if parts else raw)


# ------------------------------------------------------------------ IDs
_EMP = re.compile(r"^\s*(?:emp|e)?[\s_-]*0*(\d{1,6})\s*$", re.I)


def employee_ref(raw: str | None, prefix: str = "E", digits: int = 4) -> tuple[str | None, str | None]:
    """'83', 'EMP-0083', 'e0083', 'E-0083', 'E83' -> 'E0083'."""
    if raw is None:
        return None, None
    m = _EMP.match(str(raw))
    if not m:
        return None, "unparseable_id"
    out = f"{prefix}{int(m.group(1)):0{digits}d}"
    return out, None if out == raw else "id_format"


_TASK = re.compile(r"^\s*([A-Za-z]{2,6})[\s_-]*0*(\d{1,6})\s*$")


def task_ref(raw: str | None, project_keys: set[str], digits: int = 4) -> tuple[str | None, str | None]:
    """'fal 12', 'FAL0012', 'fal-0012' -> 'FAL-0012' when FAL is a known project key."""
    if raw is None:
        return None, None
    m = _TASK.match(str(raw))
    if not m or m.group(1).upper() not in project_keys:
        return None, None
    out = f"{m.group(1).upper()}-{int(m.group(2)):0{digits}d}"
    return out, None if out == raw else "task_ref_format"


# ------------------------------------------------------------------ dates
_ISO_D = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_ISO_MIDNIGHT = re.compile(r"^(\d{4}-\d{2}-\d{2})[ T]00:00:00$")
_ISO_DT = re.compile(r"^\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}(:\d{2}(\.\d+)?)?$")
_SLASH = re.compile(r"^(\d{1,2})/(\d{1,2})/(\d{4})$")
_SLASH_DT = re.compile(r"^(\d{1,2})/(\d{1,2})/(\d{4})[ T](\d{1,2}):(\d{2})(?::(\d{2}))?$")
_DMONY = re.compile(r"^\d{1,2}-[A-Za-z]{3}-\d{4}$")


def slash_order_evidence(values) -> dict[str, int]:
    """Count slash dates that can only be month-first or only day-first."""
    ev = {"month_first": 0, "day_first": 0}
    for v in values:
        m = _SLASH.match(str(v)) or _SLASH_DT.match(str(v)) if v is not None else None
        if not m:
            continue
        a, b = int(m.group(1)), int(m.group(2))
        if b > 12 >= a:
            ev["month_first"] += 1
        elif a > 12 >= b:
            ev["day_first"] += 1
    return ev


def choose_slash_order(values, default: str) -> tuple[str, str]:
    """Use what the data proves; fall back to the configured order. -> (order, reason)."""
    ev = slash_order_evidence(values)
    if ev["month_first"] and not ev["day_first"]:
        return "month_first", f"{ev['month_first']} values have a day > 12 in second place"
    if ev["day_first"] and not ev["month_first"]:
        return "day_first", f"{ev['day_first']} values have a day > 12 in first place"
    if ev["month_first"] and ev["day_first"]:
        return default, f"mixed evidence {ev}; using configured {default}"
    return default, f"no value proves the order; using configured {default}"


def _ymd(a: int, b: int, y: int, order: str) -> date:
    return date(y, a, b) if order == "month_first" else date(y, b, a)


def parse_date(raw: str | None, slash_order: str) -> tuple[date | None, str | None]:
    if raw is None:
        return None, None
    s = str(raw).strip()
    try:
        if _ISO_D.match(s):
            return date.fromisoformat(s), None
        m = _ISO_MIDNIGHT.match(s)
        if m:  # an Excel date cell: same value, just a date type
            return date.fromisoformat(m.group(1)), None
        m = _SLASH.match(s)
        if m:
            d = _ymd(int(m.group(1)), int(m.group(2)), int(m.group(3)), slash_order)
            return d, f"text_date_{slash_order}"
        if _DMONY.match(s):
            return datetime.strptime(s, "%d-%b-%Y").date(), "text_date_dd-mon-yyyy"
    except ValueError:
        pass
    return None, "unparseable_date"


def parse_datetime(raw: str | None, slash_order: str) -> tuple[datetime | None, str | None]:
    if raw is None:
        return None, None
    s = str(raw).strip()
    try:
        if _ISO_DT.match(s):
            return datetime.fromisoformat(s.replace("T", " ")), None
        m = _SLASH_DT.match(s)
        if m:
            d = _ymd(int(m.group(1)), int(m.group(2)), int(m.group(3)), slash_order)
            return datetime(d.year, d.month, d.day, int(m.group(4)), int(m.group(5)), int(m.group(6) or 0)), \
                f"legacy_datetime_{slash_order}"
        if _ISO_D.match(s):
            return datetime.fromisoformat(s), "date_only"
    except ValueError:
        pass
    return None, "unparseable_datetime"


# ------------------------------------------------------------------ numbers
_HOURS = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*(h|hr|hrs|hours?|d|days?)?\s*$", re.I)


def parse_hours_estimate(raw: str | None, day_hours: float) -> tuple[float | None, str | None]:
    """'7.5h' -> 7.5, '2d' -> 16.0 (day_hours=8), '12' -> 12.0."""
    if raw is None:
        return None, None
    m = _HOURS.match(str(raw))
    if not m:
        return None, "unparseable_number"
    val, unit = float(m.group(1)), (m.group(2) or "").lower()
    if unit.startswith("d"):
        return val * day_hours, "days_to_hours"
    return val, "strip_unit_h" if unit else None


def parse_number(raw: str | None) -> tuple[float | None, str | None]:
    if raw is None:
        return None, None
    try:
        return float(str(raw).strip()), None
    except ValueError:
        return None, "unparseable_number"


def fmt(v) -> str:
    """How a clean value is written to CSV and the change log."""
    if v is None:
        return ""
    if isinstance(v, float):
        s = repr(v)
        return s[:-2] if s.endswith(".0") else s
    if isinstance(v, datetime):
        return v.isoformat(sep=" ", timespec="seconds" if not v.microsecond else "microseconds")
    if isinstance(v, date):
        return v.isoformat()
    if isinstance(v, bool):
        return "true" if v else "false"
    return str(v)
