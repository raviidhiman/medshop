# MedStock Pro (MedShop)

A pharmacy inventory web app. It tracks medicines, shows what is expired, expiring soon, low or out of stock, and sends an automatic daily email alert so nothing goes unnoticed.

**Stack:** Python · Flask · MongoDB Atlas (PyMongo) · Jinja2 templates · SMTP (Gmail)

---

## Features

- **Self-service accounts:** anyone can create an account from the sign-in page by confirming their email with a 6-digit one-time code (OTP)
- **Password reset by email code** if a password is forgotten
- **Private inventory per account:** every user sees and edits only their own medicines
- **Login-protected dashboard** with live counts: total, in stock, low stock, expired
- **Medicine management (CRUD):** add, edit, delete, with server-side validation
- **Search and filters:** search by name or manufacturer; filter by *low stock*, *expired* or *expiring within 30 days*
- **Live search API:** `GET /api/search?q=...` returns JSON
- **Email alerts:** a styled HTML email listing out-of-stock, expired, low-stock and expiring-soon medicines
- **Automatic daily alert** sent by a background scheduler at a configurable time per account
- **Settings page** to configure the Gmail sender, recipient, alert time and change the account password
- **Responsive apothecary-ledger UI:** pine sidebar, chalk-paper ledger figures, inline line icons, tables on desktop and cards on mobile (`static/medstock.css`, `static/medstock.js`, `templates/_icons.html`)

---

## Architecture

```
                    ┌──────────────────────────┐
   Browser  ──────► │  app.py (Flask routes)   │ ──────►  MongoDB Atlas
                    └───────┬──────────────────┘   users, pending_registrations,
                            │                      password_resets, medicines, app_meta
              ┌─────────────┼─────────────┐
              ▼             ▼             ▼
      security.py     notifier.py    scheduler.py
      - password hash - alerts        - background thread
      - OTP + CSRF    - emails (OTP   - checks every 60s
      - rate limits     + digests)    - per account, once per day
      - Fernet        - Gmail SMTP
```

| File | Responsibility |
|---|---|
| `app.py` | Routes, authentication, CSRF + security headers, CRUD, search, dashboard, settings |
| `database.py` | MongoDB connection (`get_db`), secret key (`get_secret_key`), indexes (`init_db`) |
| `security.py` | Password policy + hashing, OTP generation/HMAC, CSRF/rate-limit helpers, Gmail-password encryption |
| `notifier.py` | Finds items needing attention, builds and sends verification / reset / alert emails |
| `scheduler.py` | Daily alert thread; loops over verified accounts and sends once per day per account |
| `templates/` | Jinja2 pages: `auth_base`, `login`, `register`, `verify_otp`, `forgot_password`, `reset_password`, `base`, `dashboard`, `medicines`, `add_medicine`, `settings`, `error`, plus `_icons.html`, `_flash.html` |
| `static/medstock.css` | All UI styling — colours, typography, layout, responsive rules |
| `static/medstock.js` | Sidebar, confirmation prompts and live search (works under a strict CSP) |
| `Procfile` / `render.yaml` | Start command and Render Blueprint for hosting (`python app.py`) |

### Data model

**`users`** (one document per account)

| Field | Type | Notes |
|---|---|---|
| `name` | string | |
| `email` | string | normalised lowercase, unique index |
| `password_hash` | string | Werkzeug scrypt hash — plain passwords are never stored |
| `email_verified` | bool | true only after the OTP step |
| `failed_logins` / `locked_until` | int / datetime | temporary lockout after repeated failures |
| `session_ver` | int | bumped on password change/reset to sign out other devices |
| `password_changed_at`, `created_at`, `updated_at`, `last_login_at` | ISO datetime string | |
| `alert_settings` | object | recipient, alert hour/minute, last alert date, optional sender and encrypted app password |

**`pending_registrations`** (unverified sign-ups): email, name, pre-hashed password, HMAC of the OTP, expiry, attempt count, sent time. An OTP document is removed after verification, after 5 wrong tries, or automatically by a TTL index.

**`password_resets`**: same shape for the forgot-password flow.

**`medicines`** (each row is owned by exactly one account)

| Field | Type | Notes |
|---|---|---|
| `user_id` | ObjectId | owner; every query filters on it |
| `name` | string | required |
| `manufacturer` | string | |
| `category` | string | |
| `price` | float | in ₹ |
| `quantity` | int | units in stock |
| `expiry_date` | string | ISO format `YYYY-MM-DD` |
| `description` | string | |
| `created_at` / `updated_at` | ISO datetime string | |

