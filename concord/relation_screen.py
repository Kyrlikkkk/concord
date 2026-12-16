"""Подтверждение связи из каталога в локальной копии профиля."""
from dataclasses import asdict, replace
from hashlib import sha256
import json
from uuid import uuid4

from .sources.reader import PREVIEW_IDS, PREVIEW_VALUES, preview_relation
from .sources.relations import available_edges
from .view_html import form_value as val, html, identifier, layout, options
from .wizard_state import carried_inputs


RELATION_ACTIONS = ("relation", "add_key", "remove_key", "preview_relation", "confirm_relation")


def relation_picker(tables, relations, root):
    if len(tables) < 2:
        return ""
    choices = [("", "Выберите таблицу")]
    for i, r in enumerate(relations):
        if r["from_table"] == root:
            label = f'Изменить · {", ".join(r["from"])} → {r["to_table"]} ({", ".join(r["to"])})'
            choices.append((f"edit:{i}", label))
    choices.extend(("new:" + t["table"], t["table"]) for t in tables)
    return f"""<fieldset class="src-link"><legend>Связь без внешнего ключа</legend>
        <label>Связанная таблица<select name="relation_target">{options(choices, "")}</select></label>
        <button class="src-check" name="intent" value="relation">Настроить связь</button></fieldset>"""


def preview_table(rows, key, field):
    if not rows:
        return '<p class="src-empty">Основная таблица пуста. Нет ID для предварительного просмотра.</p>'
    body = []
    for row in rows:
        values = "<br>".join(html(v) if v else "—" for v in row["values"])
        if row["count"] > PREVIEW_VALUES:
            values += f'<small>Ещё {row["count"] - PREVIEW_VALUES}</small>'
        body.append(f'<tr><td>{identifier(row["id"])}</td><td>{row["count"]}</td><td>{values or "—"}</td></tr>')
    note = "" if any(r["count"] for r in rows) else "<p>Для этих ID связанных записей не найдено.</p>"
    return f"""{note}<div class="src-preview"><table><thead><tr><th>ID · {html(key)}</th>
        <th>Связанных строк</th><th>Значения · {html(field)}</th></tr></thead>
        <tbody>{''.join(body)}</tbody></table></div>"""


def edit_relation(conn, profile, catalog, form, token):
    """Возвращает экран редактора или профиль после подтверждения просмотренных настроек."""
    tables = {t["table"]: t for t in catalog}
    root = profile.table
    action = val(form, "intent")
    choice = val(form, "relation_target")
    index = len(profile.relations)
    old = None
    if choice.startswith("edit:"):
        if not choice[5:].isascii() or not choice[5:].isdecimal():
            raise ValueError("Выберите связь из профиля")
        index = int(choice[5:])
        if not 0 <= index < len(profile.relations) or profile.relations[index]["from_table"] != root:
            raise ValueError("Связь изменилась. Откройте профиль заново")
        old = profile.relations[index]
        target = old["to_table"]
    elif choice.startswith("new:"):
        target = choice[4:]
    else:
        raise ValueError("Выберите связанную таблицу")
    if target not in tables or target == root:
        raise ValueError("Выберите две разные таблицы из выбранной схемы")

    primary = tables[root]["primary_key"]
    default_id = primary[0] if len(primary) == 1 else ""
    key = val(form, "relation_id", default_id)
    field = val(form, "relation_field")
    left = form.get("relation_from", old["from"] if old else [default_id])
    right = form.get("relation_to", old["to"] if old else [""])
    if len(left) != len(right) or not left:
        raise ValueError("Укажите обе колонки каждой пары")
    if action == "add_key":
        left, right = left + [""], right + [""]
    elif action == "remove_key" and len(left) > 1:
        left, right = left[:-1], right[:-1]

    relation = {"from_table": root, "from": left, "to_table": target, "to": right}
    confirm = ""
    preview = f"<p>Выберите колонки и поле для примера. Здесь появятся первые {PREVIEW_IDS} ID и связанные значения.</p>"
    if action in ("preview_relation", "confirm_relation"):
        relations = profile.relations.copy()
        if old:
            relations.pop(index)
        try:
            if relation in relations:
                raise ValueError("Эта связь уже есть в профиле")
            relations.insert(index, relation)
            candidate = replace(profile, relations=relations)
            available_edges(profile.schema, tables, root, profile.routes, relations)
            rows = preview_relation(conn, candidate, tables, relation, key, field)
        except ValueError as exc:
            preview = f'<p role="alert">{html(exc)}</p>'
        else:
            link = f'{root} ({", ".join(left)}) → {target} ({", ".join(right)})'
            preview = f'<p class="src-route">{html(link)}</p>' + preview_table(rows, key, field)
            # Изменение выбора или примеров после просмотра требует нового подтверждения.
            state = json.dumps([asdict(candidate), choice, key, field, rows], sort_keys=True)
            digest = sha256(state.encode()).hexdigest()
            if action == "confirm_relation":
                if val(form, "preview_digest") == digest:
                    return candidate
                preview = '<p role="alert">Данные или настройки изменились. Проверьте новые примеры.</p>' + preview
            confirm = f"""<input type="hidden" name="preview_digest" value="{digest}">
                <input type="hidden" name="ticket" value="{uuid4().hex}">
                <button class="primary-action" name="intent" value="confirm_relation">Сохранить связь в новом профиле</button>"""

    return editor_page(profile, tables, relation, key, field, preview, confirm, form, token)


