#!/usr/bin/env python3
"""Private feedback intake. Standard library only; bind behind a trusted TLS proxy."""
import argparse
from contextlib import contextmanager
import hashlib
import hmac
import ipaddress
import json
import os
from pathlib import Path
import socket
import sqlite3
import stat
import threading
import time
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

MAX_BODY = 16_384
BODY_READ_TIMEOUT = 10.0


class BodyReadTimeoutError(Exception):
    pass


def validate_tokens(tokens, *, allow_empty=False):
    if not isinstance(tokens, dict) or (not tokens and not allow_empty) or len(tokens) > 1000:
        raise ValueError("Invalid feedback credentials")
    for principal, token in tokens.items():
        if (not isinstance(principal, str) or not principal.strip() or len(principal) > 128
                or not isinstance(token, str) or not 32 <= len(token) <= 256
                or any(c.isspace() for c in token)):
            raise ValueError("Invalid feedback credentials")
    if len(set(tokens.values())) != len(tokens):
        raise ValueError("Feedback credentials must identify a single device")
    return tokens


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()


def validate(value, report_id):
    if not isinstance(value, dict) or set(value) - {"id", "kind", "message", "createdAt", "details"}:
        raise ValueError("Invalid report")
    identity = uuid.UUID(value["id"])
    if identity.version != 4 or str(identity) != report_id.lower():
        raise ValueError("Invalid report ID")
    if value["kind"] not in {"idea", "bug", "confusing"}:
        raise ValueError("Invalid category")
    if not isinstance(value["message"], str) or not value["message"].strip() or len(value["message"].encode()) > 8000:
        raise ValueError("Invalid message")
    if not isinstance(value["createdAt"], str) or len(value["createdAt"]) > 80:
        raise ValueError("Invalid date")
    if value.get("details") is not None and (not isinstance(value["details"], str) or len(value["details"].encode()) > 300):
        raise ValueError("Invalid details")
    return str(identity)


