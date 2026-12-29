import functools
import hmac
import os
import re
import secrets
from datetime import date, datetime, timedelta

from bson import ObjectId
from bson.errors import InvalidId
from flask import Flask, abort, flash, g, jsonify, redirect, render_template, request, session, url_for
from pymongo.errors import DuplicateKeyError
from werkzeug.middleware.proxy_fix import ProxyFix

import notifier
from database import get_db, get_secret_key, init_db
from scheduler import start_scheduler
from security import (
    encrypt_secret, generate_otp, hash_otp, hash_password, is_valid_email,
    iso, normalize_email, otp_expiry, otp_is_expired, password_problems,
    rate_limit, utcnow, verify_otp as verify_otp_code, verify_password,
)

app = Flask(__name__)
# Render (and most hosts) terminate TLS at one proxy in front of the app.
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)

LOW_STOCK_THRESHOLD = 10
OTP_TTL_MINUTES = 10
OTP_RESEND_SECONDS = 60
OTP_MAX_ATTEMPTS = 5
MAX_LOGIN_FAILURES = 5
LOCKOUT_MINUTES = 15
SESSION_DAYS = 7
SEARCH_MAX_LENGTH = 80

DEFAULT_ALERT_HOUR = int(os.environ.get('ALERT_HOUR', 9) or 9)
DEFAULT_ALERT_MINUTE = int(os.environ.get('ALERT_MINUTE', 0) or 0)


def _env_flag(name, default=False):
    value = os.environ.get(name)
    if value is None:
        return default
    return value.strip().lower() not in ('', '0', 'false', 'no', 'off')


app.secret_key = get_secret_key()
app.config.update(
    SESSION_COOKIE_NAME='medstock_session',
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE='Lax',
    SESSION_COOKIE_SECURE=_env_flag('SESSION_COOKIE_SECURE', default=bool(os.environ.get('RENDER'))),
    PERMANENT_SESSION_LIFETIME=timedelta(days=SESSION_DAYS),
    MAX_CONTENT_LENGTH=1024 * 1024,  # 1 MB is plenty for these forms
)

# Used to keep login timing similar whether or not the email exists.
_DUMMY_PASSWORD_HASH = hash_password('medstock-timing-equalizer')


# ── Request lifecycle ────────────────────────────────────────────────────────
def csrf_token():
    token = session.get('csrf_token')
    if not token:
        token = secrets.token_urlsafe(32)
        session['csrf_token'] = token
    return token


@app.context_processor
def inject_helpers():
    return {'csrf_token': csrf_token}


@app.before_request
def before_request():
    g.user = None
    if request.method == 'POST':
        sent = str(request.form.get('csrf_token', ''))
        expected = str(session.get('csrf_token', ''))
        if not expected or not sent or not hmac.compare_digest(sent, expected):
            abort(400, description='Your session expired or the form could not be verified. Go back, refresh the page and try again.')
    if session.get('logged_in') and session.get('user_id'):
        try:
            user_oid = ObjectId(session['user_id'])
        except (InvalidId, TypeError):
            session.clear()
            return
        user = get_db().users.find_one({'_id': user_oid})
        # A session is valid only while the account exists and its session
        # version matches — changing or resetting the password bumps the version
        # and signs every other device out.
        if user and user.get('email_verified') and session.get('sv') == user.get('session_ver', 1):
            g.user = user
        else:
            session.clear()


@app.after_request
def security_headers(response):
    response.headers.setdefault('X-Content-Type-Options', 'nosniff')
    response.headers.setdefault('X-Frame-Options', 'DENY')
    response.headers.setdefault('Referrer-Policy', 'strict-origin-when-cross-origin')
    response.headers.setdefault('Permissions-Policy', 'camera=(), microphone=(), geolocation=()')
    response.headers.setdefault(
        'Content-Security-Policy',
        "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
        "font-src 'self' https://fonts.gstatic.com; img-src 'self' data:; form-action 'self'; "
        "frame-ancestors 'none'; base-uri 'self'",
    )
    if request.is_secure:
        response.headers.setdefault('Strict-Transport-Security', 'max-age=15552000; includeSubDomains')
    if not request.path.startswith('/static/'):
        response.headers.setdefault('Cache-Control', 'no-store')
    return response


@app.errorhandler(400)
def handle_400(e):
    message = getattr(e, 'description', '') or 'Please go back, refresh the page and try again.'
    return render_template('error.html', code=400, title='That request could not be verified', message=message), 400


