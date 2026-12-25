"""Two public issue examples for the archived delivery audit."""
from pathlib import Path

BLACK = "pytest-black-collection-v1"
RETENTION = "pytest-tmp-path-retention-v1"
DELIVERY_CASES = {"pytest-dev__pytest-9279": BLACK, "pytest-dev__pytest-10442": RETENTION}
SOURCES = Path(__file__).with_name("examples")
BLACK_CACHE = SOURCES.parents[1] / "local_bench/_work/pytest_black_9279"
BLACK_LOCK = {
    "black-22.10.0-py3-none-any.whl": "c957b2b4ea88587b46cf49d1dc17681c1e672864fd7af32fc1e9664d572b3458",
    "click-8.0.4-py3-none-any.whl": "6a7a62563bbfabfda3a38f3023a1db4a35978c0abd76f6c9605ecd6554d6d9b1",
    "mypy_extensions-0.4.3-py2.py3-none-any.whl": "090fedd75945a69ae91ce1303b5824f428daf5a028d2f6ab8a299250a846f15d",
    "pathspec-0.9.0-py2.py3-none-any.whl": "7d15c4ddb0b5c802d161efc417ec1a2558ea2653c2e8ad9c19098201dc1c993a",
    "platformdirs-2.4.0-py3-none-any.whl": "8868bbe3c3c80d42f20156f22e7131d2fb321f5bc86a2a345375c6481a67021d",
    "pytest-black-0.3.12.tar.gz": "1d339b004f764d6cd0f06e690f6dd748df3d62e6fe1a692d6a5500ac2c5b75a5",
    "toml-0.10.2-py2.py3-none-any.whl": "806143ae5bfb6a3c6e736a764057db0e6a0e05e338b5630894a5f779cabb4f9b",
    "tomli-1.2.3-py3-none-any.whl": "e3069e4be3ead9668e21cb9b074cd948f7b3113fd9c8bba083f48247aab8b11c",
}
PUBLIC_CASES = {
    BLACK: "pytest-black 0.3.12: run pytest --black on an empty test_something.py",
    RETENTION: ("The linked proposal defaults to failed: keep the failing test's tmp_path, remove the passing one's. "
                "Explicit all keeps both, none removes both; retain the latest three session roots."),
}


def classify_black(data):
    node = "test_something.py::BLACK"
    errors = data.get("collection_errors")
    if data.get("code") == 0 and data.get("items") == [[node, "pytest_black", "BlackItem"]]:
        if data.get("calls") == [[node, "passed"]] and errors == []:
            return "expected_behavior"
    if data.get("code") == 2 and data.get("items") == [] and data.get("calls") == []:
        if (isinstance(errors, list) and len(errors) == 1 and "BlackItem.from_parent" in errors[0]
                and "unexpected keyword argument 'path'" in errors[0] and "TypeError" in errors[0]):
            return "reported_bug"
    return "unexpected_behavior"


def classify_retention(data):
    sessions = data.get("sessions", [])
    policies = ["default"] * 4 + ["failed", "all", "none"]
    if [r["policy"] for r in sessions] != policies:
        return "unexpected_behavior"
    for row in sessions:
        paths = row["paths"]
        if (row["code"] != 1 or not row["intended_failure"] or "1 failed, 1 passed" not in " ".join(row["summary"])
                or set(paths) != {"failed", "passed"} or paths["passed"] == paths["failed"]):
            return "unexpected_behavior"
    masks = [(row["retained"].get("passed"), row["retained"].get("failed")) for row in sessions]
    if masks == [(True, True)] * 7:
        return "reported_bug"
    if [r["retained_sessions"] for r in sessions[:4]] != [[1], [1, 2], [1, 2, 3], [2, 3, 4]]:
        return "unexpected_behavior"
    if masks[-3:] == [(False, True), (True, True), (False, False)]:
        if masks[:4] == [(False, True)] * 4:
            return "expected_behavior"
        if masks[:4] == [(True, True)] * 4:
            return "explicit_policies_pass_default_retains_all"
    return "unexpected_behavior"