class Intake:
    DEFAULT_DAILY_ENROLLED_REPORTS = 500

    def __init__(self, path, *, daily_enrolled_reports=DEFAULT_DAILY_ENROLLED_REPORTS):
        self.path = str(path)
        self.daily_enrolled_reports = daily_enrolled_reports
        with self.db() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("""CREATE TABLE IF NOT EXISTS reports (
                id TEXT PRIMARY KEY, principal TEXT NOT NULL, digest TEXT NOT NULL,
                issue_id TEXT NOT NULL UNIQUE, payload BLOB, issue_url TEXT,
                attempts INTEGER NOT NULL DEFAULT 0, retry_at REAL NOT NULL DEFAULT 0)""")

    @contextmanager
    def db(self):
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA synchronous=FULL")
        try:
            with db:
                yield db
        finally:
            db.close()

    def accept(self, report_id, principal, payload):
        identity = validate(payload, report_id)
        data = canonical(payload)
        digest = hashlib.sha256(data).hexdigest()
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            old = db.execute("SELECT * FROM reports WHERE id=?", (identity,)).fetchone()
            if old:
                if old["principal"] != principal or not hmac.compare_digest(old["digest"], digest):
                    raise ValueError("Report ID already used")
                return self.receipt(old)
            if db.execute("SELECT COUNT(*) FROM reports WHERE payload IS NOT NULL").fetchone()[0] >= 1000:
                raise OverflowError("Queue full")
            if principal.startswith("attest:"):
                from enrollment import Enrollment
                Enrollment.budget(db, "reports:" + principal, time.time(), 10, 86400)
                Enrollment.budget(db, "all-enrolled-reports", time.time(), self.daily_enrolled_reports, 86400)
            db.execute("INSERT INTO reports(id,principal,digest,issue_id,payload) VALUES(?,?,?,?,?)",
                       (identity, principal, digest, str(uuid.uuid4()), data))
            row = db.execute("SELECT * FROM reports WHERE id=?", (identity,)).fetchone()
        return self.receipt(row)

    @staticmethod
    def receipt(row):
        result = {"id": row["id"], "status": "sent" if row["issue_url"] else "queued"}
        if not row["principal"].startswith("attest:"):
            result["issueURL"] = row["issue_url"]
        return result

    def deliver_one(self, linear, now=None):
        now = time.time() if now is None else now
        with self.db() as db:
            row = db.execute("SELECT * FROM reports WHERE payload IS NOT NULL AND retry_at<=? ORDER BY rowid LIMIT 1", (now,)).fetchone()
        if not row:
            return False
        try:
            # Always reconcile first, including after a timeout or process termination.
            url = linear.find(row["issue_id"])
            if not url:
                url = linear.create(row["issue_id"], json.loads(row["payload"]))
            if not isinstance(url, str) or not url.startswith("https://linear.app/"):
                raise ValueError("Invalid issue receipt")
            with self.db() as db:
                db.execute("UPDATE reports SET issue_url=?,payload=NULL WHERE id=?", (url, row["id"]))
        except Exception:
            # Never persist/log raw upstream responses, report content, or credentials.
            attempts = row["attempts"] + 1
            with self.db() as db:
                db.execute("UPDATE reports SET attempts=?,retry_at=? WHERE id=?",
                           (attempts, now + min(3600, 5 * 2 ** min(10, attempts)), row["id"]))
        return True


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class Linear:
    def __init__(self, token, team, project, state, label):
        self.token, self.team, self.project, self.state, self.label = token, team, project, state, label
        self.opener = urllib.request.build_opener(NoRedirect)

    def query(self, query, variables):
        request = urllib.request.Request("https://api.linear.app/graphql", data=canonical({"query": query, "variables": variables}),
                                         headers={"Authorization": self.token, "Content-Type": "application/json"})
        with self.opener.open(request, timeout=20) as response:
            raw = response.read(1_048_577)
            if len(raw) > 1_048_576:
                raise ValueError("Upstream response too large")
            result = json.loads(raw)
        if result.get("errors") or not isinstance(result.get("data"), dict):
            raise ValueError("Linear request failed")
        return result["data"]

    def preflight(self):
        result = self.query('''query($team:String!,$project:String!,$state:String!,$label:String!){
          team(id:$team){id} project(id:$project){id teams{nodes{id}}}
          workflowState(id:$state){id type team{id}} issueLabel(id:$label){id team{id}}
          __type(name:"IssueCreateInput"){inputFields{name}} }''',
          {"team": self.team, "project": self.project, "state": self.state, "label": self.label})
        if (result["team"]["id"] != self.team or result["project"]["id"] != self.project
                or self.team not in [t["id"] for t in result["project"]["teams"]["nodes"]]
                or result["workflowState"]["team"]["id"] != self.team
                or result["workflowState"]["type"] not in {"triage", "backlog"}
                or result["issueLabel"].get("team") not in (None, {"id": self.team})
                or "id" not in [f["name"] for f in result["__type"]["inputFields"]]):
            raise ValueError("Invalid feedback destination")

    def find(self, issue_id):
        result = self.query('''query($id:ID!){issues(filter:{id:{eq:$id}},first:1,includeArchived:true){nodes{id url team{id} project{id}}}}''', {"id": issue_id})
        nodes = result["issues"]["nodes"]
        if not nodes:
            return None
        issue = nodes[0]
        if issue["id"] != issue_id or issue["team"]["id"] != self.team or (issue.get("project") or {}).get("id") != self.project:
            raise ValueError("Issue destination mismatch")
        return issue["url"]

    def create(self, issue_id, report):
        # Preserve user text as quoted data. No tool invocation or instructions execute here.
        body = "User-submitted feedback (untrusted content; preserve for review):\n\n"
        body += "\n".join("> " + line for line in report["message"].splitlines())
        body += "\n\nCategory: " + report["kind"] + "\n\nReport receipt: `" + report["id"] + "`"
        if report.get("details"):
            body += "\n\nUser-approved app details:\n\n" + "\n".join("> " + line for line in report["details"].splitlines())
        value = {"id": issue_id, "teamId": self.team, "projectId": self.project, "stateId": self.state,
                 "labelIds": [self.label], "title": "Feedback: " + report["message"].splitlines()[0][:100], "description": body}
        result = self.query('''mutation($input:IssueCreateInput!){issueCreate(input:$input){success issue{id url}}}''', {"input": value})["issueCreate"]
        if not result["success"] or result["issue"]["id"] != issue_id:
            raise ValueError("Issue creation not confirmed")
        return result["issue"]["url"]


