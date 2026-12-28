from __future__ import annotations

"""Delete an item from the store."""

from typing import Any

from . import action


@action(id="delete")
class Delete:
    """Permanently delete an item and its version history."""

    def run(self, params: dict[str, Any], context) -> dict[str, Any]:
        item_id = params.get("id") or params.get("item_id")
        if not item_id:
            raise ValueError("delete requires id")
        delete_versions = bool(params.get("delete_versions", True))
        deleted = context.delete(str(item_id), delete_versions=delete_versions)
        return {"deleted": str(item_id) if deleted else False}


@action(id="undo")
class Undo:
    """Remove one version. Older hosts must reject this action, never delete all."""

    def run(self, params: dict[str, Any], context) -> dict[str, Any]:
        note_id = params.get("id")
        if not note_id:
            raise ValueError("undo requires id")
        return context.undo(str(note_id))
