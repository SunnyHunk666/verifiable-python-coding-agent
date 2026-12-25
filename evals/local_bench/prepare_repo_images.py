"""Build missing local benchmark images from the project's pinned dependency locks."""
import argparse
from pathlib import Path
import re
import shutil
from importlib.metadata import distributions
import subprocess
import tempfile

from .fetch import _WORK
from evals.dev_acceptance.repository_container import docker_executable


def image_tag(environment):
    if environment in ("sphinx-6.2", "sphinx-7.2"):
        return "py39-git"
    if environment.startswith("xarray-"):
        return "py39-io"
    if environment == "pylint-2.13":
        return "py39-toml"
    if environment.startswith(("sphinx-", "pylint-")) and environment != "pylint-3.0":
        return "py39-portable"
    return "3.9"


def prepare(environment):
    if not re.fullmatch(r"(sphinx|pylint|seaborn|xarray)-\d+\.\d+", environment):
        raise ValueError(f"Unsupported image environment {environment!r}")
    package = environment.split("-")[0]
    tag = image_tag(environment)
    portable = tag in ("py39-portable", "py39-toml", "py39-git")
    image = f"openclaw-{environment}-eval:{tag}"
    docker = docker_executable()
    if subprocess.run([docker, "image", "inspect", image], capture_output=True).returncode == 0:
        return image
    path = _WORK / "envs" / environment / "requirements.lock.txt"
    pins = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not re.fullmatch(r"[\w.-]+==[\w.+-]+", line):
            raise ValueError(f"Unexpected dependency entry in {path}")
        if line.partition("==")[0].lower() not in (package, "cython"):
            pins.append(line)
    if environment == "pylint-2.13":
        # The 2.13 checkout still imports toml. Its original shared Windows lock omits it.
        pins.append("toml==0.10.2")
    if package == "xarray":
        # The labelled pass-to-pass nodes include lazy arrays and NetCDF I/O.
        pins.extend(("dask==2022.9.2", "netCDF4==1.6.5", "cftime==1.6.4.post1", "certifi==2026.10.23",
                     "cloudpickle==2.2.1", "fsspec==2022.10.0", "partd==1.3.0", "PyYAML==6.0.2",
                     "toolz==0.12.1", "locket==1.0.0"))
    with tempfile.TemporaryDirectory() as tmp:
        folder = Path(tmp)
        if portable:
            # These two dependency families have Python fallbacks for their optional C accelerators.
            # Copy only lock-listed distributions, omitting host scripts, bytecode and native modules.
            site = (path.parent / "Lib" / "site-packages").resolve()
            wanted = {(re.sub("[-_.]+", "-", name.lower()), version)
                      for name, version in (p.split("==") for p in pins)}
            for dist in distributions(path=[str(site)]):
                pin = (re.sub("[-_.]+", "-", dist.metadata["Name"].lower()), dist.version)
                if pin not in wanted:
                    continue
                wanted.remove(pin)
                for rel in dist.files or ():
                    src = Path(dist.locate_file(rel)).resolve()
                    if (not src.is_relative_to(site) or not src.is_file() or "__pycache__" in src.parts
                            or src.suffix.lower() in (".pyc", ".pyd", ".so", ".dll", ".exe")):
                        continue
                    dest = folder / "deps" / src.relative_to(site)
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(src, dest)
            if wanted:
                raise ValueError(f"Lock entries missing in {site}: {sorted(wanted)}")
            install = "COPY deps/ /usr/local/lib/python3.9/site-packages/\n"
        else:
            (folder / "requirements.txt").write_text("\n".join(pins) + "\n", encoding="utf-8")
            install = ("COPY requirements.txt /tmp/eval-requirements.txt\n"
                       "RUN --mount=type=cache,id=openclaw-eval-wheels,target=/wheels "
                       "xargs -P 6 -n 1 python -m pip download --disable-pip-version-check "
                       "--no-deps --only-binary=:all: -d /wheels < /tmp/eval-requirements.txt && "
                       "python -m pip install --no-index --find-links=/wheels -r /tmp/eval-requirements.txt\n")
        os_deps = ""
        if tag == "py39-git":
            # These Sphinx source checkouts run git to identify their development version at import time.
            os_deps = ("RUN apt-get -o Acquire::Retries=1 -o Acquire::http::Timeout=20 update && "
                       "apt-get -o Acquire::Retries=1 -o Acquire::http::Timeout=20 install -y --no-install-recommends git\n")
        (folder / "Dockerfile").write_text(
            "FROM python:3.9.25-slim-bookworm\n" + os_deps + install +
            "ENV HOME=/tmp XDG_CACHE_HOME=/tmp/.cache MPLBACKEND=Agg\n", encoding="utf-8")
        subprocess.run([docker, "build", "--pull=false", "-t", image, str(folder)], check=True)
    return image


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("environment", nargs="+")
    for name in parser.parse_args().environment:
        print(prepare(name), flush=True)