**`app_meta`**: stores an automatically generated `SECRET_KEY` when the environment variable is not set.

---

## How it works

**Stock and expiry rules**

- *Low stock:* quantity ≤ 10
- *Out of stock:* quantity = 0
- *Expired:* `expiry_date` is before today
- *Expiring soon:* expires within the next 30 days

Dates are stored as ISO strings, so range checks in MongoDB are simple string comparisons (`$lt`, `$gte`, `$lte`).

**Registration and sign-in**

1. On `/register` the user enters name, email and a password (at least 8 characters with upper/lower case and a number, not their name/email, not a common password).
2. No account is created yet. The server stores a pending record with a hashed password and emails a 6-digit code that expires in 10 minutes.
3. On `/verify-otp` the correct code creates the verified account and signs the user in. A wrong code can be tried 5 times; after that the pending sign-up is cancelled. A new code can be requested after 60 seconds.
4. `/login` accepts email + password. After 5 wrong passwords the account is locked for 15 minutes (or until the password is reset by email code).
5. `/forgot-password` emails a reset code; `/reset-password` verifies it and sets a new password. The page shows the same message whether or not the email exists.

**Existing data:** medicines saved before accounts existed have no `user_id`. The first verified account claims them automatically (or set `LEGACY_OWNER_EMAIL` to choose which email should receive them). Accounts created after that start with an empty inventory.

**Security measures**

- Passwords hashed with Werkzeug scrypt; password policy checked on registration, reset and change
- OTPs are random 6-digit codes, stored only as an HMAC (never in plain text), expire after 10 minutes, allow 5 attempts and a 60-second resend gap
- CSRF token required on every POST form and verified with a constant-time comparison
- Session cookie is `HttpOnly`, `SameSite=Lax`, and `Secure` when `SESSION_COOKIE_SECURE=1` or on Render; sessions last 7 days
- Changing or resetting a password increments `session_ver` and signs out every other device
- Account lockout after 5 failed logins; in-memory rate limits on login, registration, OTP, reset and password-change attempts
- Generic error messages do not reveal whether an email address or medicine exists, and login timing is equalised for unknown emails
- Strict Content Security Policy (no inline scripts), `X-Frame-Options: DENY`, `nosniff`, referrer and permissions policies, HSTS on HTTPS, `Cache-Control: no-store` on pages
- Saved Gmail app passwords are encrypted at rest with Fernet (key derived from `SECRET_KEY`)
- All inventory queries, edits and deletes are scoped to the signed-in account

**Alert flow**

1. `scheduler.py` starts a daemon thread when the app launches.
2. Every 60 seconds it loops over verified accounts and checks whether each account's alert time has arrived and whether an email was already sent today.
3. When it is time, `notifier.get_alerts(db, user_id)` runs four queries for that account and groups the results.
4. If anything needs attention, `send_alert_email()` sends a plain-text and HTML email through Gmail SMTP over SSL (port 465), using the account's sender or the server sender (`GMAIL_ADDRESS` / `GMAIL_PASSWORD`).

---

## Getting started

