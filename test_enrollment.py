import base64
from concurrent.futures import ThreadPoolExecutor
import datetime
import hashlib
import json
import os
from unittest.mock import patch
from pathlib import Path
import tempfile
import unittest

import cbor2
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from enrollment import AppleVerifier, Enrollment
from service import Intake, Service, attestation_settings, validate_tokens, main
from test_service import report


def b64(value):
    return base64.b64encode(value).decode()


class IdentityCommandTests(unittest.TestCase):
    def test_local_binding_never_reads_secrets_or_starts_network(self):
        with tempfile.TemporaryDirectory() as directory:
            environment = {"FEEDBACK_ATTEST_APP_ID": "TEAM.net.example.app",
                           "FEEDBACK_ATTEST_ENVIRONMENT": "development"}
            with patch.dict(os.environ, environment, clear=True), patch("sys.argv", [
                "service", "--data", directory, "--bind-enrollment-identity-only"
            ]), patch("service.secret_file", side_effect=AssertionError("secret access")), \
                    patch("service.Service", side_effect=AssertionError("listener")), \
                    patch("service.Linear", side_effect=AssertionError("Linear access")):
                main()
            intake = Intake(Path(directory) / "feedback.sqlite3")
            with intake.db() as db:
                self.assertEqual(tuple(db.execute("SELECT app_id, environment FROM feedback_service_identity").fetchone()),
                                 ("TEAM.net.example.app", "development"))


class EnrollmentTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.intake = Intake(Path(self.directory.name) / 'feedback.sqlite3')
        self.proofs = 0
        def verify(proof, key, client_hash):
            self.proofs += 1
            if proof != b'valid' or len(client_hash) != 32:
                raise ValueError('Invalid proof')
        self.enrollment = Enrollment(self.intake, verify)

    def tearDown(self):
        self.directory.cleanup()

    def request(self, now=100):
        challenge = self.enrollment.challenge(now=now)
        return dict(challengeID=challenge['id'], keyID=b64(b'k' * 32), token=b64(b't' * 32), attestation=b64(b'valid'))

    def test_restart_lost_response_replay_and_revocation(self):
        request = self.request()
        result = self.enrollment.enroll(request, now=101)
        restarted = Enrollment(self.intake, lambda *_: self.fail('Reverified committed proof'))
        self.assertEqual(restarted.enroll(request, now=10000), result)
        digest = hashlib.sha256(request['token'].encode()).hexdigest()
        self.assertTrue(restarted.authorize(digest).startswith('attest:'))
        restarted.revoke(request['keyID'])
        self.assertIsNone(restarted.authorize(digest))
        with self.assertRaises(PermissionError):
            restarted.enroll(request)

    def test_bad_proof_expiry_and_credential_substitution(self):
        request = self.request()
        with self.assertRaises(ValueError):
            self.enrollment.enroll(dict(request, attestation=b64(b'bad')), now=101)
        with self.assertRaises(TimeoutError):
            self.enrollment.enroll(request, now=701)
        self.enrollment.enroll(request, now=102)
        with self.assertRaises(PermissionError):
            self.enrollment.enroll(dict(request, token=b64(b'x' * 32)), now=103)
        with self.intake.db() as db:
            row = db.execute('SELECT * FROM feedback_devices').fetchone()
            self.assertNotIn(request['token'], tuple(row))

    def test_concurrent_retries_create_one_device(self):
        request = self.request()
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(lambda _: self.enrollment.enroll(request, now=101), range(4)))
        self.assertEqual(results, [{'status': 'enrolled'}] * 4)
        with self.intake.db() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM feedback_devices').fetchone()[0], 1)

    def test_persistent_challenge_limit_and_report_limit(self):
        limited = Enrollment(self.intake, lambda *_: None, hourly_challenges=100)
        request = self.request()
        limited.enroll(request, now=101)
        for _ in range(99):
            limited.challenge(now=101)
        with self.assertRaises(OverflowError):
            Enrollment(self.intake, None, hourly_challenges=100).challenge(now=102)
        limited.challenge(now=3601)
        principal = limited.authorize(hashlib.sha256(request['token'].encode()).hexdigest())
        values = [report() for _ in range(11)]
        for value in values[:10]:
            self.intake.accept(value['id'], principal, value)
        with self.assertRaises(OverflowError):
            self.intake.accept(values[10]['id'], principal, values[10])
        self.intake.accept(values[0]['id'], principal, values[0])  # Retries don't spend quota.
        server = Service(('127.0.0.1', 0), self.intake, {'legacy': 'l' * 40}, self.enrollment)
        try:
            self.assertEqual(server.authorize('Bearer ' + request['token']), principal)
            self.assertEqual(server.authorize('Bearer ' + 'l' * 40), 'legacy')
            self.assertIsNone(server.authorize('Bearer nonsense'))
        finally:
            server.server_close()

    def test_budget_prunes_expired_rows_without_evicting_other_cadence(self):
        t0 = 1_700_000_000
        with self.intake.db() as db:
            Enrollment.budget(db, "reports:attest:old", t0, 10, 86400)
            Enrollment.budget(db, "enrollments", t0, 200, 86400)
            Enrollment.budget(db, "challenges", t0, 500, 3600)
            # An hourly update 1 hour later must not prune active daily rows (smaller numeric window).
            Enrollment.budget(db, "challenges", t0 + 3600, 500, 3600)
            active = {row[0] for row in db.execute("SELECT bucket FROM feedback_limits").fetchall()}
            self.assertEqual(active, {"reports:attest:old", "enrollments", "challenges"})
            # Two days later, expired daily and hourly rows are pruned while the new bucket remains.
            Enrollment.budget(db, "reports:attest:new", t0 + 2 * 86400, 10, 86400)
            remaining = {row[0] for row in db.execute("SELECT bucket FROM feedback_limits").fetchall()}
            self.assertEqual(remaining, {"reports:attest:new"})

    def test_commit_race_with_mismatched_hash_is_denied(self):
        request = self.request()
        def racing_verify(proof, key, client_hash):
            with self.intake.db() as db:
                db.execute("INSERT INTO feedback_devices VALUES(?,?,?,?,0)",
                           (request["keyID"], "other-token-hash", "0" * 64, 100))
        racer = Enrollment(self.intake, racing_verify)
        with self.assertRaises(PermissionError):
            racer.enroll(request, now=101)


class EnvironmentIsolationTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.intake = Intake(Path(self.directory.name) / 'feedback.sqlite3')

    def test_config_requires_explicit_environment_and_app(self):
        self.assertIsNone(attestation_settings({}))
        self.assertEqual(attestation_settings({'FEEDBACK_ATTEST_APP_ID': 'TEAM.app',
                                              'FEEDBACK_ATTEST_ENVIRONMENT': 'production'}), ('TEAM.app', 'production'))
        for settings in ({'FEEDBACK_ATTEST_APP_ID': 'TEAM.app'},
                         {'FEEDBACK_ATTEST_ENVIRONMENT': 'production'},
                         {'FEEDBACK_ATTEST_APP_ID': 'TEAM.app', 'FEEDBACK_ATTEST_ENVIRONMENT': 'both'},
                         {'FEEDBACK_ATTEST_APP_ID': 'TEAM app', 'FEEDBACK_ATTEST_ENVIRONMENT': 'development'}):
            with self.assertRaises(ValueError):
                attestation_settings(settings)

    def test_automatic_enrollment_does_not_require_a_legacy_shared_token(self):
        with self.assertRaises(ValueError):
            validate_tokens({})
        self.assertEqual(validate_tokens({}, allow_empty=True), {})
        enrollment = Enrollment(self.intake, AppleVerifier('TEAM.app', 'production'))
        server = Service(('127.0.0.1', 0), self.intake, {}, enrollment)
        try:
            self.assertIsNone(server.authorize('Bearer ' + 'x' * 40))
        finally:
            server.server_close()

    def test_database_is_pinned_across_restart_and_cannot_switch_environment_or_app(self):
        Enrollment(self.intake, AppleVerifier('TEAM.app', 'development'))
        Enrollment(self.intake, AppleVerifier('TEAM.app', 'development'))
        for app, environment in [('TEAM.app', 'production'), ('OTHER.app', 'development')]:
            with self.assertRaisesRegex(ValueError, 'another attestation'):
                Enrollment(self.intake, AppleVerifier(app, environment))
        with self.intake.db() as db:
            self.assertEqual(tuple(db.execute('SELECT app_id,environment FROM feedback_service_identity').fetchone()),
                             ('TEAM.app', 'development'))

    def test_existing_unbound_data_needs_explicit_development_adoption(self):
        Enrollment(self.intake, lambda *_: None)
        with self.intake.db() as db:
            db.execute("INSERT INTO feedback_devices VALUES('key','token-hash','proof-hash',100,0)")
        for environment in ['development', 'production']:
            with self.assertRaisesRegex(ValueError, 'explicit development adoption'):
                Enrollment(self.intake, AppleVerifier('TEAM.app', environment))
        with self.assertRaisesRegex(ValueError, 'development-only'):
            Enrollment(self.intake, AppleVerifier('TEAM.app', 'production'), adopt_legacy_development=True)
        enrollment = Enrollment(self.intake, AppleVerifier('TEAM.app', 'development'), adopt_legacy_development=True)
        self.assertEqual(enrollment.authorize('token-hash'), 'attest:key')
        with self.assertRaisesRegex(ValueError, 'another attestation'):
            Enrollment(self.intake, AppleVerifier('TEAM.app', 'production'))

    def test_production_uses_independent_fresh_store(self):
        Enrollment(self.intake, AppleVerifier('TEAM.app', 'development'))
        production = Intake(Path(self.directory.name) / 'production.sqlite3')
        Enrollment(production, AppleVerifier('TEAM.app', 'production'))
        with production.db() as db:
            self.assertEqual(tuple(db.execute('SELECT app_id,environment FROM feedback_service_identity').fetchone()),
                             ('TEAM.app', 'production'))

    def test_unbound_legacy_reports_are_not_adopted_as_production(self):
        value = report()
        self.intake.accept(value['id'], 'legacy-phone', value)
        with self.assertRaisesRegex(ValueError, 'fresh data'):
            Enrollment(self.intake, AppleVerifier('TEAM.app', 'production'))
        with self.intake.db() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM reports').fetchone()[0], 1)


