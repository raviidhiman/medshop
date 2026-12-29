"""Security helpers for MedStock Pro accounts.

Kept dependency-light and framework-agnostic so every part can be unit tested:
password policy + hashing, OTP generation/hashing, CSRF tokens, a small
in-memory rate limiter, and Fernet encryption for saved Gmail app passwords.
"""
import base64
import hashlib
import hmac
import re
import secrets
import threading
import time
from datetime import datetime, timedelta, timezone

from werkzeug.security import check_password_hash, generate_password_hash

from database import get_secret_key

# ── Time helpers ─────────────────────────────────────────────────────────────
def utcnow():
    """Naive UTC timestamp (comparable, no tzinfo surprises with MongoDB)."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def iso(dt=None):
    return (dt or utcnow()).replace(microsecond=0).isoformat()


# ── Passwords ────────────────────────────────────────────────────────────────
COMMON_PASSWORDS = {
    "password", "password1", "password12", "password123", "password1234",
    "passw0rd", "p@ssw0rd", "p@ssword1", "12345678", "123456789", "1234567890",
    "qwerty123", "qwertyuiop", "qwerty12", "letmein1", "letmein123",
    "welcome1", "welcome123", "iloveyou1", "abc12345", "abcd1234", "admin123",
    "admin1234", "administrator", "changeme1", "medshop123", "medstock123",
    "medstockpro", "shop12345", "shopowner1", "pharmacy1", "pharmacy123",
}

EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+\-]+@[A-Za-z0-9\-]+(\.[A-Za-z0-9\-]+)+$")


def normalize_email(value):
    return (value or "").strip().lower()


def is_valid_email(email):
    if not email or len(email) > 254:
        return False
    local, _, domain = email.partition("@")
    if not local or len(local) > 64 or ".." in email:
        return False
    return bool(EMAIL_RE.fullmatch(email))


def password_problems(password, name="", email=""):
    """Return a list of human-readable problems; empty list means acceptable."""
    password = password or ""
    problems = []
    if len(password) < 8:
        problems.append("Password must be at least 8 characters long.")
    if len(password) > 128:
        problems.append("Password must be 128 characters or fewer.")
    if not (re.search(r"[a-z]", password) and re.search(r"[A-Z]", password) and re.search(r"\d", password)):
        problems.append("Password must include at least one uppercase letter, one lowercase letter and one number.")
    lowered = password.lower()
    if lowered in COMMON_PASSWORDS:
        problems.append("That password is too common. Choose something less predictable.")
    tokens = []
    if email:
        local = normalize_email(email).partition("@")[0]
        if len(local) >= 3:
            tokens.append(local)
    for part in re.split(r"[\s.'\-]+", (name or "").strip().lower()):
        if len(part) >= 3:
            tokens.append(part)
    if any(tok and tok in lowered for tok in tokens):
        problems.append("Password must not contain your name or email address.")
    return problems


def hash_password(password):
    return generate_password_hash(password)


def verify_password(password_hash, password):
    if not password_hash:
        return False
    try:
        return check_password_hash(password_hash, password or "")
    except (ValueError, TypeError):
        return False


# Kept as aliases so call sites read naturally.
check_password = verify_password


# ── OTP codes ────────────────────────────────────────────────────────────────
def generate_otp():
    return f"{secrets.randbelow(1_000_000):06d}"


def _otp_material(secret, purpose, email, otp):
    return f"medstock-otp:{purpose}:{normalize_email(email)}:{otp}".encode("utf-8")


def hash_otp(secret, purpose, email, otp):
    return hmac.new(str(secret).encode("utf-8"), _otp_material(secret, purpose, email, otp), hashlib.sha256).hexdigest()


def verify_otp(secret, purpose, email, otp, stored_hash):
    if not otp or not stored_hash:
        return False
    candidate = hash_otp(secret, purpose, email, otp)
    return hmac.compare_digest(candidate, str(stored_hash))


def otp_is_expired(expires_at, now=None):
    now = now or utcnow()
    if not expires_at:
        return True
    if isinstance(expires_at, str):
        try:
            expires_at = datetime.fromisoformat(expires_at)
        except ValueError:
            return True
    if expires_at.tzinfo is not None:
        expires_at = expires_at.replace(tzinfo=None)
    return expires_at < now


def otp_expiry(minutes=10):
    return utcnow() + timedelta(minutes=minutes)


# ── Rate limiting (per process) ──────────────────────────────────────────────
_limit_lock = threading.Lock()
_hits = {}


def rate_limit(bucket, limit, window_seconds):
    """Sliding-window limiter. Returns (allowed, retry_after_seconds)."""
    now = time.monotonic()
    with _limit_lock:
        if len(_hits) > 5000:
            _hits.clear()
        recent = [t for t in _hits.get(bucket, []) if now - t < window_seconds]
        if len(recent) >= limit:
            _hits[bucket] = recent
            retry = int(window_seconds - (now - recent[0])) + 1
            return False, max(1, retry)
        recent.append(now)
        _hits[bucket] = recent
        return True, 0


def reset_rate_limits():
    """Testing helper."""
    with _limit_lock:
        _hits.clear()


# ── Encryption for saved Gmail app passwords ─────────────────────────────────
def _fernet():
    from cryptography.fernet import Fernet  # imported lazily

    secret = str(get_secret_key())
    key = base64.urlsafe_b64encode(hashlib.sha256(("medstock-settings:" + secret).encode("utf-8")).digest())
    return Fernet(key)


def encrypt_secret(value):
    if not value:
        return ""
    try:
        return _fernet().encrypt(value.encode("utf-8")).decode("ascii")
    except Exception:
        return ""


def decrypt_secret(token):
    if not token:
        return ""
    try:
        return _fernet().decrypt(token.encode("ascii")).decode("utf-8")
    except Exception:
        return ""
