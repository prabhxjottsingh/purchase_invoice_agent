"""Text similarity for matching invoice descriptions to past coding decisions.

Overlap coefficient on content words: |A ∩ B| / min(|A|, |B|). It tolerates extra words on
either side (long invoice descriptions, or injected text), which plain Jaccard punishes.
Supplier-name words are removed so "Pixelboard" doesn't make every Pixelboard line look alike.
"""

from __future__ import annotations

import re

STOPWORDS = frozenset("""
a an and the of per for to with from in on at by as or is it this that x no nos pcs pack box boxes item items qty
""".split())


def tokens(text: str, drop: frozenset[str] | set[str] = frozenset()) -> frozenset[str]:
    """Lower-case content words. Pure numbers are dropped ('2026', '100'); alphanumerics stay ('q3', 'fy27')."""
    words = re.findall(r"[a-z][a-z0-9]*", (text or "").lower())
    stems = (stem(w) for w in words if len(w) > 1 and w not in STOPWORDS)
    return frozenset(w for w in stems if w not in drop)


def stem(word: str) -> str:
    """Naive plural folding so 'laptops' matches 'laptop' and 'charges' matches 'charge'."""
    if len(word) > 3 and word.endswith("s") and not word.endswith("ss"):
        return word[:-1]
    return word


def similarity(a: frozenset[str], b: frozenset[str]) -> float:
    if not a or not b:
        return 0.0
    return len(a & b) / min(len(a), len(b))


def lead_weighted_match(description: str, name: str) -> float:
    """How well an account name matches a description, weighting the description's leading words.

    Invoice lines lead with what is being bought ("Housekeeping services ... (2 staff)"), so a match on
    the first word counts fully and later words count less (1, 1/2, 1/3, ...).
    """
    words = [stem(w) for w in re.findall(r"[a-z][a-z0-9]*", (description or "").lower()) if len(w) > 1 and w not in STOPWORDS]
    target = tokens(name)
    seen, score = set(), 0.0
    for i, w in enumerate(words):
        if w in target and w not in seen:
            seen.add(w)
            score += 1.0 / (i + 1)
    return round(score, 3)
