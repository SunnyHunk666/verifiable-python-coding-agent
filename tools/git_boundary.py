"""Git discovery constrained to an owned workspace."""
import os
from pathlib import Path
import subprocess


def clean_git_env():
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
    return env


def verify_git_root(root: Path, *, env: dict | None = None) -> None:
    root = root.resolve()
    for flag in ("--show-toplevel", "--absolute-git-dir"):
        result = subprocess.run(["git", "-C", str(root), "rev-parse", flag], env=env,
                                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10)
        if result.returncode:
            raise ValueError("workspace has no valid Git repository")
        path = Path(result.stdout.strip()).resolve()
        if flag == "--show-toplevel" and path != root:
            raise ValueError("Git discovered a parent repository")
        if flag == "--absolute-git-dir" and root not in path.parents:
            raise ValueError("Git metadata is outside workspace")


def initialize_public_repo(root: Path):
    root = root.resolve()
    if (root / ".git").exists():
        raise ValueError("refusing to reuse existing Git metadata")
    env = clean_git_env()
    subprocess.run(["git", "init", "-q", str(root)], env=env, check=True, capture_output=True)
    (root / ".git/info/exclude").write_text("memory/\n_scratch/\n__pycache__/\n.pytest_cache/\n", encoding="utf-8")
    commands = [["config", "core.autocrlf", "false"]]
    if os.name == "nt":
        commands.append(["config", "core.longpaths", "true"])
    commands.extend([["add", "--all"],
                     ["-c", "user.name=Acceptance Pilot", "-c", "user.email=pilot@example.invalid",
                      "-c", "commit.gpgsign=false", "-c", "core.hooksPath=" + str(root / ".git/no-hooks"),
                      "commit", "-qm", "public baseline"]])
    for args in commands:
        subprocess.run(["git", "-C", str(root), *args], env=env, check=True, capture_output=True)
    verify_git_root(root, env=env)
