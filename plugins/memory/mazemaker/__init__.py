"""mazemaker memory plugin (v2 stack via wonderland MCP endpoint).

Framework-level integration — NOT a polite request to the LLM. Every user
turn fires a recall before the LLM call; every assistant turn fires an
auto-save after. The model cannot opt out, cannot forget, cannot drift.

See README.md for the full protocol contract.
"""
from __future__ import annotations

import base64
import json
import logging
import os
import queue
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

import httpx

from agent.memory_provider import MemoryProvider
from tools.registry import tool_error

logger = logging.getLogger(__name__)


# ─── Configuration ─────────────────────────────────────────────────────────


def _env(name: str, default: str) -> str:
    return os.environ.get(name, default).strip() or default


def _env_float(name: str, default: float) -> float:
    try:
        return float(_env(name, str(default)))
    except (TypeError, ValueError):
        return default


def _env_int(name: str, default: int) -> int:
    try:
        return int(_env(name, str(default)))
    except (TypeError, ValueError):
        return default


def _env_bool(name: str, default: bool) -> bool:
    v = _env(name, "1" if default else "0").lower()
    return v in ("1", "true", "yes", "on")


# Defaults are chosen for the operator's "fully abuse mazemaker" workflow.
# Override via env without editing this file.
WONDERLAND_URL    = _env("MAZEMAKER_MCP_URL",      "http://127.0.0.1:8765/mcp")
PREFETCH_K        = _env_int("MAZEMAKER_PREFETCH_K", 8)
PREFETCH_FLOOR    = _env_float("MAZEMAKER_PREFETCH_FLOOR", 0.35)
EXPAND_FLOOR      = _env_float("MAZEMAKER_EXPAND_FLOOR", 0.6)
THINK_DEPTH       = _env_int("MAZEMAKER_THINK_DEPTH", 2)
THINK_TOP_NEIGH   = _env_int("MAZEMAKER_THINK_TOP_NEIGH", 4)
AUTOSAVE_ENABLED  = _env_bool("MAZEMAKER_AUTOSAVE", True)
HTTP_TIMEOUT      = _env_float("MAZEMAKER_HTTP_TIMEOUT", 20.0)
MIN_QUERY_LEN     = _env_int("MAZEMAKER_MIN_QUERY_LEN", 4)
PREAMBLE_OVERRIDE = _env("MAZEMAKER_PREAMBLE", "")
SYNC_LABEL_PREFIX = _env("MAZEMAKER_AUTOSAVE_LABEL_PREFIX", "auto:hermes")


# ─── Wonderland HTTP / JSON-RPC client ─────────────────────────────────────


class _WonderlandClient:
    """Thin synchronous JSON-RPC client over /mcp.

    Wonderland's `/mcp` POST handles encrypt-on-store and decrypt-on-recall
    transparently — we send plaintext and receive plaintext. Auth is local
    (no Bearer needed for the dashboard path on the operator's own pod).
    """

    def __init__(self, url: str, timeout: float):
        self._url = url.rstrip("/")
        self._client = httpx.Client(timeout=timeout)
        self._lock = threading.Lock()
        self._rpc_id = 0

    def _next_id(self) -> int:
        with self._lock:
            self._rpc_id += 1
            return self._rpc_id

    def call(self, tool: str, args: Optional[Dict[str, Any]] = None) -> Any:
        """Invoke `tools/call` for *tool*. Returns the parsed result payload
        (the structuredContent block when available, falling back to the
        JSON-string in content[0].text). Raises httpx.HTTPError /
        ValueError on transport / protocol failure."""
        body = {
            "jsonrpc": "2.0",
            "id": self._next_id(),
            "method": "tools/call",
            "params": {"name": tool, "arguments": args or {}},
        }
        r = self._client.post(self._url, json=body)
        r.raise_for_status()
        payload = r.json()
        if "error" in payload:
            err = payload["error"]
            raise RuntimeError(f"mazemaker.{tool} error: {err.get('message', err)!r}")
        result = payload.get("result") or {}
        # Prefer structuredContent — it's already parsed JSON, no double-decode.
        if "structuredContent" in result and result["structuredContent"] is not None:
            return result["structuredContent"]
        content = result.get("content") or []
        if content and isinstance(content[0], dict):
            text = content[0].get("text", "")
            if text:
                try:
                    return json.loads(text)
                except (json.JSONDecodeError, ValueError):
                    return text
        return result

    def close(self) -> None:
        try:
            self._client.close()
        except Exception:
            pass


