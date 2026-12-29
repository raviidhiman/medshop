import html
import logging
import os
import smtplib
from datetime import date, timedelta
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.utils import formataddr

from security import decrypt_secret

log = logging.getLogger("notifier")

EXPIRY_WARNING_DAYS = 30
LOW_STOCK_THRESHOLD = 10

# Palette shared with the app's "apothecary ledger" design.
INK        = "#14201c"
INK_SOFT   = "#45554f"
INK_MUTE   = "#74827c"
LINE       = "#e4e2d8"
PAPER      = "#f3f2ea"
CARD       = "#fdfdfb"
PINE_900   = "#0a2a23"
PINE_700   = "#0f5648"
PINE_50    = "#eef5f2"
AMBER      = "#95590f"
RED        = "#9b2a22"
FONT       = "'Segoe UI', Roboto, Helvetica, Arial, sans-serif"
MONO       = "'SFMono-Regular', Consolas, 'Liberation Mono', Menlo, monospace"


class MailNotConfigured(Exception):
    """No usable sender is available."""


class MailError(Exception):
    """SMTP rejected or could not deliver the message."""


# ── Sender configuration ─────────────────────────────────────────────────────
def server_mail():
    """The server-wide sender used for verification codes and default alerts.

    Configured with the GMAIL_ADDRESS and GMAIL_PASSWORD environment variables.
    Returns (address, app_password) or None when not configured.
    """
    address = (os.environ.get("GMAIL_ADDRESS") or "").strip()
    password = (os.environ.get("GMAIL_PASSWORD") or "").strip()
    if not address or not password:
        return None
    if address == "your_gmail@gmail.com" or password == "your_app_password_here":
        return None
    return address, password


def mask_email(email):
    email = (email or "").strip()
    if "@" not in email:
        return "***"
    local, _, domain = email.partition("@")
    return (local[:1] or "*") + "***@" + domain


def send_email(sender, password, to, subject, plain, html_body=None, sender_name="MedStock Pro"):
    """Send one email through Gmail SMTP over SSL. Raises MailError on failure."""
    if not sender or not password:
        raise MailNotConfigured("No sender is configured.")
    msg = MIMEMultipart("alternative")
    msg["Subject"] = subject
    msg["From"] = formataddr((sender_name, sender))
    msg["To"] = to
    msg.attach(MIMEText(plain, "plain", "utf-8"))
    if html_body:
        msg.attach(MIMEText(html_body, "html", "utf-8"))
    try:
        with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=20) as server:
            server.login(sender, password)
            server.sendmail(sender, [to], msg.as_string())
    except smtplib.SMTPAuthenticationError:
        raise MailError("Gmail rejected the sender login. Check the Gmail address and its app password.")
    except (smtplib.SMTPException, OSError) as exc:
        log.warning("SMTP delivery failed: %s", exc)
        raise MailError("The email could not be sent right now. Please try again in a moment.")


# ── Shared email shell ───────────────────────────────────────────────────────
def _shell(kicker, heading, intro, body_html, footer_html):
    return f'''<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1.0">
<title>MedStock Pro</title>
</head>
<body style="margin:0;padding:0;background:{PAPER};">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="background:{PAPER};">
  <tr>
    <td align="center" style="padding:28px 14px;">
      <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="max-width:600px;background:{CARD};border:1px solid {LINE};border-radius:14px;overflow:hidden;">
        <tr>
          <td style="background:{PINE_900};padding:20px 26px;">
            <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0"><tr>
              <td style="font-family:{FONT};font-size:18px;font-weight:700;color:#f5f4ee;letter-spacing:-0.01em;">
                MedStock <span style="font-weight:400;color:#a6c7bd;">Pro</span>
              </td>
              <td align="right" style="font-family:{FONT};font-size:11px;color:#9dbdb3;letter-spacing:0.04em;text-transform:uppercase;">
                {html.escape(kicker)}
              </td>
            </tr></table>
          </td>
        </tr>
        <tr>
          <td style="padding:26px 26px 4px;">
            <div style="font-family:{FONT};font-size:21px;line-height:1.3;font-weight:700;color:{INK};letter-spacing:-0.01em;">
              {heading}
            </div>
            <div style="font-family:{FONT};font-size:13.5px;line-height:1.65;color:{INK_SOFT};margin-top:8px;">
              {intro}
            </div>
          </td>
        </tr>
        <tr>
          <td style="padding:20px 26px 6px;">
            {body_html}
          </td>
        </tr>
        <tr>
          <td style="padding:16px 26px 20px;">
            <div style="font-family:{FONT};font-size:11.5px;line-height:1.65;color:{INK_MUTE};">
              {footer_html}
            </div>
          </td>
        </tr>
      </table>
    </td>
  </tr>
</table>
</body>
</html>'''


