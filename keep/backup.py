"""The portable keep-export format, shared by local and hosted backups."""

from collections.abc import Iterable, Iterator
from datetime import datetime
from typing import Any

from .types import is_part_id, normalize_id, tag_values


def check_inverse_definitions(notes: Iterable[dict]) -> None:
    """Validate both directions before a replacement commits.

    Even if a reverse definition is absent, Keep will create it. Two
    predicates claiming the same reverse name therefore also conflict.
    """
    links: dict[str, str] = {}
    for note in notes:
        note_id = note["id"]
        if not note_id.startswith(".tag/") or "/" in note_id[5:]:
            continue
        key = note_id[5:]
        names = tag_values(note.get("tags", {}), "_inverse")
        for name in names:
            if not name:
                continue
            for source, target in ((key, name), (name, key)):
                previous = links.setdefault(source, target)
                if previous != target:
                    raise ValueError(
                        f"Inverse conflict: .tag/{source} would need both "
                        f"{previous!r} and {target!r} as its inverse"
                    )


def export_note(record, versions, parts) -> dict[str, Any]:
    """Render a single note identically for JSON and incremental Markdown."""
    note = {
        "id": record.id,
        "summary": record.summary,
        "tags": dict(record.tags),
        "content_hash": record.content_hash,
        "content_hash_full": record.content_hash_full,
        "created_at": record.created_at,
        "updated_at": record.updated_at,
        "accessed_at": record.accessed_at,
    }
    if versions:
        note["versions"] = [
            {"version": v.version, "summary": v.summary, "tags": dict(v.tags),
             "content_hash": v.content_hash, "created_at": v.created_at}
            for v in versions
        ]
    if parts:
        note["parts"] = [
            {"part_num": p.part_num, "summary": p.summary, "tags": dict(p.tags),
             "created_at": p.created_at}
            for p in parts
        ]
    return note


_COUNT_KEYS = ("document_count", "version_count", "part_count")


def _header_info(header: dict, *, streaming: bool) -> dict:
    if not isinstance(header, dict) or header.get("format") != "keep-export":
        raise ValueError("Invalid export format (expected 'keep-export')")
    version = header.get("version", 1)
    if type(version) is not int or not 1 <= version <= 3:
        raise ValueError(
            f"Export format version {version} is not supported "
            "(this version supports up to 3)"
        )
    info = header.get("store_info", {})
    if not isinstance(info, dict):
        raise ValueError("Invalid store_info in export")
    for key in _COUNT_KEYS:
        if key in info:
            if type(info[key]) is not int or info[key] < 0:
                raise ValueError(f"Invalid {key} in export")
        elif streaming:
            # NDJSON has no closing delimiter. A clean EOF alone doesn't
            # prove we received the entire backup.
            raise ValueError(f"Missing {key} in export stream")
    return info


def _check_record(record: dict, label: str, *, head: bool, part: bool = False) -> None:
    if not isinstance(record, dict):
        raise ValueError(f"Expected a record for {label}")
    summary = record.get("summary", record.get("content") if part else None)
    if not isinstance(summary, str):
        raise ValueError(f"Invalid or missing summary for {label}")
    if not isinstance(record.get("tags", {}), dict):
        raise ValueError(f"Invalid tags for {label}")
    for field in ("content_hash", "content_hash_full", "content"):
        if record.get(field) is not None and not isinstance(record[field], str):
            raise ValueError(f"Invalid {field} for {label}")
    fields = ["created_at"]
    if head:
        fields.append("updated_at")
        if record.get("accessed_at") is not None:
            fields.append("accessed_at")
    for field in fields:
        try:
            datetime.fromisoformat(record[field])
        except (KeyError, TypeError, ValueError):
            raise ValueError(f"Invalid or missing {field} for {label}") from None


def checked_notes(notes: Iterable[dict], info: dict) -> Iterator[dict]:
    """Validate structure and check every declared count at end of stream."""
    seen: set[str] = set()
    counts = dict.fromkeys(_COUNT_KEYS, 0)
    for note in notes:
        note_id = note.get("id") if isinstance(note, dict) else None
        if not isinstance(note_id, str) or not note_id.strip():
            raise ValueError("Invalid or missing note ID in export")
        # Use the same identity as get/put. Distinct byte strings can
        # normalize to the same URI or Unicode note ID.
        canonical = normalize_id(note_id)
        if is_part_id(canonical):
            raise ValueError(f"A part cannot be a standalone note: {note_id}")
        if canonical in seen:
            raise ValueError(f"Duplicate note ID in export: {note_id}")
        seen.add(canonical)
        _check_record(note, note_id, head=True)
        counts["document_count"] += 1
        for group, field, key in (
            ("versions", "version", "version_count"),
            ("parts", "part_num", "part_count"),
        ):
            children = note.get(group, [])
            if not isinstance(children, list):
                raise ValueError(f"Expected a list of {group} for {note_id}")
            numbers: set[int] = set()
            for child in children:
                number = child.get(field) if isinstance(child, dict) else None
                if type(number) is not int or not 1 <= number <= 2**63 - 1 or number in numbers:
                    raise ValueError(f"Invalid or duplicate {field} for {note_id}: {number}")
                numbers.add(number)
                _check_record(child, f"{note_id} {field} {number}", head=False, part=group == "parts")
            counts[key] += len(children)
        yield note
    for key, actual in counts.items():
        if key in info and actual != info[key]:
            raise ValueError(f"Incomplete export: expected {key}={info[key]}, received {actual}")


def validate_backup(data: dict) -> list[dict]:
    """Older JSON exports may omit counts, but must explicitly contain notes."""
    info = _header_info(data, streaming=False)
    notes = data.get("documents")
    if not isinstance(notes, list):
        raise ValueError("Missing or invalid documents array in export")
    for _ in checked_notes(notes, info):
        pass
    return notes


def checked_stream(rows: Iterator[dict]) -> Iterator[dict]:
    """Pass through a header and notes only after checking their shape."""
    header = next(rows, None)
    info = _header_info(header, streaming=True)
    yield header
    yield from checked_notes(rows, info)
