"""Canonical model wire format. Semantic evidence checks run after decoding."""

EXPRESSIONS = {"question", "report", "request", "material", "statement"}
DELIVERIES = {"answer", "chat_code", "workspace_findings", "workspace_change"}
ACTIONS = {"explain", "inspect", "modify", "create", "run_tests", "write_tests"}
UNRESOLVED = {"target", "delivery", "action", "condition"}


def _object(**properties):
    return {"type": "object", "properties": properties, "required": list(properties), "additionalProperties": False}


def _array(item):
    return {"type": "array", "items": item}


def _claim(values=None, *, operand=False):
    string = {"type": "string"}
    value = {"type": "string", "enum": sorted(values)} if values else string
    fields = {"value": value, "quote": string, "turn": {"type": "integer", "enum": [-1, 0]}}
    if operand:
        fields["file"] = {"type": "string", "description": "符号所属文件；应能由 quote 核实。文件本身或归属未知时填空串。"}
    return _object(**fields)


_OPERANDS = _array(_claim(operand=True))
FORMAT = {
    "type": "json_schema", "name": "user_intent_v5", "strict": True,
    "schema": _object(
        expression=_claim(EXPRESSIONS), deliveries=_array(_claim(DELIVERIES)),
        actions=_array(_object(kind=_claim(ACTIONS), targets=_OPERANDS, references=_OPERANDS,
                               requirements=_array(_claim()), test_subjects=_OPERANDS)),
        constraints=_array(_claim()), unresolved=_array({"type": "string", "enum": sorted(UNRESOLVED)}),
    ),
}
