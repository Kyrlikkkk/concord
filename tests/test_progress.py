from contextlib import closing
import http.client
import json
import re
import sqlite3
import signal
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from urllib.parse import urlencode

from concord.matching import match_in_database
from concord.progress import ProgressJob, progress_page
from concord.rules import Rules
from concord.runs import export_run


class ProgressTests(unittest.TestCase):
    def setUp(self):
        self.rules = Rules.parse(dict(left_id="left.id", right_id="right.id", fields=[
            dict(left="left.name", right="right.name", mode="exact", weight=100)]))

    def test_matching_reports_batched_source_and_pair_counts(self):
        events = []
        left = [dict({"left.id": str(i), **({"left.name": "unique"} if i == 0 else {})})
                for i in range(1001)]
        right = [dict({"right.id": str(i), **({"right.name": "unique"} if i == 0 else {})})
                 for i in range(1001)]
        with closing(sqlite3.connect(":memory:")) as db:
            results = list(match_in_database(db, left, right, self.rules, on_progress=events.append))
        self.assertIn("reading_left", [event["stage"] for event in events])
        self.assertIn("reading_right", [event["stage"] for event in events])
        self.assertIn("indexing", [event["stage"] for event in events])
        self.assertIn("scoring", [event["stage"] for event in events])
        self.assertEqual(max(event.get("left_records", 0) for event in events), 1001)
        self.assertEqual(max(event.get("right_records", 0) for event in events), 1001)
        self.assertEqual(max(event.get("pairs_evaluated", 0) for event in events), 1)
        self.assertEqual(len(results), 2001)

    def test_export_reports_live_and_final_file_sizes(self):
        with tempfile.TemporaryDirectory() as folder:
            destination = Path(folder) / "run.jsonl"
            events = []
            export_run(destination, [{"left.id": "1", "left.name": "A"}],
                       [{"right.id": "1", "right.name": "A"}], self.rules, {},
                       on_progress=events.append)
            indexing = next(event for event in events if event["stage"] == "indexing")
            self.assertTrue(any(str(path).endswith(".sqlite3") for path in indexing["local_files"]))
            completed = events[-1]
            self.assertEqual(completed["stage"], "completed")
            header = json.loads(destination.read_text().splitlines()[0])
            self.assertEqual(set(completed["local_files"]), {
                destination,
                Path(folder) / f"concord-diagnostics-{header['diagnostics']['id']}.sqlite3",
            })
            self.assertTrue(all(path.stat().st_size > 0 for path in completed["local_files"]))

    def test_progress_snapshot_and_page_survive_reload_with_same_job(self):
        with tempfile.TemporaryDirectory() as folder:
            local = Path(folder) / "index.sqlite3"
            local.write_bytes(b"abc")
            job = ProgressJob()
            job.update(dict(stage="scoring", left_records=20, right_records=10,
                            pairs_evaluated=37, local_files=(local,)))
            first = job.snapshot()
            second = job.snapshot()
            self.assertEqual(first, second)
            self.assertEqual(first["local_bytes"], 3)
            page = progress_page("job_1234567890123456789012", second)
            self.assertIn('data-job-id="job_1234567890123456789012"', page)
            self.assertIn('data-progress="pairs_evaluated">37', page)
            self.assertIn('http-equiv="refresh"', page)
            job.complete("/runs/abcdef0123456789abcdef01/", (local,))
            finished = job.snapshot()
            self.assertEqual(finished["state"], "completed")
            self.assertNotIn('http-equiv="refresh"', progress_page("job_1234567890123456789012", finished))

    def test_submit_interceptor_respects_button_formaction(self):
        script = Path(__file__).resolve().parents[1].joinpath("concord", "progress.js").read_text()
        self.assertIn("event.submitter?.formAction || form.action", script)
        self.assertIn("if (targetPath !== formPath) return;", script)
        self.assertIn("fetch(submitAction", script)

    def test_browser_launch_refresh_poll_and_open_result(self):
        root = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as folder:
            workspace = Path(folder) / "workspace"
            workspace.mkdir()
            left = Path(folder) / "left.jsonl"
            right = Path(folder) / "right.jsonl"
            left.write_text('{"left.id":"001","left.name":"Same"}\n', encoding="utf-8")
            right.write_text('{"right.id":7,"right.name":"Same"}\n', encoding="utf-8")
            with socket.socket() as sock:
                sock.bind(("127.0.0.1", 0))
                port = sock.getsockname()[1]
            process = subprocess.Popen([sys.executable, "-m", "concord.viewer", "--workspace",
                                        str(workspace), "--port", str(port)], cwd=root,
                                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                       creationflags=subprocess.CREATE_NEW_PROCESS_GROUP)
            def stop_server():
                if process.poll() is None:
                    process.send_signal(signal.CTRL_BREAK_EVENT)
                    try:
                        process.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait()
            self.addCleanup(stop_server)
            deadline = time.monotonic() + 10
            while True:
                try:
                    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=1)
                    connection.request("GET", "/new")
                    response = connection.getresponse()
                    page = response.read().decode()
                    connection.close()
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        self.fail("Локальный просмотрщик не запустился")
                    time.sleep(0.1)
            token = re.search(r'name="token" value="([^"]+)"', page).group(1)
            headers = {"Content-Type": "application/x-www-form-urlencoded",
                       "Origin": f"http://127.0.0.1:{port}", "X-Concord-Async": "1"}
            form = [
                ("token", token), ("left_kind", "jsonl"), ("left_path", str(left)), ("left_id", "left.id"),
                ("right_kind", "jsonl"), ("right_path", str(right)), ("right_id", "right.id"),
                ("field_left", "left.name"), ("field_right", "right.name"), ("field_mode", "exact"),
                ("field_weight", "100"), ("review", "65"), ("accept", "85"),
            ]
            connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            connection.request("POST", "/new", urlencode(form), headers)
            response = connection.getresponse()
            response_body = response.read()
            self.assertEqual(response.status, 202, response_body)
            location = json.loads(response_body)["location"]
            connection.close()
            self.assertEqual(self._get(port, location)[0], 200)
            deadline = time.monotonic() + 10
            while True:
                status_code, status = self._get(port, location + "/status", json_response=True)
                self.assertEqual(status_code, 200)
                if status["state"] != "running":
                    break
                if time.monotonic() >= deadline:
                    self.fail("Запуск не завершился за отведённое время")
                time.sleep(0.05)
            self.assertEqual(status["state"], "completed", status.get("error"))
            self.assertEqual((status["left_records"], status["right_records"],
                              status["pairs_evaluated"]), (1, 1, 1))
            self.assertGreater(status["local_bytes"], 0)
            result_code, result_page = self._get(port, status["result_url"])
            self.assertEqual(result_code, 200)
            self.assertIn("Same", result_page)
            script_code, _ = self._get(port, "/progress.js")
            self.assertEqual(script_code, 200)
            stop_server()

    def _get(self, port, path, *, json_response=False):
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        connection.request("GET", path)
        response = connection.getresponse()
        code = response.status
        body = response.read().decode()
        connection.close()
        return (code, json.loads(body)) if json_response else (code, body)


if __name__ == "__main__":
    unittest.main()
