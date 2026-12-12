"""Require a matching package tag and a published coder image before release."""

import ast
import os
import subprocess
from pathlib import Path

import tomllib

version = tomllib.loads(Path("pyproject.toml").read_text())["project"]["version"]
if os.environ["GITHUB_REF"] != f"refs/tags/v{version}":
    raise SystemExit("Release tag does not match package version")
tree = ast.parse(Path("src/oduflow/settings.py").read_text())
image = next(
    ast.literal_eval(node.value)
    for node in tree.body
    if isinstance(node, ast.Assign)
    and any(
        isinstance(target, ast.Name) and target.id == "DEFAULT_AGENT_IMAGE"
        for target in node.targets
    )
)
subprocess.run(
    ["docker", "manifest", "inspect", image], check=True, stdout=subprocess.DEVNULL
)
