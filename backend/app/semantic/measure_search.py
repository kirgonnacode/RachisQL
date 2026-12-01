import math
import re
from collections import Counter
from unicodedata import normalize


def _terms(text: str) -> set[str]:
    text = normalize("NFKC", text.casefold()).replace("ё", "е")
    words = re.findall(r"[^\W\d_]+|\d+", text)
    return {word if word.isdecimal() else word[:5] for word in words}


def shortlist(question: str, labels: dict[str, str]) -> dict[str, str]:
    if len(labels) <= 16:
        return labels

    limit = 8
    query = _terms(question)
    documents = {
        key: _terms(f"{key} {label}")
        for key, label in labels.items()
    }
    frequency = Counter(
        term for terms in documents.values() for term in terms
    )

    scores: dict[str, float] = {}
    for key, terms in documents.items():
        shared = query & terms
        has_anchor = any(
            term.isalpha()
            and len(term) >= 3
            and frequency[term] * 2 <= len(documents)
            for term in shared
        )
        if has_anchor:
            scores[key] = sum(
                math.log((len(documents) + 1) / frequency[term])
                for term in sorted(shared)
            )

    ranked = sorted(scores, key=scores.__getitem__, reverse=True)
    if len(ranked) > limit and scores[ranked[limit - 1]] == scores[ranked[limit]]:
        cutoff = scores[ranked[limit]]
        ranked = [key for key in ranked if scores[key] > cutoff]

    return {key: labels[key] for key in ranked[:limit]}