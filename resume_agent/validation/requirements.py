"""A posting's must-haves, checked against its text by code. No model call in here.

`jd.analyze` lists what the posting requires. `check_must_haves` keeps only the
entries whose quote, terms and years are really in the posting and numbers them,
and `fit.evaluate` is then asked about that verified list.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Tuple

KINDS = ("experience", "skill", "education", "certification", "other")


_TR = str.maketrans({"‘": "'", "’": "'", "“": '"', "”": '"', "–": "-", "—": "-", " ": " "})


def _tr(text: Any) -> str:
    """Typographic quotes and dashes to ASCII; line breaks kept."""
    return str(text or "").translate(_TR)


def _flat(text: Any) -> str:
    return re.sub(r"\s+", " ", _tr(text)).strip()


def _phrase_re(phrase: str) -> Optional["re.Pattern[str]"]:
    words = _flat(phrase).split(" ")
    if not words or not words[0]:
        return None
    return re.compile(r"\s+".join(re.escape(w) for w in words), re.IGNORECASE)


def contains(text: str, phrase: str) -> bool:
    """Whitespace-, case- and quote-style-insensitive substring test."""
    pattern = _phrase_re(phrase)
    return bool(pattern and pattern.search(_tr(text)))


def _short(text: str, n: int = 70) -> str:
    text = _flat(text)
    return text if len(text) <= n else text[: n - 3].rstrip() + "..."


# ---------------------------------------------------------------- headings (posting)

_REQ_HEADS = (
    "basic qualifications", "minimum qualifications", "required qualifications", "minimum requirements",
    "required skills", "required experience", "what you'll need", "what you will need", "what you need",
    "what we're looking for", "what we are looking for", "must-haves", "must haves", "must-have", "must have",
    "requirements", "qualifications", "required",
)
_END_HEADS = (
    "preferred qualifications", "preferred skills", "preferred experience", "preferred", "nice-to-haves",
    "nice to haves", "nice-to-have", "nice to have", "bonus points", "bonus", "benefits", "perks",
    "what we offer", "compensation", "salary", "pay range", "equal opportunity", "equal employment", "eeo",
    "visa sponsorship", "sponsorship", "about us", "about the company", "who we are", "responsibilities",
    "what you'll do", "what you will do", "about the role", "the role", "how to apply", "work authorization",
)
_HEAD_RE = re.compile(
    r"(?<![A-Za-z])("
    + "|".join(re.escape(h).replace(r"\ ", r"\s+") for h in sorted(_REQ_HEADS + _END_HEADS, key=len, reverse=True))
    + r")(?![A-Za-z])",
    re.IGNORECASE,
)


def _headings(text: str) -> List[Tuple[int, int, bool]]:
    """(start, end, is_required_heading) for each heading, in order.

    On flattened text there are no line breaks to rely on, so a heading is a known
    phrase followed by a colon, alone on its line, or written in Title Case.
    """
    found = []
    for m in _HEAD_RE.finditer(text):
        phrase = m.group(1)
        after = text[m.end():m.end() + 40].lstrip(" ")
        before = text[max(0, m.start() - 1):m.start()]
        colon = after.startswith(":")
        own_line = before in ("", "\n") and (after.startswith("\n") or not after)
        words = [w for w in re.split(r"\s+", phrase) if len(w) > 3]
        titled = all(w[0].isupper() for w in words) if words else phrase[0].isupper()
        if colon or own_line or titled:
            found.append((m.start(), m.end(), _flat(phrase).lower() in _REQ_HEADS))
    return found


def required_segments(posting: str) -> List[Tuple[int, int]]:
    """Character spans of the posting's required section(s); [] when no heading is found."""
    text = _tr(posting)
    heads = _headings(text)
    spans = []
    for i, (_, end, required) in enumerate(heads):
        if required:
            stop = heads[i + 1][0] if i + 1 < len(heads) else len(text)
            if text[end:stop].strip(" :\n"):
                spans.append((end, stop))
    return spans


