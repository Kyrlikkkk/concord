"""Общие компоненты локального интерфейса Concord."""
from html import escape
import json

from .typos import PARTIAL_CREDIT


MODE_LABELS = {
    "text": "Нормализованный текст", "exact": "Точное совпадение",
    "email_domain_swap": "Email · перестановка в домене",
    "name_typo": "ФИО · опечатка в слове",
    "name_one_letter": "ФИО · пропуск одной буквы",
}


def mode_options(selected):
    return "".join(f'<option value="{key}"{" selected" if key == selected else ""}>{label}</option>'
                   for key, label in MODE_LABELS.items())


def comparison_help():
    return f"""<details class="rule-explanation"><summary>Как сравниваются значения</summary>
        <p>В точном режиме учитывается каждый символ. Для нормализованного текста и ФИО
        выравниваются регистр, форма Unicode и пробелы.</p>
        <p><b>Email.</b> Часть до @ должна совпадать с учётом регистра. В домене допустима
        одна перестановка соседних букв. Регистр домена и крайние пробелы игнорируются.</p>
        <p><b>ФИО.</b> Режим «Опечатка в слове» допускает замену, добавление или пропуск одной буквы,
        а также перестановку двух соседних букв. В коротком варианте слова остаётся
        минимум три символа. Остальные слова должны совпасть в том же порядке.</p>
        <p>Точное совпадение имеет приоритет. Опечатка даёт {PARTIAL_CREDIT:.0%} веса поля
        и допускает автосовпадение. Вклад делится на квадратный корень из наибольшей частоты
        учтённых значений в любом источнике. При нескольких значениях учитывается один вариант.</p>
        <p>Пропуск даёт 0 баллов. Для расхождения действует выбранная блокировка.
        Для режимов ФИО кандидат также может попасть в оценку по совпавшему слову,
        если его частота не выше лимита <code>name_part_limit</code> (по умолчанию 1000).
        Основание отбора показывается в разборе пары.</p></details>"""


LABELS = {"accepted": "Совпадение", "review": "Возможное совпадение", "unmatched": "Без пары"}
REASONS = {
    "accept_threshold": "Достигнут порог автоматического совпадения.",
    "review_threshold": "Балл достиг нижнего порога кандидата и остаётся ниже порога автосовпадения.",
    "conflict_blocks_acceptance": "Балл достиг порога автосовпадения. Обнаружено расхождение по полю, для которого включена блокировка.",
    "below_review_threshold": "Балл не достиг нижнего порога кандидата.",
    "no_block_candidate": "Совместных значений и частей ФИО, прошедших отбор по частоте, не найдено.",
    "no_retained_pair": "Для этой записи справа ни одна пара не попала в результат.",
}


def html(value):
    return escape(str(value))


def source_role(sources, side, path):
    info = sources.get(side) if isinstance(sources, dict) else None
    routes = info.get("routes") if isinstance(info, dict) else None
    spec = routes.get(path) if isinstance(routes, dict) else None
    if not isinstance(spec, dict):
        return None
    if isinstance(spec.get("label"), str) and spec["label"].strip():
        return spec["label"]
    via = spec.get("via")
    if isinstance(via, list) and via and isinstance(via[0], dict) and isinstance(via[0].get("from"), list):
        from .sources.relations import role_label
        return role_label(via[0]["from"])
    return None


def form_value(form, key, default=""):
    values = form.get(key, [default])
    return values[0] if len(values) == 1 else default


def options(values, current):
    return "".join(f'<option value="{html(k)}" {"selected" if k == current else ""}>{html(v)}</option>'
                   for k, v in values)


def badge(status):
    return f'<span class="badge {status}">● &nbsp;{LABELS[status]}</span>'


def outcome_label(field):
    outcome = field.get("outcome")
    if outcome == "different":
        if field.get("block_on_conflict", True):
            return "Расхождение · блокирует автосовпадение"
        return "Расхождение · допускается правилами"
    return {"equal": "Совпало", "similar": "Близкое написание",
            "missing": "Пропуск"}.get(outcome, "Недостаточно данных")


