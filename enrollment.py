"""Bounded, durable App Attest enrollment. No shared secret ships in the app."""
import base64
import hashlib
import hmac
import io
from pathlib import Path
import secrets
import time

import cbor2
from cryptography import x509
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from OpenSSL import crypto


def decode64(value, size=None):
    if not isinstance(value, str) or len(value) > 24000:
        raise ValueError("Invalid encoding")
    result = base64.b64decode(value, validate=True)
    if size is not None and len(result) != size:
        raise ValueError("Invalid size")
    if base64.b64encode(result).decode() != value:
        raise ValueError("Noncanonical encoding")
    return result


def cbor(data):
    stream = io.BytesIO(data)
    value = cbor2.CBORDecoder(stream).decode()
    if stream.read(1):
        raise ValueError("Trailing CBOR")
    return value


class AppleVerifier:
    def __init__(self, app_id, environment, root=None):
        if environment not in {"development", "production"} or not app_id:
            raise ValueError("Invalid attestation configuration")
        self.app_id = app_id
        self.rp = hashlib.sha256(app_id.encode()).digest()
        self.environment = environment
        self.root = root or Path(__file__).with_name("apple-app-attest-root.pem").read_bytes()

    def __call__(self, attestation, key_id, client_hash):
        value = cbor(attestation)
        if value.get("fmt") != "apple-appattest":
            raise ValueError("Invalid attestation format")
        chain = value["attStmt"]["x5c"]
        if not isinstance(chain, list) or len(chain) != 2:
            raise ValueError("Invalid certificate chain")
        certs = [crypto.load_certificate(crypto.FILETYPE_ASN1, data) for data in chain]
        store = crypto.X509Store()
        store.add_cert(crypto.load_certificate(crypto.FILETYPE_PEM, self.root))
        crypto.X509StoreContext(store, certs[0], certs[1:]).verify_certificate()
        leaf = x509.load_der_x509_certificate(chain[0])
        public = leaf.public_key()
        if not isinstance(public, ec.EllipticCurvePublicKey) or not isinstance(public.curve, ec.SECP256R1):
            raise ValueError("Invalid attested key")
        point = public.public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
        if not hmac.compare_digest(hashlib.sha256(point).digest(), key_id):
            raise ValueError("Key ID mismatch")
        auth = value["authData"]
        if not isinstance(auth, bytes) or len(auth) < 87 or not auth[32] & 0x40:
            raise ValueError("Missing credential data")
        if auth[:32] != self.rp or auth[33:37] != b"\0" * 4:
            raise ValueError("App identity or counter mismatch")
        expected = b"appattestdevelop" if self.environment == "development" else b"appattest" + b"\0" * 7
        if auth[37:53] != expected or auth[53:55] != b"\0\x20" or auth[55:87] != key_id:
            raise ValueError("Environment or credential mismatch")
        # This fixed DER structure is SEQUENCE { [1] { OCTET STRING (32 bytes) } }.
        nonce = hashlib.sha256(auth + client_hash).digest()
        extension = leaf.extensions.get_extension_for_oid(x509.ObjectIdentifier("1.2.840.113635.100.8.2")).value.value
        if not hmac.compare_digest(extension, b"\x30\x24\xa1\x22\x04\x20" + nonce):
            raise ValueError("Challenge mismatch")
        stream = io.BytesIO(auth[87:])
        decoder = cbor2.CBORDecoder(stream)
        cose = decoder.decode()
        if (cose.get(1) != 2 or cose.get(3) != -7 or cose.get(-1) != 1
                or cose.get(-2) != point[1:33] or cose.get(-3) != point[33:]):
            raise ValueError("Credential public key mismatch")
        if auth[32] & 0x80:
            extensions = decoder.decode()
            category = extensions.get("apple_validation_category_01")
            if category is not None:
                if not isinstance(category, bytes) or len(category) != 4:
                    raise ValueError("Invalid validation category")
                allowed = {3, 5} if self.environment == "development" else {2, 4, 5}
                if int.from_bytes(category, "little") not in allowed:
                    raise ValueError("Unsupported distribution")
        if stream.read(1):
            raise ValueError("Trailing authenticator data")


