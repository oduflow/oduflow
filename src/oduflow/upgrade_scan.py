"""Static checks on the addon roots used by Odoo. Never import addon code."""

from __future__ import annotations

import ast
import json
import os
import re
from collections import defaultdict
from pathlib import Path
from typing import Any

from oduflow.upgrades import GUIDES

CATALOG = json.loads((GUIDES / "scan" / "rules.json").read_text())
SKIP = {"node_modules", "__pycache__", "lib", "venv"}
COMMENTS = {
    ".py": r"(?m)^[ \t]*#.*$",
    ".js": r"(?ms)/\*.*?\*/|^[ \t]*//[^\n]*",
    ".xml": r"(?s)<!--.*?-->",
}


def scan(roots: dict[str, Path], target: int) -> dict[str, Any]:
    modules: dict[str, Any] = {}
    issues: list[str] = []
    patterns: dict[str, list[tuple[dict[str, Any], re.Pattern[str]]]] = defaultdict(
        list
    )
    for rule in CATALOG["rules"]:
        if target >= rule["since"] and rule["pattern"]:
            for extension in rule["extensions"]:
                patterns[extension].append((rule, re.compile(rule["pattern"])))
    if target < 17:
        issues.append(f"No static compatibility rules for target {target}")
    for repo, root in roots.items():
        addons = root / "addons" if (root / "addons").is_dir() else root
        if addons.is_symlink():
            issues.append(f"{repo}: symlinked addons root was skipped")
            continue
        for directory in sorted(addons.iterdir()):
            manifest = directory / "__manifest__.py"
            if directory.is_symlink():
                # Only a symlinked module costs coverage; a symlinked README
                # or config file at the addons root is not an addon.
                if (directory / "__manifest__.py").exists():
                    issues.append(f"{repo}/{directory.name}: symlink skipped")
                continue
            if manifest.is_symlink():
                issues.append(f"{repo}/{directory.name}: symlinked manifest skipped")
                continue
            if not manifest.is_file():
                continue
            name = directory.name
            if name in modules:
                issues.append(f"{repo}/{name}: duplicate module")
                continue
            findings: list[dict[str, Any]] = []
            module = {"repo": repo, "installable": False, "findings": findings}
            modules[name] = module
            try:
                meta = ast.literal_eval(manifest.read_text())
                if not isinstance(meta, dict):
                    raise ValueError("expected a manifest dictionary")
                module.update(
                    installable=bool(meta.get("installable", True)),
                    version=str(meta.get("version", "")),
                )
            except (
                OSError,
                ValueError,
                SyntaxError,
                TypeError,  # e.g. an unhashable key: {[1]: 2}
                MemoryError,
                RecursionError,
            ) as exc:
                issues.append(f"{repo}/{name}: invalid manifest ({type(exc).__name__})")

            def walk_error(exc: OSError) -> None:
                issues.append(f"{repo}/{name}: unreadable directory")

            for base, dirs, files in os.walk(directory, onerror=walk_error):
                dirs[:] = sorted(
                    d for d in dirs if not d.startswith(".") and d not in SKIP
                )
                for d in dirs.copy():
                    if (Path(base) / d).is_symlink():
                        issues.append(f"{repo}/{name}: skipped symlink {d}")
                        dirs.remove(d)
                for filename in sorted(files):
                    file = Path(base) / filename
                    rel = file.relative_to(directory).as_posix()
                    if (
                        file.suffix not in patterns
                        and filename != "ir.model.access.csv"
                    ):
                        continue
                    if file.is_symlink() or not file.is_file():
                        issues.append(f"{repo}/{name}/{rel}: skipped non-regular file")
                        continue
                    if filename == "ir.model.access.csv":
                        if target >= 20:
                            findings.append(
                                {
                                    "rule": "V20-IR-ACCESS-CSV",
                                    "file": rel,
                                    "line": 1,
                                    "severity": "breaks",
                                }
                            )
                        continue
                    try:
                        source = file.read_text()
                    except (OSError, UnicodeError):
                        issues.append(f"{repo}/{name}/{rel}: unreadable")
                        continue
                    source = re.sub(
                        COMMENTS[file.suffix],
                        lambda m: re.sub(r"[^\n]", " ", m[0]),
                        source,
                    )
                    for line_no, line in enumerate(source.splitlines(), 1):
                        for rule, pattern in patterns[file.suffix]:
                            if pattern.search(line):
                                severity = rule["severity"]
                                if isinstance(severity, dict):
                                    severity = severity[
                                        str(
                                            max(
                                                int(k)
                                                for k in severity
                                                if int(k) <= target
                                            )
                                        )
                                    ]
                                findings.append(
                                    dict(
                                        rule=rule["id"],
                                        file=rel,
                                        line=line_no,
                                        severity=severity,
                                    )
                                )
    return {"modules": modules, "issues": issues}
