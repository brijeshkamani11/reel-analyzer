"""Every tool declares all four MCP hints as booleans (directories such as OpenAI's reject missing ones),
and tools that write files or delete things are not marked read-only. Static: reads server.py, imports nothing."""

import ast
from pathlib import Path

HINTS = ("readOnlyHint", "destructiveHint", "idempotentHint", "openWorldHint")
SERVER = Path(__file__).resolve().parent.parent / "server.py"


def tool_annotations() -> dict[str, dict[str, object]]:
    tree = ast.parse(SERVER.read_text(encoding="utf-8"))
    out = {}
    for node in tree.body:
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for dec in node.decorator_list:
            if not (isinstance(dec, ast.Call) and getattr(dec.func, "attr", "") == "tool"):
                continue
            ann = next((k.value for k in dec.keywords if k.arg == "annotations"), None)
            assert isinstance(ann, ast.Call), f"{node.name}: no ToolAnnotations(...)"
            out[node.name] = {k.arg: ast.literal_eval(k.value) for k in ann.keywords}
    return out


def test_every_tool_declares_all_four_hints_as_booleans():
    tools = tool_annotations()
    assert len(tools) == 14
    for name, hints in tools.items():
        for h in HINTS:
            assert isinstance(hints.get(h), bool), f"{name}: {h} missing or not a boolean"


def test_hints_match_behaviour():
    tools = tool_annotations()
    # These write files on the server (subtitle/transcript files, downloads, edits, settings, reports).
    for name in ("get_transcript", "download_video", "deliver", "transform", "preferences", "feedback"):
        assert tools[name]["readOnlyHint"] is False, name
    # These delete files or caches, or restart the server.
    for name in ("manage", "maintenance"):
        assert tools[name]["destructiveHint"] is True, name
    for name, hints in tools.items():
        if hints["readOnlyHint"]:
            assert hints["destructiveHint"] is False, name
