"""Bounded, content-free ACE traces and separate private recovery checkpoints."""

from collections import deque
import logging
from pathlib import Path
from threading import Lock
from time import monotonic, time
from uuid import uuid4

from utils import atomic_json_write

logger = logging.getLogger(__name__)
_TRACE_EVENTS = 192
_TRACE_FILES = 20
_STREAM_FLUSH_SECONDS = 1.0
_STREAM_FLUSH_CHARS = 4096


class ACEFlightRecorder:
    def __init__(self, profile: Path, session_id: str, request_text: str | None = None, *,
                 source_messages: list | None = None):
        self.id = uuid4().hex
        self.session_id = session_id
        self.request_text = request_text
        self._source_messages = source_messages
        self.trace_path = profile / "ace" / "traces" / f"{self.id}.json"
        self.checkpoint_path = profile / "ace" / "recovery" / f"{self.id}.json"
        self._events = deque(maxlen=_TRACE_EVENTS)
        self._started = self._last_flush = monotonic()
        self._request_started = None
        self._first = set()
        self._draft = []
        self._unflushed_chars = 0
        self._last_delta = None
        self._accepted = ""
        self._unfinished = ""
        self._tool_results = []
        self._pending_tools = set()
        self._handoff = None
        self._status = "running"
        self._lock = Lock()

    def _event(self, event, **fields):
        self._events.append({"event": event, "elapsed_s": round(monotonic() - self._started, 6), **fields})

    def event(self, event, *, flush=False, **fields):
        """Record only caller-supplied operational metadata, never model text."""
        with self._lock:
            self._event(event, **fields)
            if flush:
                self._flush_trace()

    def dispatch(self, **fields):
        with self._lock:
            if self._draft:
                # The previous dispatch's provisional text is still useful if
                # the next one fails before providing replacement text.
                self._unfinished = "".join(self._draft)
            self._draft = []
            self._unflushed_chars = 0
            self._request_started = monotonic()
            self._first.clear()
            self._last_delta = None
            self._event("dispatch", **fields)
            self._flush_trace()

    def delta(self, phase, text=None):
        """Observe phase timing, and periodically save scrubbed visible text."""
        with self._lock:
            if self._request_started is None or self._status != "running":
                return
            now = monotonic()
            first = phase not in self._first
            if first:
                self._first.add(phase)
                self._event("first_delta", phase=phase, after_dispatch_s=round(now - self._request_started, 6))
            gap = self._last_delta is not None and now - self._last_delta >= 2
            if gap:
                self._event("delta_gap", seconds=round(now - self._last_delta, 6), phase=phase)
            self._last_delta = now
            if first or gap:
                self._flush_trace()
            if text:
                self._draft.append(text)
                self._unflushed_chars += len(text)
                if (now - self._last_flush >= _STREAM_FLUSH_SECONDS
                        or self._unflushed_chars >= _STREAM_FLUSH_CHARS or len(self._draft) == 1):
                    self._flush_checkpoint()

    def checkpoint_text(self, accepted, unfinished):
        with self._lock:
            self._accepted, self._unfinished = accepted, unfinished
            self._draft = []
            self._unflushed_chars = 0
            self._event("checkpoint", accepted_chars=len(accepted), unfinished_chars=len(unfinished))
            self._flush_checkpoint()
            self._flush_trace()

    def tools_started(self, calls):
        with self._lock:
            self._pending_tools.update(call.id for call in calls if call.id)
            self._event("tool_batch", count=len(calls))
            self._flush_checkpoint()

    def tool_result(self, message):
        with self._lock:
            self._pending_tools.discard(message.get("tool_call_id"))
            self._tool_results.append(dict(message))
            self._event("tool_result", pending=len(self._pending_tools))
            self._flush_checkpoint()

    def save_handoff(self, text, *, source_messages=None):
        with self._lock:
            self._handoff = text
            if source_messages is not None:
                self._source_messages = list(source_messages)
            saved = self._flush_checkpoint()
            self._event("handoff", saved=saved)
            self._flush_trace()
            return saved

    def finish(self, result):
        with self._lock:
            completed = bool(result and result.get("completed"))
            interrupted = bool(result and result.get("interrupted"))
            self._status = "completed" if completed else ("interrupted" if interrupted else "incomplete")
            self._event("turn_end", status=self._status)
            self._flush_trace()
            if completed and not self._pending_tools:
                try:
                    self.checkpoint_path.unlink(missing_ok=True)
                except OSError:
                    logger.warning("Could not remove completed ACE recovery checkpoint")
                return False
            return self._flush_checkpoint()

    def _write(self, path, data):
        try:
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            atomic_json_write(path, data, indent=None)
            return True
        except (OSError, ValueError, TypeError):
            logger.warning("Could not write ACE %s", path.parent.name)
            return False

    def _flush_checkpoint(self):
        if not (self._accepted or self._unfinished or self._draft or self._pending_tools
                or self._tool_results or self._handoff):
            return False
        checkpoint = {
            "version": 1, "id": self.id, "session_id": self.session_id, "status": self._status,
            "request_text": self.request_text, "accepted_text": self._accepted,
            "unfinished_text": self._unfinished,
            "draft": "".join(self._draft), "tool_results": self._tool_results,
            "tool_outcomes_unknown": sorted(self._pending_tools),
        }
        if self._handoff:
            checkpoint["handoff"] = self._handoff
        if self._source_messages is not None:
            checkpoint["source_messages"] = self._source_messages
        saved = self._write(self.checkpoint_path, checkpoint)
        if saved:
            self._last_flush = monotonic()
            self._unflushed_chars = 0
        return saved

    def _flush_trace(self):
        if self._write(self.trace_path, {
            "version": 1, "id": self.id, "updated_at": time(), "events": list(self._events),
        }):
            try:
                paths = sorted(self.trace_path.parent.glob("*.json"), key=lambda path: path.stat().st_mtime)
                for path in paths[:-_TRACE_FILES]:
                    path.unlink(missing_ok=True)
            except OSError:
                # Another active turn may have pruned the same file.
                pass
