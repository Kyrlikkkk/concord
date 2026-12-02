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
        if i % 3 == 0:
            variant = short + suffix
        elif i % 3 == 1:
            variant = short + suffix[:-1] + "а"
        else:
            variant = random.choice(SURNAMES).casefold() + suffix
        yield surname + suffix, variant


def main():
    import rapidfuzz

    pairs = list(samples())
    native = typos.distance
    with patch.object(typos, "distance", None):
        expected = [typos.name_one_letter(a, b) for a, b in pairs]
    assert expected == [typos.name_one_letter(a, b) for a, b in pairs]
    print(f"Пар: {len(pairs)}, с допустимой опечаткой: {sum(d is not None for d in expected)}")
    engines = [("Python", None), (f"RapidFuzz {rapidfuzz.__version__}", native)]
    durations = {label: [] for label, _ in engines}
    for _ in range(7):
        for label, engine in engines:
            with patch.object(typos, "distance", engine):
                start = perf_counter()
                for a, b in pairs:
                    typos.name_one_letter(a, b)
                durations[label].append(perf_counter() - start)
        engines.reverse()
    for label, times in durations.items():
        print(f"{label} · медиана 7 прогонов: {median(times):.4f} с")


if __name__ == "__main__":
    main()