# ── One-time verification codes (sign-up + password reset) ───────────────────
def _otp_html(name, otp, purpose, ttl_minutes):
    safe_name = html.escape(name or "there")
    if purpose == "reset":
        kicker = "Password reset"
        heading = "Reset your password"
        intro = f"Hi {safe_name}, use this code to choose a new MedStock Pro password. It expires in {ttl_minutes} minutes."
        footer = "If you did not ask to reset your password, you can ignore this email — your password will not change."
    else:
        kicker = "Verify your email"
        heading = "Confirm your email address"
        intro = f"Hi {safe_name}, use this code to verify your email and finish creating your MedStock Pro account. It expires in {ttl_minutes} minutes."
        footer = "If you did not create a MedStock Pro account, you can ignore this email — no account will be created without this code."
    digits = "".join(
        f'<span style="display:inline-block;width:40px;height:52px;line-height:52px;margin:0 3px;'
        f'text-align:center;font-family:{MONO};font-size:26px;font-weight:700;color:{PINE_900};'
        f'background:{PINE_50};border:1px solid #cfe2db;border-radius:9px;">{ch}</span>'
        for ch in html.escape(otp)
    )
    body = (
        f'<div style="font-family:{FONT};font-size:11px;color:{INK_MUTE};margin-bottom:8px;">Your 6-digit code</div>'
        f'<div style="white-space:nowrap;">{digits}</div>'
    )
    return _shell(kicker, heading, intro, body, footer)


def send_otp_email(to_email, name, otp, purpose="verify", ttl_minutes=10):
    """Send a 6-digit one-time code. Never raises; returns {sent, message}."""
    mail = server_mail()
    if not mail:
        log.warning("OTP email not sent: server mail sender is not configured.")
        return {"sent": False, "message": "Verification email cannot be sent right now because the server's mail sender is not configured."}
    sender, password = mail
    if purpose == "reset":
        subject = "Reset your MedStock Pro password"
        plain = (
            f"Hi {name or 'there'},\n\n"
            f"Use this code to choose a new MedStock Pro password:\n\n    {otp}\n\n"
            f"The code expires in {ttl_minutes} minutes. If you did not ask to reset your password, ignore this email.\n"
        )
    else:
        subject = "Your MedStock Pro verification code"
        plain = (
            f"Hi {name or 'there'},\n\n"
            f"Use this code to verify your email and finish creating your MedStock Pro account:\n\n    {otp}\n\n"
            f"The code expires in {ttl_minutes} minutes. If you did not create an account, ignore this email.\n"
        )
    try:
        send_email(sender, password, to_email, subject, plain, _otp_html(name, otp, purpose, ttl_minutes))
        return {"sent": True, "message": "Verification code sent."}
    except MailError as exc:
        log.warning("OTP email failed for %s: %s", mask_email(to_email), exc)
        return {"sent": False, "message": "We could not send the email right now. Please try again in a moment."}
    except MailNotConfigured:
        return {"sent": False, "message": "Verification email is not available right now."}