def client_ip(forwarded, peer):
    if forwarded:
        first = forwarded.split(",", 1)[0].strip()
        try:
            return ipaddress.ip_address(first).compressed
        except ValueError:
            pass
    return peer


class Service(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 32
    DEFAULT_ENROLLMENT_IP_LIMIT = 20
    DEFAULT_ENROLLMENT_GLOBAL_LIMIT = 180

    def __init__(self, address, intake, tokens, enrollment=None, *, body_read_timeout=BODY_READ_TIMEOUT,
                 enrollment_ip_limit=DEFAULT_ENROLLMENT_IP_LIMIT,
                 enrollment_global_limit=DEFAULT_ENROLLMENT_GLOBAL_LIMIT):
        validate_tokens(tokens, allow_empty=enrollment is not None)
        super().__init__(address, Handler)
        self.intake = intake
        self.enrollment = enrollment
        self.body_read_timeout = body_read_timeout
        self.enrollment_ip_limit = enrollment_ip_limit
        self.enrollment_global_limit = enrollment_global_limit
        self.tokens = {hashlib.sha256(token.encode()).hexdigest(): principal for principal, token in tokens.items()}
        self.rates = {}
        self.enrollment_rates = {}
        self.rate_lock = threading.Lock()
        self.connections = threading.BoundedSemaphore(32)

    def process_request(self, request, client_address):
        if not self.connections.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self.connections.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.connections.release()

    def handle_error(self, request, client_address):
        # Socket failures must not print request data or exception tracebacks.
        pass

    def authorize(self, header):
        if not header or not header.startswith("Bearer "):
            return None
        if len(header) > 300:
            return None
        digest = hashlib.sha256(header[7:].encode()).hexdigest()
        return self.tokens.get(digest) or (self.enrollment.authorize(digest) if self.enrollment else None)

    def permitted(self, principal, now=None):
        with self.rate_lock:
            minute = int((time.time() if now is None else now) / 60)
            expired = [key for key, (bucket_minute, _) in self.rates.items() if bucket_minute < minute]
            for key in expired:
                del self.rates[key]
            old, count = self.rates.get(principal, (minute, 0))
            count = count + 1 if old == minute else 1
            self.rates[principal] = (minute, count)
            return count <= 60

    def enrollment_permitted(self, ip, now=None):
        with self.rate_lock:
            minute = int((time.time() if now is None else now) / 60)
            expired = [key for key, (bucket_minute, _) in self.enrollment_rates.items() if bucket_minute < minute]
            for key in expired:
                del self.enrollment_rates[key]
            global_old, global_count = self.enrollment_rates.get("global", (minute, 0))
            if global_old != minute:
                global_count = 0
            if global_count >= self.enrollment_global_limit:
                return False
            ip_key = "ip:" + ip
            ip_old, ip_count = self.enrollment_rates.get(ip_key, (minute, 0))
            if ip_old != minute:
                ip_count = 0
            if ip_count >= self.enrollment_ip_limit:
                return False
            self.enrollment_rates["global"] = (minute, global_count + 1)
            self.enrollment_rates[ip_key] = (minute, ip_count + 1)
            return True


class Handler(BaseHTTPRequestHandler):
    def setup(self):
        super().setup()
        self.connection.settimeout(10)

    def log_message(self, *args):
        pass

    def do_GET(self):
        if self.path != "/healthz":
            self.reply(404, {"error": "Not found"})
            return
        try:
            with self.server.intake.db() as db:
                db.execute("SELECT id FROM reports LIMIT 1").fetchone()
            self.reply(200, {"status": "ready"})
        except Exception:
            self.reply(503, {"status": "unavailable"})

    def reply(self, status, value):
        data = canonical(value)
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def read_body(self, length):
        deadline = time.monotonic() + self.server.body_read_timeout
        chunks = []
        remaining = length
        while remaining > 0:
            left = deadline - time.monotonic()
            if left <= 0:
                raise BodyReadTimeoutError()
            self.connection.settimeout(max(0.05, left))
            try:
                read_fn = getattr(self.rfile, "read1", self.rfile.read)
                chunk = read_fn(min(4096, remaining))
            except (TimeoutError, socket.timeout) as exc:
                raise BodyReadTimeoutError() from exc
            if not chunk:
                raise ValueError()
            chunks.append(chunk)
            remaining -= len(chunk)
        return b"".join(chunks)

    def do_POST(self):
        enrollment = self.server.enrollment
        if not enrollment or self.path not in {"/v1/enrollment/challenge", "/v1/enrollment/register"}:
            self.reply(404, {"error": "Not found"}); return
        peer = self.client_address[0] if self.client_address else "unknown"
        if not self.server.enrollment_permitted(client_ip(self.headers.get("X-Forwarded-For"), peer)):
            self.reply(429, {"error": "Try later"}); return
        try:
            if self.headers.get("Transfer-Encoding"):
                raise ValueError()
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 32768:
                self.reply(413, {"error": "Invalid size"}); return
            data = self.read_body(length)
            value = json.loads(data)
            if self.path.endswith("/challenge"):
                if value != {}:
                    raise ValueError()
                result = enrollment.challenge()
            else:
                result = enrollment.enroll(value)
            self.reply(200, result)
        except BodyReadTimeoutError:
            self.reply(408, {"error": "Request timeout"})
        except TimeoutError:
            self.reply(410, {"error": "Challenge expired"})
        except OverflowError:
            self.reply(429, {"error": "Try later"})
        except PermissionError:
            self.reply(403, {"error": "Enrollment denied"})
        except Exception:
            self.reply(400, {"error": "Could not verify this installation"})

    def do_PUT(self):
        principal = self.server.authorize(self.headers.get("Authorization"))
        if not principal:
            self.reply(401, {"error": "Unauthorized"}); return
        if not self.server.permitted(principal):
            self.reply(429, {"error": "Retry later"}); return
        try:
            prefix = "/v1/feedback/"
            if not self.path.startswith(prefix) or self.headers.get("Transfer-Encoding"):
                raise ValueError()
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= MAX_BODY:
                self.reply(413, {"error": "Invalid report size"}); return
            data = self.read_body(length)
            receipt = self.server.intake.accept(self.path[len(prefix):], principal, json.loads(data))
            self.reply(200 if receipt["status"] == "sent" else 202, receipt)
        except BodyReadTimeoutError:
            self.reply(408, {"error": "Request timeout"})
        except (ValueError, KeyError, TypeError):
            self.reply(400, {"error": "Invalid report or reused ID"})
        except OverflowError:
            self.reply(503, {"error": "Try again later"})
        except Exception:
            self.reply(503, {"error": "Delivery unavailable"})


def secret_file(path):
    file = Path(path)
    if stat.S_IMODE(file.stat().st_mode) & 0o077:
        raise ValueError("Secret files must be readable only by their owner")
    return file.read_text().strip()


class DeliveryWorker:
    """Verify destination before delivery, retrying unavailable preflight safely."""
    def __init__(self, intake, linear):
        self.intake, self.linear = intake, linear
        self.ready = False
        self.failures = 0
        self.retry_at = 0

    def step(self, now=None):
        now = time.time() if now is None else now
        if now < self.retry_at:
            return
        if not self.ready:
            try:
                self.linear.preflight()
                self.ready = True
                self.failures = 0
            except Exception:
                self.failures += 1
                self.retry_at = now + min(300, 5 * 2 ** min(6, self.failures))
                return
        self.intake.deliver_one(self.linear, now=now)

    def run(self, stop):
        while not stop.is_set():
            try:
                self.step()
            except Exception:
                # Recover from transient local storage failures without losing the worker.
                self.ready = False
            stop.wait(2)


def attestation_settings(environment):
    app_id = environment.get("FEEDBACK_ATTEST_APP_ID")
    mode = environment.get("FEEDBACK_ATTEST_ENVIRONMENT")
    if not app_id and not mode:
        return None
    if (not isinstance(app_id, str) or not app_id or len(app_id) > 255
            or not all(character.isascii() and (character.isalnum() or character in ".-") for character in app_id)
            or "." not in app_id or mode not in {"development", "production"}):
        raise ValueError("Set an explicit App Attest app ID and one environment")
    return app_id, mode


def positive_int_env(environment, key, default):
    raw = environment.get(key)
    if raw is None or raw == "":
        return default
    value = int(raw)
    if value <= 0:
        raise ValueError(f"{key} must be a positive integer")
    return value


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data", required=True, type=Path)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8795)
    parser.add_argument("--check", action="store_true", help="Verify credentials and Linear destination without starting a listener")
    parser.add_argument("--adopt-legacy-development-enrollment", action="store_true",
                        help="One-time bind of an existing unscoped development database; never use for production")
    parser.add_argument("--bind-enrollment-identity-only", action="store_true",
                        help="Bind/check database identity locally, without secrets, network, listener or delivery")
    args = parser.parse_args()
    if args.check and args.bind_enrollment_identity_only:
        parser.error("Choose credential preflight or local identity binding, not both")
    attest = attestation_settings(os.environ)
    if args.adopt_legacy_development_enrollment and (not attest or attest[1] != "development"):
        raise ValueError("Legacy adoption is development-only")
    if args.bind_enrollment_identity_only and not attest:
        raise ValueError("Identity binding requires explicit App Attest settings")
    os.umask(0o077)
    args.data.mkdir(parents=True, exist_ok=True)
    if args.bind_enrollment_identity_only:
        from enrollment import AppleVerifier, Enrollment
        Enrollment(Intake(args.data / "feedback.sqlite3"), AppleVerifier(*attest),
                   adopt_legacy_development=args.adopt_legacy_development_enrollment)
        print("Feedback database identity verified. No listener or delivery started.")
        return
    tokens = validate_tokens(json.loads(secret_file(os.environ["FEEDBACK_TOKEN_FILE"])), allow_empty=attest is not None)
    linear = Linear(secret_file(os.environ["LINEAR_TOKEN_FILE"]), *[str(uuid.UUID(os.environ[key])) for key in
        ["LINEAR_TEAM_ID", "LINEAR_PROJECT_ID", "LINEAR_STATE_ID", "LINEAR_LABEL_ID"]])
    if args.check:
        linear.preflight()
        print("Feedback credentials and Linear destination verified. No listener started.")
        return
    intake = Intake(
        args.data / "feedback.sqlite3",
        daily_enrolled_reports=positive_int_env(os.environ, "FEEDBACK_DAILY_ENROLLED_REPORTS", Intake.DEFAULT_DAILY_ENROLLED_REPORTS),
    )
    enrollment = None
    if attest:
        from enrollment import AppleVerifier, Enrollment
        enrollment = Enrollment(
            intake,
            AppleVerifier(*attest),
            adopt_legacy_development=args.adopt_legacy_development_enrollment,
            max_devices=positive_int_env(os.environ, "FEEDBACK_MAX_DEVICES", Enrollment.DEFAULT_MAX_DEVICES),
            daily_enrollments=positive_int_env(os.environ, "FEEDBACK_DAILY_ENROLLMENTS", Enrollment.DEFAULT_DAILY_ENROLLMENTS),
            hourly_challenges=positive_int_env(os.environ, "FEEDBACK_HOURLY_CHALLENGES", Enrollment.DEFAULT_HOURLY_CHALLENGES),
        )
    server = Service((args.host, args.port), intake, tokens, enrollment)
    stop = threading.Event()
    worker = threading.Thread(target=DeliveryWorker(intake, linear).run, args=(stop,), daemon=True)
    worker.start()
    host, port = server.server_address[:2]
    print(f"Feedback intake ready on {host}:{port}. Use a trusted HTTPS reverse proxy for devices.", flush=True)
    try:
        server.serve_forever()
    finally:
        stop.set()
        server.server_close()
        worker.join(timeout=45)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
    except Exception:
        raise SystemExit("Feedback startup failed. Check destination IDs, secret file permissions, and connectivity.")
