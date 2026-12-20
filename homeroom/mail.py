"""What the two emails share: the palette, the page shell, and the Gmail send."""

import email.message
import html
import smtplib
import ssl
import time

from lookout import keychain

from homeroom.retry import KidError, Transient, with_retries

SMTP_HOST, SMTP_PORT = "smtp.gmail.com", 465
APP_PASSWORD = "gmail-app-password"

FONT = "-apple-system, 'SF Pro Text', 'Segoe UI', Roboto, Helvetica, Arial, sans-serif"
MONO = "ui-monospace, Menlo, Consolas, monospace"
PATH_GREEN, NUDGE_AMBER, SLATE, INK, TRACK, FIX_PANEL = "#2F7D14", "#B35900", "#5A6472", "#1F2A33", "#C3CDD6", "#EEF2F5"


class MailAttempted(Exception):
    """sendmail was called and failed, so the message may have gone out."""


class MailRejected(Exception):
    """The Gmail app password is missing or was refused. Retrying the same run changes nothing."""


def td(style, content, attrs=""):
    return f'<td {attrs}style="font-family:{FONT};{style}">{content}</td>'


def page_html(headline, body):
    """The email shell around `body`: the preheader, the verdict line, and the fixed-width wrapper tables. The
    preheader is Gmail's preview text. The padding after it keeps the body copy out of the preview. The wrapper
    tables use a fixed layout so the nowrap fix command scrolls inside its box instead of widening the email."""
    preheader = (f'<div style="display:none;max-height:0;overflow:hidden;mso-hide:all;font-size:1px;line-height:1px;'
                 f'opacity:0">{html.escape(headline)}{"&zwnj;&nbsp;" * 40}</div>')
    lead = (f'<div style="font-family:{FONT};font-size:17px;line-height:24px;margin:0 0 16px 0">'
            f"{html.escape(headline)}</div>")
    return (
        '<!doctype html>\n<html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1"></head>\n'
        f'<body style="margin:0;padding:0">{preheader}\n'
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" '
        'style="table-layout:fixed"><tr><td align="left" style="padding:16px">'
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" '
        'style="table-layout:fixed;max-width:560px"><tr><td align="left">\n'
        f"{lead}\n{body}\n"
        "</td></tr></table></td></tr></table></body></html>\n")


def send_mail(cfg, subject, text, html_body, *, sleep=time.sleep, smtp_class=smtplib.SMTP_SSL):
    """Send over Gmail. Retries only while the connection or login hasn't completed; sendmail runs once."""
    try:
        password = keychain.secret(APP_PASSWORD)
    except keychain.SecretError as err:
        raise MailRejected(str(err)) from None
    message = email.message.EmailMessage()
    message["From"], message["To"], message["Subject"] = cfg["from"], ", ".join(cfg["to"]), subject
    message.set_content(text)
    message.add_alternative(html_body, subtype="html")

    def connect():
        try:
            server = smtp_class(SMTP_HOST, SMTP_PORT, timeout=30, context=ssl.create_default_context())
            try:
                server.login(cfg["from"], password)
            except Exception:
                server.close()
                raise
            return server
        except smtplib.SMTPAuthenticationError as err:
            if err.smtp_code < 500:  # Gmail's 454 4.7.0 is a temporary refusal
                raise Transient(f"SMTP {err.smtp_code}") from None
            raise MailRejected(f"Gmail refused the login ({err.smtp_code}); store a fresh app password") from None
        except OSError as err:
            if isinstance(err, smtplib.SMTPException) and not isinstance(
                    err, (smtplib.SMTPConnectError, smtplib.SMTPServerDisconnected)):
                raise
            raise Transient(type(err).__name__) from None

    try:
        server = with_retries(connect, "smtp connect", sleep=sleep)
    except KidError as err:  # with_retries' exhausted-retries error
        raise RuntimeError(str(err)) from None
    try:
        server.sendmail(cfg["from"], cfg["to"], message.as_string())
    except Exception as err:
        raise MailAttempted(f"{type(err).__name__}: {err}") from err
    try:
        server.quit()
    except (OSError, smtplib.SMTPException):
        pass  # the message is already accepted