@app.errorhandler(404)
def handle_404(e):
    return render_template('error.html', code=404, title='Page not found',
                           message='The page you were looking for does not exist or has moved.'), 404


@app.errorhandler(405)
def handle_405(e):
    return render_template('error.html', code=405, title='That action is not available here',
                           message='Go back to the previous page and try again from there.'), 405


@app.errorhandler(500)
def handle_500(e):
    app.logger.exception('Unhandled server error')
    return render_template('error.html', code=500, title='Something went wrong',
                           message='An unexpected error occurred on our side. Please try again in a moment.'), 500


# ── Auth helpers ─────────────────────────────────────────────────────────────
def login_required(f):
    @functools.wraps(f)
    def decorated(*args, **kwargs):
        if not g.get('user'):
            return redirect(url_for('login'))
        return f(*args, **kwargs)
    return decorated


def client_ip():
    return (request.remote_addr or 'unknown')[:64]


def _too_many(retry_seconds, what='attempts'):
    minutes = max(1, (int(retry_seconds) + 59) // 60)
    flash(f'Too many {what} from this device. Please wait about {minutes} minute{"s" if minutes != 1 else ""} and try again.', 'error')


def _sign_in(user):
    """Start a fresh session for a verified user (old session data is dropped)."""
    session.clear()
    session.permanent = True
    session['logged_in'] = True
    session['user_id'] = str(user['_id'])
    session['sv'] = user.get('session_ver', 1)


def _otp_state(now):
    return {
        'otp_expires_at': otp_expiry(OTP_TTL_MINUTES),
        'expires_at': now + timedelta(minutes=OTP_TTL_MINUTES + 5),  # TTL cleanup
        'sent_at': now,
        'attempts': 0,
    }


def _claim_legacy_medicines(db, user):
    """Move medicines saved before accounts existed into the first account.

    The old single-user version stored medicines without an owner. They stay
    untouched until the shop owner creates the first verified account (or the
    account named in LEGACY_OWNER_EMAIL, when that variable is set).
    """
    owner_email = (os.environ.get('LEGACY_OWNER_EMAIL') or '').strip().lower()
    if owner_email and owner_email != user['email']:
        return 0
    if db.medicines.count_documents({'user_id': {'$exists': False}}) == 0:
        return 0
    if not owner_email:
        earlier = db.users.count_documents({'email_verified': True, '_id': {'$ne': user['_id']}})
        if earlier > 0:
            return 0
    result = db.medicines.update_many({'user_id': {'$exists': False}}, {'$set': {'user_id': user['_id']}})
    return result.modified_count


# ── Sign in / sign out ───────────────────────────────────────────────────────
@app.route('/login', methods=['GET', 'POST'])
def login():
    if g.get('user'):
        return redirect(url_for('dashboard'))
    email_value = ''
    if request.method == 'POST':
        email_value = normalize_email(request.form.get('email', ''))
        password = request.form.get('password', '')
        allowed, retry = rate_limit(f'login-ip:{client_ip()}', 60, 600)
        if not allowed:
            _too_many(retry, 'sign-in attempts')
            return render_template('login.html', email=email_value), 429
        allowed, retry = rate_limit(f'login-pair:{client_ip()}:{email_value[:120]}', 12, 600)
        if not allowed:
            _too_many(retry, 'sign-in attempts')
            return render_template('login.html', email=email_value), 429

        db = get_db()
        user = db.users.find_one({'email': email_value}) if is_valid_email(email_value) else None
        if not user:
            verify_password(_DUMMY_PASSWORD_HASH, password)  # equalise response time
            flash('Invalid email or password. Check the details and try again.', 'error')
            return render_template('login.html', email=email_value), 401

        now = utcnow()
        locked_until = user.get('locked_until')
        if locked_until and not otp_is_expired(locked_until, now):
            minutes = max(1, int((locked_until - now).total_seconds() // 60) + 1)
            flash(f'This account is temporarily locked after too many failed attempts. Try again in about {minutes} minute{"s" if minutes != 1 else ""}, or reset your password.', 'error')
            return render_template('login.html', email=email_value), 423
        if locked_until:
            db.users.update_one({'_id': user['_id']}, {'$set': {'failed_logins': 0, 'locked_until': None}})
            user['failed_logins'] = 0

        if not verify_password(user.get('password_hash', ''), password):
            failures = int(user.get('failed_logins', 0)) + 1
            if failures >= MAX_LOGIN_FAILURES:
                db.users.update_one({'_id': user['_id']}, {'$set': {
                    'failed_logins': 0, 'locked_until': now + timedelta(minutes=LOCKOUT_MINUTES)}})
                flash(f'Too many failed attempts. This account is locked for {LOCKOUT_MINUTES} minutes.', 'error')
            else:
                db.users.update_one({'_id': user['_id']}, {'$set': {'failed_logins': failures}})
                flash('Invalid email or password. Check the details and try again.', 'error')
            return render_template('login.html', email=email_value), 401

        if not user.get('email_verified'):
            flash('This account is not verified yet. Please register again to get a new code.', 'error')
            return render_template('login.html', email=email_value), 403

        db.users.update_one({'_id': user['_id']}, {'$set': {
            'failed_logins': 0, 'locked_until': None, 'last_login_at': iso(now)}})
        _sign_in(user)
        flash(f'Welcome back, {user.get("name", "there")}.', 'success')
        return redirect(url_for('dashboard'))
    return render_template('login.html', email=email_value)


@app.route('/logout', methods=['POST'])
def logout():
    session.clear()
    flash('You have been signed out.', 'success')
    return redirect(url_for('login'))


# ── Registration with email OTP ──────────────────────────────────────────────
@app.route('/register', methods=['GET', 'POST'])
def register():
    if g.get('user'):
        return redirect(url_for('dashboard'))
    form = {'name': '', 'email': ''}
    if request.method == 'POST':
        name = re.sub(r'\s+', ' ', request.form.get('name', '')).strip()
        email = normalize_email(request.form.get('email', ''))
        password = request.form.get('password', '')
        confirm = request.form.get('confirm_password', '')
        form.update(name=name, email=email)

        allowed, retry = rate_limit(f'register:{client_ip()}', 10, 3600)
        if not allowed:
            _too_many(retry, 'registration attempts')
            return render_template('register.html', form=form), 429

        errors = []
        if len(name) < 2 or len(name) > 80:
            errors.append('Enter your full name (2 to 80 characters).')
        if not is_valid_email(email):
            errors.append('Enter a valid email address.')
        errors.extend(password_problems(password, name=name, email=email))
        if password != confirm:
            errors.append('The two passwords do not match.')
        if errors:
            for e in errors:
                flash(e, 'error')
            return render_template('register.html', form=form)

        db = get_db()
        if db.users.find_one({'email': email}):
            flash('An account with this email already exists. Sign in instead, or reset your password if you have forgotten it.', 'error')
            return render_template('register.html', form=form), 409
        if not notifier.server_mail():
            flash('Email verification is unavailable right now because the server mail sender is not configured. Please try again later.', 'error')
            return render_template('register.html', form=form), 503

        now = utcnow()
        existing = db.pending_registrations.find_one({'email': email})
        if existing and existing.get('name') == name and not otp_is_expired(existing.get('sent_at'), now) \
                and (now - existing['sent_at']).total_seconds() < OTP_RESEND_SECONDS:
            session['pending_email'] = email
            flash(f'A verification code was already sent to {email} a moment ago. Enter it below, or request a new one shortly.', 'success')
            return redirect(url_for('verify_otp'))

        otp = generate_otp()
        result = notifier.send_otp_email(email, name, otp, 'verify', ttl_minutes=OTP_TTL_MINUTES)
        if not result['sent']:
            flash(result['message'], 'error')
            return render_template('register.html', form=form), 502

        secret = app.secret_key if isinstance(app.secret_key, str) else app.secret_key.decode()
        db.pending_registrations.update_one({'email': email}, {'$set': {
            'email': email, 'name': name, 'password_hash': hash_password(password),
            'otp_hash': hash_otp(secret, 'verify', email, otp), **_otp_state(now),
        }}, upsert=True)
        session['pending_email'] = email
        flash(f'We sent a 6-digit code to {email}. Enter it below to finish creating your account. It expires in {OTP_TTL_MINUTES} minutes.', 'success')
        return redirect(url_for('verify_otp'))
    return render_template('register.html', form=form)


@app.route('/verify-otp', methods=['GET', 'POST'])
def verify_otp():
    if g.get('user'):
        return redirect(url_for('dashboard'))
    email = normalize_email(session.get('pending_email', ''))
    if not email:
        flash('Enter your details to create an account first.', 'error')
        return redirect(url_for('register'))
    db = get_db()
    pending = db.pending_registrations.find_one({'email': email})
    if not pending:
        session.pop('pending_email', None)
        flash('That verification request has expired. Please create your account again.', 'error')
        return redirect(url_for('register'))

    if request.method == 'POST':
        allowed, retry = rate_limit(f'verify-ip:{client_ip()}', 30, 900)
        if not allowed:
            _too_many(retry, 'code attempts')
            return render_template('verify_otp.html', email=email), 429
        otp = re.sub(r'\s+', '', request.form.get('otp', ''))
        now = utcnow()
        if otp_is_expired(pending.get('otp_expires_at'), now):
            flash('That code has expired. Request a new code to continue.', 'error')
            return render_template('verify_otp.html', email=email), 400
        if int(pending.get('attempts', 0)) >= OTP_MAX_ATTEMPTS:
            db.pending_registrations.delete_one({'email': email})
            session.pop('pending_email', None)
            flash('Too many incorrect codes. For your security this sign-up was cancelled — please register again.', 'error')
            return redirect(url_for('register'))

        secret = app.secret_key if isinstance(app.secret_key, str) else app.secret_key.decode()
        if not re.fullmatch(r'\d{6}', otp) or not verify_otp_code(secret, 'verify', email, otp, pending.get('otp_hash', '')):
            db.pending_registrations.update_one({'email': email}, {'$inc': {'attempts': 1}})
            left = OTP_MAX_ATTEMPTS - (int(pending.get('attempts', 0)) + 1)
            if left > 0:
                flash(f'That code is not correct. {left} attempt{"s" if left != 1 else ""} left.', 'error')
            else:
                flash('That code is not correct. You can request a new code below.', 'error')
            return render_template('verify_otp.html', email=email), 400

        # Code is correct — create the verified account.
        now_iso = iso(now)
        new_user = {
            'name': pending['name'], 'email': email, 'password_hash': pending['password_hash'],
            'email_verified': True, 'created_at': now_iso, 'updated_at': now_iso,
            'last_login_at': now_iso, 'failed_logins': 0, 'locked_until': None,
            'session_ver': 1, 'password_changed_at': now_iso,
        }
        try:
            inserted = db.users.insert_one(new_user)
        except DuplicateKeyError:
            db.pending_registrations.delete_one({'email': email})
            session.pop('pending_email', None)
            flash('An account with this email already exists. Sign in instead.', 'error')
            return redirect(url_for('login'))
        db.pending_registrations.delete_one({'email': email})
        new_user['_id'] = inserted.inserted_id
        claimed = _claim_legacy_medicines(db, new_user)
        _sign_in(new_user)
        flash(f'Welcome, {new_user["name"]}. Your email is verified and your account is ready.', 'success')
        if claimed:
            flash(f'{claimed} medicine{"s" if claimed != 1 else ""} already in the ledger {"were" if claimed != 1 else "was"} moved into your inventory.', 'success')
        return redirect(url_for('dashboard'))

    return render_template('verify_otp.html', email=email)


@app.route('/resend-otp', methods=['POST'])
def resend_otp():
    email = normalize_email(session.get('pending_email', ''))
    if not email:
        flash('Enter your details to create an account first.', 'error')
        return redirect(url_for('register'))
    allowed, retry = rate_limit(f'resend-ip:{client_ip()}', 10, 3600)
    if not allowed:
        _too_many(retry, 'code requests')
        return redirect(url_for('verify_otp'))
    db = get_db()
    pending = db.pending_registrations.find_one({'email': email})
    if not pending:
        session.pop('pending_email', None)
        flash('That verification request has expired. Please create your account again.', 'error')
        return redirect(url_for('register'))
    now = utcnow()
    wait = OTP_RESEND_SECONDS - int((now - pending.get('sent_at', now)).total_seconds())
    if wait > 0:
        flash(f'A code was sent a moment ago. Please wait {wait} second{"s" if wait != 1 else ""} before requesting another.', 'error')
        return redirect(url_for('verify_otp'))
    if not notifier.server_mail():
        flash('Email delivery is not configured on this server right now. Please try again later.', 'error')
        return redirect(url_for('verify_otp'))
    otp = generate_otp()
    result = notifier.send_otp_email(email, pending.get('name', 'there'), otp, 'verify', ttl_minutes=OTP_TTL_MINUTES)
    if not result['sent']:
        flash(result['message'], 'error')
        return redirect(url_for('verify_otp'))
    secret = app.secret_key if isinstance(app.secret_key, str) else app.secret_key.decode()
    db.pending_registrations.update_one({'email': email}, {'$set': {
        'otp_hash': hash_otp(secret, 'verify', email, otp), **_otp_state(now)}})
    flash(f'A new 6-digit code was sent to {email}. It expires in {OTP_TTL_MINUTES} minutes.', 'success')
    return redirect(url_for('verify_otp'))


# ── Password reset with email OTP ────────────────────────────────────────────
@app.route('/forgot-password', methods=['GET', 'POST'])
def forgot_password():
    if g.get('user'):
        return redirect(url_for('dashboard'))
    email_value = ''
    if request.method == 'POST':
        email_value = normalize_email(request.form.get('email', ''))
        allowed, retry = rate_limit(f'forgot:{client_ip()}', 8, 900)
        if not allowed:
            _too_many(retry, 'reset requests')
            return render_template('forgot_password.html', email=email_value), 429
        if not is_valid_email(email_value):
            flash('Enter the email address you registered with.', 'error')
            return render_template('forgot_password.html', email=email_value)
        db = get_db()
        user = db.users.find_one({'email': email_value, 'email_verified': True})
        # The response is identical whether or not the account exists, so this
        # page cannot be used to discover registered emails.
        session['reset_email'] = email_value
        if user and notifier.server_mail():
            existing = db.password_resets.find_one({'email': email_value})
            now = utcnow()
            wait = OTP_RESEND_SECONDS - int((now - existing.get('sent_at', now)).total_seconds()) if existing else 0
            if wait <= 0:
                otp = generate_otp()
                result = notifier.send_otp_email(email_value, user.get('name', 'there'), otp, 'reset', ttl_minutes=OTP_TTL_MINUTES)
                if result['sent']:
                    secret = app.secret_key if isinstance(app.secret_key, str) else app.secret_key.decode()
                    db.password_resets.update_one({'email': email_value}, {'$set': {
                        'email': email_value, 'otp_hash': hash_otp(secret, 'reset', email_value, otp), **_otp_state(now)}}, upsert=True)
                else:
                    app.logger.warning('Password reset email failed for %s: %s', notifier.mask_email(email_value), result['message'])
        flash(f'If an account exists for {email_value}, a 6-digit reset code is on its way. It expires in {OTP_TTL_MINUTES} minutes.', 'success')
        return redirect(url_for('reset_password'))
    return render_template('forgot_password.html', email=email_value)


@app.route('/reset-password', methods=['GET', 'POST'])
def reset_password():
    if g.get('user'):
        return redirect(url_for('dashboard'))
    email = normalize_email(session.get('reset_email', ''))
    if not email:
        flash('Request a reset code first.', 'error')
        return redirect(url_for('forgot_password'))
    db = get_db()
    if request.method == 'POST':
        allowed, retry = rate_limit(f'reset-ip:{client_ip()}', 20, 900)
        if not allowed:
            _too_many(retry, 'reset attempts')
            return render_template('reset_password.html', email=email), 429
        otp = re.sub(r'\s+', '', request.form.get('otp', ''))
        password = request.form.get('password', '')
        confirm = request.form.get('confirm_password', '')
        doc = db.password_resets.find_one({'email': email})
        now = utcnow()
        if not doc or otp_is_expired(doc.get('otp_expires_at'), now) or int(doc.get('attempts', 0)) >= OTP_MAX_ATTEMPTS:
            if doc:
                db.password_resets.delete_one({'email': email})
            session.pop('reset_email', None)
            flash('That reset code is no longer valid. Request a new code to try again.', 'error')
            return redirect(url_for('forgot_password'))
        secret = app.secret_key if isinstance(app.secret_key, str) else app.secret_key.decode()
        if not re.fullmatch(r'\d{6}', otp) or not verify_otp_code(secret, 'reset', email, otp, doc.get('otp_hash', '')):
            db.password_resets.update_one({'email': email}, {'$inc': {'attempts': 1}})
            left = OTP_MAX_ATTEMPTS - (int(doc.get('attempts', 0)) + 1)
            if left > 0:
                flash(f'That code is not correct. {left} attempt{"s" if left != 1 else ""} left.', 'error')
            else:
                flash('That code is not correct. Request a new code to try again.', 'error')
            return render_template('reset_password.html', email=email), 400

        problems = password_problems(password, email=email)
        if problems:
            for e in problems:
                flash(e, 'error')
            return render_template('reset_password.html', email=email), 400
        if password != confirm:
            flash('The two passwords do not match.', 'error')
            return render_template('reset_password.html', email=email), 400
        user = db.users.find_one({'email': email, 'email_verified': True})
        if not user:
            db.password_resets.delete_one({'email': email})
            session.pop('reset_email', None)
            flash('That reset code is no longer valid. Request a new code to try again.', 'error')
            return redirect(url_for('forgot_password'))
        if verify_password(user.get('password_hash', ''), password):
            flash('Choose a new password that is different from your current one.', 'error')
            return render_template('reset_password.html', email=email), 400

        db.users.update_one({'_id': user['_id']}, {
            '$set': {'password_hash': hash_password(password), 'password_changed_at': iso(now),
                     'updated_at': iso(now), 'failed_logins': 0, 'locked_until': None},
            '$inc': {'session_ver': 1},
        })
        db.password_resets.delete_one({'email': email})
        session.clear()
        flash('Your password has been updated. Sign in with your new password.', 'success')
        return redirect(url_for('login'))
    return render_template('reset_password.html', email=email)


# ── Dashboard ────────────────────────────────────────────────────────────────
@app.route('/')
@login_required
def dashboard():
    db        = get_db()
    col       = db.medicines
    owner     = {'user_id': g.user['_id']}
    today     = date.today().isoformat()
    total     = col.count_documents(owner)
    low_stock = col.count_documents({**owner, 'quantity': {'$lte': LOW_STOCK_THRESHOLD}})
    expired   = col.count_documents({**owner, 'expiry_date': {'$lt': today}})
    in_stock  = col.count_documents({**owner, 'quantity': {'$gt': LOW_STOCK_THRESHOLD}})
    recent    = list(col.find(owner).sort('created_at', -1).limit(5))
    low_items = list(col.find({**owner, 'quantity': {'$lte': LOW_STOCK_THRESHOLD}}).sort('quantity', 1).limit(5))
    alerts    = notifier.get_alerts(db, g.user['_id'])
    return render_template('dashboard.html',
        total=total, low_stock=low_stock, expired=expired, in_stock=in_stock,
        recent=recent, low_items=low_items, today=today, alerts=alerts)


@app.route('/send-alert', methods=['POST'])
@login_required
def send_alert():
    db     = get_db()
    result = notifier.send_alert_email(db, g.user)
    flash(result['message'], 'success' if (result['sent'] or result.get('healthy')) else 'error')
    return redirect(url_for('dashboard'))


# ── Settings (per account) ───────────────────────────────────────────────────
@app.route('/settings', methods=['GET', 'POST'])
@login_required
def settings():
    db   = get_db()
    user = g.user
    cfg  = dict(user.get('alert_settings') or {})
    if request.method == 'POST':
        sender       = normalize_email(request.form.get('gmail', ''))
        password     = re.sub(r'\s+', '', request.form.get('password', ''))
        notify       = normalize_email(request.form.get('notify_email', ''))
        alert_hour   = request.form.get('alert_hour', str(DEFAULT_ALERT_HOUR)).strip()
        alert_minute = request.form.get('alert_minute', str(DEFAULT_ALERT_MINUTE)).strip()

        if sender and not is_valid_email(sender):
            flash('Enter a valid Gmail address for the sender, or leave it blank to use the server sender.', 'error')
            return redirect(url_for('settings') + '#alerts')
        if not is_valid_email(notify):
            flash('Enter a valid email address to receive alerts.', 'error')
            return redirect(url_for('settings') + '#alerts')
        try:
            hour, minute = int(alert_hour), int(alert_minute)
            if not (0 <= hour <= 23 and 0 <= minute <= 59):
                raise ValueError
        except (TypeError, ValueError):
            flash('Alert hour must be between 0 and 23, and minute between 0 and 59.', 'error')
            return redirect(url_for('settings') + '#alerts')

        new_cfg = dict(cfg)
        if sender:
            if password:
                if len(password) < 12:
                    flash('That app password looks too short. Paste the 16-character Google app password.', 'error')
                    return redirect(url_for('settings') + '#alerts')
                encrypted = encrypt_secret(password)
                if not encrypted:
                    flash('The app password could not be stored securely right now. Please try again.', 'error')
                    return redirect(url_for('settings') + '#alerts')
                new_cfg['sender_password_enc'] = encrypted
            elif not (cfg.get('sender_email') == sender and cfg.get('sender_password_enc')):
                flash('Enter the app password for the sender Gmail address, or leave the sender blank to use the server sender.', 'error')
                return redirect(url_for('settings') + '#alerts')
            new_cfg['sender_email'] = sender
        else:
            new_cfg['sender_email'] = ''
            new_cfg.pop('sender_password_enc', None)
        new_cfg['notify_email'] = notify
        new_cfg['alert_hour']   = hour
        new_cfg['alert_minute'] = minute
        if 'last_alert_date' in cfg:
            new_cfg['last_alert_date'] = cfg['last_alert_date']

        db.users.update_one({'_id': user['_id']}, {'$set': {
            'alert_settings': new_cfg, 'updated_at': iso(utcnow())}})
        flash(f'Alert settings saved. Daily alerts are scheduled for {hour:02d}:{minute:02d}.', 'success')
        return redirect(url_for('settings'))

    return render_template('settings.html',
        gmail=cfg.get('sender_email', ''),
        has_saved_password=bool(cfg.get('sender_password_enc')),
        notify=cfg.get('notify_email') or user['email'],
        alert_hour=cfg.get('alert_hour', DEFAULT_ALERT_HOUR),
        alert_minute=cfg.get('alert_minute', DEFAULT_ALERT_MINUTE),
        server_sender=bool(notifier.server_mail()),
        notify_default=user['email'])


@app.route('/account/password', methods=['POST'])
@login_required
def change_password():
    current = request.form.get('current_password', '')
    new     = request.form.get('new_password', '')
    confirm = request.form.get('confirm_password', '')
    user    = g.user
    allowed, retry = rate_limit(f'chpw:{user["_id"]}', 8, 900)
    if not allowed:
        _too_many(retry, 'password attempts')
        return redirect(url_for('settings') + '#account')
    if not verify_password(user.get('password_hash', ''), current):
        flash('Your current password is not correct.', 'error')
        return redirect(url_for('settings') + '#account')
    problems = password_problems(new, name=user.get('name', ''), email=user.get('email', ''))
    if problems:
        for e in problems:
            flash(e, 'error')
        return redirect(url_for('settings') + '#account')
    if new != confirm:
        flash('The two new passwords do not match.', 'error')
        return redirect(url_for('settings') + '#account')
    if verify_password(user.get('password_hash', ''), new):
        flash('Choose a new password that is different from your current one.', 'error')
        return redirect(url_for('settings') + '#account')

    now = utcnow()
    new_version = int(user.get('session_ver', 1)) + 1
    db = get_db()
    db.users.update_one({'_id': user['_id']}, {'$set': {
        'password_hash': hash_password(new), 'password_changed_at': iso(now),
        'updated_at': iso(now), 'session_ver': new_version}})
    session['sv'] = new_version  # keep this device signed in, sign out the rest
    flash('Password changed. Any other devices signed in to this account have been signed out.', 'success')
    return redirect(url_for('settings') + '#account')


# ── Inventory (always scoped to the signed-in account) ───────────────────────
def _parse_medicine_form(form):
    name         = (form.get('name') or '').strip()
    manufacturer = (form.get('manufacturer') or '').strip()
    category     = (form.get('category') or '').strip()
    expiry_date  = (form.get('expiry_date') or '').strip()
    description  = (form.get('description') or '').strip()
    errors = []
    if not name:
        errors.append('Medicine name is required.')
    elif len(name) > 160:
        errors.append('Medicine name is too long (160 characters max).')
    if len(manufacturer) > 160:
        errors.append('Manufacturer is too long (160 characters max).')
    if len(description) > 2000:
        errors.append('Description is too long (2000 characters max).')
    price = None
    try:
        price = float(form.get('price', ''))
        if price < 0 or price > 10_000_000:
            raise ValueError
    except (TypeError, ValueError):
        price = None
        errors.append('Invalid price. Enter a number of zero or more.')
    quantity = None
    try:
        quantity = int(form.get('quantity', ''))
        if quantity < 0 or quantity > 10_000_000:
            raise ValueError
    except (TypeError, ValueError):
        quantity = None
        errors.append('Invalid quantity. Enter a whole number of zero or more.')
    if not expiry_date:
        errors.append('Expiry date is required.')
    else:
        try:
            if not re.fullmatch(r'\d{4}-\d{2}-\d{2}', expiry_date):
                raise ValueError
            date.fromisoformat(expiry_date)
        except ValueError:
            errors.append('Expiry date must be a valid date in YYYY-MM-DD format.')
    data = {'name': name, 'manufacturer': manufacturer, 'category': category,
            'price': price, 'quantity': quantity, 'expiry_date': expiry_date,
            'description': description}
    return data, errors


@app.route('/medicines')
@login_required
def medicines():
    db          = get_db()
    col         = db.medicines
    today       = date.today().isoformat()
    search      = (request.args.get('search', '') or '').strip()[:SEARCH_MAX_LENGTH]
    filter_type = request.args.get('filter', 'all')
    if filter_type not in ('all', 'low', 'expired', 'expiring'):
        filter_type = 'all'
    query = {'user_id': g.user['_id']}
    if search:
        pattern = re.escape(search)
        query['$or'] = [
            {'name':         {'$regex': pattern, '$options': 'i'}},
            {'manufacturer': {'$regex': pattern, '$options': 'i'}},
        ]
    if filter_type == 'low':
        query['quantity'] = {'$lte': LOW_STOCK_THRESHOLD}
    elif filter_type == 'expired':
        query['expiry_date'] = {'$lt': today}
    elif filter_type == 'expiring':
        soon = (date.today() + timedelta(days=30)).isoformat()
        query['expiry_date'] = {'$gte': today, '$lte': soon}
    meds = list(col.find(query).sort('name', 1))
    return render_template('medicines.html', medicines=meds, today=today,
                           search=search, filter=filter_type, threshold=LOW_STOCK_THRESHOLD)


@app.route('/medicines/add', methods=['GET', 'POST'])
@login_required
def add_medicine():
    if request.method == 'POST':
        data, errors = _parse_medicine_form(request.form)
        if errors:
            for e in errors:
                flash(e, 'error')
            return render_template('add_medicine.html', form=request.form), 400
        get_db().medicines.insert_one({
            **data, 'user_id': g.user['_id'], 'created_at': datetime.now().isoformat(),
        })
        flash(f'Medicine "{data["name"]}" added successfully!', 'success')
        return redirect(url_for('medicines'))
    return render_template('add_medicine.html', form={})


def _owned_medicine_or_redirect(med_id):
    try:
        oid = ObjectId(med_id)
    except (InvalidId, TypeError):
        return None
    med = get_db().medicines.find_one({'_id': oid, 'user_id': g.user['_id']})
    return med


@app.route('/medicines/edit/<med_id>', methods=['GET', 'POST'])
@login_required
def edit_medicine(med_id):
    med = _owned_medicine_or_redirect(med_id)
    if not med:
        # Same answer whether the medicine belongs to someone else or does not exist.
        flash('Medicine not found.', 'error')
        return redirect(url_for('medicines'))
    if request.method == 'POST':
        data, errors = _parse_medicine_form(request.form)
        if errors:
            for e in errors:
                flash(e, 'error')
            return render_template('add_medicine.html', form=request.form, edit=True, med_id=med_id), 400
        get_db().medicines.update_one({'_id': med['_id'], 'user_id': g.user['_id']}, {'$set': {
            **data, 'updated_at': datetime.now().isoformat(),
        }})
        flash(f'Medicine "{data["name"]}" updated!', 'success')
        return redirect(url_for('medicines'))
    return render_template('add_medicine.html', form=med, edit=True, med_id=med_id)


@app.route('/medicines/delete/<med_id>', methods=['POST'])
@login_required
def delete_medicine(med_id):
    med = _owned_medicine_or_redirect(med_id)
    if med:
        get_db().medicines.delete_one({'_id': med['_id'], 'user_id': g.user['_id']})
        flash(f'Medicine "{med["name"]}" deleted.', 'success')
    else:
        flash('Medicine not found.', 'error')
    return redirect(url_for('medicines'))


@app.route('/api/search')
@login_required
def api_search():
    q = (request.args.get('q', '') or '').strip()[:SEARCH_MAX_LENGTH]
    if not q:
        return jsonify([])
    db    = get_db()
    today = date.today().isoformat()
    meds  = list(db.medicines.find({
        'user_id': g.user['_id'],
        'name': {'$regex': re.escape(q), '$options': 'i'},
    }).sort('name', 1).limit(10))
    return jsonify([{
        'id':           str(m['_id']),
        'name':         m['name'],
        'price':        m['price'],
        'quantity':     m['quantity'],
        'expiry_date':  m['expiry_date'],
        'manufacturer': m.get('manufacturer', ''),
        'category':     m.get('category', ''),
        'is_expired':   m['expiry_date'] < today,
        'is_low':       m['quantity'] <= LOW_STOCK_THRESHOLD
    } for m in meds])


@app.route('/healthz')
def healthz():
    return jsonify({'status': 'ok'})


if __name__ == '__main__':
    init_db()
    start_scheduler(app)
    port = int(os.environ.get('PORT', 5000))
    app.run(host='0.0.0.0', port=port, debug=False)
