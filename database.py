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


def ensure_demo_account(db=None):
    """Create or refresh the optional demo admin account (off unless configured).

    Set DEMO_ADMIN_PASSWORD (and optionally DEMO_ADMIN_EMAIL, default
    admin@medstock.local) to enable a ready-to-use verified account. When the
    variables are missing no demo account exists and the old hardcoded
    admin/admin123 login stays disabled.

    The demo account never claims existing medicines on its own — point
    LEGACY_OWNER_EMAIL at its address if you want it to receive the legacy ledger.
    """
    from datetime import datetime, timezone

    from werkzeug.security import check_password_hash, generate_password_hash

    password = (os.environ.get("DEMO_ADMIN_PASSWORD") or "").strip()
    if not password:
        return None
    email = (os.environ.get("DEMO_ADMIN_EMAIL") or "admin@medstock.local").strip().lower()
    name = (os.environ.get("DEMO_ADMIN_NAME") or "Demo Admin").strip() or "Demo Admin"
    db = db if db is not None else get_db()
    now = datetime.now(timezone.utc).replace(tzinfo=None).isoformat(timespec="seconds")

    user = db.users.find_one({"email": email})
    if user:
        update = {"email_verified": True, "demo_account": True, "updated_at": now}
        if not check_password_hash(user.get("password_hash", ""), password):
            update.update({
                "password_hash": generate_password_hash(password),
                "password_changed_at": now,
                "failed_logins": 0,
                "locked_until": None,
            })
            db.users.update_one({"_id": user["_id"]}, {"$set": update, "$inc": {"session_ver": 1}})
        else:
            db.users.update_one({"_id": user["_id"]}, {"$set": update})
            if user.get("locked_until") or user.get("failed_logins"):
                db.users.update_one({"_id": user["_id"]}, {"$set": {"failed_logins": 0, "locked_until": None}})
        user = db.users.find_one({"_id": user["_id"]})
    else:
        doc = {
            "name": name, "email": email, "password_hash": generate_password_hash(password),
            "email_verified": True, "demo_account": True, "created_at": now, "updated_at": now,
            "last_login_at": None, "failed_logins": 0, "locked_until": None,
            "session_ver": 1, "password_changed_at": now,
        }
        result = db.users.insert_one(doc)
        doc["_id"] = result.inserted_id
        user = doc

    owner_email = (os.environ.get("LEGACY_OWNER_EMAIL") or "").strip().lower()
    if owner_email == email:
        try:
            db.medicines.update_many({"user_id": {"$exists": False}}, {"$set": {"user_id": user["_id"]}})
        except Exception as exc:
            print(f"[warn] Legacy medicines not moved to the demo account: {exc}")
    return user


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
    try:
        if ensure_demo_account(db):
            print("Demo admin account is enabled (DEMO_ADMIN_PASSWORD is set).")
    except Exception as exc:
        print(f"[warn] Demo admin account could not be prepared: {exc}")
    print("MongoDB connected. Database ready.")