### Prerequisites
- Python 3.9+ (`cryptography` is installed from `requirements.txt`)
- A MongoDB Atlas cluster (free tier works)
- A Gmail account with an [App Password](https://support.google.com/accounts/answer/185833) — required for verification/reset codes and as the default alert sender

### Install and run

```bash
git clone <your-repo-url>
cd medshop-main
pip install -r requirements.txt

# set your connection string (Windows: use `set` instead of `export`)
export MONGO_URI="mongodb+srv://<user>:<password>@<cluster>.mongodb.net/?retryWrites=true&w=majority"
export GMAIL_ADDRESS="yourshop@gmail.com"
export GMAIL_PASSWORD="your 16-character app password"

python app.py
```

Open http://localhost:5000 and choose **Create an account**.

### Environment variables

| Variable | Required | Purpose |
|---|---|---|
| `MONGO_URI` | Yes | MongoDB Atlas connection string |
| `GMAIL_ADDRESS` | Yes, for OTP + default alerts | Server sender Gmail address |
| `GMAIL_PASSWORD` | Yes, for OTP + default alerts | Gmail App Password for that address |
| `SECRET_KEY` | Recommended | Signs sessions, CSRF tokens, OTP hashes and encrypts saved sender passwords. If unset, one is generated and stored in the database. |
| `SESSION_COOKIE_SECURE` | No | `1` to mark the session cookie Secure (automatic on Render) |
| `NOTIFY_EMAIL` | No | Fallback recipient (otherwise each account's own email is used) |
| `ALERT_HOUR` / `ALERT_MINUTE` | No | Default daily alert time for new accounts (default 09:00) |
| `LEGACY_OWNER_EMAIL` | No | Account that should receive medicines saved before accounts existed |
| `DEMO_ADMIN_EMAIL` | No | Email for the optional demo admin, default `admin@medstock.local` |
| `DEMO_ADMIN_PASSWORD` | No | **Enables the demo admin only when set.** Leave empty to keep it off. |
| `DEMO_ADMIN_NAME` | No | Display name for the demo admin, default `Demo Admin` |
| `PORT` | No | Server port (default 5000) |

### Optional demo admin (dummy credentials)

The old hardcoded `admin / admin123` login stays disabled. To get a ready-to-use dummy account again, set these on the host (or before `python app.py`):

```bash
DEMO_ADMIN_EMAIL=admin@medstock.local   # default if omitted
DEMO_ADMIN_PASSWORD=admin123            # any password you choose; enables the account
```

On startup the app creates (or refreshes) that verified account, so you can sign in at `/login` with `admin@medstock.local` / `admin123` without needing an OTP email. Notes:

- Only enabled when `DEMO_ADMIN_PASSWORD` is non-empty; with it unset no demo account exists.
- The demo account starts with an empty inventory and does **not** take over existing medicines. To hand it the pre-account ledger too, set `LEGACY_OWNER_EMAIL=admin@medstock.local`.
- Because the credentials are shared and simple, use it for testing/demo only, and unset `DEMO_ADMIN_PASSWORD` (and delete that user in MongoDB) before real use.

Email sender, recipient and alert time can be changed per account on the **Email & account settings** page. Verification and reset codes are always sent from the server sender, so `GMAIL_ADDRESS` / `GMAIL_PASSWORD` must be set for registration to work.

---

## Routes

| Route | Method | Description |
|---|---|---|
| `/login` | GET, POST | Sign in with email and password |
| `/logout` | POST | Sign out (CSRF-protected; GET returns 405) |
| `/register` | GET, POST | Create an account and send a verification code |
| `/verify-otp` | GET, POST | Enter the code to finish creating the account |
| `/resend-otp` | POST | Send a new verification code |
| `/forgot-password` | GET, POST | Request a password reset code |
| `/reset-password` | GET, POST | Enter the reset code and choose a new password |
| `/` | GET | Dashboard (signed in) |
| `/medicines` | GET | List with `?search=` and `?filter=low\|expired\|expiring` |
| `/medicines/add` | GET, POST | Add a medicine |
| `/medicines/edit/<id>` | GET, POST | Edit a medicine |
| `/medicines/delete/<id>` | POST | Delete a medicine |
| `/api/search?q=` | GET | JSON search results for the signed-in account |
| `/send-alert` | POST | Send the alert email now |
| `/settings` | GET, POST | Configure email and alert time |
| `/account/password` | POST | Change the account password |
| `/healthz` | GET | Health check |

---

## Design decisions

- **Flask with server-side templates:** the app is small, so a full front-end framework was unnecessary.
- **MongoDB:** each medicine is an independent document and no joins are needed.
- **Own OTP + CSRF helpers instead of an auth library:** keeps dependencies small and every check is visible in `security.py` and `app.py`.
- **Inline scripts removed:** the CSP forbids inline JavaScript, so confirmation prompts and live search live in `static/medstock.js`.
- **Custom scheduler thread:** no extra dependency, and the per-account "last sent" date prevents duplicate emails.
- **Two email parts (plain text and HTML):** works in every email client.

---

## Known limitations and next steps

These are deliberate scope limits for this version, and the first things I would improve:

- **No email change or account deletion** yet, and no "remember me" option.
- **Rate limits are per process and in memory:** they reset on restart and are not shared between multiple workers. For multiple workers, move them to Redis or a MongoDB collection.
- **Scheduler in production:** the thread runs once per worker, so with several workers it could send duplicates. Next: a cron job, or a shared lock.
- **No pagination** on the medicines list.
- **No automated test suite in the repo:** the app was checked locally with browser-driven flows and unit checks during development.

---

## Author

**Ravi Dhiman**
