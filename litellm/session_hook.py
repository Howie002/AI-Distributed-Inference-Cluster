"""
KV-cache-friendly sticky routing for the cluster LiteLLM proxy (2026-12-15).

Why: a model served by more than one box (Foundation MOE Gen 2 on Death Star 2 and
Nano 2) is routed least-busy, so an agent run or a chat could bounce between boxes
from one step to the next. Each box keeps the conversation's prompt in its KV cache
(llama.cpp cache_prompt, vLLM prefix caching); landing on the other box means reading
the whole prompt again. Measured on the shadow proxy: without this, 3 of 6 four-turn
conversations moved mid-conversation; with it, 0 of 6.

How:
1. async_pre_call_hook gives each chat request a session id, unless the app sent one
   (`x-litellm-session-id: <id>`, at least 8 characters, letters/digits/-/_):
   a hash of the model, the first system message and the first user message. A run
   or chat re-sends that same opening on every step, so its steps share one id.
2. async_filter_deployments (called by the Router for every callback) keeps a session
   on the box that served it last, for TTL_SECONDS. A new session is left to
   least-busy, so different conversations still spread across the boxes.
3. A box that failed in the last FAILED_HOLD_SECONDS is never pinned to: the Router's
   own retry then goes to a healthy box, which becomes the session's new home.
   (LiteLLM's built-in `session_affinity` check pins retries to the dead box until its
   cooldown, and the first requests fail: tested, which is why this exists.)

Loaded by litellm_settings.callbacks: session_hook.proxy_handler_instance
(agent/agent.py writes it next to cluster_config.yaml). Nothing here can block a
request: any error falls back to the Router's normal choice.
"""
import hashlib
import json
import time
from collections import OrderedDict
from typing import Any, Optional

from litellm.integrations.custom_logger import CustomLogger

TTL_SECONDS = 900
FAILED_HOLD_SECONDS = 60
MAX_SESSIONS = 20000
_CHAT_CALLS = {"completion", "acompletion", "text_completion", "atext_completion"}


def _text(content: Any) -> str:
    if isinstance(content, str):
        return content
    try:
        return json.dumps(content, sort_keys=True, separators=(",", ":"), default=str)
    except Exception:
        return str(content)


def prefix_session_id(model: str, messages: Any) -> Optional[str]:
    """Stable id from the conversation's opening: first system + first user message."""
    if not isinstance(messages, list) or not messages:
        return None
    system = next((m.get("content") for m in messages if isinstance(m, dict) and m.get("role") in ("system", "developer")), "")
    user = next((m.get("content") for m in messages if isinstance(m, dict) and m.get("role") == "user"), None)
    if user is None:
        return None
    h = hashlib.sha256()
    for part in (str(model), _text(system), _text(user)):
        h.update(part.encode("utf-8", "replace"))
        h.update(b"\x00")
    return "pfx-" + h.hexdigest()[:32]


def _session_of(kwargs: Optional[dict]) -> Optional[str]:
    if not isinstance(kwargs, dict):
        return None
    for key in ("metadata", "litellm_metadata"):
        md = kwargs.get(key)
        if isinstance(md, dict) and md.get("session_id"):
            return str(md["session_id"])
    lp = kwargs.get("litellm_params")
    if isinstance(lp, dict):
        md = lp.get("metadata")
        if isinstance(md, dict) and md.get("session_id"):
            return str(md["session_id"])
    return None


def _deployment_id(d: dict) -> Optional[str]:
    info = d.get("model_info") if isinstance(d, dict) else None
    if isinstance(info, dict) and info.get("id") is not None:
        return str(info["id"])
    return None


def _model_id_of(kwargs: Optional[dict]) -> Optional[str]:
    if not isinstance(kwargs, dict):
        return None
    slo = kwargs.get("standard_logging_object")
    if isinstance(slo, dict) and slo.get("model_id"):
        return str(slo["model_id"])
    lp = kwargs.get("litellm_params")
    if isinstance(lp, dict):
        info = lp.get("model_info")
        if isinstance(info, dict) and info.get("id") is not None:
            return str(info["id"])
    return None


class PrefixSessionHook(CustomLogger):
    def __init__(self):
        super().__init__()
        self.sessions: "OrderedDict[str, tuple]" = OrderedDict()  # session -> (model_id, expires)
        self.failed: dict = {}  # model_id -> time of last failure

    # 1. name the session
    async def async_pre_call_hook(self, user_api_key_dict, cache, data: dict, call_type):
        try:
            if call_type not in _CHAT_CALLS:
                return data
            md = data.get("metadata")
            if not isinstance(md, dict):
                md = {}
                data["metadata"] = md
            if not md.get("session_id"):
                sid = prefix_session_id(data.get("model", ""), data.get("messages"))
                if sid:
                    md["session_id"] = sid
        except Exception:
            pass
        return data

    def _recently_failed(self, model_id: str) -> bool:
        t = self.failed.get(model_id)
        return t is not None and time.time() - t < FAILED_HOLD_SECONDS

    # 2. keep it on its box
    async def async_filter_deployments(self, model, healthy_deployments, messages, request_kwargs=None, parent_otel_span=None):
        try:
            if not healthy_deployments or len(healthy_deployments) < 2:
                return healthy_deployments
            usable = [d for d in healthy_deployments if not self._recently_failed(_deployment_id(d) or "")]
            if not usable:
                return healthy_deployments
            sid = _session_of(request_kwargs)
            if sid:
                pin = self.sessions.get(sid)
                if pin and pin[1] > time.time():
                    for d in usable:
                        if _deployment_id(d) == pin[0]:
                            return [d]
            return usable
        except Exception:
            return healthy_deployments

    # 3. remember where it went, and which box just failed
    async def async_log_success_event(self, kwargs, response_obj, start_time, end_time):
        try:
            sid, mid = _session_of(kwargs), _model_id_of(kwargs)
            if sid and mid:
                self.sessions[sid] = (mid, time.time() + TTL_SECONDS)
                self.sessions.move_to_end(sid)
                while len(self.sessions) > MAX_SESSIONS:
                    self.sessions.popitem(last=False)
                self.failed.pop(mid, None)
        except Exception:
            pass

    async def async_log_failure_event(self, kwargs, response_obj, start_time, end_time):
        try:
            # Only the box's own trouble counts: a bad request from an app (4xx) says nothing about the box.
            exc = kwargs.get("exception") if isinstance(kwargs, dict) else None
            status = getattr(exc, "status_code", None)
            if isinstance(status, int) and status < 500 and status not in (408, 429):
                return
            mid = _model_id_of(kwargs)
            if mid:
                self.failed[mid] = time.time()
        except Exception:
            pass


proxy_handler_instance = PrefixSessionHook()
