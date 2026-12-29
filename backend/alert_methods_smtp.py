"""
SMTP Email Alert Method.

Sends notifications via email using the shared SMTP settings from Email Settings.
This alert method only configures recipients and alert filters - SMTP server
configuration is centralized in Settings > Email Settings.

Every connection goes through :func:`security.smtp_outbound.open_smtp`, which
holds the SMTP host to the outbound address policy and connects to the address
it checked (bead nnqqz).
"""
import logging
import smtplib
import ssl
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
from html import escape as _escape_html
from typing import Any, Dict, List, Tuple

import safe_regex  # bd-eio04.x: ReDoS-guarded wrapper for stdlib re
from alert_methods import AlertMethod, AlertMessage, register_method
from config import get_settings
from log_utils import redact_exception, redact_exception_text
from security import ssrf
from security.smtp_outbound import (
    SMTP_HOST_SUBJECT,
    SMTPCancelScope,
    close_smtp,
    open_smtp,
    run_smtp_in_thread,
    smtp_failure_log_text,
)

logger = logging.getLogger(__name__)

# HTML5-style email regex — copied verbatim from
# frontend/src/components/tabs/SettingsTab.tsx (`isValidHtml5EmailAddress`)
# so server-side and client-side validation accept the same set. When the
# frontend regex is extracted into `frontend/src/utils/smtpRecipients.ts`
# (bd-cp14f), that file is the source-of-truth — keep this constant in sync
# manually rather than importing across the JS/Python boundary.
_HTML5_EMAIL_REGEX = safe_regex.compile(
    r"^[a-zA-Z0-9.!#$%&'*+/=?^_`{|}~-]+"
    r"@[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?"
    r"(?:\.[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?)*$"
)

# Characters that must never appear in an email recipient token. CR/LF would
# enable header injection if a future code path used to_emails inside a header
# without sanitization; angle brackets and colons are header-structure
# delimiters per RFC 5322. Python's stdlib (`email.generator`, `smtplib`)
# already rejects CR/LF in headers — this defends the property at the sink.
_FORBIDDEN_EMAIL_CHARS = ("\r", "\n", "<", ">", ":")


def _coerce_to_emails_to_list(value: Any) -> List[str]:
    """Normalize a to_emails value to a list of trimmed, non-empty strings.

    Accepts both the canonical `list[str]` shape and the legacy comma-joined
    `str` shape (kept for backward-compat reads of pre-bd-9vz32 rows).
    Anything else returns an empty list — the caller is expected to treat
    that as "no recipients configured" and surface an error.
    """
    if isinstance(value, list):
        return [str(item).strip() for item in value if str(item).strip()]
    if isinstance(value, str):
        return [token.strip() for token in value.split(",") if token.strip()]
    return []


