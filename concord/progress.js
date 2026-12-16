"use strict";

const progressPanel = document.querySelector("#run-progress");
if (progressPanel) {
  const jobId = progressPanel.dataset.jobId;
  const setText = (key, value) => {
    const node = progressPanel.querySelector(`[data-progress="${key}"]`);
    if (node) node.textContent = value;
  };
  const refresh = async () => {
    try {
      const response = await fetch(`/progress/${encodeURIComponent(jobId)}/status`, {cache: "no-store"});
      if (!response.ok) return;
      const status = await response.json();
      setText("stage", status.stage_label);
      setText("left_records", status.left_records.toLocaleString("ru-RU"));
      setText("right_records", status.right_records.toLocaleString("ru-RU"));
      setText("pairs_evaluated", status.pairs_evaluated.toLocaleString("ru-RU"));
      setText("local_bytes", status.local_bytes.toLocaleString("ru-RU"));
      if (status.space_estimate) {
        const required = status.space_estimate.required_bytes.toLocaleString("ru-RU");
        const available = status.space_estimate.available_bytes.toLocaleString("ru-RU");
        setText("space_estimate", `Оценка места: требуется около ${required} байт, доступно ${available} байт.`);
      }
      const stateText = {
        completed: "Завершено",
        failed: "Ошибка",
        cancelled: "Отменено. Незавершённый результат не сохранён.",
        cancelling: "Отмена запрошена; завершаем текущую порцию."
      };
      setText("state", stateText[status.state] ||
              (status.can_cancel ? "Обработка продолжается" : "Расчёт завершается; отмена уже недоступна."));
      const cancel = progressPanel.querySelector(".progress-cancel");
      if (cancel) cancel.hidden = !status.can_cancel;
      const error = progressPanel.querySelector("#progress-error");
      if (error) error.textContent = status.error || "";
      const result = progressPanel.querySelector("#progress-result");
      if (status.result_url && result) {
        result.href = status.result_url;
        result.textContent = status.state === "cancelled" ?
          "Открыть последний завершённый запуск" : "Открыть результат";
        result.hidden = false;
      }
      if (!["running", "cancelling"].includes(status.state)) clearInterval(timer);
    } catch (_) {
      // The next poll retries a transient local connection failure.
    }
  };
  const timer = setInterval(refresh, 800);
  refresh();
}

document.querySelectorAll("form").forEach((form) => {
  if (!form.action.match(/\/new$/)) return;
  form.addEventListener("submit", async (event) => {
    const submitAction = event.submitter?.formAction || form.action;
    const targetPath = new URL(submitAction, window.location.href).pathname;
    const formPath = new URL(form.action, window.location.href).pathname;
    if (targetPath !== formPath) return;
    event.preventDefault();
    const submit = form.querySelector("button.primary-action");
    if (submit) submit.disabled = true;
    try {
      const response = await fetch(submitAction, {
        method: "POST",
        headers: {"X-Concord-Async": "1"},
        body: new URLSearchParams(new FormData(form))
      });
      const result = await response.json();
      if (!response.ok) throw new Error(result.error || "Не удалось запустить обработку");
      window.location.assign(result.location);
    } catch (error) {
      if (submit) submit.disabled = false;
      let alert = form.querySelector(".run-submit-error");
      if (!alert) {
        alert = document.createElement("p");
        alert.className = "run-submit-error";
        alert.setAttribute("role", "alert");
        form.prepend(alert);
      }
      alert.textContent = error.message;
    }
  });
});