_FILLER = frozenset("""
a an the and or of in on at by for to with as is are be been have has had must should will would can may
all any one more most least than that this these those who what which you we our your their it its
following include includes including such e.g i.e etc eg ie plus
at least minimum min years year yrs yr experience experienced
required requirement requirements qualification qualifications basic skills skill need needed needs
ability able demonstrated proven strong solid good excellent working knowledge understanding hands-on
total combined relevant candidate candidates role position job
""".split())


_RUN_SPLIT = re.compile(r"(?<=[a-z0-9)][.!?])\s+(?=[A-Z])|\s*[•●▪]\s*|\n\s*[-*]\s+")


def _uncovered(posting: str, segments: List[Tuple[int, int]], quotes: Sequence[str]) -> List[str]:
    text = _tr(posting)
    mask = bytearray(len(text))
    for quote in quotes:
        pattern = _phrase_re(quote)
        for m in (pattern.finditer(text) if pattern else ()):
            mask[m.start():m.end()] = b"\x01" * (m.end() - m.start())
    out: List[str] = []
    for start, stop in segments:
        pos = start
        while pos < stop:
            if mask[pos]:
                pos += 1
                continue
            end = pos
            while end < stop and not mask[end]:
                end += 1
            for piece in _RUN_SPLIT.split(text[pos:end]):
                words = re.findall(r"[A-Za-z][A-Za-z0-9'+#./-]*", piece)
                if any(w.lower().strip(".'-/") not in _FILLER for w in words):
                    fragment = _flat(piece).strip(" ,;:.-*•()")
                    if fragment:
                        out.append(_short(fragment, 110))
            pos = end
    return out


# ---------------------------------------------------------------- the must-have list

_WORD_NUMBERS = {w: i for i, w in enumerate(
    "zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen".split())}


def _numbers_in(text: str) -> set:
    nums = {float(n) for n in re.findall(r"(?<![\d.])\d+(?:\.\d+)?", text)}
    nums |= {float(_WORD_NUMBERS[w]) for w in re.findall(r"[a-z]+", text.lower()) if w in _WORD_NUMBERS}
    return nums


_SENT_END = re.compile(r"[a-z0-9)]{2}[.!?]\s+(?:[-*•●▪]\s*)?[A-Z]")
_LUMP = re.compile(r"\b(?:all|each)\s+of\s+(?:the\s+following|these)\b|\n\s*[-*•●▪]\s", re.I)
_YEARS_STMT = re.compile(
    r"(?<![\w.])(\d+(?:\.\d+)?|" + "|".join(_WORD_NUMBERS) + r")\s*\+?\s*(?:or\s+more\s+)?(?:years?|yrs?)\b", re.I)
_OPTIONAL = re.compile(r"preferred|a plus|nice to have|bonus|ideal|desired|desirable", re.I)
_EACH_LEAD = re.compile(r"\b(?:all|each)\s+of\s+(?:the\s+following|these)\b", re.I)


def _years_problems(text: str, segments: List[Tuple[int, int]], items: List[Dict[str, Any]]) -> List[str]:
    """A years figure the required section states must reach the must-haves it governs."""
    out: List[str] = []
    for start, stop in segments:
        stmts = []
        for m in _YEARS_STMT.finditer(text, start, stop):
            word = m.group(1).lower()
            n = float(_WORD_NUMBERS[word]) if word in _WORD_NUMBERS else float(word)
            after = text[m.end():min(stop, m.end() + 40)]
            cut = _SENT_END.search(after)
            if 0 < n <= 60 and not _OPTIONAL.search(after[: cut.start() + 2] if cut else after):
                stmts.append((m, n))
        for i, (m, n) in enumerate(stmts):
            if not any(it["years"] == n for it in items):
                out.append(f"the posting states {n:g} years ('{_short(m.group(0), 40)}') but no must-have has years {n:g}")
                continue
            if not _EACH_LEAD.search(text[m.end():m.end() + 60]):
                continue
            bound = stmts[i + 1][0].start() if i + 1 < len(stmts) else stop
            cut = _SENT_END.search(text, m.end(), bound)
            bound = cut.start() + 2 if cut else bound
            lacking = []
            for it in items:
                hit = _phrase_re(it["quote"]).search(text, m.end(), stop)
                if hit and hit.start() < bound and it["years"] != n:
                    lacking.append(f"'{_short(it['quote'], 50)}'")
            if lacking:
                out.append(f"under '{_short(m.group(0), 30)} ... all of the following' the posting gives {n:g} years to each; "
                           f"years {n:g} is missing on: " + ", ".join(lacking))
    return out