class Enrollment:
    DEFAULT_MAX_DEVICES = 2500
    DEFAULT_DAILY_ENROLLMENTS = 200
    DEFAULT_HOURLY_CHALLENGES = 500

    def __init__(self, intake, verifier, *, adopt_legacy_development=False,
                 max_devices=DEFAULT_MAX_DEVICES, daily_enrollments=DEFAULT_DAILY_ENROLLMENTS,
                 hourly_challenges=DEFAULT_HOURLY_CHALLENGES):
        self.intake, self.verifier = intake, verifier
        self.max_devices = max_devices
        self.daily_enrollments = daily_enrollments
        self.hourly_challenges = hourly_challenges
        if adopt_legacy_development and (not isinstance(verifier, AppleVerifier) or verifier.environment != "development"):
            raise ValueError("Legacy adoption is development-only")
        with intake.db() as db:
            db.executescript('''
                CREATE TABLE IF NOT EXISTS feedback_challenges (
                    id TEXT PRIMARY KEY, nonce TEXT NOT NULL, created REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS feedback_devices (
                    key_id TEXT PRIMARY KEY, token_hash TEXT UNIQUE NOT NULL,
                    request_hash TEXT NOT NULL, created REAL NOT NULL, revoked INTEGER NOT NULL DEFAULT 0);
                CREATE TABLE IF NOT EXISTS feedback_limits (
                    bucket TEXT PRIMARY KEY, window INTEGER NOT NULL, count INTEGER NOT NULL);
                CREATE TABLE IF NOT EXISTS feedback_service_identity (
                    singleton INTEGER PRIMARY KEY CHECK(singleton=1),
                    app_id TEXT NOT NULL,
                    environment TEXT NOT NULL CHECK(environment IN ('development','production')));
            ''')
            if isinstance(verifier, AppleVerifier):
                # Tokens already in this DB bypass attestation on future requests.
                # Pin their authority before accepting either old or new credentials.
                db.execute("BEGIN IMMEDIATE")
                identity = db.execute("SELECT app_id,environment FROM feedback_service_identity WHERE singleton=1").fetchone()
                expected = (verifier.app_id, verifier.environment)
                if identity:
                    if tuple(identity) != expected:
                        raise ValueError("Feedback database belongs to another attestation environment or app")
                else:
                    occupied = (db.execute("SELECT COUNT(*) FROM feedback_devices").fetchone()[0]
                                or db.execute("SELECT COUNT(*) FROM reports").fetchone()[0])
                    if occupied and not (adopt_legacy_development and verifier.environment == "development"):
                        raise ValueError("Existing feedback database needs explicit development adoption; production needs fresh data")
                    db.execute("INSERT INTO feedback_service_identity VALUES(1,?,?)", expected)

    @staticmethod
    def budget(db, bucket, now, maximum, seconds=3600):
        window = int(now // seconds)
        row = db.execute("SELECT window,count FROM feedback_limits WHERE bucket=?", (bucket,)).fetchone()
        count = row[1] + 1 if row and row[0] == window else 1
        if count > maximum:
            raise OverflowError("Try later")
        # Preserve distinct window units (hourly vs daily) without altering the 3-column schema.
        hourly_cutoff = int((now - 86400) // 3600)
        daily_cutoff = int((now - 86400) // 86400)
        db.execute(
            "DELETE FROM feedback_limits WHERE (bucket='challenges' AND window<?) "
            "OR ((bucket IN ('enrollments','all-enrolled-reports') OR bucket LIKE 'reports:%') AND window<?)",
            (hourly_cutoff, daily_cutoff),
        )
        db.execute("INSERT OR REPLACE INTO feedback_limits VALUES(?,?,?)", (bucket, window, count))

    def challenge(self, now=None):
        now = time.time() if now is None else now
        identity, nonce = secrets.token_hex(16), base64.b64encode(secrets.token_bytes(32)).decode()
        with self.intake.db() as db:
            db.execute("BEGIN IMMEDIATE")
            self.budget(db, "challenges", now, self.hourly_challenges)
            db.execute("DELETE FROM feedback_challenges WHERE created<?", (now - 600,))
            db.execute("INSERT INTO feedback_challenges VALUES(?,?,?)", (identity, nonce, now))
        return {"id": identity, "nonce": nonce}

    def enroll(self, value, now=None):
        now = time.time() if now is None else now
        if not isinstance(value, dict) or set(value) != {"challengeID", "keyID", "token", "attestation"}:
            raise ValueError("Invalid enrollment")
        key = decode64(value["keyID"], 32)
        token = decode64(value["token"], 32)
        attestation = decode64(value["attestation"])
        challenge_id = value["challengeID"]
        if not isinstance(challenge_id, str) or len(challenge_id) != 32:
            raise ValueError("Invalid challenge")
        # Bind every requested credential to the attested key and a server nonce.
        digest = hashlib.sha256(attestation + key + token + challenge_id.encode()).hexdigest()
        token_hash = hashlib.sha256(value["token"].encode()).hexdigest()
        with self.intake.db() as db:
            row = db.execute("SELECT * FROM feedback_devices WHERE key_id=?", (value["keyID"],)).fetchone()
            if row:
                if row["revoked"] or not hmac.compare_digest(row["request_hash"], digest):
                    raise PermissionError("Enrollment denied")
                return {"status": "enrolled"}  # Lost response, including after expiry/restart.
            row = db.execute("SELECT * FROM feedback_challenges WHERE id=?", (challenge_id,)).fetchone()
            if not row or now - row["created"] > 600:
                raise TimeoutError("Challenge expired")
            nonce = decode64(row["nonce"], 32)
        self.verifier(attestation, key, hashlib.sha256(nonce + key + token).digest())
        with self.intake.db() as db:
            db.execute("BEGIN IMMEDIATE")
            # Recheck under the commit lock: concurrent retries must not consume twice.
            existing = db.execute("SELECT * FROM feedback_devices WHERE key_id=?", (value["keyID"],)).fetchone()
            if existing:
                if existing["revoked"] or not hmac.compare_digest(existing["request_hash"], digest):
                    raise PermissionError("Enrollment denied")
                return {"status": "enrolled"}
            row = db.execute("SELECT created FROM feedback_challenges WHERE id=?", (challenge_id,)).fetchone()
            if not row or now - row[0] > 600:
                raise TimeoutError("Challenge expired")
            if db.execute("SELECT COUNT(*) FROM feedback_devices").fetchone()[0] >= self.max_devices:
                raise OverflowError("Enrollment capacity reached")
            self.budget(db, "enrollments", now, self.daily_enrollments, 86400)
            db.execute("INSERT INTO feedback_devices VALUES(?,?,?,?,0)", (value["keyID"], token_hash, digest, now))
            db.execute("DELETE FROM feedback_challenges WHERE id=?", (challenge_id,))
        return {"status": "enrolled"}

    def authorize(self, token_hash):
        with self.intake.db() as db:
            row = db.execute("SELECT key_id FROM feedback_devices WHERE token_hash=? AND revoked=0", (token_hash,)).fetchone()
        return "attest:" + row[0] if row else None

    def revoke(self, key_id):
        with self.intake.db() as db:
            db.execute("UPDATE feedback_devices SET revoked=1 WHERE key_id=?", (key_id,))
