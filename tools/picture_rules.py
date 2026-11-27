"""
tools/picture_rules.py
======================
The one place that decides whether a photo really shows what its folder claims.

Both halves of the picture pipeline need this opinion:

    tools/fetch_pictures.py   asks it *before* downloading, so a hawk never
                              lands in the Squirrel folder in the first place
    tools/check_pictures.py   asks it again afterwards, as the safety net

The evidence used is the set of Wikimedia Commons categories the file is filed
in. Volunteers curate those by hand, so "Category:Turdus migratorius" is a much
better witness than a filename.

This is a judgement call, not a proof: a file is only questioned when *none* of
its categories mention the class. Loose filing ("Birds of Massachusetts") is
therefore rejected for a robin folder - that is deliberate, because the usual
alternative is quietly training on a hawk.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

# Categories that mention the class, loosely enough to match cultivars and
# subspecies ("Rosa 'Peace'", "Taraxacum officinale subsp. ...").
EXPECTED: dict[str, str] = {
    "American robin": r"turdus migratorius|american robin|turdidae",
    "Northern cardinal": r"cardinalis cardinalis|northern cardinal",
    "Blue jay": r"cyanocitta cristata|blue jay",
    "Mourning dove": r"zenaida macraura|zenaida macroura|mourning dove|columbiformes",
    "Dandelion": r"taraxacum|dandelion",
    "Daisy": r"bellis perennis|\bdaisy|daisies",
    "Sunflower": r"helianthus|sunflower",
    "Rose": r"\brosa\b|rose",
    "Maple tree": r"\bacer\b|maple",
    "Squirrel": r"sciurus|squirrel|tamiasciurus",
    "Human": r"people|\bhuman|person|\bman\b|\bwoman|portrait|child|children|crowd|walking",
}

# For the "Other" class: if a file is filed under one of these, it is a living
# thing after all, and teaching the model otherwise makes it worse, not better.
LIVING = (
    r"\baves\b|\bbirds?\b|bird|robin|cardinal|jay|dove|sparrow|finch|hawk|owl|"
    r"\binsects?\b|butterfl|bee|beetle|spider|\bants?\b|moth|dragonfl|"
    r"\bmammals?\b|squirrel|dogs?\b|cats?\b|rabbit|deer|fox|horse|cow|sheep|"
    r"\bplants?\b|plantae|flowers?\b|\btree|trees\b|leaf|leaves|\brosa\b|rose|"
    r"taraxacum|dandelion|bellis|helianthus|sunflower|\bacer\b|maple|grass|fern|moss|"
    r"\bfungi\b|mushroom|lichen|\bfish\b|reptile|amphibian|snake|lizard|frog"
)

# Names that are never a photograph of the living thing, whatever folder they
# are in: a 1950 rose catalogue is filed under Category:Rosa.
NOT_A_PHOTO = (
    r"\b(catalogue|catalog|price\s*list|nursery|bulletin|journal|magazine|"
    r"advertisement|map|maps|range|distribution|diagram|drawing|drawings|"
    r"illustration|sketch|engraving|lithograph|plate|stamp|coin|logo|poster|"
    r"skeleton|skull|nest|nests|egg|eggs|taxidermy|specimen|herbarium|microform|seeds|"
    r"pollen|microscope|x-ray|silhouette|icon|chart|graph)\b"
)


# Subjects that share a category with the class but are the wrong animal.
# Category:Sciurus carolinensis contains hawk photos, because a hawk eating a
# squirrel is filed under both - the squirrel is in the picture, but it is not
# the subject, and twenty of them teach the model that "squirrel" means "hawk".
AVOID: dict[str, str] = {
    "Squirrel": r"hawk|owl|eagle|falcon|kestrel|buzzard|vulture|crow|raven|magpie|fox|snake|coyote|cat\b",
    "American robin": r"hawk|owl|eagle|falcon|nest with eggs|chick being fed",
    "Blue jay": r"hawk|owl|eagle|falcon",
    "Northern cardinal": r"hawk|owl|eagle|falcon",
    "Mourning dove": r"hawk|owl|eagle|falcon",
    "Rose": r"geranium|pelargonium|begonia|peony",
    "Daisy": r"gerbera|osteospermum|echinacea|sunflower",
    "Sunflower": r"daisy|gerbera",
    "Dandelion": r"hawkweed|sow thistle",
}


@dataclass(frozen=True)
class Rules:
    """Which patterns apply to which class.

    Built from the class list in `pictures_classes.json`, so a training set
    about other species can be fetched without editing the patterns above. A
    class the list says nothing about falls back to the built-in dicts, which is
    what keeps the original bird and flower set exactly as strict as before.
    """

    expected: dict[str, str] = field(default_factory=dict)
    avoid: dict[str, str] = field(default_factory=dict)
    # Classes that must not collect plants or animals at all ("Other").
    reject_living: frozenset[str] = frozenset()


# The patterns the built-in classes use, unchanged.
DEFAULT_RULES = Rules(
    expected=dict(EXPECTED),
    avoid=dict(AVOID),
    reject_living=frozenset({"Other"}),
)


def living_classes(rules: Rules | None = None) -> frozenset[str]:
    """The classes that refuse photos of living things."""
    chosen = rules or DEFAULT_RULES
    return chosen.reject_living or DEFAULT_RULES.reject_living


def title_conflict(
    class_name: str, title: str, rules: Rules | None = None
) -> str | None:
    """None if the filename names the right subject, else what it names instead."""
    if not title:
        return None
    chosen = rules or DEFAULT_RULES
    pattern = chosen.avoid.get(class_name) or AVOID.get(class_name)
    if not pattern:
        return None
    found = re.search(pattern, title, re.IGNORECASE)
    if found:
        return f"its name says '{found.group(0)}', which is a different subject"
    return None


def judged_on_categories(class_name: str, rules: Rules | None = None) -> bool:
    """False for classes there is no sensible category rule for."""
    chosen = rules or DEFAULT_RULES
    return class_name in living_classes(rules) or bool(
        chosen.expected.get(class_name) or EXPECTED.get(class_name)
    )


def category_verdict(
    class_name: str, categories: list[str], rules: Rules | None = None
) -> str | None:
    """None if the categories agree with the class, else the reason they do not.

    An empty category list means "no evidence either way" and always passes:
    photos the team adds by hand have no Commons categories at all.
    """
    if not categories:
        return None
    chosen = rules or DEFAULT_RULES
    joined = " | ".join(categories).lower()
    if class_name in living_classes(rules):
        found = re.search(LIVING, joined)
        return f"this is a living thing (filed under '{found.group(0)}')" if found else None
    pattern = chosen.expected.get(class_name) or EXPECTED.get(class_name)
    if pattern and not re.search(pattern, joined):
        return "Commons files it as: " + ", ".join(categories[:3])
    return None


def title_verdict(title: str) -> str | None:
    """None if the filename looks like a photograph, else the reason it does not."""
    if not title:
        return None
    found = re.search(NOT_A_PHOTO, title, re.IGNORECASE)
    if found:
        return f"its title says it is a '{found.group(0)}', not a photograph"
    return None