@dataclass
class MustHaveCheck:
    items: List[Dict[str, Any]] = field(default_factory=list)  # verified, numbered
    problems: List[str] = field(default_factory=list)  # reasons to reject the answer
    uncovered: List[str] = field(default_factory=list)  # required-section text no quote covers
    section_found: bool = False
    empty: bool = False  # no must-haves listed for a posting that has text


def check_must_haves(posting: str, raw: Any) -> MustHaveCheck:
    """Verify the model's must_haves against the posting text."""
    result = MustHaveCheck()
    text = _tr(posting)
    if raw is None:
        raw = []
    if not isinstance(raw, list):
        result.problems.append("must_haves must be a list")
        return result
    numbers = _numbers_in(text)
    seen = set()
    for index, entry in enumerate(raw, 1):
        where = f"must_haves[{index}]"
        if not isinstance(entry, dict):
            result.problems.append(f"{where} is not an object")
            continue
        quote = entry.get("quote")
        match = _word_re(quote).search(text) if isinstance(quote, str) else None
        if not match:
            result.problems.append(f"{where} quote is not word for word in the posting: '{_short(str(quote), 60)}'")
            continue
        problems_before = len(result.problems)
        span = text[match.start():match.end()]
        if _LUMP.search(span) or _SENT_END.search(span):
            result.problems.append(f"{where} lumps several requirements into one quote: '{_short(span, 60)}' (one item per requirement)")
        terms = entry.get("terms")
        if not isinstance(terms, list) or not (1 <= len(terms) <= 4) or not all(isinstance(t, str) and t.strip() for t in terms):
            result.problems.append(f"{where} needs 1-4 terms (strings)")
        else:
            for term in terms:
                if len(term.split()) > 4:
                    result.problems.append(f"{where} term has more than 4 words: '{_short(term, 40)}'")
                elif not contains(text, term):
                    result.problems.append(f"{where} term is not in the posting: '{_short(term, 40)}'")
        years = entry.get("years")
        if years is not None:
            if isinstance(years, bool) or not isinstance(years, (int, float)) or not (0 < years <= 60):
                result.problems.append(f"{where} years must be a number or null")
            elif float(years) not in numbers:
                result.problems.append(f"{where} years {years:g} does not appear in the posting")
        if entry.get("kind") not in KINDS:
            result.problems.append(f"{where} kind must be one of {'|'.join(KINDS)}")
        key = _flat(text[match.start():match.end()]).lower()
        if len(result.problems) > problems_before or key in seen:
            continue
        seen.add(key)
        result.items.append({
            "id": f"M{len(result.items) + 1}",
            "quote": _flat(text[match.start():match.end()]),
            "terms": [_flat(t) for t in terms],
            "years": float(years) if years is not None else None,
            "kind": entry["kind"],
        })
    result.empty = not raw and bool(text.strip())
    segments = required_segments(text)
    result.section_found = bool(segments)
    if segments:
        result.uncovered = _uncovered(text, segments, [i["quote"] for i in result.items])
        if result.items and not [p for p in result.problems if "lumps" in p]:
            result.problems.extend(_years_problems(text, segments, result.items))
    return result


def _word_re(term: Any) -> "re.Pattern[str]":
    flat = _flat(term) if isinstance(term, str) else ""
    if not flat:
        return re.compile(r"(?!)")
    body = re.escape(flat).replace(r"\ ", r"\s+")
    return re.compile(rf"(?<![A-Za-z0-9_]){body}(?![A-Za-z0-9_+#])", re.IGNORECASE)
