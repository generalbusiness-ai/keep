"""KeepStore — LangGraph BaseStore backed by Keep reflective memory.

Maps LangGraph's namespace/key model to Keep's document model using
configurable positional tag mapping:

- Namespace components become regular Keep tags via ``namespace_keys``
- Note IDs join percent-encoded namespace components and keys with "/"
- ``value[content_key]`` becomes Keep text; other string values become tags
- Search uses Keep's vector similarity with tag pre-filtering

Usage::

    from keep.langchain import KeepStore

    store = KeepStore()                    # default store
    store = KeepStore(store="~/.keep")     # explicit path
    store = KeepStore(keeper=my_keeper)    # existing Keeper instance

    # Custom namespace mapping
    store = KeepStore(namespace_keys=["category", "user"])

    # With LangGraph
    from langgraph.graph import StateGraph
    graph = StateGraph(...)
    graph.compile(store=store)

    # langmem tools work automatically
    from langmem import create_manage_memory_tool, create_search_memory_tool
    tools = [
        create_manage_memory_tool(namespace=("memories", "{user_id}")),
        create_search_memory_tool(namespace=("memories", "{user_id}")),
    ]
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from typing import Any, Iterable
from urllib.parse import quote

try:
    from langgraph.store.base import (
        BaseStore,
        GetOp,
        Item as LGItem,
        ListNamespacesOp,
        MatchCondition,
        PutOp,
        SearchItem,
        SearchOp,
    )
except ImportError as e:
    raise ImportError(
        "langgraph is required for KeepStore. "
        "Install with: pip install langgraph"
    ) from e

from keep.api import Keeper
from keep.types import Item as KeepItem, excludes_embeddings, parse_utc_timestamp, validate_id

logger = logging.getLogger(__name__)

# ── Constants ─────────────────────────────────────────────────────────

_SOURCE_TAG = "_source"        # Keep convention: provenance marker
_SOURCE_VALUE = "langchain"    # Identifies KeepStore-managed items
_DATA_TAG = "_keep_data"       # JSON for value entries not represented as tags
_ADDRESS_TAG = "_keep_address"  # Original namespace and key, including unmapped levels
_FIELDS_TAG = "_keep_fields"    # Value keys, independent of extra tags on the note

# Default namespace key mapping: single-level user scoping
_DEFAULT_NS_KEYS: list[str] = ["user"]
_DEFAULT_CONTENT_KEY = "content"

# Result type from batch() — matches langgraph's type alias
_Result = LGItem | list[LGItem] | list[SearchItem] | list[tuple[str, ...]] | None
# Op type — union of all operation types
_Op = GetOp | SearchOp | PutOp | ListNamespacesOp


# ── Helpers ───────────────────────────────────────────────────────────

def _namespace_to_id(namespace: tuple[str, ...], key: str) -> str:
    """Keep simple paths readable while escaping delimiters and selectors."""
    def component(value: str) -> str:
        # "!" is reserved for the empty component and collision prefixes.
        escaped = quote(value, safe="") or "!"
        if escaped.startswith("."):
            return "%2E" + escaped[1:]
        return escaped

    return "/".join(component(part) for part in (*namespace, key))


def _id_to_namespace_key(
    doc_id: str,
    depth: int,
) -> tuple[tuple[str, ...], str]:
    """Split a Keep document ID into (namespace_tuple, key).

    Uses the known depth to split precisely, allowing keys that
    contain "/" characters.
    """
    parts = doc_id.split("/")
    if depth > 0 and depth < len(parts):
        return tuple(parts[:depth]), "/".join(parts[depth:])
    if depth == 0:
        return (), doc_id
    # Fallback: last segment is key
    if len(parts) > 1:
        return tuple(parts[:-1]), parts[-1]
    return (), parts[0]


def _namespace_to_tags(
    namespace: tuple[str, ...],
    namespace_keys: list[str],
) -> dict[str, str]:
    """Map a namespace tuple to Keep tags using positional keys.

    Example::

        _namespace_to_tags(("memories", "alice"), ["category", "user"])
        # → {"category": "memories", "user": "alice"}
    """
    tags: dict[str, str] = {}
    for i, part in enumerate(namespace):
        if i < len(namespace_keys):
            tags[namespace_keys[i]] = part
    return tags


def _tags_to_namespace(
    tags: dict[str, str],
    namespace_keys: list[str],
) -> tuple[str, ...]:
    """Reconstruct a namespace tuple from tags using positional keys.

    Stops at the first missing key to determine depth.

    Example::

        _tags_to_namespace({"category": "memories", "user": "alice"}, ["category", "user"])
        # → ("memories", "alice")
    """
    parts: list[str] = []
    for key in namespace_keys:
        val = tags.get(key)
        if val is None or val == "":
            break
        parts.append(val)
    return tuple(parts)


def _infer_depth(
    tags: dict[str, str],
    namespace_keys: list[str],
) -> int:
    """Infer namespace depth from which consecutive keys are present."""
    depth = 0
    for key in namespace_keys:
        if key in tags and tags[key]:
            depth += 1
        else:
            break
    return depth


def _extract_text(
    value: dict[str, Any],
    index: list[str] | None,
) -> str:
    """Extract text from a value dict for embedding.

    Args:
        value: The value dict to extract text from.
        index: If a list, only these fields are used. If None, all string values.
    """
    if isinstance(index, list):
        parts = [str(value[k]) for k in index if k in value]
    else:
        parts = [str(v) for v in value.values() if isinstance(v, str)]
    return " ".join(parts) if parts else json.dumps(value)


def _parse_ts(ts_str: str | None) -> datetime:
    """Parse a Keep timestamp string, falling back to now."""
    if not ts_str:
        return datetime.now(timezone.utc)
    try:
        return parse_utc_timestamp(ts_str)
    except (ValueError, TypeError):
        return datetime.now(timezone.utc)


def _matches_condition(
    ns: tuple[str, ...],
    cond: MatchCondition,
) -> bool:
    """Check if a namespace matches a prefix/suffix condition."""
    path = cond.path
    if len(path) > len(ns):
        return False
    if cond.match_type == "prefix":
        return all(p == "*" or p == n for p, n in zip(path, ns))
    elif cond.match_type == "suffix":
        return all(
            p == "*" or p == n
            for p, n in zip(reversed(path), reversed(ns))
        )
    return True


# ── KeepStore ─────────────────────────────────────────────────────────

class KeepStore(BaseStore):
    """LangGraph BaseStore backed by Keep reflective memory.

    Args:
        keeper: An existing Keeper instance to wrap. If None, a new one
            is created from ``store`` path.
        store: Path to the Keep store directory (e.g. ``"~/.keep"``).
            Ignored if ``keeper`` is provided.
        user_id: Optional user scope. When set, all operations auto-add
            a ``user`` tag for multi-user isolation.
        namespace_keys: Positional mapping from namespace components to
            Keep tag names. Default: ``["user"]``.
        content_key: Which key in the value dict holds the text content
            that becomes Keep's document text. Default: ``"content"``.
    """

    def __init__(
        self,
        keeper: Keeper | None = None,
        store: str | None = None,
        user_id: str | None = None,
        namespace_keys: list[str] | None = None,
        content_key: str = _DEFAULT_CONTENT_KEY,
    ):
        super().__init__()
        if keeper is not None:
            self._keeper = keeper
        else:
            self._keeper = Keeper(store_path=store)
        self._user_id = user_id
        # Resolve namespace_keys: explicit > config > default
        if namespace_keys is not None:
            self._namespace_keys = namespace_keys
        elif self._keeper._config.namespace_keys:
            self._namespace_keys = list(self._keeper._config.namespace_keys)
        else:
            self._namespace_keys = list(_DEFAULT_NS_KEYS)
        self._content_key = content_key
        # Set for fast lookup when excluding namespace tags from value recovery
        self._ns_keys_set = set(self._namespace_keys)

    @property
    def keeper(self) -> Keeper:
        """The underlying Keeper instance."""
        return self._keeper

    def batch(self, ops: Iterable[_Op]) -> list[_Result]:
        results: list[_Result] = []
        for op in ops:
            if isinstance(op, GetOp):
                results.append(self._handle_get(op))
            elif isinstance(op, SearchOp):
                results.append(self._handle_search(op))
            elif isinstance(op, PutOp):
                self._handle_put(op)
                results.append(None)
            elif isinstance(op, ListNamespacesOp):
                results.append(self._handle_list_namespaces(op))
            else:
                raise ValueError(f"Unknown op type: {type(op)}")
        return results

    async def abatch(self, ops: Iterable[_Op]) -> list[_Result]:
        # Keeper is synchronous; async wrapper for the interface.
        return self.batch(list(ops))

    # ── Op handlers ──────────────────────────────────────────────────

    def _owned(self, item) -> bool:
        return item.tags.get(_SOURCE_TAG) == _SOURCE_VALUE and (
            not self._user_id or item.tags.get("user") == self._user_id
        )

    def _address(self, item) -> tuple[tuple[str, ...], str]:
        """Read a stored key, consulting namespace tags only for legacy notes."""
        marker = item.tags.get(_ADDRESS_TAG)
        if marker:
            parts = json.loads(marker)
            if not isinstance(parts, list) or not parts or not all(isinstance(p, str) for p in parts):
                raise ValueError(f"Invalid LangGraph address on note {item.id!r}")
            return tuple(parts[:-1]), parts[-1]

        # Old IDs did not escape slashes. Mapped tags can identify the
        # boundary unless all positions are used and more separators remain.
        ns = _tags_to_namespace(item.tags, self._namespace_keys)
        prefix = "/".join(ns) + "/" if ns else ""
        key = item.id.removeprefix(prefix)
        if not item.id.startswith(prefix) or (len(ns) == len(self._namespace_keys) and "/" in key):
            raise ValueError(
                f"Ambiguous legacy LangGraph note {item.id!r}. "
                "Confirm the namespace and key with KeepStore.identify_legacy_key()."
            )
        return ns, key

    def _locate(self, namespace: tuple[str, ...], key: str):
        """Prefer existing identities, preserving legacy history in place."""
        canonical = _namespace_to_id(namespace, key)
        legacy = "/".join((*namespace, key))
        # A legacy compound key or a plain Keep note may occupy the new ID.
        # Always check the alternate too, even if the old occupant was deleted.
        alternate = f"!lg-{quote(self._user_id or '', safe='')}!/{canonical}"
        ids = list(dict.fromkeys((canonical, alternate, legacy)))
        rows = self._keeper._document_store.get_many(self._keeper._resolve_doc_collection(), ids)
        for note_id in ids:
            row = rows.get(note_id)
            if row is not None and self._owned(row) and self._address(row) == (namespace, key):
                return note_id, row
        for note_id in (canonical, alternate):
            if note_id not in rows:
                validate_id(note_id)
                return note_id, None
        raise ValueError(f"LangGraph note ID already in use: {canonical!r}")

    def identify_legacy_key(self, namespace: tuple[str, ...], key: str) -> None:
        """Record a known legacy boundary without moving or rewriting content."""
        legacy = "/".join((*namespace, key))
        collection = self._keeper._resolve_doc_collection()
        store = self._keeper._document_store
        row = store.get(collection, legacy)
        if not row or not self._owned(row) or _ADDRESS_TAG in row.tags:
            raise ValueError(f"Not an unresolved LangGraph note: {legacy!r}")
        mapped = _tags_to_namespace(row.tags, self._namespace_keys)
        if namespace[:len(mapped)] != mapped:
            raise ValueError(f"Namespace disagrees with the saved tags on {legacy!r}")
        if not store.patch_head_tags(collection, legacy, {_ADDRESS_TAG: json.dumps([*namespace, key])}):
            raise ValueError(f"Legacy note no longer exists: {legacy!r}")

    def _handle_get(self, op: GetOp) -> LGItem | None:
        doc_id, row = self._locate(op.namespace, op.key)
        if row is None:
            return None
        item = self._keeper.get(doc_id)
        if item is None or not self._owned(item) or self._address(item) != (op.namespace, op.key):
            return None
        return self._to_lg_item(item, op.namespace, op.key)

    def _handle_search(self, op: SearchOp) -> list[SearchItem]:
        if op.limit <= 0:
            return []
        filter_tags = _namespace_to_tags(op.namespace_prefix, self._namespace_keys)

        # Merge LangGraph filter (simple key=value equality only)
        if op.filter:
            for k, v in op.filter.items():
                if isinstance(v, dict):
                    # Operator filters ($gt, $lt, etc.) — not supported
                    logger.warning(
                        "Operator filters not supported, ignoring: %s", k
                    )
                    continue
                filter_tags[k] = str(v)

        filter_tags[_SOURCE_TAG] = _SOURCE_VALUE
        if self._user_id:
            filter_tags["user"] = self._user_id

        # Unmapped namespace levels and index opt-outs require a final check
        # against the saved address. Apply the offset to eligible results.
        end = op.offset + op.limit
        limit = max(1, end)
        while True:
            if op.query:
                items = self._keeper.find(op.query, tags=filter_tags, limit=limit)
            else:
                items = self._keeper.list_items(tags=filter_tags, limit=limit)
            results: list[SearchItem] = []
            for item in items:
                if not self._owned(item) or (op.query and excludes_embeddings(item.tags)):
                    continue
                ns, key = self._address(item)
                if ns[:len(op.namespace_prefix)] != op.namespace_prefix:
                    continue
                results.append(self._to_search_item(item, ns, key))
            if len(results) >= end or len(items) < limit:
                return results[op.offset:end]
            limit *= 2

    def _handle_put(self, op: PutOp) -> None:
        doc_id, existing = self._locate(op.namespace, op.key)
        if op.value is None:
            if existing is not None:
                self._keeper.delete(doc_id)
            return

        # --- Tags from namespace mapping ---
        user_tags = _namespace_to_tags(op.namespace, self._namespace_keys)

        # --- Extract content and extra tags from value dict ---
        content = ""
        non_string_data: dict[str, Any] = {}

        for k, v in op.value.items():
            if k == self._content_key:
                content = str(v) if v is not None else ""
            elif (isinstance(v, str) and v.strip() and k.casefold() == k
                    and k not in self._ns_keys_set and not k.startswith("_")
                    and not (self._user_id and k == "user")):
                user_tags[k] = v
                if v != v.strip():
                    non_string_data[k] = v
            else:
                non_string_data[k] = v

        # user_id scoping
        if self._user_id:
            user_tags["user"] = self._user_id

        # Enforce required_tags (mirrors Keeper.put() check).
        # System docs (dot-prefix IDs) are exempt.
        required = self._keeper._config.required_tags
        if required and not doc_id.startswith("."):
            non_system = {k: v for k, v in user_tags.items()
                         if not k.startswith("_")}
            missing = [t for t in required if t not in non_system]
            if missing:
                raise ValueError(f"Required tags missing: {', '.join(missing)}")

        # New writes make the full address explicit. A legacy record keeps
        # its original ID, links and history when it is next updated.
        system_tags = {
            _SOURCE_TAG: _SOURCE_VALUE,
            _ADDRESS_TAG: json.dumps([*op.namespace, op.key], separators=(",", ":")),
            _FIELDS_TAG: json.dumps(list(op.value), separators=(",", ":")),
        }
        fields = op.index if isinstance(op.index, list) else None
        text = _extract_text(op.value, fields) if fields is not None or not content else content
        if self._content_key in op.value and (
            op.value[self._content_key] != text or len(content) > self._keeper._config.max_summary_length
        ):
            non_string_data[self._content_key] = op.value[self._content_key]
        if non_string_data:
            system_tags[_DATA_TAG] = json.dumps(non_string_data, separators=(",", ":"))

        # LangGraph put replaces the value. Remove old field tags as well,
        # otherwise a filter could still select values no longer present.
        if existing is not None:
            previous = self._recover_value(existing)
            for key in previous:
                if key in existing.tags and not key.startswith("_") and key not in self._ns_keys_set:
                    user_tags.setdefault(key, "")
        self._keeper._upsert(
            doc_id, text, tags=user_tags, system_tags=system_tags,
            index=op.index is not False, queue_summarize=False,
            # A value can change only in its JSON fields or indexing policy.
            force=True,
        )

    def _handle_list_namespaces(
        self,
        op: ListNamespacesOp,
    ) -> list[tuple[str, ...]]:
        # Page through the same source as get(), including namespaces deeper
        # than the configured positional tags.
        seen: set[tuple[str, ...]] = set()
        offset = 0
        while True:
            rows = self._keeper._document_store.query_by_tag_value(
                self._keeper._resolve_doc_collection(), _SOURCE_TAG, _SOURCE_VALUE,
                limit=500, offset=offset,
            )
            for row in rows:
                if self._owned(row):
                    ns, _ = self._address(row)
                    seen.add(ns[:op.max_depth])
            if len(rows) < 500:
                break
            offset += len(rows)

        # Apply match conditions
        result = list(seen)
        if op.match_conditions:
            for cond in op.match_conditions:
                result = [ns for ns in result if _matches_condition(ns, cond)]

        # Sort for deterministic output, then apply offset/limit
        result.sort()
        return result[op.offset : op.offset + op.limit]

    # ── Value recovery ───────────────────────────────────────────────

    def _recover_value(self, item: KeepItem) -> dict[str, Any]:
        """Reconstruct a LangGraph value dict from a Keep item.

        Inverse of the put mapping:
        - summary → {content_key: summary}
        - Non-system, non-namespace tags → value entries
        - _keep_data → merged in (non-string values)
        """
        value: dict[str, Any] = {self._content_key: item.summary}

        # Add string tags (exclude namespace keys and system tags)
        for k, v in item.tags.items():
            if k.startswith("_"):
                continue
            if k in self._ns_keys_set:
                continue
            value[k] = v

        # Merge non-string data from overflow tag
        data_json = item.tags.get(_DATA_TAG)
        if data_json:
            try:
                value.update(json.loads(data_json))
            except (json.JSONDecodeError, TypeError):
                pass

        fields = item.tags.get(_FIELDS_TAG)
        if fields:
            return {key: value[key] for key in json.loads(fields) if key in value}
        return value

    def _to_lg_item(
        self,
        item: KeepItem,
        namespace: tuple[str, ...],
        key: str,
    ) -> LGItem:
        """Convert a Keep Item to a LangGraph Item."""
        return LGItem(
            namespace=namespace,
            key=key,
            value=self._recover_value(item),
            created_at=_parse_ts(item.tags.get("_created")),
            updated_at=_parse_ts(item.tags.get("_updated")),
        )

    def _to_search_item(
        self,
        item: KeepItem,
        namespace: tuple[str, ...],
        key: str,
    ) -> SearchItem:
        """Convert a Keep Item to a LangGraph SearchItem."""
        return SearchItem(
            namespace=namespace,
            key=key,
            value=self._recover_value(item),
            created_at=_parse_ts(item.tags.get("_created")),
            updated_at=_parse_ts(item.tags.get("_updated")),
            score=item.score,
        )
