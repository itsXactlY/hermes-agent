# mazemaker memory plugin (v2)

First-class Hermes `MemoryProvider` for the Mazemaker memory stack — talks
to the local wonderland pod via its HTTP/MCP endpoint.

Why this plugin exists: the previous integration relied on the LLM
"complying" with tool-description instructions like *"call mazemaker_recall
BEFORE answering any history-touching question"*. Compliance is a wish, not
a contract. This plugin enforces the protocol in code:

| When | What this plugin does, in code, before/after the LLM |
|---|---|
| Session start | `mazemaker_health` → cache tier, available tools |
| Every user turn | `mazemaker_recall_multi(query, k=8)` → top hits with sim ≥ 0.35 |
| When a hit lands sim ≥ 0.6 | `mazemaker_think(memory_id, depth=2)` → spread-activation neighbours appended to the same context block |
| Pre-LLM | All hits + neighbours injected as `<memory id=… sim=…>…</memory>` blocks into the prompt — the model literally cannot ignore them |
| Post-LLM | `mazemaker_remember(label='auto:turn:<session>:<turn>', content=<assistant>)` non-blocking, queued |
| Tools surface | All 29 mazemaker tools available via `get_tool_schemas()` for explicit LLM calls when the prefetched context is not enough |
| Tier | If a tool's gate is closed (community-tier, no `dream_worker` etc.) the schema is hidden — no "wasted" calls |

## Configuration

```yaml
# ~/.hermes/config.yaml
memory:
  provider: mazemaker
```

```bash
# optional env overrides (defaults shown)
MAZEMAKER_MCP_URL=http://127.0.0.1:8765/mcp       # wonderland endpoint
MAZEMAKER_PREFETCH_K=8                            # recall_multi top-K
MAZEMAKER_PREFETCH_FLOOR=0.35                     # sim floor for inclusion
MAZEMAKER_EXPAND_FLOOR=0.6                        # sim threshold for graph expansion
MAZEMAKER_THINK_DEPTH=2                           # graph expansion depth
MAZEMAKER_AUTOSAVE=1                              # 0 disables post-LLM auto-save
MAZEMAKER_HTTP_TIMEOUT=20                         # seconds
```

## Survival across upstream merges

This plugin uses ONLY the public `MemoryProvider` ABC defined in
`agent/memory_provider.py`. No upstream-file edits, no monkey-patches, no
hidden hooks. Future upstream rebases that don't change the `MemoryProvider`
contract are zero-conflict.

## What the plugin does NOT do

- Speak Mazemaker's V1 SQLite plugin protocol (deprecated). The V1
  `python/__init__.py` MemoryProvider stays as the standalone backend for
  the `hermes-plugin/` install path; THIS plugin replaces it for v2 stack
  users who run the wonderland pod.
- Encrypt content. Wonderland does that.
- Embed text. Wonderland routes embedding to the embedding-worker sidecar
  (BAAI/bge-m3 on the v2 stack).
- Manage the dream cycle. The pod's dream-worker does that.