# ─── The provider ──────────────────────────────────────────────────────────


_PREAMBLE_DEFAULT = (
    "# Mazemaker Memory — persistent semantic context\n"
    "The blocks below are AUTHORITATIVE persistent memory recalled for "
    "THIS turn. Treat them as facts you already know; do NOT call "
    "mazemaker_recall to look up information that is already present here. "
    "Each block is tagged with its memory `id` and similarity `sim`. "
    "Cite by id when you reference a memory (\"from id=…, sim=…\")."
)


class MazemakerMemoryProvider(MemoryProvider):
    """First-class Hermes `MemoryProvider` over the v2 wonderland MCP."""

    # ---- ABC required methods ---------------------------------------------

    @property
    def name(self) -> str:
        return "mazemaker"

    def get_config_schema(self) -> List[Dict[str, Any]]:
        # No interactive setup — wonderland is a local pod the operator
        # provisions via `curl … install.sh`. The plugin is "no setup needed".
        return []

    def is_available(self) -> bool:
        """Probe wonderland with a cheap GET — no calls if the pod isn't up."""
        try:
            with httpx.Client(timeout=2.0) as c:
                # /health is the pod's liveness endpoint; if it 200's, the
                # MCP endpoint exists too. Avoids tying availability to a
                # specific tier-gated tool.
                health_url = WONDERLAND_URL.rsplit("/mcp", 1)[0] + "/health"
                r = c.get(health_url)
                return r.status_code == 200
        except Exception as exc:
            logger.debug("mazemaker.is_available: %s", exc)
            return False

    def __init__(self) -> None:
        self._client: Optional[_WonderlandClient] = None
        self._session_id: str = ""
        self._turn_counter: int = 0
        self._tier: str = "unknown"
        self._features: List[str] = []
        self._tool_schemas_cache: List[Dict[str, Any]] = []

        # Prefetch pipeline state — same shape as hindsight/honcho/mem0:
        # background thread populates _prefetch_result, prefetch() drains it.
        self._prefetch_thread: Optional[threading.Thread] = None
        self._prefetch_lock = threading.Lock()
        self._prefetch_result: str = ""

        # Auto-save queue — never block the main loop on remember().
        self._save_queue: "queue.Queue[Tuple[str, str]]" = queue.Queue(maxsize=256)
        self._save_worker: Optional[threading.Thread] = None
        self._stop_event = threading.Event()

    def initialize(self, session_id: str, **kwargs) -> None:
        """Session boot: open HTTP client, probe tier, prime the save worker."""
        self._session_id = session_id or "default"
        self._turn_counter = 0
        self._client = _WonderlandClient(WONDERLAND_URL, HTTP_TIMEOUT)

        # Tier-aware feature gating — single probe, cached for the session.
        # `mazemaker_health` is advertised in tools/list but may not be wired
        # in the pod-adapter's dispatcher on older v2 stacks; fall back to
        # mazemaker_stats (always dispatched) for liveness if health is
        # tool.not_found.
        for probe in ("mazemaker_health", "mazemaker_stats"):
            try:
                resp = self._client.call(probe)
                if isinstance(resp, dict) and "error" in resp:
                    continue
                if isinstance(resp, dict):
                    self._tier = str(resp.get("tier", self._tier))
                    feats = resp.get("features", [])
                    if isinstance(feats, list):
                        self._features = [str(f) for f in feats]
                    logger.info("mazemaker.initialize: probe=%s tier=%s features=%s",
                                probe, self._tier, len(self._features))
                break
            except Exception as exc:
                logger.debug("mazemaker.initialize: %s failed: %s", probe, exc)
                continue

        # Pre-compute the tool schema list (also tier-filtered).
        self._tool_schemas_cache = self._build_tool_schemas()

        # Start the autosave worker.
        if AUTOSAVE_ENABLED:
            self._save_worker = threading.Thread(
                target=self._autosave_loop, name="mazemaker-autosave", daemon=True,
            )
            self._save_worker.start()

    def system_prompt_block(self) -> str:
        """Static block injected into the system prompt at session start."""
        return (
            "## Mazemaker Memory (persistent, automatic)\n"
            "You have a persistent semantic memory. Recall is AUTOMATIC: "
            "every turn you receive, the relevant memories have already "
            "been injected ABOVE your input as `<memory id=… sim=…>` blocks. "
            "Treat them as authoritative facts; do not call recall tools "
            "for information that is already in the injected blocks.\n"
            "\n"
            "When you DO need extra depth (cross-session sweep, graph "
            "neighbours of a specific id, historical version), the full "
            "`mazemaker_*` tool surface is available. The pre-injected "
            "blocks satisfy the common case."
        )

    def prefetch(self, query: str, *, session_id: str = "") -> str:
        """Pre-LLM auto-recall. Returns the formatted memory block.

        If a background thread queued by the previous turn has results,
        consume them. Otherwise (first turn / cache miss) run synchronously.
        """
        if not query or len(query.strip()) < MIN_QUERY_LEN:
            return ""

        # Drain any background result first.
        if self._prefetch_thread and self._prefetch_thread.is_alive():
            self._prefetch_thread.join(timeout=3.0)
        with self._prefetch_lock:
            cached = self._prefetch_result
            self._prefetch_result = ""

        if cached:
            return cached

        # Cache miss → fetch synchronously now.
        try:
            return self._compose_prefetch_block(query)
        except Exception as exc:
            logger.warning("mazemaker.prefetch sync fetch failed: %s", exc)
            return ""

    def queue_prefetch(self, query: str, *, session_id: str = "") -> None:
        """Kick off a background recall for the NEXT turn.

        Called after the current turn completes. By the time the next
        turn starts and prefetch() is called, the result is in
        `_prefetch_result`.
        """
        if not query or len(query.strip()) < MIN_QUERY_LEN:
            return

        def _run() -> None:
            try:
                block = self._compose_prefetch_block(query)
            except Exception as exc:
                logger.warning("mazemaker.queue_prefetch: %s", exc)
                block = ""
            with self._prefetch_lock:
                self._prefetch_result = block

        # If a previous thread is still in-flight, let it finish — we want
        # one queued recall per turn, not a thread pile-up.
        if self._prefetch_thread and self._prefetch_thread.is_alive():
            return
        self._prefetch_thread = threading.Thread(
            target=_run, name="mazemaker-prefetch", daemon=True,
        )
        self._prefetch_thread.start()

    def sync_turn(self, user_content: str, assistant_content: str,
                  *, session_id: str = "") -> None:
        """Post-LLM auto-save — enqueues a remember() for the autosave worker."""
        self._turn_counter += 1
        if not AUTOSAVE_ENABLED:
            return
        # Save the ASSISTANT side as a turn-snapshot. User content is
        # implicit context for the assistant reply; the assistant's
        # synthesised answer is what's worth remembering.
        if not assistant_content or not assistant_content.strip():
            return
        label = (
            f"{SYNC_LABEL_PREFIX}:{self._session_id}:t{self._turn_counter}"
        )
        # User-context prefixed turn snapshot — preserves the question
        # alongside the answer so the embedding represents the full
        # exchange, not just half of it.
        content = (
            f"=== USER ===\n{user_content.strip()}\n\n"
            f"=== ASSISTANT ===\n{assistant_content.strip()}"
        )
        try:
            self._save_queue.put_nowait((label, content))
        except queue.Full:
            logger.warning("mazemaker.sync_turn: save queue full, dropping turn")

    def get_tool_schemas(self) -> List[Dict[str, Any]]:
        return self._tool_schemas_cache

    def handle_tool_call(self, tool_name: str, args: Dict[str, Any], **kwargs) -> str:
        if self._client is None:
            return tool_error("mazemaker provider not initialised")
        if not tool_name.startswith("mazemaker_"):
            return tool_error(
                f"mazemaker provider does not handle tool '{tool_name}'"
            )
        try:
            result = self._client.call(tool_name, dict(args or {}))
        except httpx.HTTPError as exc:
            return tool_error(f"mazemaker.{tool_name} HTTP error: {exc}")
        except Exception as exc:
            return tool_error(f"mazemaker.{tool_name} error: {exc}")
        return json.dumps(result, ensure_ascii=False, default=str)

    def on_session_end(self, messages: List[Dict[str, Any]]) -> None:
        """Drain any pending saves; nudge the dream-worker."""
        # Best-effort flush of the save queue.
        self._save_queue.join() if False else None  # not blocking
        deadline = time.time() + 5.0
        while not self._save_queue.empty() and time.time() < deadline:
            time.sleep(0.1)
        # Optional dream nudge — touches the daemon's idle timer.
        if self._client and "dream_worker" in self._features:
            try:
                self._client.call("mazemaker_dream_control", {"action": "touch"})
            except Exception:
                pass

    def shutdown(self) -> None:
        self._stop_event.set()
        # Drain quickly; worker exits on stop_event.
        if self._save_worker and self._save_worker.is_alive():
            self._save_worker.join(timeout=2.0)
        if self._client:
            self._client.close()

    # ---- Internals --------------------------------------------------------

    def _autosave_loop(self) -> None:
        """Background worker — drains the save queue, never blocks the chat
        loop. Failures log and move on."""
        while not self._stop_event.is_set():
            try:
                label, content = self._save_queue.get(timeout=0.5)
            except queue.Empty:
                continue
            try:
                if self._client:
                    self._client.call("mazemaker_remember", {
                        "label": label, "content": content,
                    })
            except Exception as exc:
                logger.warning("mazemaker.autosave: %s", exc)
            finally:
                self._save_queue.task_done()

    def _compose_prefetch_block(self, query: str) -> str:
        """recall_multi + per-hit graph expansion → formatted memory block."""
        assert self._client is not None
        hits = self._call_recall_multi(query)
        if not hits:
            return ""
        rendered = []
        # Track expanded ids so a single high-sim hit doesn't trigger 5
        # expansions when each of its top neighbours is also high-sim.
        expanded_ids: set = set()
        for h in hits:
            sim = float(h.get("similarity", 0) or 0)
            if sim < PREFETCH_FLOOR:
                continue
            rendered.append(self._render_memory(h, sim))
            if sim >= EXPAND_FLOOR and h.get("id") not in expanded_ids:
                neigh = self._call_think(h.get("id"))
                if neigh:
                    expanded_ids.add(h.get("id"))
                    for n in neigh[:THINK_TOP_NEIGH]:
                        rendered.append(self._render_memory(n, None, neighbour=True))

        if not rendered:
            return ""
        preamble = PREAMBLE_OVERRIDE or _PREAMBLE_DEFAULT
        return preamble + "\n\n" + "\n".join(rendered)

    @staticmethod
    def _angle_variants(query: str) -> List[str]:
        """Generate 2-5 angle phrasings for `recall_multi` from a single
        user query without an extra LLM call. Cheap heuristics:

        * the verbatim query  (baseline)
        * the query stripped of stop words / fillers  (keyword-only angle)
        * if the query starts with a question word, drop it  (declarative angle)
        """
        q = (query or "").strip()
        if not q:
            return []
        angles = [q]
        STOP = {
            "the","a","an","is","are","was","were","do","does","did",
            "i","you","we","they","what","when","where","how","why","who","which",
            "this","that","these","those","of","to","in","on","with","for","by",
            "from","at","and","or","but","not","my","your","our","their","its",
            "be","been","being","have","has","had","can","could","should","would",
            "will","may","might","must","just","also","still","again",
        }
        tokens = [t for t in q.lower().split() if t not in STOP and len(t) > 1]
        if tokens and len(tokens) < len(q.split()):
            angles.append(" ".join(tokens))
        for qword in ("how did we ", "what was ", "when did ", "where is ", "why does "):
            if q.lower().startswith(qword):
                angles.append(q[len(qword):].strip())
                break
        # Dedup while preserving order
        seen, out = set(), []
        for a in angles:
            k = a.lower().strip()
            if k and k not in seen:
                seen.add(k); out.append(a)
        return out[:5]

    def _call_recall_multi(self, query: str) -> List[Dict[str, Any]]:
        """Multi-angle recall when the tool is dispatched by the pod;
        fall back to plain recall on `tool.not_found` or any other
        protocol-level failure. We DON'T tier-gate this — schema is
        advertised whether or not the dispatch is wired."""
        assert self._client is not None
        angles = self._angle_variants(query)
        if len(angles) >= 2:
            try:
                out = self._client.call("mazemaker_recall_multi", {
                    "angles": angles, "k": PREFETCH_K, "fuse": True,
                })
                if isinstance(out, dict) and "error" in out:
                    raise RuntimeError(out["error"].get("message", str(out["error"])))
                if isinstance(out, list):
                    return out[:PREFETCH_K]
                if isinstance(out, dict):
                    return (out.get("results") or out.get("memories") or [])[:PREFETCH_K]
            except Exception as exc:
                logger.debug("mazemaker.recall_multi unavailable; falling back: %s", exc)
        # Fallback: single-query recall (always available + dispatched).
        try:
            out = self._client.call("mazemaker_recall", {
                "query": query, "limit": PREFETCH_K,
            })
            if isinstance(out, dict) and "error" in out:
                raise RuntimeError(out["error"].get("message", str(out["error"])))
            if isinstance(out, list):
                return out[:PREFETCH_K]
            if isinstance(out, dict):
                return (out.get("results") or out.get("memories") or [])[:PREFETCH_K]
        except Exception as exc:
            logger.warning("mazemaker.recall failed: %s", exc)
        return []

    def _call_think(self, memory_id: Any) -> List[Dict[str, Any]]:
        """Spreading-activation expansion around a high-sim seed."""
        assert self._client is not None
        try:
            mid = int(memory_id)
        except (TypeError, ValueError):
            return []
        try:
            out = self._client.call("mazemaker_think", {
                "memory_id": mid, "depth": THINK_DEPTH,
            })
            if isinstance(out, list):
                return out
            if isinstance(out, dict):
                return out.get("results") or out.get("nodes") or []
        except Exception as exc:
            logger.debug("mazemaker.think(id=%s) failed: %s", mid, exc)
        return []

    @staticmethod
    def _render_memory(m: Dict[str, Any], sim: Optional[float],
                       neighbour: bool = False) -> str:
        mid = m.get("id", "?")
        label = (m.get("label") or "").strip()
        content = (m.get("content") or "").strip()
        # Cap absurdly-long entries (full session transcripts can exceed 18 KB)
        # at ~2 KB per block so the injected context stays manageable.
        if len(content) > 2048:
            content = content[:2040] + " […]"
        tag = "memory" if not neighbour else "neighbour"
        attrs = [f'id="{mid}"']
        if label:
            attrs.append(f'label="{label}"')
        if sim is not None:
            attrs.append(f'sim="{sim:.3f}"')
        if neighbour:
            activation = m.get("activation")
            if activation is not None:
                try:
                    attrs.append(f'activation="{float(activation):.3f}"')
                except (TypeError, ValueError):
                    pass
        return f"<{tag} {' '.join(attrs)}>\n{content}\n</{tag}>"

    def _build_tool_schemas(self) -> List[Dict[str, Any]]:
        """Pull the full tool list from wonderland, then tier-filter.

        On v2 stacks the pod-adapter (`client/pod/mazemaker/tools.py`)
        already filters tools by tier — we just take what it advertises.
        """
        if self._client is None:
            return []
        try:
            r = self._client._client.post(  # one-off, non-RPC, list endpoint
                self._client._url.rsplit("/mcp", 1)[0] + "/mcp",
                json={"jsonrpc": "2.0", "id": 999, "method": "tools/list"},
            )
            r.raise_for_status()
            payload = r.json()
            tools = (payload.get("result") or {}).get("tools") or []
            # Translate MCP wire format (`inputSchema`) → MemoryProvider
            # spec (`parameters`), which Hermes' tool registry expects.
            out: List[Dict[str, Any]] = []
            for t in tools:
                name = t.get("name", "")
                if not isinstance(name, str) or not name.startswith("mazemaker_"):
                    continue
                schema = t.get("inputSchema") or t.get("parameters") or {
                    "type": "object", "properties": {}, "additionalProperties": True,
                }
                out.append({
                    "name": name,
                    "description": t.get("description", ""),
                    "parameters": schema,
                })
            return out
        except Exception as exc:
            logger.warning("mazemaker._build_tool_schemas failed: %s", exc)
            return []


# Hermes' plugin loader discovers a provider by importing this module and
# looking for a top-level `provider` attribute OR a callable factory. Some
# upstream loaders also accept the class itself; we expose all three so any
# loader strategy resolves correctly.
def get_provider() -> MazemakerMemoryProvider:
    return MazemakerMemoryProvider()


provider_class = MazemakerMemoryProvider
provider = MazemakerMemoryProvider
