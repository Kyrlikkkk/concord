from urllib.parse import urlencode
import json

from .dashboard import number, select_filter
from .view_html import MODE_LABELS, REASONS, html, identifier, layout, outcome_label, partial_explanation


STATUS_LABELS = {
    "not_candidate": "Не была кандидатом",
    "below_threshold": "Ниже порога",
    "review": "Возможное совпадение",
    "accepted": "Автосовпадение",
}
TRUTH_LABELS = {"": "Любая разметка", "correct": "Верная связь", "false": "Ложная связь", "unknown": "Без независимой метки"}


def _result(result, status, link=""):
    if result is None:
        return "<small>Пара не попала в кандидаты; балл и основания не вычислялись.</small>"
    score = result.get("score")
    reason = REASONS.get(result.get("reason"), "Сохранённое основание недоступно")
    evidence = result.get("evidence")
    detail = ""
    if evidence:
        detail = "<ul>" + "".join(f'<li>{html(field.get("left_path", ""))} ↔ {html(field.get("right_path", ""))}: {html(outcome_label(field))} · {html(MODE_LABELS.get(field.get("mode"), field.get("mode", "")))}</li>{partial_explanation(field)}'
                                      for field in evidence) + "</ul>"
    detail += f'<br><a href="{html(link)}">Основания расчёта</a>' if link else ""
    return f'<small>{html(reason)}</small><br><strong>{score:g}%</strong>{detail}' if score is not None else f"<small>{html(reason)}</small>"


def _rules(rules):
    fields = "; ".join(f"{field.left} ↔ {field.right}, {MODE_LABELS.get(field.mode, field.mode)}, {field.weight:g}%" for field in rules.fields)
    return f"{rules.left_id} → {rules.right_id}. {fields}"


def comparison_page(comparison, before_name, after_name, before_rules, after_rules, params, context, before_key="", after_key=""):
    truth = params.get("truth", [""])[0]
    query = params.get("id", [""])[0].strip()
    counts = comparison.transition_counts(truth, query)
    before = params.get("before_status", [None])[0]
    after = params.get("after_status", [None])[0]
    if before is None or after is None:
        before, after = next(iter(counts), ("review", "accepted"))
    page = max(1, int(params.get("page", ["1"])[0]))
    if before not in STATUS_LABELS or after not in STATUS_LABELS:
        raise ValueError("Неизвестный статус перехода")
    rows, more = comparison.page(before, after, page, 20, truth, query, True)
    total = comparison.total(before, after, truth, query)
    qs = dict(context=context, before_status=before,
              after_status=after, truth=truth, id=query)
    summary = "".join(f'<a class="card {second}" href="/history/compare?{html(urlencode({**qs, "before_status": first, "after_status": second}))}">'
                      f'<b>{number(count)}</b>{html(STATUS_LABELS[first])} → {html(STATUS_LABELS[second])}</a>'
                      for (first, second), count in counts.items()) or '<p>По выбранным условиям переходов нет.</p>'
    labels_notice = ("Независимая разметка не выбрана: показаны наблюдаемые переходы статусов." if comparison.truth_signature is None
                     else "Метка есть только у явно размеченных пар; отсутствие метки не означает ложную связь.")
    body = f"""<div class="page-heading"><div><h1>Изменения между запусками</h1>
        <p>{html(before_name)} → {html(after_name)}</p></div><a class="primary-action" href="/history">Выбрать другие</a></div>
        <section class="dash-history"><p>Правила до: {html(_rules(before_rules))}</p><p>Правила после: {html(_rules(after_rules))}</p><p>{labels_notice}</p>
        <div class="cards dash-counts">{summary}</div>"""
    if comparison.messages:
        body += "".join(f'<p class="dash-empty">{html(message)}</p>' for message in comparison.messages)
    body += f"""<form class="history-filters" action="/history/compare" method="get">
        <input type="hidden" name="context" value="{html(context)}">
        {select_filter("before_status", STATUS_LABELS, before, "Статус до")}
        {select_filter("after_status", STATUS_LABELS, after, "Статус после")}
        {select_filter("truth", TRUTH_LABELS, truth, "Независимая разметка")}
        <input type="search" name="id" value="{html(query)}" placeholder="Точный ID пары"><button class="dash-secondary">Показать</button>
        <a href="/history/compare.csv?{html(urlencode(qs))}" download="concord-run-comparison.csv">Скачать выбранные пары · CSV</a></form>
        <div class="scroll"><table><thead><tr><th>ID слева</th><th>ID справа</th><th>До</th><th>После</th><th>Независимая разметка</th></tr></thead><tbody>"""
    if rows:
        for row in rows:
            truth_text = {"correct": "Верная связь", "false": "Ложная связь", "unknown": "Нет метки"}[row["truth"]]
            pair = urlencode(dict(left=json.dumps(row["left_id"], ensure_ascii=False), right=json.dumps(row["right_id"], ensure_ascii=False)))
            before_link = f"/runs/{before_key}/scored-pair?{pair}" if before == "below_threshold" else ""
            after_link = f"/runs/{after_key}/scored-pair?{pair}" if after == "below_threshold" else ""
            body += f"<tr><td><code>{identifier(row['left_id'])}</code></td><td><code>{identifier(row['right_id'])}</code></td><td><b>{html(STATUS_LABELS[before])}</b><br>{_result(row['before_result'], before, before_link)}</td><td><b>{html(STATUS_LABELS[after])}</b><br>{_result(row['after_result'], after, after_link)}</td><td>{truth_text}</td></tr>"
    else:
        body += '<tr><td colspan="5">Нет пар с выбранным переходом.</td></tr>'
    links = []
    if page > 1:
        links.append(f'<a href="/history/compare?{html(urlencode({**qs, "page": page - 1}))}">Назад</a>')
    if more:
        links.append(f'<a href="/history/compare?{html(urlencode({**qs, "page": page + 1}))}">Далее</a>')
    body += f"</tbody></table></div><footer>Показано {min(total, (page - 1) * 20 + 1)}–{min(total, page * 20)} из {total}<div>{' &nbsp; '.join(links)}</div></footer></section>"
    return layout(body, active="history")
