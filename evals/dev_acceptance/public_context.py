"""Format a bounded snapshot of the controller's explicit public fixtures."""
import json

MAX_CONTEXT_BYTES = 16 * 1024


def format_public_context(files, implementation):
    allowed = {implementation, "README.md", "pytest.ini", "tests/test_existing.py"}
    if not isinstance(files, dict) or set(files) != allowed or not all(isinstance(v, str) for v in files.values()):
        raise ValueError("initial context requires the four public fixture files")
    snapshot = {
        "root_entries": sorted({path.split("/", 1)[0] + ("/" if "/" in path else "") for path in files}),
        "files": files,
    }
    message = ("Initial public workspace snapshot. Use these file contents to start work directly. "
               "Use tools if you need more information or the files have since changed.\n"
               + json.dumps(snapshot, ensure_ascii=False, indent=2, sort_keys=True))
    if len(message.encode("utf-8")) > MAX_CONTEXT_BYTES:
        raise ValueError("public context exceeds the 16 KiB snapshot limit")
    return message
