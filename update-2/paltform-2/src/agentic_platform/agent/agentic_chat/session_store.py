"""Session persistence for the agentic chat agent, backed by the memory gateway.

Failure policy (decided): if the memory gateway is unavailable the chat request
degrades to *no history* and still answers. Because the gateway's upsert replaces
the whole ``messages`` list, a degraded load MUST NOT be followed by a save: that
would overwrite the stored conversation with a single turn. ``save_turn`` therefore
skips whenever the matching load was degraded.
"""
import logging
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from agentic_platform.core.client.memory_gateway.memory_gateway_client import MemoryGatewayClient
from agentic_platform.core.models.memory_models import (
    GetSessionContextRequest,
    Message,
    SessionContext,
    UpsertSessionContextRequest,
)

logger = logging.getLogger(__name__)

DEFAULT_AGENT_ID = "agentic-chat"
MAX_TRACKED_REQUEST_IDS = 50
MAX_ERROR_CHARS = 200


@dataclass
class LoadedSession:
    messages: List[Message] = field(default_factory=list)
    metadata: Dict[str, Any] = field(default_factory=dict)
    # False means the gateway failed and this is NOT the real history.
    available: bool = True


class SessionStore:
    def __init__(
        self,
        client: Optional[Any] = None,
        agent_id: str = DEFAULT_AGENT_ID,
    ):
        self.client = client or MemoryGatewayClient
        self.agent_id = agent_id

    def _degraded(self, operation: str, exc: Exception) -> None:
        logger.warning(
            "memory_unavailable",
            extra={
                "event": "memory_unavailable",
                "operation": operation,
                "error_type": type(exc).__name__,
                "error": str(exc)[:MAX_ERROR_CHARS],
            },
        )

    def load(self, session_id: Optional[str]) -> LoadedSession:
        """Load stored history. Never raises; degrades to an empty, unavailable session."""
        if not session_id:
            return LoadedSession()
        try:
            response = self.client.get_session_context(GetSessionContextRequest(session_id=session_id))
        except Exception as exc:
            self._degraded("load", exc)
            return LoadedSession(available=False)
        if not response.results:
            return LoadedSession()  # brand-new session: not an error
        stored = response.results[0]
        return LoadedSession(
            messages=list(stored.messages),
            metadata=dict(stored.session_metadata or {}),
        )

    def save_turn(
        self,
        session_id: Optional[str],
        loaded: LoadedSession,
        new_messages: List[Message],
        system_prompt: Optional[str] = None,
        request_id: Optional[str] = None,
        extra_metadata: Optional[Dict[str, Any]] = None,
    ) -> bool:
        """Persist history + this turn. Returns True only if it was written."""
        if not session_id:
            return False
        if not loaded.available:
            logger.warning(
                "memory_save_skipped",
                extra={"event": "memory_save_skipped", "reason": "history_load_degraded"},
            )
            return False

        metadata = {**loaded.metadata, **(extra_metadata or {})}
        if request_id:
            tracked = list(metadata.get("request_ids", []))
            tracked.append(request_id)
            metadata["request_ids"] = tracked[-MAX_TRACKED_REQUEST_IDS:]

        context = SessionContext(
            session_id=session_id,
            agent_id=self.agent_id,
            messages=[*loaded.messages, *new_messages],
            system_prompt=system_prompt,
            session_metadata=metadata,
        )
        try:
            self.client.upsert_session_context(UpsertSessionContextRequest(session_context=context))
        except Exception as exc:
            self._degraded("save", exc)
            return False
        return True