def editor_page(profile, tables, relation, key, field, preview, confirm, form, token):
    target = relation["to_table"]
    left, right = relation["from"], relation["to"]
    root = profile.table

    def select(name, label, table, current, *, values=False):
        columns = [(c["name"], f'{c["name"]} · {c["type"]}') for c in tables[table]["columns"]
                   if not values or c["family"]]
        return f"""<label>{html(label)}<select name="{name}" required>
            <option value="">Выберите колонку</option>{options(columns, current)}</select></label>"""

    pairs = "".join(f"""<div class="src-pair">
        {select("relation_from", root, root, a)}{select("relation_to", target, target, b)}</div>"""
        for a, b in zip(left, right))
    remove = ('<button class="src-check" name="intent" value="remove_key" formnovalidate>Убрать последнюю пару</button>'
              if len(left) > 1 else "")
    keep = ("side", "mode", "profile", "driver", "database", "host", "port", "user", "schema", "table", "relation_target")
    hidden = "".join(f'<input type="hidden" name="{k}" value="{html(val(form, k))}">' for k in keep if k in form)
    password = "" if profile.driver == "sqlite" else """
        <label>Пароль для этого запроса<input type="password" name="password" autocomplete="off"></label>"""
    return layout(f"""<div class="page-heading"><div><h1>Проверить связь таблиц</h1>
        <p>{html(profile.schema)} · {html(root)} → {html(target)} · Только чтение</p></div></div>
        <form method="post" action="/sources/connect" class="src-grid src-form src-editor">
        <input type="hidden" name="token" value="{html(token)}">{hidden}{carried_inputs(form)}
        <section class="src-config">{select("relation_id", f"ID записи · {root}", root, key)}
        <fieldset><legend>Колонки связи</legend>{pairs}
        <div class="src-actions"><button class="src-check" name="intent" value="add_key" formnovalidate>Добавить пару</button>{remove}</div></fieldset>
        {select("relation_field", f"Поле для примера · {target}", target, field, values=True)}{password}
        <div class="src-actions"><button class="src-check" name="intent" value="preview_relation">Показать примеры</button>
        <button class="src-check" name="intent" value="inspect" formnovalidate>Отменить</button></div></section>
        <section class="src-inspect"><div class="src-title"><h2>Предварительный просмотр</h2></div>
        <div class="src-content">{preview}
        <details><summary>Как будет использоваться связь</summary><p>В профиле сохранятся таблицы и колонки связи.
        При подборе полей можно выбрать несколько признаков. ID без связанных строк останутся в расчёте.
        Повтор значения не увеличит балл.</p></details>{confirm}</div></section></form>""", active="sources")