# ── Inventory alerts (per account) ───────────────────────────────────────────
def get_alerts(db, user_id):
    col   = db.medicines
    today = date.today().isoformat()
    soon  = (date.today() + timedelta(days=EXPIRY_WARNING_DAYS)).isoformat()

    def find(extra, sort_field):
        query = {"user_id": user_id}
        query.update(extra)
        return list(col.find(query).sort(sort_field, 1))

    out_of_stock  = find({"quantity": 0}, "name")
    low_stock     = find({"quantity": {"$gt": 0, "$lte": LOW_STOCK_THRESHOLD}}, "quantity")
    expired       = find({"expiry_date": {"$lt": today}}, "expiry_date")
    expiring_soon = find({"expiry_date": {"$gte": today, "$lte": soon}}, "expiry_date")
    return {
        'out_of_stock':  out_of_stock,
        'low_stock':     low_stock,
        'expired':       expired,
        'expiring_soon': expiring_soon,
        'has_alerts':    any([out_of_stock, low_stock, expired, expiring_soon])
    }


def _esc(value):
    return html.escape(str(value), quote=True)


def _rows(medicines, cols):
    today = date.today().isoformat()
    rows = ''
    for m in medicines:
        cells = ''
        for c in cols:
            raw = m.get(c, '—')
            if raw in (None, ''):
                raw = '—'
            if c == 'name':
                cells += (
                    f'<td style="padding:11px 14px;border-bottom:1px solid {LINE};font-size:13px;'
                    f'color:{INK};font-weight:600;line-height:1.4;">{_esc(raw)}</td>'
                )
            elif c == 'quantity':
                value = int(raw) if str(raw).isdigit() else raw
                color = RED if value == 0 else AMBER if isinstance(value, int) and value <= LOW_STOCK_THRESHOLD else INK_SOFT
                label = f'{value} units' if value != '—' else '—'
                cells += (
                    f'<td style="padding:11px 14px;border-bottom:1px solid {LINE};font-size:13px;'
                    f'color:{color};font-weight:600;white-space:nowrap;">{_esc(label)}</td>'
                )
            elif c == 'expiry_date':
                expired = str(raw) < today
                color = RED if expired else AMBER
                cells += (
                    f'<td style="padding:11px 14px;border-bottom:1px solid {LINE};font-size:13px;'
                    f'color:{color};font-weight:500;white-space:nowrap;">{_esc(raw)}</td>'
                )
            elif c == 'price':
                try:
                    formatted = f'₹{float(raw):.2f}'
                except (TypeError, ValueError):
                    formatted = _esc(raw)
                cells += (
                    f'<td style="padding:11px 14px;border-bottom:1px solid {LINE};font-size:13px;'
                    f'color:{INK_SOFT};">{formatted}</td>'
                )
            else:
                cells += (
                    f'<td style="padding:11px 14px;border-bottom:1px solid {LINE};font-size:13px;'
                    f'color:{INK_SOFT};">{_esc(raw)}</td>'
                )
        rows += f'<tr>{cells}</tr>'
    return rows


def _section(title, color, medicines, cols):
    if not medicines:
        return ''
    count = len(medicines)
    headers = ''.join(
        f'<th align="left" style="padding:9px 14px;font-family:{FONT};font-size:10px;'
        f'font-weight:600;letter-spacing:0.06em;text-transform:uppercase;color:{INK_MUTE};'
        f'background:#f6f5ef;border-bottom:1px solid {LINE};">{_esc(h)}</th>'
        for h in cols
    )
    rows = _rows(medicines, cols)
    return f'''
    <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="margin:0 0 24px;">
      <tr>
        <td style="padding:0 0 8px;">
          <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0"><tr>
            <td style="font-family:{FONT};font-size:15px;font-weight:700;color:{color};">
              <span style="display:inline-block;width:8px;height:8px;border-radius:50%;background:{color};margin-right:8px;vertical-align:middle;"></span>{_esc(title)}
            </td>
            <td align="right" style="font-family:{FONT};font-size:12px;color:{INK_MUTE};white-space:nowrap;">
              {count} item{"s" if count != 1 else ""}
            </td>
          </tr></table>
        </td>
      </tr>
      <tr>
        <td style="border:1px solid {LINE};border-radius:10px;background:{CARD};">
          <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="border-collapse:separate;border-spacing:0;border-radius:10px;overflow:hidden;">
            <tr>{headers}</tr>
            {rows}
          </table>
        </td>
      </tr>
    </table>'''


