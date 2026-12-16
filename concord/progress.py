"""Состояние и локальная страница длительного запуска."""
from pathlib import Path
from threading import Event, Lock

from .view_html import html, layout


STAGES = {
    "queued": "В очереди",
    "starting": "Подготовка запуска",
    "reading_left": "Чтение левого источника",
    "reading_right": "Чтение правого источника",
    "indexing": "Построение индекса",
    "scoring": "Оценка пар и запись результатов",
    "publishing": "Сохранение результата",
    "finalizing": "Открытие сохранённого запуска",
    "completed": "Запуск завершён",
    "failed": "Запуск завершился с ошибкой",
    "cancelled": "Запуск отменён",
}


class RunCancelled(Exception):
    """Raised at a safe checkpoint after the user requests cancellation."""


class ProgressJob:
    def __init__(self):
        self.lock = Lock()
        self.data = dict(state="running", stage="queued", left_records=0, right_records=0,
                         pairs_evaluated=0, error="", result_url=None)
        self.local_files = ()
        self.cancel_requested = Event()

    def update(self, event):
        with self.lock:
            if (self.cancel_requested.is_set()
                    and self.data["stage"] not in ("publishing", "finalizing", "completed")):
                raise RunCancelled("Запуск отменён пользователем")
            self.data.update({key: value for key, value in event.items() if key != "local_files"})
            if "local_files" in event:
                self.local_files = tuple(Path(path) for path in event["local_files"])

    def request_cancel(self):
        """Request cancellation unless publication or completion already began."""
        with self.lock:
            if self.data["state"] == "cancelling":
                return True
            if self.data["state"] != "running":
                return False
            if self.data["stage"] in ("publishing", "finalizing", "completed"):
                return False
            self.cancel_requested.set()
            self.data["state"] = "cancelling"
            return True

    def cancelled(self, result_url=None):
        with self.lock:
            self.data.update(state="cancelled", stage="cancelled", error="", result_url=result_url)

    def complete(self, result_url, local_files):
        self.update(dict(state="completed", stage="completed", result_url=result_url,
                         local_files=local_files))

    def fail(self, message, result_url=None):
        with self.lock:
            if self.cancel_requested.is_set():
                self.data.update(state="cancelled", stage="cancelled", error="", result_url=result_url)
            else:
                self.data.update(state="failed", stage="failed", error=message, result_url=None)

    def snapshot(self):
        with self.lock:
            data = dict(self.data)
            local_files = self.local_files
        data["stage_label"] = STAGES.get(data["stage"], data["stage"])
        total = 0
        for path in local_files:
            try:
                total += path.stat().st_size
            except OSError:
                continue
        data["local_bytes"] = total
        data["can_cancel"] = (data["state"] == "running"
                              and data["stage"] not in ("publishing", "finalizing", "completed"))
        return data

    def running(self):
        with self.lock:
            return self.data["state"] in ("running", "cancelling")


def progress_page(job_id, status, token=""):
    finished = status["state"] in ("completed", "failed", "cancelled")
    message = f'<p role="alert">{html(status["error"])}</p>' if status["error"] else ""
    estimate = status.get("space_estimate")
    estimate_view = ""
    if estimate:
        required = estimate["required_bytes"]
        available = estimate["available_bytes"]
        estimate_text = (f'Оценка места: требуется около {required:,} байт, '
                         f'доступно {available:,} байт.').replace(",", " ")
        estimate_view = f'<p class="space-estimate" data-progress="space_estimate">{estimate_text}</p>'
    else:
        estimate_view = '<p class="space-estimate" data-progress="space_estimate"></p>'
    result_label = ("Открыть последний завершённый запуск" if status["state"] == "cancelled"
                    else "Открыть результат")
    result = (f'<p><a id="progress-result" class="primary-action" href="{html(status["result_url"])}">'
              f"{result_label}</a></p>" if status["result_url"] else
              f'<p><a id="progress-result" class="primary-action" hidden>{result_label}</a></p>')
    refresh = "" if finished else '<meta http-equiv="refresh" content="3">'
    can_cancel = status.get("can_cancel", status["state"] == "running")
    cancel_form = (f'<form class="progress-cancel" method="post" action="/progress/{html(job_id)}/cancel"'
                   f' {"" if can_cancel else "hidden"}><input type="hidden" name="token" value="{html(token)}">'
                   '<button class="primary-action" type="submit">Отменить расчёт</button></form>')
    state_text = {
        "completed": "Завершено",
        "failed": "Ошибка",
        "cancelled": "Отменено. Незавершённый результат не сохранён.",
        "cancelling": "Отмена запрошена; завершаем текущую порцию.",
    }.get(status["state"], "Обработка продолжается" if can_cancel else "Расчёт завершается; отмена уже недоступна.")
    page = layout(f"""<a href="/">← К сопоставлению</a><h1>Ход запуска</h1>
        <section class="run-progress" id="run-progress" data-job-id="{html(job_id)}" aria-live="polite">
        <h2 data-progress="stage">{html(status['stage_label'])}</h2>
        <p data-progress="state">{html(state_text)}</p>
        <div class="progress-metrics"><div><small>Прочитано слева</small><b data-progress="left_records">{status['left_records']}</b></div>
        <div><small>Прочитано справа</small><b data-progress="right_records">{status['right_records']}</b></div>
        <div><small>Оценено пар</small><b data-progress="pairs_evaluated">{status['pairs_evaluated']}</b></div>
        <div><small>Локальные файлы</small><b><span data-progress="local_bytes">{status['local_bytes']}</span> байт</b></div></div>
        <progress aria-label="Выполнение запуска"></progress>{estimate_view}{message}<p id="progress-error" role="alert"></p>
        {cancel_form}{result}</section>""", "matching")
    return page.replace('<meta name="viewport"', refresh + '<meta name="viewport"', 1)
