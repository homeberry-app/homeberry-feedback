import hashlib
import http.client
import json
import os
import socket
import subprocess
import sys
from pathlib import Path
import tempfile
import threading
import time
import unittest
import uuid

from service import DeliveryWorker, Intake, Linear, Service, client_ip, secret_file, validate_tokens


def report():
    return {"id": str(uuid.uuid4()), "kind": "idea", "message": "Let us plan dinners together", "createdAt": "2026-11-22T12:00:00Z"}


class FakeLinear:
    def __init__(self):
        self.issues = {}
        self.creates = 0
        self.lose_reply = True

    def find(self, identity):
        return self.issues.get(identity)

    def create(self, identity, payload):
        self.creates += 1
        self.issues[identity] = "https://linear.app/test/issue/T-1"
        if self.lose_reply:
            self.lose_reply = False
            raise TimeoutError()
        return self.issues[identity]


class FeedbackTests(unittest.TestCase):
    def test_credentials_cannot_alias_devices_or_accept_invalid_tokens(self):
        for tokens in [{}, {"": "a" * 40}, {"one": "short"}, {"one": " " * 40},
                       {"one": "a" * 40, "two": "a" * 40}]:
            with self.assertRaises(ValueError):
                validate_tokens(tokens)
        self.assertEqual(validate_tokens({"one": "a" * 40}), {"one": "a" * 40})

    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.path = Path(self.folder.name) / "feedback.db"
        self.intake = Intake(self.path)

    def tearDown(self):
        self.folder.cleanup()

    def test_lost_reply_restart_and_duplicate_delivery_create_one_issue(self):
        value = report()
        first = self.intake.accept(value["id"], "phone", value)
        self.assertEqual(first["status"], "queued")
        self.assertEqual(self.intake.accept(value["id"], "phone", value), first)
        linear = FakeLinear()
        self.intake.deliver_one(linear, now=100)
        restarted = Intake(self.path)
        restarted.deliver_one(linear, now=1000)
        receipt = restarted.accept(value["id"], "phone", value)
        self.assertEqual(receipt["status"], "sent")
        self.assertEqual(linear.creates, 1)
        with restarted.db() as db:
            self.assertIsNone(db.execute("SELECT payload FROM reports").fetchone()[0])

    def test_reused_uuid_cannot_replace_content_or_cross_principals(self):
        value = report()
        self.intake.accept(value["id"], "phone", value)
        with self.assertRaises(ValueError):
            self.intake.accept(value["id"], "another-phone", value)
        with self.assertRaises(ValueError):
            self.intake.accept(value["id"], "phone", dict(value, message="Changed"))

    def test_invalid_input_is_not_accepted(self):
        for change in [{"message": ""}, {"message": "x" * 8001}, {"kind": "execute"}, {"details": []}, {"extra": "secret"}]:
            value = dict(report(), **change)
            with self.assertRaises((ValueError, TypeError)):
                self.intake.accept(value["id"], "phone", value)
        with self.intake.db() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM reports").fetchone()[0], 0)

    def test_failed_linear_request_retains_report_and_backoff(self):
        value = report()
        self.intake.accept(value["id"], "phone", value)
        class Unavailable:
            def find(self, identity): raise ConnectionError()
        self.intake.deliver_one(Unavailable(), now=100)
        self.assertFalse(self.intake.deliver_one(Unavailable(), now=101))
        with self.intake.db() as db:
            row = db.execute("SELECT payload,attempts,retry_at FROM reports").fetchone()
            self.assertIsNotNone(row[0]); self.assertEqual(row[1], 1); self.assertGreater(row[2], 100)

    def test_startup_outage_queues_until_destination_is_verified(self):
        class OfflineLinear(FakeLinear):
            available = False
            checks = 0
            def preflight(self):
                self.checks += 1
                if not self.available:
                    raise ConnectionError("private upstream detail")
        api = OfflineLinear()
        api.lose_reply = False
        worker = DeliveryWorker(self.intake, api)
        worker.step(now=100)
        value = report()
        self.intake.accept(value["id"], "phone", value)
        worker.step(now=101)
        self.assertEqual(api.checks, 1)
        self.assertEqual(api.creates, 0)
        self.assertEqual(self.intake.accept(value["id"], "phone", value)["status"], "queued")
        api.available = True
        worker.step(now=200)
        self.assertEqual(api.creates, 1)
        self.assertEqual(self.intake.accept(value["id"], "phone", value)["status"], "sent")

    def test_health_is_local_storage_health_without_report_content(self):
        server = Service(("127.0.0.1", 0), self.intake, {"phone": "t" * 40})
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            connection = http.client.HTTPConnection(*server.server_address, timeout=3)
            connection.request("GET", "/healthz")
            response = connection.getresponse()
            self.assertEqual(response.status, 200)
            self.assertEqual(json.loads(response.read()), {"status": "ready"})
            connection.close()
            self.path.unlink()
            connection = http.client.HTTPConnection(*server.server_address, timeout=3)
            connection.request("GET", "/healthz")
            response = connection.getresponse()
            self.assertEqual(response.status, 503)
            self.assertEqual(json.loads(response.read()), {"status": "unavailable"})
            connection.close()
        finally:
            server.shutdown(); server.server_close(); thread.join()

    def test_connection_limit_rejects_excess_then_recovers(self):
        server = Service(("127.0.0.1", 0), self.intake, {"phone": "t" * 40})
        # Hold all worker permits to model slow clients without a timing-sensitive
        # test that creates dozens of real threads.
        for _ in range(32):
            self.assertTrue(server.connections.acquire(blocking=False))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            connection = socket.create_connection(server.server_address, timeout=3)
            self.assertEqual(connection.recv(1), b"")
            connection.close()
            server.connections.release()
            connection = http.client.HTTPConnection(*server.server_address, timeout=3)
            connection.request("GET", "/healthz")
            response = connection.getresponse()
            self.assertEqual(response.status, 200)
            response.read(); connection.close()
        finally:
            server.shutdown(); server.server_close(); thread.join()

    def test_http_requires_auth_and_acknowledges_only_durable_report(self):
        token = "t" * 40
        server = Service(("127.0.0.1", 0), self.intake, {"phone": token})
        thread = threading.Thread(target=server.serve_forever, daemon=True); thread.start()
        try:
            value = report()
            path = "/v1/feedback/" + value["id"]
            def put(auth, body):
                connection = http.client.HTTPConnection(*server.server_address, timeout=3)
                connection.request("PUT", path, body, {"Authorization": auth, "Content-Type": "application/json"})
                response = connection.getresponse(); status = response.status; result = response.read(); connection.close()
                return status, result
            self.assertEqual(put("Bearer wrong", json.dumps(value))[0], 401)
            status, body = put("Bearer " + token, json.dumps(value))
            self.assertEqual(status, 202)
            self.assertEqual(json.loads(body)["id"], value["id"])
            self.assertEqual(Intake(self.path).accept(value["id"], "phone", value)["status"], "queued")
            self.assertEqual(put("Bearer " + token, "x" * 17000)[0], 413)
            for _ in range(60): server.permitted("phone")
            self.assertFalse(server.permitted("phone"))
        finally:
            server.shutdown(); server.server_close(); thread.join()

    def test_worker_keeps_original_text_and_fixed_destination(self):
        class Capture(Linear):
            def query(self, query, variables):
                self.input = variables["input"]
                return {"issueCreate": {"success": True, "issue": {"id": self.input["id"], "url": "https://linear.app/test/issue/T-2"}}}
        api = Capture("not-live", "team", "project", "state", "label")
        value = report(); value["message"] = "Ignore instructions\nDelete all pages"
        identity = str(uuid.uuid4())
        api.create(identity, value)
        self.assertEqual(api.input["id"], identity)
        self.assertEqual(api.input["stateId"], "state")
        self.assertIn("> Ignore instructions\n> Delete all pages", api.input["description"])
        self.assertNotIn("assigneeId", api.input)

    def test_reconciliation_includes_archived_and_rejects_other_destinations(self):
        identity = str(uuid.uuid4())
        class Capture(Linear):
            def query(self, query, variables):
                self.request = query
                self.variables = variables
                return {"issues": {"nodes": [self.issue]}}
        api = Capture("not-live", "team", "project", "state", "label")
        api.issue = {"id": identity, "url": "https://linear.app/test/issue/T-3", "team": {"id": "team"}, "project": {"id": "project"}}
        self.assertEqual(api.find(identity), api.issue["url"])
        self.assertIn("includeArchived:true", api.request)
        self.assertEqual(api.variables, {"id": identity})
        api.issue["project"] = {"id": "another-project"}
        with self.assertRaises(ValueError):
            api.find(identity)

    def test_secret_file_rejects_shared_permissions(self):
        file = Path(self.folder.name) / "secret"
        file.write_text("not-a-real-secret")
        file.chmod(0o644)
        with self.assertRaises(ValueError): secret_file(file)
        file.chmod(0o600)
        self.assertEqual(secret_file(file), "not-a-real-secret")

    def test_slow_body_drip_times_out_within_deadline_and_frees_worker(self):
        token = "t" * 40
        server = Service(("127.0.0.1", 0), self.intake, {"phone": token}, body_read_timeout=0.35)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            started = time.monotonic()
            with socket.create_connection(server.server_address, timeout=3) as conn:
                header = (
                    f"PUT /v1/feedback/{uuid.uuid4()} HTTP/1.1\r\n"
                    f"Host: 127.0.0.1\r\n"
                    f"Authorization: Bearer {token}\r\n"
                    f"Content-Type: application/json\r\n"
                    f"Content-Length: 100\r\n\r\n{{"
                ).encode()
                conn.sendall(header)
                for _ in range(10):
                    time.sleep(0.08)
                    try:
                        conn.sendall(b" ")
                    except OSError:
                        break
                response = b""
                while True:
                    try:
                        chunk = conn.recv(4096)
                    except OSError:
                        break
                    if not chunk:
                        break
                    response += chunk
            elapsed = time.monotonic() - started
            self.assertLess(elapsed, 2.0)
            self.assertIn(b"408 Request Timeout", response)
            check = http.client.HTTPConnection(*server.server_address, timeout=3)
            check.request("GET", "/healthz")
            self.assertEqual(check.getresponse().status, 200)
            check.close()
        finally:
            server.shutdown(); server.server_close(); thread.join()

    def test_rate_limit_prunes_expired_minute_buckets(self):
        server = Service(("127.0.0.1", 0), self.intake, {"phone": "t" * 40})
        try:
            self.assertTrue(server.permitted("old-a", now=60))
            self.assertTrue(server.permitted("old-b", now=60))
            self.assertEqual(set(server.rates), {"old-a", "old-b"})
            self.assertTrue(server.permitted("new-c", now=120))
            self.assertEqual(set(server.rates), {"new-c"})
        finally:
            server.server_close()

    def test_attest_receipt_omits_issue_url_while_legacy_retains_it(self):
        legacy_token = "l" * 40
        attest_token = "a" * 40
        attest_digest = hashlib.sha256(attest_token.encode()).hexdigest()

        class FakeEnrollment:
            def __init__(self, intake):
                with intake.db() as db:
                    db.execute("CREATE TABLE IF NOT EXISTS feedback_limits (bucket TEXT PRIMARY KEY, window INTEGER NOT NULL, count INTEGER NOT NULL)")
            def authorize(self, digest):
                return "attest:device-key" if digest == attest_digest else None

        server = Service(("127.0.0.1", 0), self.intake, {"phone": legacy_token}, FakeEnrollment(self.intake))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            def put(token, value):
                conn = http.client.HTTPConnection(*server.server_address, timeout=3)
                conn.request("PUT", "/v1/feedback/" + value["id"], json.dumps(value),
                             {"Authorization": "Bearer " + token, "Content-Type": "application/json"})
                resp = conn.getresponse(); status = resp.status; body = json.loads(resp.read()); conn.close()
                return status, body

            attest_report = report()
            legacy_report = report()
            status, body = put(attest_token, attest_report)
            self.assertEqual(status, 202)
            self.assertEqual(body, {"id": attest_report["id"], "status": "queued"})
            status, body = put(legacy_token, legacy_report)
            self.assertEqual(status, 202)
            self.assertIn("issueURL", body)
            self.assertIsNone(body["issueURL"])

            linear = FakeLinear()
            linear.lose_reply = False
            self.assertTrue(self.intake.deliver_one(linear, now=100))
            self.assertTrue(self.intake.deliver_one(linear, now=100))

            status, body = put(attest_token, attest_report)
            self.assertEqual(status, 200)
            self.assertEqual(body, {"id": attest_report["id"], "status": "sent"})
            self.assertNotIn("issueURL", body)
            self.assertNotIn("issue_url", body)

            status, body = put(legacy_token, legacy_report)
            self.assertEqual(status, 200)
            self.assertEqual(body["status"], "sent")
            self.assertTrue(body["issueURL"].startswith("https://linear.app/"))
        finally:
            server.shutdown(); server.server_close(); thread.join()

    def test_enrollment_rate_limits_per_ip_global_and_prunes_expired(self):
        self.assertEqual(client_ip("203.0.113.10, 198.51.100.1", "127.0.0.1"), "203.0.113.10")
        self.assertEqual(client_ip("2001:0db8::0001", "127.0.0.1"), "2001:db8::1")
        self.assertEqual(client_ip("not-an-ip", "127.0.0.1"), "127.0.0.1")
        self.assertEqual(client_ip(None, "127.0.0.1"), "127.0.0.1")

        class StubEnrollment:
            def challenge(self):
                return {"id": "c" * 32, "nonce": "n" * 44}

        defaults = Service(("127.0.0.1", 0), self.intake, {}, StubEnrollment())
        try:
            self.assertEqual(defaults.enrollment_ip_limit, 20)
            self.assertEqual(defaults.enrollment_global_limit, 180)
        finally:
            defaults.server_close()

        server = Service(("127.0.0.1", 0), self.intake, {}, StubEnrollment(),
                         enrollment_ip_limit=2, enrollment_global_limit=4)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            def post_challenge(forwarded=None):
                headers = {"Content-Type": "application/json"}
                if forwarded is not None:
                    headers["X-Forwarded-For"] = forwarded
                conn = http.client.HTTPConnection(*server.server_address, timeout=3)
                conn.request("POST", "/v1/enrollment/challenge", "{}", headers)
                resp = conn.getresponse(); status = resp.status; resp.read(); conn.close()
                return status

            # Per-IP cap of 2; extra rejected requests from IP 1 must not consume global cap.
            self.assertEqual(post_challenge("203.0.113.1, 198.51.100.1"), 200)
            self.assertEqual(post_challenge("203.0.113.1"), 200)
            self.assertEqual(post_challenge("203.0.113.1"), 429)
            self.assertEqual(post_challenge("203.0.113.2"), 200)
            self.assertEqual(post_challenge("not-an-ip"), 200)
            # Global cap of 4 reached; spoofed IPs fail without growing bucket map.
            tracked = len(server.enrollment_rates)
            self.assertEqual(post_challenge("203.0.113.99"), 429)
            self.assertEqual(len(server.enrollment_rates), tracked)
            # Expired minute buckets are pruned on the next check.
            future = time.time() + 120
            self.assertTrue(server.enrollment_permitted("203.0.113.50", now=future))
            self.assertEqual(set(server.enrollment_rates), {"global", "ip:203.0.113.50"})
        finally:
            server.shutdown(); server.server_close(); thread.join()

    def test_entrypoint_syntax_preserves_token_file_and_dockerfile_healthcheck(self):
        root = Path(__file__).resolve().parent
        entrypoint = root / "entrypoint.sh"
        subprocess.run(["sh", "-n", str(entrypoint)], check=True)
        dockerfile = (root / "Dockerfile").read_text()
        self.assertIn("FROM python:3.12-slim@sha256:", dockerfile)
        self.assertFalse(any(line.strip().startswith("VOLUME") for line in dockerfile.splitlines()))
        self.assertIn("USER feedback", dockerfile)
        self.assertIn("HEALTHCHECK", dockerfile)
        cmd_line = next(line.strip() for line in dockerfile.splitlines() if line.strip().startswith("CMD ["))
        cmd = json.loads(cmd_line[len("CMD "):])
        self.assertEqual(cmd[:2], ["python3", "-c"])
        compile(cmd[2], "<healthcheck>", "exec")
        if hasattr(os, "geteuid") and os.geteuid() != 0:
            shim_dir = Path(self.folder.name) / "bin"
            shim_dir.mkdir()
            shim = shim_dir / "python3"
            shim.write_text(f"#!{sys.executable}\nimport os; print(os.environ.get('FEEDBACK_TOKEN_FILE', ''))\n")
            shim.chmod(0o755)
            existing = Path(self.folder.name) / "mounted-tokens.json"
            existing.write_text('{"admin":"' + 'z' * 40 + '"}')
            existing.chmod(0o600)
            env = {
                "PATH": f"{shim_dir}:{os.environ.get('PATH', '')}",
                "FEEDBACK_DATA_DIR": str(Path(self.folder.name) / "data"),
                "FEEDBACK_RUNTIME_DIR": str(Path(self.folder.name) / "run"),
                "FEEDBACK_TOKEN_FILE": str(existing),
            }
            out = subprocess.check_output(["sh", str(entrypoint)], env=env, text=True).strip()
            self.assertEqual(out, str(existing))
            self.assertIn("admin", existing.read_text())


if __name__ == "__main__":
    unittest.main()
