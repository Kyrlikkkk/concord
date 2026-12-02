"""Правила сохранённого запуска и подготовка настроек следующего."""
from .conflict_form import conflict_select, conflict_value, parse_conflict
from .rules import Rules
from .view_html import comparison_help, html, layout, mode_options


def edited_rules(rules, params):
    """Прочитать HTML-форму и проверить полученный набор общими правилами ядра."""
    def value(key):
        values = params.get(key, [])
        if len(values) != 1:
            raise ValueError("Форма правил неполна. Откройте правила запуска повторно.")
        return values[0]

    def number(key):
        raw = value(key)
        try:
            return float(raw)
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError("Проверьте числовые значения весов и порогов.") from exc

    fields = []
    for i, field in enumerate(rules.fields):
        # В старой форме снятый переключатель точного сравнения не передавал mode.
        mode = value(f"mode_{i}") if f"mode_{i}" in params else "exact"
        policy = f"block_on_conflict_{i}"
        fields.append(dict(left=field.left, right=field.right, mode=mode,
                           weight=number(f"weight_{i}"),
                           block_on_conflict=parse_conflict(value(policy)) if policy in params else field.block_on_conflict))
    review = number("review")
    accept = number("accept")
    return Rules.parse(dict(left_id=rules.left_id, right_id=rules.right_id, fields=fields,
                            review=review, accept=accept))


def rules_page(rules, params):
    normalization = []
    weights = []
    for i, field in enumerate(rules.fields):
        left, right = html(field.left), html(field.right)
        normalization.append(f"""<label class="rule-mode-row">
            <b>{left} ↔ {right}</b>
            <select name="mode_{i}">{mode_options(field.mode)}</select></label>""")
        policy = conflict_select(f"block_on_conflict_{i}", conflict_value(field.block_on_conflict),
                                 f"При расхождении {field.left} и {field.right}")
        weights.append(f"""<tr><td><code>{left}</code></td><td class="rule-arrow" aria-hidden="true">→</td>
            <td><code>{right}</code></td><td><input class="rule-number" type="number" name="weight_{i}"
            aria-label="Вес для {left} и {right}" required step="any" min="0" max="100" value="{field.weight}"></td><td>{policy}</td></tr>""")

    threshold_rows = []
    for key, label, status, note in (
        ("accept", "Автосовпадение", "accepted", "При достижении порога и отсутствии блокирующих расхождений."),
        ("review", "Возможное совпадение", "review", "Нижний порог кандидата. Блокирующее расхождение оставляет пару в этой категории даже при достижении порога автосовпадения."),
    ):
        threshold_rows.append(f"""<div class="rule-threshold"><label>
            <span class="badge {status}">{label}</span><span>от <input class="rule-number" type="number"
            aria-label="Порог: {label}" name="{key}" value="{getattr(rules, key)}" required step="any" min="0" max="100"> %</span>
            </label><small>{note}</small></div>""")

    return layout(f"""<form class="rules-form" action="/new" method="get">
        <input type="hidden" name="from_rules" value="1">
        <div class="page-heading"><div><h1>Правила</h1>
        <p>Нормализация, поля и пороги выбранного запуска.</p></div>
        <button class="primary-action" type="submit">Применить к новому запуску</button></div>
        <div class="rules-grid"><div class="rule-column">
        <section><div class="rule-panel-heading"><h2>Сравнение значений</h2>
        <small>Выберите, какие различия допустимы для каждого признака.</small></div>
        {''.join(normalization)}
        {comparison_help()}
        </section>
        <section><div class="rule-panel-heading"><h2>Сопоставление полей и веса</h2>
        <small>Вес задаёт максимальный вклад поля. Итоговый балл выражается в процентах от суммы весов.</small></div>
        <div class="scroll"><table class="rule-fields"><thead><tr><th scope="col">Слева</th><th></th><th scope="col">Справа</th>
        <th scope="col">Вес</th><th scope="col">При расхождении</th></tr></thead><tbody>{''.join(weights)}</tbody></table></div></section>
        </div><div class="rule-column">
        <section class="rule-identifiers"><span class="id-marker" aria-hidden="true">ID</span>
        <h2>Идентификаторы записей</h2><small>Сохраняются вместе с каждой парой для поиска исходных строк.
        Балл рассчитывается по выбранным полям.</small>
        <dl><dt>Слева</dt><dd><code>{html(rules.left_id)}</code></dd>
        <dt>Справа</dt><dd><code>{html(rules.right_id)}</code></dd></dl></section>
        <section><div class="rule-panel-heading"><h2>Пороги решения</h2><small>Границы категорий результата.</small></div>
        {''.join(threshold_rows)}
        <div class="rule-threshold"><span class="badge unmatched">Без пары</span>
        <small>Кандидатов нет или каждый из них набрал меньше нижнего порога кандидата.</small></div></section>
        <section><div class="rule-panel-heading"><h2>Отбор кандидатов</h2></div>
        <small>В сравнение входят все пары с общим значением хотя бы одного выбранного поля.</small></section>
        </div></div></form>""", active="rules")
