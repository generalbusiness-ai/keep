# LangChain / LangGraph Integration

Initial integration for using keep as memory within LangChain and LangGraph applications. Provides a LangGraph `BaseStore`, LangChain tools, a retriever, and middleware.

## Installation

```bash
pip install keep-skill[langchain]
```

Or install the discovery shim (pulls in everything):
```bash
pip install langchain-keep
```

You still need an embedding/summarization provider configured — see [QUICKSTART.md](QUICKSTART.md).

## Components

### KeepStore — LangGraph BaseStore

`KeepStore` saves each LangGraph value as a Keep note.

```python
from keep.langchain import KeepStore

store = KeepStore()                    # default store (~/.keep)
store = KeepStore(store="~/.keep")     # explicit path
store = KeepStore(keeper=my_keeper)    # existing Keeper instance
```

Use with LangGraph:

```python
from langgraph.graph import StateGraph

graph = StateGraph(...)
graph.compile(store=store)
```

Use with [langmem](https://github.com/langchain-ai/langmem):

```python
from langmem import create_manage_memory_tool, create_search_memory_tool

tools = [
    create_manage_memory_tool(namespace=("memories", "{user_id}")),
    create_search_memory_tool(namespace=("memories", "{user_id}")),
]
```

#### Namespace-to-tag mapping

LangGraph uses hierarchical namespace tuples like `("memories", "alice")`. Keep uses flat key-value tags. The `namespace_keys` setting bridges these:

```python
# Default: namespace_keys=["user"]
# ("alice",) → {"user": "alice"}

# Custom mapping:
store = KeepStore(namespace_keys=["category", "user"])
# ("memories", "alice") → {"category": "memories", "user": "alice"}
```

These become regular Keep tags — visible to CLI, searchable, filterable:

```bash
keep list --tag user=alice            # Find notes for Alice
keep find "auth" -t category=memories # Search within a namespace
```

Configure in `keep.toml` instead of code:

```toml
[tags]
namespace_keys = ["category", "user"]
```

#### Keys and upgrades

Keep preserves ordinary IDs such as `team/project/fact`. A slash inside a key or a namespace component is encoded as `%2F`. For example, the key `"project/fact"` in `("team",)` becomes `team/project%2Ffact`. It can coexist with the key `"fact"` in `("team", "project")`. Keep records the full namespace even when only some levels have tag names.

Existing notes keep their IDs and history. Keep uses the original namespace tags to read older notes and records the full key on the next write. If a legacy note could represent more than one key, Keep raises `ValueError` with the note ID before changing it. Check the original application and its namespace settings, then confirm the intended split once. For example, if the old ID `team/project/fact` used a one-level namespace, run this on the original store.

```python
store.identify_legacy_key(("team",), "project/fact")
```

This records the split without rewriting the text or moving the note. If an older write already replaced a value, check the note's history or a backup for the earlier version.

#### Value mapping

- `value["content"]` supplies the note text. Set `content_key` to use another field.
- Other string values become tags where possible. Keep saves the remaining values in `_keep_data` as JSON.
- `_source=langchain` identifies notes managed by `KeepStore`.
- `index=False` skips embedding and removes existing vectors for the note, versions and parts. You can still use `get()` and search without a query. The text stays in Keep and can appear in full-text searches. A later indexed put enables embedding again.
- `search(..., limit=10, offset=10)` returns the second page of matching notes.

### KeepNotesToolkit — LangChain Tools

Four curated tools for LangChain agents:

```python
from keep.langchain import KeepNotesToolkit
from keep import Keeper

toolkit = KeepNotesToolkit(keeper=Keeper())
tools = toolkit.get_tools()
# → [remember, recall, get_context, update_context]
```

| Tool | Description |
|------|-------------|
| `remember` | Store a note with tags |
| `recall` | Semantic search |
| `get_context` | Get current intentions (`keep now`) |
| `update_context` | Update current intentions |

### KeepNotesRetriever — BaseRetriever

For RAG chains with optional now-context injection:

```python
from keep.langchain import KeepNotesRetriever
from keep import Keeper

retriever = KeepNotesRetriever(keeper=Keeper(), k=5)
docs = retriever.invoke("authentication patterns")
```

With now-context (prepends current intentions):

```python
retriever = KeepNotesRetriever(keeper=Keeper(), include_now=True)
```

### KeepNotesMiddleware — LCEL Runnable

Auto-injects memory context into `RunnableConfig`:

```python
from keep.langchain import KeepNotesMiddleware
from keep import Keeper

middleware = KeepNotesMiddleware(keeper=Keeper())
chain = middleware | your_chain
```

## Multi-user scoping

For multi-user applications, use `user_id` to scope all operations:

```python
store = KeepStore(user_id="alice")
# All put/search/list operations auto-filter by user=alice
```

You can also require a `user` tag on every write to the store.

```toml
[tags]
required = ["user"]
```

With this config, `put()` calls without a `user` tag raise `ValueError`. Scoped `set_now(scope="alice")` auto-tags `user=alice`, satisfying the requirement.

## Limitations

This is an initial integration. Known limitations:

- `list_namespaces()` reads all managed notes in batches, so large stores can take longer.
- Search `filter` supports exact-match equality only (operator filters like `$gt` are not supported)
- KeepStore operations are synchronous; `abatch()` wraps the sync implementation
- The `langchain-keep` shim re-exports from `keep.langchain` — no additional functionality

## See Also

- [PYTHON-API.md](PYTHON-API.md) — Core Python API
- [TAGGING.md](TAGGING.md) — Tag system and conventions
- [KEEP-CONFIG.md](KEEP-CONFIG.md) — Configuration reference
- [ARCHITECTURE.md](ARCHITECTURE.md) — System architecture
