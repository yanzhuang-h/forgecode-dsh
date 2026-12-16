"""A small, auditable Python repair workflow on DeepSeek Harness."""

import tomllib
from importlib.metadata import version
from pathlib import Path


def _version():
    source = Path(__file__).resolve().parent
    project = source.parents[1] / "pyproject.toml"
    if source.parent.name == "src" and project.is_file():
        return tomllib.loads(project.read_text("utf-8"))["project"]["version"]
    return version("forgecode-dsh")


__version__ = _version()