def partial_explanation(field):
    detail = field.get("partial_match")
    if not detail:
        return ""
    if field["mode"] == "email_domain_swap":
        reason = (f'Ящик <code>{html(detail["mailbox"])}</code> совпал. Соседние буквы '
                  f'переставлены в домене <code>{html(detail["left_domain"])}</code> → '
                  f'<code>{html(detail["right_domain"])}</code>.')
    else:
        words = html(" ".join(detail["matching_words"]))
        operation = {"insert": "Добавлена буква", "delete": "Пропущена буква",
                     "replace": "Заменена буква", "swap": "Переставлены соседние буквы"}
        label = operation.get(detail.get("operation"), "Одно слово отличается на букву")
        reason = (f'Совпали слова «{words}». {label}: '
                  f'«{html(detail["left_word"])}» → «{html(detail["right_word"])}».')
    return (f'<div class="partial-explanation">{reason}<small>'
            f'{detail["credit"]:.0%} веса · частота {int(detail["frequency"])} · '
            f'вклад {field["points"]:.2f} из {field["weight"]:g}</small></div>')


def candidate_basis_html(items):
    if not items:
        return ""
    descriptions = []
    for item in items:
        count = "/".join(str(int(n)) for n in item["frequency"])
        path = f'{html(item["left_path"])} ↔ {html(item["right_path"])}'
        if item["kind"] == "name_part":
            descriptions.append(f'{path}: совпала часть ФИО <code>{html(item["left_value"])}</code> '
                                f'(записей слева / справа {count}, предел {item["frequency_limit"]})')
        else:
            descriptions.append(f'{path}: совпало значение <code>{html(item["left_value"])}</code> '
                                f'(записей слева / справа {count})')
    return ('<p class="candidate-basis"><strong>Основание отбора:</strong> '
            + '; '.join(descriptions) + '</p>')


SECTIONS = {
    "overview": ("/overview", "Обзор"), "matching": ("/", "Сопоставление"),
    "sources": ("/sources", "Источники данных"), "rules": ("/rules", "Правила"),
    "history": ("/history", "История запусков"),
}


def layout(content, active="matching"):
    links = []
    for key, (path, label) in SECTIONS.items():
        marker = ' aria-current="page"' if key == active else ""
        links.append(f'<a href="{path}"{marker}>{label}</a>')
    return f"""<!doctype html><html lang="ru"><meta charset="utf-8">
    <meta name="viewport" content="width=device-width,initial-scale=1">
    <title>{SECTIONS[active][1]} · Concord</title><link rel="stylesheet" href="/style.css">
    <aside><div class="brand"><b>C</b><div><strong>Concord</strong>
    <small>Сопоставление записей</small></div></div><div class="section">Работа</div>
    <nav aria-label="Разделы Concord">{"".join(links)}</nav>
    <div class="workspace-mark"><b>C</b><div>Concord<small>Локальное приложение</small></div></div></aside>
    <main><header><i></i>Контур «Основной»<details class="desk-help"><summary>Справка</summary><div><b>Как работать с Concord</b><p>Откройте «Источники данных», проверьте поля в «Правилах» и запустите новое сопоставление. К результатам и решениям можно вернуться через историю.</p></div></details></header><article>{content}</article></main></html>"""


def identifier(value):
    return "—" if value is None else html(json.dumps(value, ensure_ascii=False))


def variants(values):
    entries = []
    for norm, detail in values.items():
        raw = ", ".join(html(v) for v in detail["originals"])
        nl, nr = detail["counts"]
        entries.append(f'<div>{raw} → <code>{html(norm)}</code>'
                       f'<small>Записей слева / справа: {int(nl)} / {int(nr)}</small></div>')
    return "".join(entries) or "—"
