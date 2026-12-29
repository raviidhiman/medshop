import os
import secrets
import threading

from pymongo import ASCENDING, MongoClient

MONGO_USERNAME = ""
MONGO_PASSWORD = ""
MONGO_CLUSTER  = ""
DB_NAME        = "medshop"

username  = ""
password  = ""
MONGO_URI = os.environ.get(
    "MONGO_URI",
    f"mongodb+srv://{username}:{password}@{MONGO_CLUSTER}/?retryWrites=true&w=majority&appName=medshop"
)

_client = None
_client_uri = None
_client_lock = threading.Lock()


def get_db():
    """Return the app database, reusing one MongoClient per process."""
    global _client, _client_uri
    if _client is None or _client_uri != MONGO_URI:
        with _client_lock:
            if _client is None or _client_uri != MONGO_URI:
                _client = MongoClient(MONGO_URI, serverSelectionTimeoutMS=10000)
                _client_uri = MONGO_URI
    return _client[DB_NAME]


def get_secret_key():
    """Signing key for sessions, CSRF tokens and OTP hashes.

    Uses the SECRET_KEY environment variable when set. Otherwise a random key
    is generated once and stored in MongoDB (collection `app_meta`) so it
    survives restarts and is shared between workers — never a hardcoded value.
    """
    env_key = os.environ.get("SECRET_KEY", "").strip()
    if env_key:
        return env_key
    try:
        db = get_db()
        doc = db.app_meta.find_one({"_id": "secret_key"})
        if doc and doc.get("value"):
            return doc["value"]
        generated = secrets.token_hex(32)
        db.app_meta.update_one({"_id": "secret_key"}, {"$setOnInsert": {"value": generated}}, upsert=True)
        doc = db.app_meta.find_one({"_id": "secret_key"})
        if doc and doc.get("value"):
            return doc["value"]
        return generated
    except Exception as exc:  # database unreachable at import time
        print(f"[warn] Could not load SECRET_KEY from the database ({exc}); using a temporary key.")
        return secrets.token_hex(32)


def init_db():
    """Create the indexes the app relies on. Safe to call on every start."""
    db = get_db()
    try:
        # One account per email address. Also guards against duplicate sign-ups.
        db.users.create_index("email", unique=True)
        # Every inventory query filters by owner.
        db.medicines.create_index([("user_id", ASCENDING), ("name", ASCENDING)])
        # One pending sign-up per email; documents vanish automatically after expiry.
        db.pending_registrations.create_index("email", unique=True)
        db.pending_registrations.create_index("expires_at", expireAfterSeconds=0)
        db.password_resets.create_index("email", unique=True)
        db.password_resets.create_index("expires_at", expireAfterSeconds=0)
    except Exception as exc:
        print(f"[warn] Index setup skipped: {exc}")
    print("MongoDB connected. Database ready.")
