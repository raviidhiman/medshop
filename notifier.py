import html
import smtplib
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from datetime import date, timedelta
import os

GMAIL_ADDRESS  = os.environ.get("GMAIL_ADDRESS",  "")
GMAIL_PASSWORD = os.environ.get("GMAIL_PASSWORD", "")
NOTIFY_EMAIL   = os.environ.get("NOTIFY_EMAIL",   "")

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
AMBER      = "#95590f"
RED        = "#9b2a22"
FONT       = "'Segoe UI', Roboto, Helvetica, Arial, sans-serif"


def get_alerts(db):
    col   = db.medicines
    today = date.today().isoformat()
    soon  = (date.today() + timedelta(days=EXPIRY_WARNING_DAYS)).isoformat()
    out_of_stock  = list(col.find({'quantity': 0}).sort('name', 1))
    low_stock     = list(col.find({'quantity': {'$gt': 0, '$lte': LOW_STOCK_THRESHOLD}}).sort('quantity', 1))
    expired       = list(col.find({'expiry_date': {'$lt': today}}).sort('expiry_date', 1))
    expiring_soon = list(col.find({'expiry_date': {'$gte': today, '$lte': soon}}).sort('expiry_date', 1))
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
            elif c == 'manufacturer':
                cells += (
                    f'<td style="padding:11px 14px;border-bottom:1px solid {LINE};font-size:13px;'
                    f'color:{INK_SOFT};">{_esc(raw)}</td>'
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


def _build_html(alerts):
    today_str = date.today().strftime('%d %B %Y')
    out_sec   = _section('Out of stock',   RED,   alerts['out_of_stock'],  ['name', 'manufacturer', 'quantity'])
    exp_sec   = _section('Expired',        RED,   alerts['expired'],       ['name', 'manufacturer', 'expiry_date'])
    low_sec   = _section('Low stock',      AMBER, alerts['low_stock'],     ['name', 'manufacturer', 'quantity'])
    soon_sec  = _section('Expiring soon',  AMBER, alerts['expiring_soon'], ['name', 'manufacturer', 'expiry_date'])
    total     = sum(len(alerts[k]) for k in ['out_of_stock', 'low_stock', 'expired', 'expiring_soon'])
    return f'''<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1.0">
<title>MedStock Pro — inventory alert</title>
</head>
<body style="margin:0;padding:0;background:{PAPER};">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="background:{PAPER};">
  <tr>
    <td align="center" style="padding:28px 14px;">
      <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="max-width:640px;background:{CARD};border:1px solid {LINE};border-radius:14px;overflow:hidden;">
        <tr>
          <td style="background:{PINE_900};padding:20px 26px;">
            <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0"><tr>
              <td style="font-family:{FONT};font-size:18px;font-weight:700;color:#f5f4ee;letter-spacing:-0.01em;">
                MedStock <span style="font-weight:400;color:#a6c7bd;">Pro</span>
              </td>
              <td align="right" style="font-family:{FONT};font-size:11px;color:#9dbdb3;letter-spacing:0.04em;text-transform:uppercase;">
                Inventory alert
              </td>
            </tr></table>
          </td>
        </tr>
        <tr>
          <td style="padding:24px 26px 4px;">
            <div style="font-family:{FONT};font-size:22px;line-height:1.25;font-weight:700;color:{INK};letter-spacing:-0.01em;">
              {total} stock and expiry flag{"s" if total != 1 else ""} need attention
            </div>
            <div style="font-family:{FONT};font-size:13px;line-height:1.6;color:{INK_SOFT};margin-top:8px;">
              Generated on {today_str}. Counts follow the low-stock line of 10 units and the 30-day expiry window — open MedStock Pro to update the affected medicines.
            </div>
          </td>
        </tr>
        <tr>
          <td style="padding:22px 26px 2px;">
            {out_sec}{exp_sec}{low_sec}{soon_sec}
          </td>
        </tr>
        <tr>
          <td style="padding:16px 26px 20px;border-top:1px solid {LINE};background:#fbfaf5;">
            <div style="font-family:{FONT};font-size:11.5px;line-height:1.6;color:{INK_MUTE};">
              Automated alert from MedStock Pro. Please update your inventory at the earliest.
            </div>
          </td>
        </tr>
      </table>
    </td>
  </tr>
</table>
</body>
</html>'''


def send_alert_email(db):
    alerts = get_alerts(db)
    if not alerts['has_alerts']:
        return {'sent': False, 'message': 'No alerts — inventory looks healthy.', 'alerts': alerts}
    if GMAIL_ADDRESS == 'your_gmail@gmail.com' or GMAIL_PASSWORD == 'your_app_password_here' or not GMAIL_ADDRESS or not GMAIL_PASSWORD or not NOTIFY_EMAIL:
        return {'sent': False, 'message': 'Email not configured. Go to Email alerts in the sidebar to set it up.', 'alerts': alerts}
    try:
        total = sum(len(alerts[k]) for k in ['out_of_stock', 'low_stock', 'expired', 'expiring_soon'])
        msg = MIMEMultipart('alternative')
        msg['Subject'] = f"MedStock alert · {date.today().strftime('%d %b %Y')} · {total} flag{'s' if total != 1 else ''} need attention"
        msg['From']    = GMAIL_ADDRESS
        msg['To']      = NOTIFY_EMAIL
        plain = (
            f"MedStock Pro — Inventory alert ({date.today().strftime('%d %B %Y')})\n\n"
            f"{total} stock and expiry flag(s) need your attention:\n\n"
            f"Out of stock   : {len(alerts['out_of_stock'])} medicines\n"
            f"Expired        : {len(alerts['expired'])} medicines\n"
            f"Low stock      : {len(alerts['low_stock'])} medicines\n"
            f"Expiring soon  : {len(alerts['expiring_soon'])} medicines\n\n"
            f"Please log in to MedStock Pro to take action."
        )
        msg.attach(MIMEText(plain, 'plain', 'utf-8'))
        msg.attach(MIMEText(_build_html(alerts), 'html', 'utf-8'))
        with smtplib.SMTP_SSL('smtp.gmail.com', 465) as server:
            server.login(GMAIL_ADDRESS, GMAIL_PASSWORD)
            server.sendmail(GMAIL_ADDRESS, NOTIFY_EMAIL, msg.as_string())
        return {'sent': True, 'message': f'Alert email sent to {NOTIFY_EMAIL}.', 'alerts': alerts}
    except smtplib.SMTPAuthenticationError:
        return {'sent': False, 'message': 'Gmail authentication failed. Check your app password.', 'alerts': alerts}
    except Exception as e:
        return {'sent': False, 'message': f'Email error: {str(e)}', 'alerts': alerts}
