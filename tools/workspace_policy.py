"""Public file rules shared by the pilot executor and independent grader."""
from dataclasses import asdict, dataclass
import os
from pathlib import Path, PurePosixPath


def permitted_test(path: Path) -> bool:
    return (not path.is_absolute() and ".." not in path.parts and ":" not in path.as_posix()
            and path.suffix == ".py" and path.name.startswith("test_")
            and (path.parent == Path(".") or path.parts[0] == "tests"))


@dataclass(frozen=True)
class WorkspacePolicy:
    implementation: str
    tests_only: bool
    protected: tuple[str, ...]
    test_roots: tuple[str, ...] = ()

    def __post_init__(self):
        if type(self.tests_only) is not bool or not isinstance(self.protected, tuple):
            raise ValueError("invalid public file policy")
        if not isinstance(self.test_roots, tuple):
            raise ValueError("invalid test roots")
        for raw in (self.implementation, *self.protected, *self.test_roots):
            if not isinstance(raw, str) or not raw or "\\" in raw or ":" in raw or "\x00" in raw:
                raise ValueError("policy paths must be relative POSIX paths")
            path = PurePosixPath(raw)
            if path.is_absolute() or ".." in path.parts or raw == "." or path.as_posix() != raw:
                raise ValueError("policy paths must be canonical workspace-relative paths")

    def allows_write(self, relative: Path) -> bool:
        name = relative.as_posix()
        if os.path.normcase(name) in {os.path.normcase(p) for p in self.protected}:
            return False
        if self.test_roots:
            if any(relative.is_relative_to(root) for root in self.test_roots):
                return relative.name.startswith("test_") and relative.suffix == ".py"
            return (not self.tests_only and relative.is_relative_to(self.implementation)
                    and relative.suffix == ".py" and relative.name != "conftest.py")
        return (not self.tests_only and name == self.implementation) or permitted_test(relative)

    def to_dict(self):
        result = asdict(self)
        result["protected"] = list(self.protected)
        if self.test_roots:
            result["test_roots"] = list(self.test_roots)
        else:
            result.pop("test_roots")
        return result

    @classmethod
    def from_dict(cls, data):
        keys = {"implementation", "tests_only", "protected"}
        if (not isinstance(data, dict) or set(data) not in (keys, keys | {"test_roots"})
                or not isinstance(data["protected"], list) or not isinstance(data.get("test_roots", []), list)):
            raise ValueError("invalid public file policy")
        return cls(data["implementation"], data["tests_only"], tuple(data["protected"]),
                   tuple(data.get("test_roots", [])))
