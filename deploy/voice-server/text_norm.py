"""Transcript clean-up shared by every STT engine.

1. Spaced capital acronyms: Parakeet spells acronyms with spaces ("T V lights"); the reflex matcher in StoneSage looks
   for "tv", so an unfixed transcript would make "turn off the T V lights" miss its shortcut and go to the model.
2. Leading "It is" / "It's" question slip: Parakeet occasionally transcribes short yes/no household questions
   ("Is Alex home?", "Is the kitchen light on?") as declarative-looking "It is Alex home." / "It is the kitchen
   light on.". We conservatively rewrite leading "It is" / "It's" -> "Is ...?" ONLY for those two narrow patterns,
   leaving real declaratives ("It is cold in here", "It is 72 degrees", "It is raining") untouched.
"""

import os
import re
from typing import Dict, Iterable, Optional

import vocab

# a run of two or more single capital letters separated by single spaces: "T V", "A C", "U S B"
_SPACED_CAPS = re.compile(r"\b(?:[A-Z] ){1,}[A-Z]\b")

_IT_IS_PREFIX = re.compile(r"^(?:[Ii]t\s+[Ii]s|[Ii]t['\u2019][Ss])\s+(?P<rest>.+)$")
_TRAILING_PUNCT = re.compile(r"[.?!]+$")

_DEVICE_QUESTION_RE = re.compile(
    r"^(?P<the>[Tt]he)\s+"
    r"(?P<device>[A-Za-z0-9]+(?:\s+[A-Za-z0-9]+){0,3}?)"
    r"(?:\s+(?P<still>still))?\s+"
    r"(?P<state>on|off|open|closed|locked|unlocked)"
    r"(?:\s+(?P<tail>yet|now|right\s+now))?$"
)

_PERSON_QUESTION_RE = re.compile(
    r"^(?P<subj>[A-Za-z]+)\s+"
    r"(?P<pred>(?:still\s+)?"
    r"(?:(?:at\s+)?home|here|awake|asleep|outside|inside|back(?:\s+home)?|upstairs|downstairs"
    r"|in\s+the\s+[A-Za-z]+(?:\s+[A-Za-z]+){0,2})"
    r"(?:\s+(?:yet|now|right\s+now|already))?)$"
)

# Words that disqualify a "<device>" span because they indicate a normal declarative or relative clause
# (e.g. "It is the only store open.", "It is the door that I left open.").
_NON_DEVICE_TOKENS = frozenset({
    "only", "best", "worst", "first", "last", "next", "nearest", "closest",
    "that", "which", "who", "whom", "whose", "where", "when", "why", "how",
    "i", "you", "he", "she", "it", "we", "they", "me", "him", "her", "us", "them",
    "was", "is", "are", "were", "be", "been",
    "left", "turned", "kept", "made", "got", "had", "have", "has", "did", "do", "does",
    "with", "from", "for", "to", "by", "at", "in", "on", "of", "and", "or", "but",
})

# Capitalized non-person words that should never be treated as a person/pet subject in "It is <Subj> <place>".
_NON_PERSON_PROPER = frozenset({
    "monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday",
    "january", "february", "march", "april", "may", "june", "july", "august",
    "september", "october", "november", "december",
    "christmas", "thanksgiving", "halloween", "easter",
    "today", "tomorrow", "yesterday", "tonight",
    "everyone", "everybody", "someone", "somebody", "anyone", "anybody", "nobody",
    "nothing", "something", "everything", "anything",
    "this", "that", "there", "what", "who", "where", "when", "why", "how",
    "all", "both", "none", "one", "winter", "spring", "summer", "fall", "autumn",
})

_DEFAULT_VOCAB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "vocab.txt")
_DEFAULT_NAMES, _ = vocab.load(_DEFAULT_VOCAB_PATH)


def _name_lookup(names: Optional[Iterable[str]]) -> Dict[str, str]:
    src = _DEFAULT_NAMES if names is None else names
    out: Dict[str, str] = {}
    for n in src:
        n = (n or "").strip()
        if n:
            out[n.lower()] = n
    return out


def _fix_it_is_question(text: str, names: Optional[Iterable[str]] = None) -> str:
    m = _IT_IS_PREFIX.match(text)
    if not m:
        return text
    body = _TRAILING_PUNCT.sub("", m.group("rest")).strip()
    if not body:
        return text

    # Pattern 1: "It is the <device> (on|off|open|closed|locked|unlocked)"
    dm = _DEVICE_QUESTION_RE.match(body)
    if dm:
        dev_tokens = dm.group("device").split()
        if all(tok.lower() not in _NON_DEVICE_TOKENS for tok in dev_tokens):
            rebuilt = f"the {dm.group('device')}"
            if dm.group("still"):
                rebuilt += f" {dm.group('still')}"
            rebuilt += f" {dm.group('state')}"
            if dm.group("tail"):
                rebuilt += f" {dm.group('tail')}"
            return f"Is {rebuilt}?"

    # Pattern 2: "It is <HouseholdName|CapitalizedName> (home|here|awake|in the ...|outside|back|upstairs)"
    pm = _PERSON_QUESTION_RE.match(body)
    if pm:
        subj = pm.group("subj")
        pred = pm.group("pred")
        known = _name_lookup(names)
        sl = subj.lower()
        if sl in known:
            return f"Is {known[sl]} {pred}?"
        if len(subj) >= 2 and subj[0].isupper() and subj[1:].islower() and sl not in _NON_PERSON_PROPER:
            return f"Is {subj} {pred}?"

    return text


def normalize_transcript(text: str, names: Optional[Iterable[str]] = None) -> str:
    text = (text or "").strip()
    text = _SPACED_CAPS.sub(lambda m: m.group(0).replace(" ", ""), text)
    text = re.sub(r"\s+", " ", text)
    text = _fix_it_is_question(text, names=names)
    return text
