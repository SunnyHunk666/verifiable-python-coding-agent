"""Supply public tmp_path defaults to the configuration double in the #10442 checkout."""
from contextlib import contextmanager
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory

from .delivery_examples import RETENTION

ISSUE = "pytest-dev__pytest-10442"
TEST = Path("testing/test_tmpdir.py")
# The protected public module at the benchmark base commit, with LF newlines.
BASE_SHA256 = "c52db263be4cb2708c291e3268272bd830d59a72b653114a5889b989fb396004"
CLASS_HEADER = b"class FakeConfig:\n    basetemp = attr.ib()\n"
GETINI = b'''
    def getini(self, name):
        return {"tmp_path_retention_count": 3, "tmp_path_retention_policy": "failed"}[name]
'''


@contextmanager
def public_test_copy(workspace, repository, metadata_dir, targets):
    issue = repository.get("instance_id")
    registered = issue == ISSUE if issue else repository.get("public_reproduction") == RETENTION
    selected = any(target.partition("::")[0] in (".", TEST.parent.as_posix(), TEST.as_posix())
                   for target in targets)
    if not (selected and registered and repository.get("docker_image") and repository.get("kind") == "feature"):
        yield None
        return
    original = workspace / TEST
    if original.resolve() != original or Path(metadata_dir).resolve().is_relative_to(workspace):
        raise ValueError("The public test must be local and its temporary copy must be outside the workspace")
    source = original.read_bytes().replace(b"\r\n", b"\n")
    if sha256(source).hexdigest() != BASE_SHA256:
        raise ValueError("Unexpected protected tmp_path test module for the registered #10442 fixture")
    with TemporaryDirectory(dir=metadata_dir) as tmp:
        copy = Path(tmp) / TEST.name
        copy.write_bytes(source.replace(CLASS_HEADER, CLASS_HEADER + GETINI, 1))
        yield copy, original
