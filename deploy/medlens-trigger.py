"""Accept only signed runs of the MedLens workflow on its default branch."""

from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import sqlite3
import subprocess
from threading import Thread
import time

import jwt

from medlens_identity import workflow_run

TASKS = {"proof", "hot", "daily", "discovery", "catalogue", "vendor-salt"}
DB = "/var/lib/medlens-github/state/runs.sqlite3"
ROOT_COMMAND = "/usr/local/bin/medlens-github"


def run_job(run_id, task, remote_browser):
    status, report = "failure", "The VM could not complete the trigger. Check its journal."
    browser_run = f"{run_id}\n" if remote_browser else ""
    try:
        result = subprocess.run(
            ["/usr/bin/sudo", "-n", ROOT_COMMAND, task], stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, input=browser_run, text=True, timeout=21600, check=False,
        )
        status = "success" if result.returncode == 0 else "failure"
        report = result.stdout[:8192] or report
    except (OSError, subprocess.TimeoutExpired):
        pass
    with closing(sqlite3.connect(DB, isolation_level=None)) as db:
        db.execute("UPDATE runs SET status=?, report=? WHERE id=?", (status, report, run_id))


class TriggerHandler(BaseHTTPRequestHandler):
    def send_json(self, status_code, **fields):
        body = json.dumps(fields).encode()
        self.send_response(status_code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def handle_job(self, start):
        task = self.path.removeprefix("/")
        if task not in TASKS:
            return self.send_json(404, status="unknown job")
        try:
            run_id, event = workflow_run(self.headers.get("Authorization", ""))
        except jwt.PyJWKClientConnectionError:
            return self.send_json(503, status="identity provider unavailable")
        except (jwt.PyJWTError, ValueError, TypeError, RecursionError):
            return self.send_json(401, status="unauthorized")
        if task == "proof" and event != "workflow_dispatch":
            return self.send_json(403, status="proof requires manual dispatch")
        with closing(sqlite3.connect(DB, isolation_level=None)) as db:
            if start:
                cutoff = int(time.time()) - 14 * 86400
                db.execute("DELETE FROM runs WHERE created < ?", (cutoff,))
                row = db.execute(
                    "INSERT OR IGNORE INTO runs VALUES (?, ?, 'running', '', ?)",
                    (run_id, task, int(time.time())),
                )
                if row.rowcount:
                    remote_browser = self.headers.get("X-MedLens-Browser") == "github"
                    Thread(target=run_job, args=(run_id, task, remote_browser), daemon=True).start()
            row = db.execute("SELECT task, status, report FROM runs WHERE id=?", (run_id,)).fetchone()
        if row is None or row[0] != task:
            return self.send_json(409, status="no matching trigger for this run")
        self.send_json(200, status=row[1], report=row[2])

    def do_POST(self):
        self.handle_job(start=True)

    def do_GET(self):
        self.handle_job(start=False)


if __name__ == "__main__":
    with closing(sqlite3.connect(DB, isolation_level=None)) as db:
        db.execute("CREATE TABLE IF NOT EXISTS runs (id TEXT PRIMARY KEY, task TEXT NOT NULL, "
                   "status TEXT NOT NULL, report TEXT NOT NULL, created INTEGER NOT NULL)")
        db.execute("UPDATE runs SET status='failure', report='VM relay restarted. Check the VM journal.' "
                   "WHERE status='running'")
    ThreadingHTTPServer(("127.0.0.1", 8751), TriggerHandler).serve_forever()
