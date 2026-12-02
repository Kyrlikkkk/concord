"""Частичное сходство уже отобранной пары. Одна опечатка даёт половину веса."""
import re

try:
    from rapidfuzz.distance.Levenshtein import distance
except ModuleNotFoundError:  # Базовый запуск с JSONL поддерживает чистый Python.
    distance = None


PARTIAL_CREDIT = 0.5


def email_domain_swap(left, right):
    """Часть до @ чувствительна к регистру. Переставлять можно только соседние буквы."""
    mailbox, sep, domain = left.partition("@")
    other_mailbox, _, other = right.partition("@")
    if not sep or not mailbox or mailbox != other_mailbox or len(domain) != len(other):
        return None
    if any(c.isspace() for c in mailbox) or not all(
        re.fullmatch(r"[^\W_]+(?:-+[^\W_]+)*", label) for label in domain.split(".")
    ):
        return None
    for i, (a, b) in enumerate(zip(domain, other)):
        if a != b:
            if (a.isalpha() and b.isalpha() and domain[i:i + 2] == other[i:i + 2][::-1]
                    and domain[i + 2:] == other[i + 2:]):
                return {"mailbox": mailbox, "left_domain": domain, "right_domain": other}
            break
    return None


def _one_insertion(shorter, longer):
    if distance is not None:
        return distance(shorter, longer, score_cutoff=1) == 1
    i = next((i for i, c in enumerate(shorter) if c != longer[i]), len(shorter))
    return shorter[i:] == longer[i + 1:]


def name_one_letter(left, right):
    """Одна вставленная или пропущенная буква в одном слове при совпадении остальных."""
    if abs(len(left) - len(right)) != 1:
        return None
    shorter, longer = (left, right) if len(left) < len(right) else (right, left)
    if not _one_insertion(shorter, longer):
        return None
    words, others = left.split(), right.split()
    if len(words) < 2 or len(words) != len(others):
        return None
    changes = [(a, b) for a, b in zip(words, others) if a != b]
    if len(changes) != 1:
        return None
    a, b = changes[0]
    if min(len(a), len(b)) < 3 or a.count("-") != b.count("-"):
        return None
    if not all(part.isalpha() for word in (a, b) for part in word.split("-")):
        return None
    return {"left_word": a, "right_word": b,
            "matching_words": [a for a, b in zip(words, others) if a == b]}


TYPO_RULES = {"email_domain_swap": email_domain_swap, "name_one_letter": name_one_letter}


def closest_values(mode, left, right):
    """Из нескольких подходящих вариантов учесть один с наименьшей частотой."""
    compare = TYPO_RULES[mode]
    best = None
    for a, a_data in left.items():
        for b, b_data in right.items():
            detail = compare(a, b)
            if detail is not None:
                frequency = max(*a_data["counts"], *b_data["counts"])
                key = (frequency, a, b)
                if best is None or key < best[0]:
                    best = key, dict(left=a, right=b, frequency=frequency,
                                     credit=PARTIAL_CREDIT, **detail)
    return best[1] if best else None
