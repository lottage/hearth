"""Who is who: the people and pets the sentry knows, and how a sighting is matched to one of them.

Profiles live in `known_entities.json` in the data directory and START EMPTY. They are added by a person (the cockpit's "Correct as /
New profile" buttons, or `wildlife_admin.py profile-add`), so nobody's household ships with the code. A sighting that matches no profile
is an "Unrecognized Visitor" (a person) or "Unknown <species>" (a pet), and wildlife is registered separately by the sentry.

A profile is an object like

    {"id": "person-sam", "name": "Sam", "role": "Resident", "traits": "...", "alert_level": "trusted_resident",
     "match": {"gender": "female", "hair_any": ["curly", "brunette"], "any": ["woman"], "groups": [["red"], ["jacket", "coat"]]}}
    {"id": "pet-bella", "name": "Bella", "species": "cat", "breed": "Domestic Shorthair",
     "match": {"species": ["cat"], "any": ["tuxedo"], "coat_groups": [["black"], ["white"]]}}

A profile matches when ANY of these holds (words match whole words, case-insensitive):
  - its name is in the text the vision model wrote about the frame;
  - match.gender ("male" / "female") equals what the model saw (people);
  - a match.hair_any word is in the hair description, or every group of match.hair_groups has a word in it (people);
  - a match.species word is in the species the model saw (pets);
  - every group of match.coat_groups has a word in the coat description (pets);
  - a match.any word, or every group of match.groups, is in the whole description.
A group is a list of alternatives: ["tan", "brown"] holds when either word is there. The FIRST matching profile in the file wins. Without a
`match` object a profile is found by its name, and a pet with a `species` is found by it when it is the only pet of that species.
"""

import json
import os
import re
from typing import Any, Dict, List, Optional, Sequence

UNKNOWN_VISITOR = {"id": "unknown-visitor", "name": "Unrecognized Visitor", "role": "Visitor", "is_trusted": False, "confidence": 0.50}


def has_word(text: str, word: str) -> bool:
    word = str(word).strip().lower()
    return bool(word) and re.search(r"(?<![a-z0-9])%s(?![a-z0-9])" % re.escape(word), text) is not None


def any_word(text: str, words: Sequence[str]) -> bool:
    return any(has_word(text, w) for w in words or [])


def every_group(text: str, groups: Sequence[Sequence[str]]) -> bool:
    """True when each group has at least one of its words in the text (an empty list of groups is False: it says nothing)."""
    return bool(groups) and all(any_word(text, g if isinstance(g, (list, tuple)) else [g]) for g in groups)


def _is_trusted(profile: Dict[str, Any]) -> bool:
    return str(profile.get("alert_level", "trusted_resident")).lower() not in ("watch", "untrusted", "alert", "suspicious")


class Profiles:
    """known_entities.json, reloaded when the file changes (the cockpit adds profiles while the sentry runs)."""

    def __init__(self, path: str):
        self.path = path
        self.people: List[Dict[str, Any]] = []
        self.pets: List[Dict[str, Any]] = []
        self._mtime: Optional[float] = None

    def load(self) -> None:
        try:
            self._mtime = os.path.getmtime(self.path)
            with open(self.path, encoding="utf-8-sig") as f:
                data = json.load(f)
            self.people = [p for p in data.get("people") or [] if isinstance(p, dict) and p.get("name")]
            self.pets = [p for p in data.get("pets") or [] if isinstance(p, dict) and p.get("name")]
        except FileNotFoundError:
            self._mtime, self.people, self.pets = None, [], []
        except (OSError, ValueError, AttributeError):
            pass                                               # keep what we had; a half-written file is read again next time

    def reload_if_changed(self) -> bool:
        try:
            mtime = os.path.getmtime(self.path)
        except OSError:
            mtime = None
        if mtime != self._mtime:
            self.load()
            return True
        return False

    # -- matching
    def match_person(self, details: Dict[str, Any], summary: str) -> Optional[Dict[str, Any]]:
        gender = str(details.get("gender_presentation", "")).lower()
        hair = str(details.get("hair", "")).lower()
        clothing = clothing_of(details)
        combined = ("%s %s %s %s" % (gender, hair, clothing, summary)).lower()
        for p in self.people:
            m = p.get("match") or {}
            want = str(m.get("gender", "")).lower()
            gender_ok = (want == "female" and "female" in gender) or (want == "male" and "male" in gender and "female" not in gender)
            if (has_word(combined, p["name"]) or gender_ok or any_word(hair, m.get("hair_any")) or every_group(hair, m.get("hair_groups") or [])
                    or any_word(combined, m.get("any")) or every_group(combined, m.get("groups") or [])):
                return p
        return None

    def match_pet(self, species: str, breed: str, coat: str, summary: str) -> Optional[Dict[str, Any]]:
        combined = ("%s %s %s %s" % (species, breed, coat, summary)).lower()
        for p in self.pets:
            m = p.get("match")
            if m is None and p.get("species") and sum(1 for q in self.pets if str(q.get("species", "")).lower() == str(p["species"]).lower()) == 1:
                m = {"species": [str(p["species"]).lower()]}          # a lone cat is found by being a cat
            m = m or {}
            if (has_word(combined, p["name"]) or any_word(species, m.get("species")) or every_group(coat, m.get("coat_groups") or [])
                    or any_word(combined, m.get("any")) or every_group(combined, m.get("groups") or [])):
                return p
        return None