def _alert_count(alerts):
    return sum(len(alerts[k]) for k in ['out_of_stock', 'low_stock', 'expired', 'expiring_soon'])


def _build_html(alerts):
    today_str = date.today().strftime('%d %B %Y')
    out_sec   = _section('Out of stock',   RED,   alerts['out_of_stock'],  ['name', 'manufacturer', 'quantity'])
    exp_sec   = _section('Expired',        RED,   alerts['expired'],       ['name', 'manufacturer', 'expiry_date'])
    low_sec   = _section('Low stock',      AMBER, alerts['low_stock'],     ['name', 'manufacturer', 'quantity'])
    soon_sec  = _section('Expiring soon',  AMBER, alerts['expiring_soon'], ['name', 'manufacturer', 'expiry_date'])
    total     = _alert_count(alerts)
    intro = (f"Generated on {today_str}. Counts follow the low-stock line of 10 units and the 30-day expiry window — "
             f"open MedStock Pro to update the affected medicines.")
    body = f'''
    <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0">
      {out_sec}{exp_sec}{low_sec}{soon_sec}
    </table>'''
    return _shell(
        "Inventory alert",
        f'{total} stock and expiry flag{"s" if total != 1 else ""} need attention',
        intro, body,
        "Automated alert from MedStock Pro. Please update your inventory at the earliest.",
    )


def _sender_for(user):
    """Return (sender, app_password, recipient) for an account, or raise MailNotConfigured."""
    user = user or {}
    cfg = user.get('alert_settings') or {}
    custom_sender = (cfg.get('sender_email') or '').strip()
    if custom_sender:
        password = decrypt_secret(cfg.get('sender_password_enc'))
        if not password:
            raise MailNotConfigured("Your saved sender app password could not be read. Re-enter it under Email alerts.")
        sender = custom_sender
    else:
        mail = server_mail()
        if not mail:
            raise MailNotConfigured("No email sender is set up yet. Add a sender Gmail and app password under Email alerts to send reports.")
        sender, password = mail
    recipient = (cfg.get('notify_email') or user.get('email') or '').strip()
    if not recipient:
        raise MailNotConfigured("No recipient email address is set. Add one under Email alerts.")
    return sender, password, recipient


def send_alert_email(db, user, alerts=None):
    """Build and send this account's inventory digest. Never raises."""
    alerts = alerts if alerts is not None else get_alerts(db, user['_id'])
    if not alerts['has_alerts']:
        return {'sent': False, 'healthy': True, 'message': 'No alerts — inventory looks healthy.', 'alerts': alerts}
    try:
        sender, password, recipient = _sender_for(user)
    except MailNotConfigured as exc:
        return {'sent': False, 'message': str(exc), 'alerts': alerts}
    total = _alert_count(alerts)
    subject = f"MedStock alert · {date.today().strftime('%d %b %Y')} · {total} flag{'s' if total != 1 else ''} need attention"
    plain = (
        f"MedStock Pro — Inventory alert ({date.today().strftime('%d %B %Y')})\n\n"
        f"{total} stock and expiry flag(s) need your attention:\n\n"
        f"Out of stock   : {len(alerts['out_of_stock'])} medicines\n"
        f"Expired        : {len(alerts['expired'])} medicines\n"
        f"Low stock      : {len(alerts['low_stock'])} medicines\n"
        f"Expiring soon  : {len(alerts['expiring_soon'])} medicines\n\n"
        f"Please log in to MedStock Pro to take action.\n"
    )
    try:
        send_email(sender, password, recipient, subject, plain, _build_html(alerts))
        return {'sent': True, 'message': f'Alert email sent to {recipient}.', 'alerts': alerts}
    except MailNotConfigured as exc:
        return {'sent': False, 'message': str(exc), 'alerts': alerts}
    except MailError as exc:
        return {'sent': False, 'message': str(exc), 'alerts': alerts}