@register_method
class SMTPMethod(AlertMethod):
    """Sends alerts via SMTP email using shared SMTP settings."""

    method_type = "smtp"
    display_name = "Email"
    # Only recipient emails are configured per-method
    # SMTP server settings come from shared Email Settings
    required_config_fields = ["to_emails"]
    optional_config_fields = {}

    # Emoji alternatives for plain text
    TYPE_LABELS = {
        "info": "[INFO]",
        "success": "[SUCCESS]",
        "warning": "[WARNING]",
        "error": "[ERROR]",
    }

    @classmethod
    def validate_config(cls, config: Dict[str, Any]) -> Tuple[bool, str]:
        """Validate SMTP method config.

        Extends the base presence check with token-shape and per-recipient
        validation. Defense-in-depth (bd-6e8gv): rejects header-control
        characters (CR/LF), header-structure delimiters (<, >, :), and any
        token that fails the HTML5 email regex. No active exploit path today
        — admin-authenticated input plus stdlib `smtplib`/`email.generator`
        already reject CR/LF in headers — but this closes the property at
        the sink rather than depending on incidental defenses.
        """
        is_valid, error = super().validate_config(config)
        if not is_valid:
            return is_valid, error

        raw = config.get("to_emails")
        # Accept both list[str] (canonical) and comma-joined str (legacy).
        # Anything else (dict, int, None-after-presence-check) is a shape error.
        if not isinstance(raw, (list, str)):
            return False, "to_emails must be a list of email addresses"

        tokens = _coerce_to_emails_to_list(raw)
        if not tokens:
            return False, "to_emails must contain at least one email address"

        for token in tokens:
            for forbidden in _FORBIDDEN_EMAIL_CHARS:
                if forbidden in token:
                    label = {"\r": "CR", "\n": "LF"}.get(forbidden, forbidden)
                    return False, f"to_emails entry contains forbidden character ({label}): {token!r}"
            if not _HTML5_EMAIL_REGEX.match(token):
                return False, f"to_emails entry is not a valid email address: {token!r}"

        return True, ""

    def _get_smtp_config(self) -> dict | None:
        """Get shared SMTP configuration from settings."""
        settings = get_settings()
        if not settings.is_smtp_configured():
            return None
        return {
            "smtp_host": settings.smtp_host,
            "smtp_port": settings.smtp_port,
            "smtp_user": settings.smtp_user,
            "smtp_password": settings.smtp_password,
            "from_email": settings.smtp_from_email,
            "from_name": settings.smtp_from_name,
            "use_tls": settings.smtp_use_tls,
            "use_ssl": settings.smtp_use_ssl,
        }

    def _build_html_message(self, message: AlertMessage) -> str:
        """Build an HTML email body."""
        colors = {
            "info": "#3B82F6",
            "success": "#22C55E",
            "warning": "#F59E0B",
            "error": "#EF4444",
        }
        color = colors.get(message.notification_type, "#808080")

        html = f"""
        <html>
        <head>
            <style>
                body {{ font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif; }}
                .container {{ max-width: 600px; margin: 0 auto; padding: 20px; }}
                .header {{ background-color: {color}; color: white; padding: 15px; border-radius: 8px 8px 0 0; }}
                .header h2 {{ margin: 0; font-size: 18px; }}
                .body {{ background-color: #f8f9fa; padding: 20px; border: 1px solid #e9ecef; border-top: none; }}
                .message {{ color: #333; line-height: 1.6; }}
                .metadata {{ margin-top: 15px; padding-top: 15px; border-top: 1px solid #e9ecef; }}
                .metadata-item {{ font-size: 13px; color: #666; margin: 5px 0; }}
                .footer {{ font-size: 12px; color: #999; margin-top: 15px; padding-top: 15px; border-top: 1px solid #e9ecef; }}
            </style>
        </head>
        <body>
            <div class="container">
                <div class="header">
                    <h2>{self.get_emoji(message.notification_type)} {_escape_html(message.title or 'Notification')}</h2>
                </div>
                <div class="body">
                    <div class="message">{_escape_html(message.message).replace(chr(10), '<br>')}</div>
        """

        if message.metadata:
            html += '<div class="metadata">'
            for key, value in message.metadata.items():
                if isinstance(value, (str, int, float, bool)):
                    # Title-case before escaping: title() would corrupt entities such as &amp;.
                    label = _escape_html(key.replace("_", " ").title())
                    html += f'<div class="metadata-item"><strong>{label}:</strong> {_escape_html(str(value))}</div>'
            html += '</div>'

        html += f"""
                    <div class="footer">
                        Sent from Enhanced Channel Manager{' - ' + _escape_html(message.source) if message.source else ''}<br>
                        {message.timestamp.strftime('%Y-%m-%d %H:%M:%S UTC')}
                    </div>
                </div>
            </div>
        </body>
        </html>
        """
        return html

    def _build_plain_message(self, message: AlertMessage) -> str:
        """Build a plain text email body."""
        label = self.TYPE_LABELS.get(message.notification_type, "[NOTIFICATION]")
        parts = [
            f"{label} {message.title or 'Notification'}",
            "",
            message.message,
        ]

        if message.metadata:
            parts.append("")
            parts.append("-" * 40)
            for key, value in message.metadata.items():
                if isinstance(value, (str, int, float, bool)):
                    parts.append(f"{key.replace('_', ' ').title()}: {value}")

        parts.append("")
        parts.append("-" * 40)
        parts.append(f"Sent from Enhanced Channel Manager{' - ' + message.source if message.source else ''}")
        parts.append(f"Time: {message.timestamp.strftime('%Y-%m-%d %H:%M:%S UTC')}")

        return "\n".join(parts)

    async def send(self, message: AlertMessage) -> bool:
        """Send an email alert via SMTP using shared settings."""
        # Get shared SMTP configuration
        smtp_config = self._get_smtp_config()
        if not smtp_config:
            logger.error("[ALERTS-SMTP] SMTP method %s: Shared SMTP settings not configured. Configure in Settings > Email Settings.", self.name)
            return False

        smtp_host = smtp_config["smtp_host"]
        smtp_port = smtp_config["smtp_port"]
        from_email = smtp_config["from_email"]
        from_name = smtp_config["from_name"]

        # Canonical shape is list[str] (bd-9vz32). Legacy rows persisted as a
        # comma-joined str continue to read correctly via the coerce helper.
        to_emails = _coerce_to_emails_to_list(self.config.get("to_emails"))

        logger.debug("[ALERTS-SMTP] SMTP method %s: Using shared SMTP, recipients configured", self.name)

        if not to_emails:
            logger.error("[ALERTS-SMTP] SMTP method %s: No recipients configured", self.name)
            return False

        # Build the email
        msg = MIMEMultipart("alternative")
        msg["Subject"] = f"{self.TYPE_LABELS.get(message.notification_type, '')} {message.title or 'ECM Notification'}"
        msg["From"] = f"{from_name} <{from_email}>"
        msg["To"] = ", ".join(to_emails)

        # Attach both plain text and HTML versions
        plain_text = self._build_plain_message(message)
        html_text = self._build_html_message(message)

        msg.attach(MIMEText(plain_text, "plain"))
        msg.attach(MIMEText(html_text, "html"))

        use_tls = smtp_config["use_tls"]
        use_ssl = smtp_config["use_ssl"]

        def deliver(scope: SMTPCancelScope) -> None:
            # Bead nnqqz: refused hosts raise SSRFError before any socket.
            server = scope.attach(open_smtp(smtp_host, smtp_port, use_ssl=use_ssl, timeout=10))

            try:
                if use_tls and not use_ssl:
                    scope.checkpoint()
                    server.starttls(context=ssl.create_default_context())

                # Read credentials just before login to keep them out of log scope
                _user = smtp_config.get("smtp_user") or None
                _pass = smtp_config.get("smtp_password") or None
                if _user and _pass:
                    scope.checkpoint()
                    server.login(_user, _pass)
                del _user, _pass

                logger.debug("[ALERTS-SMTP] SMTP method %s: Sending to %s recipient(s)", self.name, len(to_emails))
                scope.checkpoint()
                server.sendmail(from_email, to_emails, msg.as_string())
            finally:
                close_smtp(server)

        try:
            # smtplib blocks for up to the timeout on a slow server; a worker
            # thread keeps the event loop serving requests (bead iuq84), and
            # stops if this send is cancelled (bead t68y7).
            await run_smtp_in_thread(deliver)
            logger.info("[ALERTS-SMTP] SMTP method %s: Email sent to %s recipient(s)", self.name, len(to_emails))
            return True

        except ssrf.SSRFError:
            logger.error(
                "[ALERTS-SMTP] SMTP method %s: SMTP host refused by the outbound address policy",
                self.name,
            )
            return False
        # Bead v6i92: a server refusal is logged by its reply code only; its
        # reply text and the recipient addresses stay out of the log.
        except smtplib.SMTPAuthenticationError as e:
            logger.error(
                "[ALERTS-SMTP] SMTP method %s: Authentication failed: %s",
                self.name, smtp_failure_log_text(e),
            )
            return False
        except smtplib.SMTPException as e:
            logger.error(
                "[ALERTS-SMTP] SMTP method %s: SMTP error: %s",
                self.name, smtp_failure_log_text(e) or redact_exception_text(e),
            )
            return False
        except Exception as e:
            logger.error("[ALERTS-SMTP] SMTP method %s: Unexpected error: %s", self.name, redact_exception(e))
            return False

    async def test_connection(self) -> tuple[bool, str]:
        """Test the SMTP connection by sending a test email."""
        # Get shared SMTP configuration
        smtp_config = self._get_smtp_config()
        if not smtp_config:
            return False, "Shared SMTP not configured. Configure in Settings > Email Settings first."

        # Canonical shape is list[str] (bd-9vz32); legacy str rows still read.
        to_emails = _coerce_to_emails_to_list(self.config.get("to_emails"))
        if not to_emails:
            return False, "No recipient email addresses configured"

        smtp_host = smtp_config["smtp_host"]
        smtp_port = smtp_config["smtp_port"]
        use_ssl = smtp_config["use_ssl"]
        use_tls = smtp_config["use_tls"]
        smtp_user = smtp_config["smtp_user"]
        smtp_password = smtp_config["smtp_password"]

        def probe(scope: SMTPCancelScope) -> None:
            # Bead nnqqz: refused hosts raise SSRFError before any socket.
            server = scope.attach(open_smtp(smtp_host, smtp_port, use_ssl=use_ssl, timeout=10))

            try:
                if use_tls and not use_ssl:
                    scope.checkpoint()
                    server.starttls(context=ssl.create_default_context())

                if smtp_user and smtp_password:
                    scope.checkpoint()
                    server.login(smtp_user, smtp_password)
            finally:
                close_smtp(server)

        try:
            # Connect and log in off the event loop (bead iuq84), then send
            # the test message through send(), which opens its own connection.
            await run_smtp_in_thread(probe)

            test_message = AlertMessage(
                title="Connection Test",
                message="This is a test message from Enhanced Channel Manager. "
                        "If you see this, your email alert is configured correctly!",
                notification_type="info",
                source="ECM Alert Test",
            )

            success = await self.send(test_message)
            if success:
                return True, f"Test email sent to {', '.join(to_emails)}"
            else:
                return False, "Connected but failed to send test email"

        except ssrf.SSRFError as exc:
            return False, f"{ssrf.refusal_operator_text(SMTP_HOST_SUBJECT, exc)}."
        except smtplib.SMTPAuthenticationError:
            return False, "SMTP authentication failed - check Email Settings"
        except smtplib.SMTPConnectError:
            return False, f"Could not connect to SMTP server - check Email Settings"
        except TimeoutError:
            return False, f"Connection timed out - check Email Settings"
        except Exception as e:
            # An SMTP server's reply can echo the account or more (security
            # review F3): fixed message out, scrubbed detail to the log.
            reply = smtp_failure_log_text(e)
            if reply is not None:
                logger.warning("[ALERTS-SMTP] Connection test for %s failed: %s", self.name, reply)
            else:
                logger.warning(
                    "[ALERTS-SMTP] Connection test for %s failed: %s: %s",
                    self.name, type(e).__name__, redact_exception_text(e),
                )
            return False, "SMTP test failed - check Email Settings; see the backend log"

    async def send_digest(self, messages: List[AlertMessage]) -> bool:
        """Send a digest of multiple messages as a nicely formatted email."""
        if not messages:
            return True

        if len(messages) == 1:
            return await self.send(messages[0])

        # Get shared SMTP configuration
        smtp_config = self._get_smtp_config()
        if not smtp_config:
            logger.error("[ALERTS-SMTP] SMTP method %s: Shared SMTP settings not configured", self.name)
            return False

        smtp_host = smtp_config["smtp_host"]
        smtp_port = smtp_config["smtp_port"]
        from_email = smtp_config["from_email"]
        from_name = smtp_config["from_name"]

        # Canonical shape is list[str] (bd-9vz32); legacy str rows still read.
        to_emails = _coerce_to_emails_to_list(self.config.get("to_emails"))
        if not to_emails:
            logger.error("[ALERTS-SMTP] SMTP method %s: No recipients configured", self.name)
            return False

        # Count by type
        counts = {"success": 0, "error": 0, "warning": 0, "info": 0}
        for msg in messages:
            counts[msg.notification_type] = counts.get(msg.notification_type, 0) + 1

        # Build summary for subject
        summary_parts = []
        if counts["success"]:
            summary_parts.append(f"{counts['success']} success")
        if counts["error"]:
            summary_parts.append(f"{counts['error']} error")
        if counts["warning"]:
            summary_parts.append(f"{counts['warning']} warning")

        subject = f"ECM Digest: {', '.join(summary_parts) if summary_parts else f'{len(messages)} notifications'}"

        # Build HTML digest
        html = self._build_html_digest(messages, counts)
        plain = self._build_plain_digest(messages, counts)

        # Create email
        msg = MIMEMultipart("alternative")
        msg["Subject"] = subject
        msg["From"] = f"{from_name} <{from_email}>"
        msg["To"] = ", ".join(to_emails)

        msg.attach(MIMEText(plain, "plain"))
        msg.attach(MIMEText(html, "html"))

        # Send using shared SMTP settings
        use_tls = smtp_config["use_tls"]
        use_ssl = smtp_config["use_ssl"]
        smtp_user = smtp_config["smtp_user"] or None
        smtp_password = smtp_config["smtp_password"] or None

        def deliver(scope: SMTPCancelScope) -> None:
            # Bead nnqqz: refused hosts raise SSRFError before any socket.
            server = scope.attach(open_smtp(smtp_host, smtp_port, use_ssl=use_ssl, timeout=10))

            try:
                if use_tls and not use_ssl:
                    scope.checkpoint()
                    server.starttls(context=ssl.create_default_context())

                if smtp_user and smtp_password:
                    scope.checkpoint()
                    server.login(smtp_user, smtp_password)

                logger.debug("[ALERTS-SMTP] SMTP method %s: Sending digest with %s alerts", self.name, len(messages))
                scope.checkpoint()
                server.sendmail(from_email, to_emails, msg.as_string())
            finally:
                close_smtp(server)

        try:
            # Off the event loop, as in send() (beads iuq84, t68y7).
            await run_smtp_in_thread(deliver)
            logger.info("[ALERTS-SMTP] SMTP method %s: Digest sent with %s alerts", self.name, len(messages))
            return True

        except ssrf.SSRFError:
            logger.error(
                "[ALERTS-SMTP] SMTP method %s: digest not sent, SMTP host refused by the "
                "outbound address policy",
                self.name,
            )
            return False
        except Exception as e:
            # Bead v6i92: a server refusal by its reply code only, as in send().
            logger.error(
                "[ALERTS-SMTP] SMTP method %s: Failed to send digest: %s",
                self.name, smtp_failure_log_text(e) or redact_exception(e),
            )
            return False

    def _build_html_digest(self, messages: List[AlertMessage], counts: dict) -> str:
        """Build an HTML digest email body."""
        colors = {
            "info": "#3B82F6",
            "success": "#22C55E",
            "warning": "#F59E0B",
            "error": "#EF4444",
        }

        # Determine header color based on worst status
        if counts.get("error", 0) > 0:
            header_color = colors["error"]
        elif counts.get("warning", 0) > 0:
            header_color = colors["warning"]
        else:
            header_color = colors["success"]

        # Build summary line
        summary_parts = []
        if counts.get("success", 0):
            summary_parts.append(f"{counts['success']} succeeded")
        if counts.get("error", 0):
            summary_parts.append(f"{counts['error']} failed")
        if counts.get("warning", 0):
            summary_parts.append(f"{counts['warning']} warnings")
        if counts.get("info", 0):
            summary_parts.append(f"{counts['info']} info")

        html = f"""
        <html>
        <head>
            <style>
                body {{ font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif; }}
                .container {{ max-width: 600px; margin: 0 auto; padding: 20px; }}
                .header {{ background-color: {header_color}; color: white; padding: 15px; border-radius: 8px 8px 0 0; }}
                .header h2 {{ margin: 0; font-size: 18px; }}
                .summary {{ font-size: 14px; margin-top: 5px; opacity: 0.9; }}
                .body {{ background-color: #f8f9fa; padding: 20px; border: 1px solid #e9ecef; border-top: none; border-radius: 0 0 8px 8px; }}
                .alert-item {{ padding: 12px; margin-bottom: 10px; border-radius: 6px; border-left: 4px solid; background: white; }}
                .alert-success {{ border-color: #22C55E; }}
                .alert-error {{ border-color: #EF4444; }}
                .alert-warning {{ border-color: #F59E0B; }}
                .alert-info {{ border-color: #3B82F6; }}
                .alert-title {{ font-weight: 600; margin-bottom: 4px; }}
                .alert-message {{ font-size: 14px; color: #666; }}
                .footer {{ font-size: 12px; color: #999; margin-top: 15px; padding-top: 15px; border-top: 1px solid #e9ecef; }}
            </style>
        </head>
        <body>
            <div class="container">
                <div class="header">
                    <h2>ECM Notification Digest</h2>
                    <div class="summary">{' | '.join(summary_parts)}</div>
                </div>
                <div class="body">
        """

        for message in messages:
            emoji = self.get_emoji(message.notification_type)
            alert_class = _escape_html(f"alert-{message.notification_type}")
            html += f"""
                    <div class="alert-item {alert_class}">
                        <div class="alert-title">{emoji} {_escape_html(message.title or 'Notification')}</div>
                        <div class="alert-message">{_escape_html(message.message)}</div>
                    </div>
            """

        now = messages[0].timestamp if messages else None
        time_str = now.strftime('%Y-%m-%d %H:%M:%S UTC') if now else ''

        html += f"""
                    <div class="footer">
                        Sent from Enhanced Channel Manager<br>
                        {time_str}
                    </div>
                </div>
            </div>
        </body>
        </html>
        """
        return html

    def _build_plain_digest(self, messages: List[AlertMessage], counts: dict) -> str:
        """Build a plain text digest."""
        parts = ["ECM NOTIFICATION DIGEST", "=" * 40, ""]

        # Summary
        summary_parts = []
        if counts.get("success", 0):
            summary_parts.append(f"{counts['success']} succeeded")
        if counts.get("error", 0):
            summary_parts.append(f"{counts['error']} failed")
        if counts.get("warning", 0):
            summary_parts.append(f"{counts['warning']} warnings")
        if counts.get("info", 0):
            summary_parts.append(f"{counts['info']} info")

        parts.append(f"Summary: {', '.join(summary_parts)}")
        parts.append("")
        parts.append("-" * 40)

        for message in messages:
            label = self.TYPE_LABELS.get(message.notification_type, "[NOTIFICATION]")
            parts.append(f"{label} {message.title or 'Notification'}")
            parts.append(f"  {message.message}")
            parts.append("")

        parts.append("-" * 40)
        parts.append("Sent from Enhanced Channel Manager")

        return "\n".join(parts)
