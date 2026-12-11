"""Outgoing service email: verification, password resets, invitations and quota notices.

With LOM_SMTP_HOST set, mail goes out over SMTP (STARTTLS on 587, implicit TLS on 465) on a background thread,
so a slow mail server never holds up a request. Without one, in local development (not LOM_ENV=production and no
https LOM_BASE_URL) the message is written to the server log so the links can still be followed; anywhere else only
the recipient and subject are logged, because the bodies carry single-use secrets (password-reset, verification and
invitation links). `OUTBOX` keeps the last messages for tests.
"""

import logging
import smtplib
import ssl
import threading
from collections import deque
from email.message import EmailMessage

from . import settings

log = logging.getLogger("mail")
OUTBOX = deque(maxlen=50)
SITE = "League of Models"


def _sender():
    s = settings.get()
    return s.mail_from or s.smtp_user or s.contact_email


def _deliver(msg):
    s = settings.get()
    try:
        if s.smtp_port == 465:
            with smtplib.SMTP_SSL(s.smtp_host, s.smtp_port, context=ssl.create_default_context(), timeout=20) as c:
                if s.smtp_user:
                    c.login(s.smtp_user, s.smtp_password)
                c.send_message(msg)
        else:
            with smtplib.SMTP(s.smtp_host, s.smtp_port, timeout=20) as c:
                c.starttls(context=ssl.create_default_context())
                if s.smtp_user:
                    c.login(s.smtp_user, s.smtp_password)
                c.send_message(msg)
    except (OSError, smtplib.SMTPException) as exc:
        log.error("mail to %s failed: %s", msg["To"], exc)


def send(to, subject, text, sync=False):
    """Send a plain-text email. Returns immediately; delivery happens on a thread unless sync."""
    msg = EmailMessage()
    msg["From"] = f"{SITE} <{_sender()}>"
    msg["To"] = to
    msg["Subject"] = subject
    msg.set_content(text)
    OUTBOX.append({"to": to, "subject": subject, "text": text})
    s = settings.get()
    if not s.smtp_host:
        if s.production or s.secure_cookies:
            log.error("mail not sent (set LOM_SMTP_HOST): to %s: %s", to, subject)
        else:
            log.warning("mail (no SMTP configured) to %s: %s\n%s", to, subject, text)
        return
    if sync:
        _deliver(msg)
    else:
        threading.Thread(target=_deliver, args=(msg,), daemon=True).start()


def footer():
    return f"\n\n—\n{SITE}\nQuestions? Reply to this email or write to {settings.get().contact_email}."
