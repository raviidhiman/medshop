import logging
import os
import threading
import time
from datetime import datetime, timedelta

logging.basicConfig(level=logging.INFO, format='%(asctime)s [SCHEDULER] %(message)s')
log = logging.getLogger('scheduler')

# Default alert time for accounts that have not chosen their own (24-hour clock).
ALERT_HOUR   = int(os.environ.get('ALERT_HOUR', 9) or 9)
ALERT_MINUTE = int(os.environ.get('ALERT_MINUTE', 0) or 0)

# How often the scheduler wakes up to check whether any account is due.
CHECK_INTERVAL = 60
# If a check is missed (deploy, slow tick), still send within this many minutes.
CATCH_UP_MINUTES = 15


class DailyAlertScheduler:
    def __init__(self):
        self.thread  = None
        self.running = False

    def start(self, app):
        """Start the background scheduler thread."""
        if self.running:
            return
        self.running = True
        self.thread  = threading.Thread(
            target=self._run_loop,
            args=(app,),
            daemon=True,
        )
        self.thread.start()
        log.info("Scheduler started — default alert time %02d:%02d", ALERT_HOUR, ALERT_MINUTE)

    def stop(self):
        self.running = False
        log.info("Scheduler stopped.")

    def _run_loop(self, app):
        while self.running:
            try:
                with app.app_context():
                    self._tick(datetime.now())
            except Exception as e:
                log.error("Scheduler error: %s", e)
            time.sleep(CHECK_INTERVAL)

    def _tick(self, now):
        """Send the daily digest to every account whose alert time has arrived."""
        from database import get_db

        db = get_db()
        today = now.date().isoformat()
        for user in db.users.find({'email_verified': True}):
            try:
                cfg = user.get('alert_settings') or {}
                if cfg.get('last_alert_date') == today:
                    continue
                hour = int(cfg.get('alert_hour', ALERT_HOUR))
                minute = int(cfg.get('alert_minute', ALERT_MINUTE))
                if not (0 <= hour <= 23 and 0 <= minute <= 59):
                    continue
                scheduled = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
                if not (scheduled <= now < scheduled + timedelta(minutes=CATCH_UP_MINUTES)):
                    continue
                self._send_for_user(db, user, today)
            except Exception as e:
                log.error("Scheduler error for one account: %s", e)

    def _send_for_user(self, db, user, today):
        from notifier import get_alerts, send_alert_email, mask_email

        label = mask_email(user.get('email'))
        alerts = get_alerts(db, user['_id'])
        if not alerts['has_alerts']:
            db.users.update_one({'_id': user['_id']}, {'$set': {'alert_settings.last_alert_date': today}})
            log.info("Inventory healthy for %s — no alert email needed today.", label)
            return
        log.info(
            "Sending daily digest to %s: %d expired, %d out of stock, %d low stock, %d expiring soon",
            label, len(alerts['expired']), len(alerts['out_of_stock']),
            len(alerts['low_stock']), len(alerts['expiring_soon']),
        )
        result = send_alert_email(db, user, alerts=alerts)
        # Mark the day either way so a failing mailbox is not hammered every minute.
        db.users.update_one({'_id': user['_id']}, {'$set': {'alert_settings.last_alert_date': today}})
        if result['sent']:
            log.info("Daily digest sent to %s", label)
        else:
            log.warning("Daily digest not sent to %s: %s", label, result['message'])


# Global scheduler instance
scheduler = DailyAlertScheduler()


def start_scheduler(app):
    """Call this from app.py to start the scheduler."""
    scheduler.start(app)
