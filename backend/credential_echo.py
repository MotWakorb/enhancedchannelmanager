"""Refuse a credentials object that echoes what a read returns instead of a secret.

Sync targets (beads ev1y8 and 5zt83) and cloud targets (bead 2vnvb) mask
every stored credential value on read and return
``{"error": "Could not decrypt"}`` for a row whose ciphertext cannot be
decrypted. A client that reads a target, edits it and writes the whole object
back would otherwise replace the real secret with what it read. Both routers
call :func:`refuse_credential_echo` on create and update.
"""
import logging
import re

from fastapi import HTTPException

from credential_sentinel import is_redaction_sentinel

logger = logging.getLogger(__name__)

# The read shape's ``credentials`` when the stored ciphertext cannot be
# decrypted. Both read sides use this constant, so the refusal below always
# matches what a read returns.
UNREADABLE_CREDENTIALS_ERROR = "Could not decrypt"

# The read shape's mask: "***" plus the last four characters, or "***" alone
# for a value of eight characters or fewer.
_MASKED_VALUE = re.compile(r"\*\*\*.{0,4}", re.DOTALL)


def masked_credential_fields(creds, prefix: str = "") -> list[str]:
    """The ``credentials`` keys whose value is the read shape's mask."""
    fields: list[str] = []
    if not isinstance(creds, dict):
        return fields
    for key, value in creds.items():
        name = f"{prefix}{key}"
        if isinstance(value, str) and _MASKED_VALUE.fullmatch(value):
            fields.append(name)
        elif isinstance(value, dict):
            fields.extend(masked_credential_fields(value, f"{name}."))
    return fields


def placeholder_credential_fields(creds, prefix: str = "") -> list[str]:
    """The ``credentials`` keys whose value is ECM's ``***REDACTED***`` placeholder."""
    fields: list[str] = []
    if not isinstance(creds, dict):
        return fields
    for key, value in creds.items():
        name = f"{prefix}{key}"
        if is_redaction_sentinel(value):
            fields.append(name)
        elif isinstance(value, dict):
            fields.extend(placeholder_credential_fields(value, f"{name}."))
    return fields


def refuse_credential_echo(creds, *, log_tag: str, subject: str) -> None:
    """400 when ``credentials`` echoes what a read returns instead of a secret.

    Three read-side shapes, one check:

    * the unreadable shape: a ``credentials`` object whose ``error`` key holds
      :data:`UNREADABLE_CREDENTIALS_ERROR`. Stored back, it would replace the
      ciphertext with a dict that cannot sign in;
    * ECM's ``***REDACTED***`` placeholder in any value, at any depth;
    * the masked values: a value that is exactly ``"***"`` followed by at most
      four characters, at any depth. A real value that starts with ``"***"``
      and is longer than seven characters is accepted (except the
      placeholder).

    Names the fields, never the values, in the response and the log line.

    Args:
        creds: the request's ``credentials`` value.
        log_tag: the caller's log prefix, without brackets (``SYNC``).
        subject: what is being saved, for the log line (``Sync target``).

    Raises:
        HTTPException: 400 when ``creds`` holds any of the three shapes.
    """
    if isinstance(creds, dict) and creds.get("error") == UNREADABLE_CREDENTIALS_ERROR:
        logger.warning("[%s] %s save refused: credentials echo the unreadable read shape", log_tag, subject)
        raise HTTPException(
            status_code=400,
            detail=(
                "credentials is the {\"error\": \"Could not decrypt\"} value ECM returns when "
                "the stored credentials could not be decrypted, not a secret. Enter the real "
                "credentials, or leave credentials out to keep the stored ones."
            ),
        )
    placeholders = placeholder_credential_fields(creds)
    if placeholders:
        logger.warning(
            "[%s] %s save refused: %d credential field(s) hold the redaction placeholder",
            log_tag, subject, len(placeholders),
        )
        raise HTTPException(
            status_code=400,
            detail=(
                f"{', '.join('credentials.' + field for field in placeholders)} "
                f"{'hold' if len(placeholders) > 1 else 'holds'} ECM's redaction placeholder, "
                "not the secret. Enter the real value, or leave credentials out to keep the "
                "stored ones."
            ),
        )
    fields = masked_credential_fields(creds)
    if fields:
        logger.warning(
            "[%s] %s save refused: %d credential field(s) hold the masked value",
            log_tag, subject, len(fields),
        )
        raise HTTPException(
            status_code=400,
            detail=(
                f"{', '.join('credentials.' + field for field in fields)} "
                f"{'hold' if len(fields) > 1 else 'holds'} the masked value ECM returns "
                "(\"***\" and up to 4 characters), not the secret. Enter the real value, "
                "or leave credentials out to keep the stored ones."
            ),
        )
