"""One structured audit record per chat request.

Metadata (ids, model, usage, timings, tool names) is always logged in clear. Content
(prompt, messages, tool arguments/results) goes through ``ContentPolicy``: hash-only
in production. The full conversation is recoverable from the session store (memory
gateway), which is access-controlled, not from logs.

``AuditRecord.emit`` never raises: auditing must not break a chat response.
"""
import logging
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from pydantic import BaseModel, Field, PrivateAttr

from agentic_platform.core.context.correlation_context import (
    get_agent_id,
    get_request_id,
    get_session_id,
    get_user_id,
)
from agentic_platform.core.observability.redaction import ContentPolicy
from agentic_platform.core.observability.version import get_version_info

logger = logging.getLogger(__name__)

EVENT_NAME = "chat_request_completed"
MAX_ERROR_CHARS = 500


class ToolCallRecord(BaseModel):
    id: Optional[str] = None
    name: str
    duration_ms: Optional[float] = None
    is_error: bool = False
    # Raw content: never dumped directly, rendered through ContentPolicy.
    arguments: Any = Field(default=None, exclude=True)
    result: Any = Field(default=None, exclude=True)


class AuditRecord(BaseModel):
    request_id: Optional[str] = None
    session_id: Optional[str] = None
    user_id: Optional[str] = None
    agent_id: Optional[str] = None
    started_at: str
    duration_ms: Optional[float] = None
    status: str = "ok"
    error: Optional[str] = None
    streamed: bool = False
    app_version: str = "unknown"
    git_sha: str = "unknown"
    model_alias: Optional[str] = None
    resolved_model: Optional[str] = None
    params: Dict[str, Any] = Field(default_factory=dict)
    history_len: int = 0
    history_loaded: Optional[bool] = None
    history_saved: Optional[bool] = None
    usage: Dict[str, Optional[int]] = Field(default_factory=dict)
    stop_reason: Optional[str] = None
    ttft_ms: Optional[float] = None
    tool_calls: List[ToolCallRecord] = Field(default_factory=list)

    # Raw content (excluded from model_dump; rendered via ContentPolicy).
    system_prompt: Optional[str] = Field(default=None, exclude=True)
    user_message: Optional[str] = Field(default=None, exclude=True)
    assistant_message: Optional[str] = Field(default=None, exclude=True)
    history: List[str] = Field(default_factory=list, exclude=True)

    _t0: float = PrivateAttr(default_factory=time.monotonic)
    _tool_t0: Dict[str, float] = PrivateAttr(default_factory=dict)
    _finished: bool = PrivateAttr(default=False)

    @classmethod
    def start(cls, **fields: Any) -> "AuditRecord":
        """Begin a record, defaulting ids from the current request context."""
        version = get_version_info()
        defaults: Dict[str, Any] = {
            "request_id": get_request_id(),
            "session_id": get_session_id(),
            "agent_id": get_agent_id(),
            "user_id": get_user_id(),
            "started_at": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
            "app_version": version["app_version"],
            "git_sha": version["git_sha"],
        }
        for key, value in defaults.items():
            fields.setdefault(key, value)
        return cls(**fields)

    # ---- tool calls -------------------------------------------------------
    def add_tool_call(self, tool_id: Optional[str], name: str, arguments: Any = None) -> None:
        self.tool_calls.append(ToolCallRecord(id=tool_id, name=name, arguments=arguments))
        self._tool_t0[tool_id or f"#{len(self.tool_calls) - 1}"] = time.monotonic()

    def add_tool_result(self, tool_id: Optional[str], result: Any, is_error: bool = False) -> None:
        call = next((c for c in reversed(self.tool_calls) if c.id == tool_id and c.result is None), None)
        if call is None:
            # Result with no matching call (e.g. id missing): keep it rather than lose it.
            call = ToolCallRecord(id=tool_id, name="unknown")
            self.tool_calls.append(call)
        call.result = result
        call.is_error = is_error
        started = self._tool_t0.pop(tool_id or "", None)
        if started is not None:
            call.duration_ms = round((time.monotonic() - started) * 1000, 2)

    # ---- timings / outcome -----------------------------------------------
    def mark_first_token(self) -> None:
        if self.ttft_ms is None:
            self.ttft_ms = round((time.monotonic() - self._t0) * 1000, 2)

    def set_usage(
        self,
        input_tokens: Optional[int] = None,
        output_tokens: Optional[int] = None,
        stop_reason: Optional[str] = None,
    ) -> None:
        self.usage = {"input_tokens": input_tokens, "output_tokens": output_tokens}
        if stop_reason is not None:
            self.stop_reason = stop_reason

    def fail(self, exc: BaseException) -> None:
        self.status = "error"
        self.error = f"{type(exc).__name__}: {exc}"[:MAX_ERROR_CHARS]

    def finish(self) -> None:
        if self._finished:
            return
        self._finished = True
        self.duration_ms = round((time.monotonic() - self._t0) * 1000, 2)

    # ---- output -----------------------------------------------------------
    def to_log_dict(self, policy: Optional[ContentPolicy] = None) -> Dict[str, Any]:
        policy = policy or ContentPolicy()
        out = self.model_dump(mode="json")
        out["content_mode"] = policy.mode.value
        out["system_prompt"] = policy.render(self.system_prompt)
        out["user_message"] = policy.render(self.user_message)
        out["assistant_message"] = policy.render(self.assistant_message)
        out["history"] = [policy.render(m) for m in self.history]
        for dumped, call in zip(out["tool_calls"], self.tool_calls):
            dumped["arguments"] = policy.render(call.arguments)
            dumped["result"] = policy.render(call.result)
        return out

    def emit(self, log: Optional[logging.Logger] = None, policy: Optional[ContentPolicy] = None) -> None:
        """Finish and log the record. Swallows (and reports) any failure."""
        try:
            self.finish()
            level = logging.ERROR if self.status == "error" else logging.INFO
            (log or logger).log(
                level,
                EVENT_NAME,
                extra={"event": EVENT_NAME, "audit": self.to_log_dict(policy)},
            )
        except Exception:  # pragma: no cover - defensive
            logger.exception("audit_emit_failed", extra={"event": "audit_emit_failed"})
