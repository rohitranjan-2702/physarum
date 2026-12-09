"""Deployed code version, injected at image build time."""
import os
from typing import Dict

UNKNOWN = "unknown"


def get_version_info() -> Dict[str, str]:
    """Return ``{"app_version", "git_sha"}`` from ``APP_VERSION`` / ``GIT_SHA``.

    Read on every call (not cached at import) so tests and late env injection work.
    """
    return {
        "app_version": os.getenv("APP_VERSION") or UNKNOWN,
        "git_sha": os.getenv("GIT_SHA") or UNKNOWN,
    }
