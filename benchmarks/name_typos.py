"""Сравнение двух реализаций правила ФИО на одинаковых синтетических парах."""
from random import Random
from statistics import median
from time import perf_counter
from unittest.mock import patch

from concord import typos
from .realistic_people import MALE, PATRONYMICS, SURNAMES


def samples():
    random = Random(34)
    for i in range(100_000):
        surname = random.choice(SURNAMES).casefold()
        suffix = " " + random.choice(MALE).casefold() + " " + random.choice(PATRONYMICS).casefold() + "ич"
        j = random.randrange(len(surname))
        short = surname[:j] + surname[j + 1:]
        if i % 5 == 0:
            variant = short + suffix
        elif i % 5 == 1:
            variant = surname[:j] + ("я" if surname[j] != "я" else "а") + surname[j + 1:] + suffix
        elif i % 5 == 2:
            k = min(j, len(surname) - 2)
            variant = surname[:k] + surname[k:k+2][::-1] + surname[k+2:] + suffix
        elif i % 5 == 3:
            variant = short + suffix[:-1] + "а"
        else:
            variant = random.choice(SURNAMES).casefold() + suffix
        yield surname + suffix, variant


def main():
    import rapidfuzz

    pairs = list(samples())
    native = dict(distance=typos.distance, osa_distance=typos.osa_distance)
    fallback = dict.fromkeys(native)
    with patch.multiple(typos, **fallback):
        expected = [typos.name_typo(a, b) for a, b in pairs]
    assert expected == [typos.name_typo(a, b) for a, b in pairs]
    print(f"Пар: {len(pairs)}, с допустимой опечаткой: {sum(d is not None for d in expected)}")
    engines = [("Python", fallback), (f"RapidFuzz {rapidfuzz.__version__}", native)]
    durations = {label: [] for label, _ in engines}
    for _ in range(7):
        for label, engine in engines:
            with patch.multiple(typos, **engine):
                start = perf_counter()
                for a, b in pairs:
                    typos.name_typo(a, b)
                durations[label].append(perf_counter() - start)
        engines.reverse()
    for label, times in durations.items():
        print(f"{label} · медиана 7 прогонов: {median(times):.4f} с")


if __name__ == "__main__":
    main()
