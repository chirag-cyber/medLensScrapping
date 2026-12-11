"""Accept only signed runs of the MedLens workflow on its default branch."""

from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import re
import sqlite3
import subprocess
from threading import Thread
import time

import jwt

ISSUER = "https://token.actions.githubusercontent.com"
AUDIENCE = "https://api.mymedisaathi.com/_ops/medlens"
CLAIMS = {
    "repository_id": "1196288256",
    "repository_owner_id": "72035335",
    "ref": "refs/heads/master",
    "workflow_ref": "chirag-cyber/medLensScrapping/.github/workflows/medlens-azure.yml@refs/heads/master",
    "environment": "medlens-azure",
    "runner_environment": "github-hosted",
}
TASKS = {"proof", "hot", "daily", "discovery", "catalogue"}
KEYS = jwt.PyJWKClient(f"{ISSUER}/.well-known/jwks", timeout=5)
DB = "/var/lib/medlens-github/state/runs.sqlite3"
ROOT_COMMAND = "/usr/local/bin/medlens-github"
TOKEN_REQUIRED = ["exp", "iat", "nbf", *CLAIMS, "event_name", "run_id"]


def workflow_run(authorization):
    if not authorization.startswith("Bearer ") or len(authorization) > 8192:
        raise jwt.InvalidTokenError("Missing workflow token")
    token = authorization.removeprefix("Bearer ")
    kid = jwt.get_unverified_header(token).get("kid")
    key = next((candidate.key for candidate in KEYS.get_signing_keys() if candidate.key_id == kid), None)
    if key is None:
        raise jwt.InvalidTokenError("Unknown signing key")
    claims = jwt.decode(
        token, key, algorithms=["RS256"], audience=AUDIENCE, issuer=ISSUER,
        options={"require": TOKEN_REQUIRED},
    )
    if any(claims[name] != value for name, value in CLAIMS.items()):
        raise jwt.InvalidTokenError("Unexpected workflow")
    if claims["event_name"] not in {"workflow_dispatch", "schedule"}:
        raise jwt.InvalidTokenError("Unexpected event")
    run_id = claims["run_id"]
    if not isinstance(run_id, str) or not re.fullmatch(r"[0-9]{1,24}", run_id):
        raise jwt.InvalidTokenError("Invalid run ID")
    return run_id, claims["event_name"]


def run_job(run_id, task):
    status, report = "failure", "The VM could not complete the trigger. Check its journal."
    try:
        result = subprocess.run(
            ["/usr/bin/sudo", "-n", ROOT_COMMAND, task], stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, text=True, timeout=21600, check=False,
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
                    Thread(target=run_job, args=(run_id, task), daemon=True).start()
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
