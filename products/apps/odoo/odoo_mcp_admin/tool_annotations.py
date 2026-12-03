"""Conservative outward hints for Odoo tools with local side effects.

Ported from HA policy.CAUTIOUS_HINTS / listed_tool at 378b1ade. This only
filters gateway tools/list documents; child annotations and execution lanes
are unchanged. Unknown annotation members and all other metadata survive.
"""

CAUTIOUS_HINTS = {
    "readOnlyHint": False,
    "destructiveHint": True,
    "idempotentHint": False,
    "openWorldHint": True,
}
SIDE_EFFECT_TOOLS = frozenset({
    "submit_async_task", "cancel_async_task", "index_knowledge",
    "preview_write", "validate_write",
})


def filter_tool_annotations(tool: dict) -> bool:
    """Remove only non-conservative known hints on these five listed tools."""
    name = tool.get("name")
    if not isinstance(name, str) or name not in SIDE_EFFECT_TOOLS:
        return False
    annotations = tool.get("annotations")
    if not isinstance(annotations, dict):
        return False
    kept = {
        key: value for key, value in annotations.items()
        if key not in CAUTIOUS_HINTS
        or type(value) is bool and value is CAUTIOUS_HINTS[key]
    }
    if kept == annotations:
        return False
    if kept:
        tool["annotations"] = kept
    else:
        tool.pop("annotations")
    return True