class AppleVerificationTests(unittest.TestCase):
    def setUp(self):
        self.root_key = ec.generate_private_key(ec.SECP384R1())
        self.intermediate_key = ec.generate_private_key(ec.SECP384R1())
        self.key = ec.generate_private_key(ec.SECP256R1())
        self.root = self.certificate('test root', self.root_key, None, self.root_key, ca=True)
        self.intermediate = self.certificate('test intermediate', self.intermediate_key, self.root, self.root_key, ca=True)
        self.point = self.key.public_key().public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
        self.key_id = hashlib.sha256(self.point).digest()
        self.client_hash = hashlib.sha256(b'challenge+key+token').digest()
        self.verifier = AppleVerifier('TEAM.app', 'development', self.root.public_bytes(serialization.Encoding.PEM))

    def certificate(self, name, key, issuer, signing, ca=False, nonce=None, expired=False):
        subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
        now = datetime.datetime.now(datetime.timezone.utc)
        builder = (x509.CertificateBuilder().subject_name(subject).issuer_name(issuer.subject if issuer else subject)
            .public_key(key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(now - datetime.timedelta(days=2))
            .not_valid_after(now + datetime.timedelta(days=-1 if expired else 2))
            .add_extension(x509.BasicConstraints(ca=ca, path_length=None), critical=True))
        if nonce:
            builder = builder.add_extension(x509.UnrecognizedExtension(x509.ObjectIdentifier('1.2.840.113635.100.8.2'), b'\x30\x24\xa1\x22\x04\x20' + nonce), critical=False)
        return builder.sign(signing, hashes.SHA384())

    def proof(self, rp='TEAM.app', environment=b'appattestdevelop', bad_nonce=False, expired=False):
        auth = (hashlib.sha256(rp.encode()).digest() + b'\x40' + b'\0' * 4 + environment + b'\0\x20' + self.key_id
            + cbor2.dumps({1: 2, 3: -7, -1: 1, -2: self.point[1:33], -3: self.point[33:]}))
        nonce = b'x' * 32 if bad_nonce else hashlib.sha256(auth + self.client_hash).digest()
        leaf = self.certificate('device', self.key, self.intermediate, self.intermediate_key, nonce=nonce, expired=expired)
        return cbor2.dumps({'fmt': 'apple-appattest', 'authData': auth, 'attStmt': {'x5c': [
            leaf.public_bytes(serialization.Encoding.DER), self.intermediate.public_bytes(serialization.Encoding.DER)]}})

    def test_trusted_chain_and_nonce(self):
        self.verifier(self.proof(), self.key_id, self.client_hash)

    def test_production_proof_and_mutual_environment_rejection(self):
        production = AppleVerifier('TEAM.app', 'production', self.root.public_bytes(serialization.Encoding.PEM))
        proof = self.proof(environment=b'appattest' + b'\0' * 7)
        production(proof, self.key_id, self.client_hash)
        with self.assertRaises(ValueError):
            production(self.proof(), self.key_id, self.client_hash)
        with self.assertRaises(ValueError):
            self.verifier(proof, self.key_id, self.client_hash)

    def test_wrong_app_environment_key_nonce_expired_and_untrusted_root(self):
        for options in ({'rp': 'TEAM.other'}, {'environment': b'appattest' + b'\0' * 7}, {'bad_nonce': True}, {'expired': True}):
            with self.assertRaises(Exception):
                self.verifier(self.proof(**options), self.key_id, self.client_hash)
        with self.assertRaises(Exception):
            self.verifier(self.proof(), b'x' * 32, self.client_hash)
        with self.assertRaises(Exception):
            AppleVerifier('TEAM.app', 'development')(self.proof(), self.key_id, self.client_hash)
        with self.assertRaises(Exception):
            self.verifier(self.proof(), self.key_id, b'x' * 32)


if __name__ == '__main__':
    unittest.main()
