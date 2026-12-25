"""Compatibility imports for Web and evaluation workers that load older agent packages."""

from agent.routing.structured_turn import (
    StructuredSession as StructuredSession,
    resolve_structured_turn as resolve_structured_turn,
    semantic_client as semantic_client,
)
