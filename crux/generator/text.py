"""Name and text helpers used to create realistic variants and typos."""
from __future__ import annotations

import re
import unicodedata

import numpy as np

# formal first name -> common nicknames
NICKNAMES: dict[str, list[str]] = {
    "Robert": ["Bob", "Rob", "Bobby"], "William": ["Bill", "Will"], "Jonathan": ["Jon"], "John": ["Jack", "Johnny"],
    "Katherine": ["Kate", "Katie"], "Catherine": ["Cathy", "Kate"], "Elizabeth": ["Liz", "Beth"],
    "Michael": ["Mike"], "Christopher": ["Chris"], "Christina": ["Tina", "Chris"], "Christine": ["Chris"],
    "Daniel": ["Dan", "Danny"], "Jennifer": ["Jen", "Jenny"], "Alexander": ["Alex"], "Alexandra": ["Alex", "Sasha"],
    "Matthew": ["Matt"], "Joseph": ["Joe"], "Thomas": ["Tom"], "James": ["Jim", "Jamie"], "Richard": ["Rick", "Rich"],
    "Steven": ["Steve"], "Stephen": ["Steve"], "Andrew": ["Andy", "Drew"], "Anthony": ["Tony"],
    "Margaret": ["Maggie", "Meg"], "Patricia": ["Pat", "Trish"], "Samantha": ["Sam"], "Samuel": ["Sam"],
    "Benjamin": ["Ben"], "Nicholas": ["Nick"], "Timothy": ["Tim"], "Edward": ["Ed", "Ted"], "Susan": ["Sue"],
    "Deborah": ["Deb"], "Rebecca": ["Becky", "Becca"], "Victoria": ["Vicky", "Tori"], "David": ["Dave"],
    "Gregory": ["Greg"], "Jeffrey": ["Jeff"], "Kenneth": ["Ken"], "Ronald": ["Ron"], "Donald": ["Don"],
    "Joshua": ["Josh"], "Zachary": ["Zach"], "Nathaniel": ["Nate"], "Nathan": ["Nate"], "Jacob": ["Jake"],
    "Kimberly": ["Kim"], "Amanda": ["Mandy"], "Pamela": ["Pam"], "Cynthia": ["Cindy"], "Barbara": ["Barb"],
    "Theresa": ["Tess", "Terry"], "Abigail": ["Abby"], "Gabriel": ["Gabe"], "Frederick": ["Fred"],
    "Philip": ["Phil"], "Raymond": ["Ray"], "Lawrence": ["Larry"], "Douglas": ["Doug"], "Peter": ["Pete"],
    "Charles": ["Charlie"], "Henry": ["Hank"], "Jessica": ["Jess"], "Melissa": ["Mel"], "Stephanie": ["Steph"],
    "Valerie": ["Val"], "Vincent": ["Vince"], "Megan": ["Meg"], "Madison": ["Maddie"], "Olivia": ["Liv"],
    "Isabella": ["Bella"], "Jacqueline": ["Jackie"], "Sebastian": ["Seb"], "Maximilian": ["Max"],
    "Oliver": ["Ollie"], "Harold": ["Harry"], "Francisco": ["Paco"], "Alejandro": ["Alex"], "Eduardo": ["Lalo"],
    "Guillermo": ["Memo"], "Johannes": ["Hannes"], "Katarzyna": ["Kasia"], "Aleksandra": ["Ola"],
    "Małgorzata": ["Gosia"], "Giuseppe": ["Beppe"], "Francesca": ["Fran"], "Antonio": ["Toni"],
    "Frances": ["Fran"], "Natalie": ["Nat"], "Jillian": ["Jill"], "Allison": ["Ally"], "Angela": ["Angie"],
    "Teresa": ["Tess"], "Ashley": ["Ash"], "Bradley": ["Brad"], "Cameron": ["Cam"], "Dominic": ["Dom"],
    "Mitchell": ["Mitch"], "Patrick": ["Pat"], "Russell": ["Russ"], "Terrence": ["Terry"], "Walter": ["Walt"],
}

_EXTRA_FOLD = str.maketrans({"ł": "l", "Ł": "L", "ß": "ss", "ø": "o", "Ø": "O", "đ": "d", "Đ": "D", "æ": "ae", "Æ": "AE"})


def strip_accents(s: str) -> str:
    s = s.translate(_EXTRA_FOLD)
    return "".join(c for c in unicodedata.normalize("NFKD", s) if not unicodedata.combining(c))


def ascii_slug(s: str) -> str:
    """'O'Brien-Núñez' -> 'obriennunez' (used to build emails and handles)."""
    return re.sub(r"[^a-z]", "", strip_accents(s).lower())


def nickname_for(first: str, rng: np.random.Generator) -> str | None:
    options = NICKNAMES.get(first) or NICKNAMES.get(strip_accents(first))
    return None if not options else options[int(rng.integers(len(options)))]


def typo(s: str, rng: np.random.Generator) -> str:
    """One realistic keyboard slip (swap, drop, double or substitute a letter), never on the first letter."""
    letters = [i for i, c in enumerate(s) if c.isalpha() and i > 0]
    if len(s) < 4 or not letters:
        return s
    for _ in range(5):
        i = letters[int(rng.integers(len(letters)))]
        op = int(rng.integers(4))
        if op == 0 and i + 1 < len(s) and s[i + 1].isalpha() and s[i] != s[i + 1]:
            out = s[:i] + s[i + 1] + s[i] + s[i + 2:]
        elif op == 1:
            out = s[:i] + s[i + 1:]
        elif op == 2:
            out = s[:i] + s[i] + s[i:]
        else:
            repl = "aeiourstnl"[int(rng.integers(10))]
            out = s[:i] + (repl.upper() if s[i].isupper() else repl) + s[i + 1:]
        if out != s:
            return out
    return s


def render_name(first: str, last: str, style: str) -> str:
    return f"{last}, {first}" if style == "last_first" else f"{first} {last}"


COMPANY_SUFFIXES = ["Inc", "Inc.", "LLC", "Ltd", "Ltd.", "Group", "PLC", "GmbH", "SA", "Corp", "Corporation", "and Sons", "Co"]


def company_variant(name: str, rng: np.random.Generator) -> str:
    """'Smith-Jones Group' -> 'SMITH-JONES', 'Smith Jones Group', 'Smith-Jones Grp.' ..."""
    op = int(rng.integers(5))
    if op == 0:
        return name.upper()
    if op == 1:
        parts = name.split()
        if len(parts) > 1 and parts[-1].rstrip(".") in {s.rstrip(".") for s in COMPANY_SUFFIXES}:
            return " ".join(parts[:-1])
        return name + " Inc."
    if op == 2:
        return name.replace(" and ", " & ") if " and " in name else name.replace("-", " ")
    if op == 3:
        return name.replace(",", "") if "," in name else name.lower()
    return typo(name, rng)