def clothing_of(details: Dict[str, Any]) -> str:
    """The clothing line the log shows: upper, lower (with 'bare legs' when the model saw them), footwear."""
    upper = str(details.get("upper_clothing", "")).strip()
    lower = str(details.get("lower_clothing", "")).strip()
    legs_bare = bool(details.get("legs_bare", False))
    footwear = str(details.get("footwear", "")).strip()
    parts = []
    if upper:
        parts.append(upper)
    if lower:
        parts.append("%s (bare legs)" % lower if legs_bare and "bare" not in lower.lower() else lower)
    if footwear and footwear.lower() not in ("none", "unknown"):
        parts.append(footwear)
    elif legs_bare and footwear.lower() in ("none", "barefoot"):
        parts.append("barefoot")
    return ", ".join(parts) if parts else str(details.get("clothing", "casual"))


def identify_person(profiles: Profiles, vision: Dict[str, Any], cam_name: str, motion_note: Optional[str] = None) -> Dict[str, Any]:
    """The sighting record for a person: a known profile, or the Unrecognized Visitor."""
    details = vision.get("person_details") or {}
    gender = str(details.get("gender_presentation", "")).lower()
    hair = str(details.get("hair", "")).lower()
    summary = str(vision.get("summary", ""))
    p = profiles.match_person(details, summary.lower())
    if p:
        ident = {"id": p.get("id") or "person-" + re.sub(r"[^a-z0-9]+", "-", p["name"].lower()), "name": p["name"],
                 "role": p.get("role", "Resident"), "is_trusted": _is_trusted(p), "confidence": 0.95}
    else:
        ident = dict(UNKNOWN_VISITOR)
    return dict(ident, camera=cam_name, clothing=clothing_of(details), hair=hair, gender=gender, summary=vision.get("summary", ""),
                motion_note=motion_note)


def identify_pet(profiles: Profiles, vision: Dict[str, Any], cam_name: str, motion_note: Optional[str] = None) -> Dict[str, Any]:
    """The sighting record for a pet: a known profile, or "Unknown <species>"."""
    details = vision.get("animal_details") or {}
    species = str(details.get("species", "")).lower()
    breed = str(details.get("breed_or_type", "")).lower()
    coat = str(details.get("coat_color_pattern", "")).lower()
    p = profiles.match_pet(species, breed, coat, str(vision.get("summary", "")).lower())
    if p:
        ident = {"id": p.get("id") or "pet-" + re.sub(r"[^a-z0-9]+", "-", p["name"].lower()), "name": p["name"],
                 "species": str(p.get("species") or species or "Pet").title(), "breed": p.get("breed") or breed.title() or "",
                 "is_resident": _is_trusted(p)}
    else:
        ident = {"id": "unknown-pet", "name": "Unknown %s" % (species.title() if species else "Pet"),
                 "species": species.title() if species else "Pet", "breed": breed.title() if breed else "Unknown Breed", "is_resident": False}
    return dict(ident, camera=cam_name, coat=coat, summary=vision.get("summary", ""), motion_note=motion_note)
