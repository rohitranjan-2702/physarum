"""Content policy for audit logs: hash-only by default, full text only outside prod.

Policy:
  * ``AUDIT_CONTENT_MODE=hash`` (default): log an HMAC-SHA256 digest and the length.
  * ``AUDIT_CONTENT_MODE=full``: also log the (truncated) text, but ONLY when
    ``ENVIRONMENT`` is a known non-production value. Anything else, including an
    unset ``ENVIRONMENT``, is treated as production and falls back to hash mode.
  * ``AUDIT_HASH_SALT``: secret key for the HMAC. Without it a short or guessable
    value (e.g. "yes") can be recovered by hashing candidates, so set it in prod.
"""
import hashlib
import hmac
import json
import logging
import os
from enum import Enum
from typing import Any, Dict, Optional

logger = logging.getLogger(__name__)

NON_PROD_ENVIRONMENTS = frozenset({"local", "dev", "development", "test"})
DEFAULT_MAX_CHARS = 8192


class ContentMode(str, Enum):
    HASH = "hash"
    FULL = "full"


def resolve_content_mode() -> ContentMode:
    """Resolve the mode from the environment, failing closed to HASH."""
    requested = (os.getenv("AUDIT_CONTENT_MODE") or "hash").strip().lower()
    if requested != ContentMode.FULL.value:
        return ContentMode.HASH
    environment = (os.getenv("ENVIRONMENT") or "").strip().lower()
    if environment in NON_PROD_ENVIRONMENTS:
        return ContentMode.FULL
    logger.warning(
        "AUDIT_CONTENT_MODE=full ignored outside a non-prod ENVIRONMENT; using hash mode",
        extra={"event": "audit_content_mode_downgraded"},
    )
    return ContentMode.HASH


class ContentPolicy:
    """Turns raw content into the loggable form dictated by the mode."""

    def __init__(
        self,
        mode: Optional[ContentMode] = None,
        max_chars: Optional[int] = None,
        salt: Optional[str] = None,
    ):
        self.mode = mode if mode is not None else resolve_content_mode()
        if max_chars is None:
            try:
                max_chars = int(os.getenv("AUDIT_MAX_CONTENT_CHARS", DEFAULT_MAX_CHARS))
            except ValueError:
                max_chars = DEFAULT_MAX_CHARS
        self.max_chars = max(0, max_chars)
        self._salt = salt if salt is not None else os.getenv("AUDIT_HASH_SALT", "")

    @staticmethod
    def _to_text(value: Any) -> str:
        if isinstance(value, str):
            return value
        return json.dumps(value, sort_keys=True, default=str, ensure_ascii=False)

    def digest(self, value: Any) -> str:
        text = self._to_text(value)
        return hmac.new(self._salt.encode(), text.encode(), hashlib.sha256).hexdigest()

    def render(self, value: Any) -> Optional[Dict[str, Any]]:
        """Return the loggable form of ``value`` (None stays None)."""
        if value is None:
            return None
        text = self._to_text(value)
        rendered: Dict[str, Any] = {
            "hash": self.digest(text),
            "alg": "hmac-sha256" if self._salt else "sha256",
            "len": len(text),
        }
        if self.mode is ContentMode.FULL:
            rendered["text"] = text[: self.max_chars]
            rendered["truncated"] = len(text) > self.max_chars
        return rendered
