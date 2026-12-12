from __future__ import annotations

import base64
import csv
import hashlib
import logging
import os
import re
import secrets
import shlex
from dataclasses import dataclass, field
from typing import Any

import docker
from oduflow import po_tools
from oduflow.docker_ops.bounded import MAX_BYTES, execute
from oduflow.docker_ops.bounded import logs as bounded_logs
from oduflow.docker_ops.client import get_client
from oduflow.env_credentials import load_credentials
from oduflow.errors import (
    ExternalCommandError,
    NotFoundError,
    PrerequisiteNotMetError,
)
from oduflow.naming import (
    get_db_name,
    get_repo_path,
    get_resource_name,
    is_prod_env_name,
    validate_env_name,
)
from oduflow.odoo_version import detect_odoo_major as _detect_odoo_major
from oduflow.settings import Settings, TeamSettings

logger = logging.getLogger("oduflow")

# Odoo module technical names are Python identifiers ([a-z0-9_]). Validate before
# they enter an `odoo -i/-u/-u <modules>` command string: even though exec_run
# tokenizes via shlex.split (no shell), an unvalidated token like
# "base --load=..." would be split into a *separate* argv flag and smuggle
# arbitrary Odoo CLI options into the invocation (argument injection).
_MODULE_NAME_RE = re.compile(r"^[A-Za-z0-9_]+$")

# Odoo's own keyword for "every installed module" in ``odoo -u``. It is not a
# module name: nothing in ir_module_module is called "all", so an upgrade that
# asks for it skips the installed-module check instead of failing it.
ALL_MODULES = "all"


def _validate_module_names(modules: "list[str] | tuple[str, ...]") -> None:
    for m in modules:
        if not _MODULE_NAME_RE.match(m or ""):
            raise ValueError(
                f"Invalid module name '{m}': only letters, digits and "
                "underscores are allowed."
            )


def _longpoll_port_flag(container: Any, image_label: str) -> str:
    """CLI flag for the test server's long-polling/gevent port, per Odoo version.

    Odoo 16.0 renamed ``--longpolling-port`` to ``--gevent-port``: the new flag
    does not exist on 15.0 and earlier, the old one survived as a deprecated
    alias on 16.0/17.0 and was **removed in 18.0**. Both mistakes are fatal —
    Odoo aborts with ``error: no such option`` — so use the legacy name only for
    a version confidently detected as 15 or older, and default to the modern
    ``--gevent-port`` whenever the version is unknown (every image Oduflow can
    still be pointed at today is 16+).
    """
    major = _detect_odoo_major(container, image_label)
    if major is not None and major <= 15:
        return "--longpolling-port"
    return "--gevent-port"


def _validate_test_tags(test_tags: str) -> None:
    """Reject anything that is not an Odoo ``--test-tags`` expression.

    Same argument-injection concern as module names: the value lands in a
    command string that ``exec_run`` tokenizes with ``shlex.split``, so a token
    containing whitespace would become a separate argv entry and smuggle extra
    Odoo CLI flags into the run. Odoo's own grammar
    (``[-][tag][/module][:Class][.method]``, comma-separated) needs no spaces.
    """
    if not re.match(r"^[A-Za-z0-9_,:./+*-]+$", test_tags):
        raise ValueError(
            f"Invalid test_tags '{test_tags}': expected a comma-separated Odoo "
            "test-tags expression such as '/my_module:TestClass.test_method' "
            "(no spaces)."
        )


def _scope_test_tags_without_upgrade(test_tags: str, module_list: list[str]) -> str:
    """Keep an upgrade-free test run inside the requested modules.

    Without ``-u`` Odoo considers post-install tests from every initialized
    module, so ``modules`` does not scope collection by itself. Positive tag
    selectors must therefore name one of the requested modules. An
    exclusion-only expression (for example ``-slow``) is prefixed with module
    selectors so it subtracts from the requested modules rather than from the
    entire registry.
    """
    if not test_tags:
        return ",".join(f"/{module}" for module in module_list)

    selectors = test_tags.split(",")
    positive_modules: list[str] = []
    for selector in selectors:
        if selector.startswith("-"):
            continue
        body = selector[1:] if selector.startswith("+") else selector
        if "/" not in body:
            raise ValueError(
                "With upgrade=False, positive test_tags must include a module "
                "scope, for example 'slow/sale' or '/sale:TestClass'."
            )
        module = body.split("/", 1)[1].split(":", 1)[0]
        if not module or module not in module_list:
            raise ValueError(
                f"test_tags selector '{selector}' is outside the requested "
                f"modules: {','.join(module_list)}."
            )
        positive_modules.append(module)

    if positive_modules:
        return test_tags
    module_scope = [f"/{module}" for module in module_list]
    return ",".join([*module_scope, *selectors])


_ODOO_TEST_SUMMARY_RE = re.compile(
    r"\b(\d+) failed, (\d+) error\(s\) of \d+ tests\b", re.IGNORECASE
)


def last_test_summary(output: str) -> re.Match[str] | None:
    """Return Odoo's last aggregate with its failure and error counts."""
    last = None
    for match in _ODOO_TEST_SUMMARY_RE.finditer(output):
        last = match
    return last


def run_environment_tests(
    settings: Settings,
    team: TeamSettings,
    env_name: str,
    modules: str,
    test_tags: str = "",
    upgrade: bool = True,
) -> str:
    client = get_client()
    odoo_container_name = get_resource_name(
        env_name, "odoo", settings.prefix, team.team_id
    )
    env_db = get_db_name(env_name, team.team_id)

    try:
        container = client.containers.get(odoo_container_name)
    except docker.errors.NotFound:
        raise NotFoundError(
            f"Environment '{env_name}' does not exist. Use create_environment first."
        )

    module_list = [m.strip() for m in modules.split(",") if m.strip()]
    if not module_list:
        # An empty list would produce a bare `-u` (no value), or with
        # upgrade=False an unscoped run over every installed module's tests.
        raise ValueError("modules is required: name the modules to test.")
    _validate_module_names(module_list)
    if test_tags:
        _validate_test_tags(test_tags)
    if not upgrade:
        # Without an upgrade nothing narrows the run to the requested modules —
        # Odoo would sweep the post-install tests of every installed module.
        # Preserve an explicit module-qualified selector, or combine an
        # exclusion-only expression with derived module filters.
        test_tags = _scope_test_tags_without_upgrade(test_tags, module_list)
    # allow_fallback=False: tests run tenant-controlled code inside the odoo
    # container, so the shared superuser password must never be exposed there
    # (cross-tenant DB access on legacy environments predating per-env
    # credentials). The per-env password itself is passed via the PGPASSWORD env
    # var (see exec_run below), not on the odoo CLI, so it stays out of the
    # container's process argv (`ps`).
    creds = load_credentials(
        env_name,
        team.workspaces_dir,
        settings.db_user,
        allow_fallback=False,
    )
    # Use -u (upgrade), not -i (install): the module is already installed in the
    # template, and -i on an installed module is a no-op that never enters the test
    # phase (→ "0 of 0 tests"). -u re-runs the module's tests on the existing DB.
    #
    # upgrade=False drops -u for a fast re-run. Odoo then takes the test set from
    # `registry._init_modules` instead of `registry.updated_modules` and builds a
    # 'post_install' suite only (odoo/service/server.py, identical on 15–20), so
    # at_install tests — the default position for TestCase/TransactionCase — are
    # NOT collected. Keep the default (-u) unless the target class is post_install.
    #
    # --no-http has no effect under --test-enable (tests need a live HTTP server),
    # so instead of disabling HTTP we move the test server's HTTP and gevent ports
    # off the defaults (8069/8072) already held by the running Odoo container.
    # Odoo 16.0 renamed --longpolling-port to --gevent-port, so pick the flag the
    # environment's Odoo version actually understands.
    port_flag = _longpoll_port_flag(container, settings.image_label)
    upgrade_flag = f"-u {','.join(module_list)} " if upgrade else ""
    # --test-tags=VALUE (not a separate argv token): a leading '-' in an
    # exclusion expression like '-slow' would otherwise parse as a CLI flag.
    tags_flag = f"--test-tags={test_tags} " if test_tags else ""
    cmd = (
        f"odoo --test-enable --stop-after-init --workers 0 "
        f"--http-port 8089 {port_flag} 8090 {upgrade_flag}{tags_flag}"
        f"--db_host={settings.shared_db_container} "
        f"-r {creds['pg_user']} "
        f"--database={env_db}"
    )
    logger.info(
        "Running tests",
        extra={
            "env_name": env_name,
            "modules": modules,
            "test_tags": test_tags,
            "upgrade": upgrade,
        },
    )
    exit_code, output = execute(
        container,
        cmd,
        seconds=3610,
        keep_tail=True,
        environment={"PGPASSWORD": creds["pg_password"]},
    )

    log = _decode(output)
    if exit_code:
        # Only accept exit 1 as a completed test failure if the final aggregate
        # confirms it. An interrupted run may contain an earlier passing result.
        summary = last_test_summary(log) if exit_code == 1 else None
        if summary is None or summary.groups() == ("0", "0"):
            raise ExternalCommandError("odoo --test-enable", exit_code, log)
    return log


def get_environment_logs(
    settings: Settings,
    env_name: str,
    n_lines: int = 100,
    grep: str = "",
    level: str = "",
    container_name: str = "",
    *,
    team: TeamSettings,
) -> str:
    client = get_client()
    if container_name:
        # Only allow containers that belong to this environment.
        env_prefix = get_resource_name(env_name, "", settings.prefix, team.team_id)
        if not container_name.startswith(env_prefix):
            raise NotFoundError(
                f"Container '{container_name}' does not belong to "
                f"environment '{env_name}'."
            )
        target_container_name = container_name
    else:
        target_container_name = get_resource_name(
            env_name, "odoo", settings.prefix, team.team_id
        )

    n_lines = max(1, min(10000, n_lines))
    # Fetch more lines when filtering to have meaningful results
    if level:
        level = level.strip().upper()
        if level not in {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}:
            raise ValueError(f"Unknown Odoo log level '{level}'.")
    fetch_lines = min(n_lines * 10, 10_000) if (grep or level) else n_lines

    try:
        container = client.containers.get(target_container_name)
    except docker.errors.NotFound:
        if container_name:
            raise NotFoundError(f"Container '{container_name}' does not exist.")
        raise NotFoundError(
            f"Environment '{env_name}' does not exist. Use create_environment first."
        )
    # Defence in depth on top of team-scoped names: never expose another
    # team's logs even if a name resolves unexpectedly (issue #39).
    label = container.labels.get(settings.team_label)
    if container_name and (
        label != team.team_id or container.labels.get(settings.branch_label) != env_name
    ):
        raise NotFoundError(
            f"Container '{container_name}' does not belong to environment '{env_name}'."
        )
    if label is not None and label != team.team_id:
        raise NotFoundError(
            f"Environment '{env_name}' does not exist. Use create_environment first."
        )
    logs = bounded_logs(container, tail=fetch_lines, stdout=True, stderr=True)
    logs_str = (
        logs.decode("utf-8", errors="replace") if isinstance(logs, bytes) else str(logs)
    )

    if grep or level:
        lines = logs_str.splitlines()
        filtered = []
        for line in lines:
            if level and f" {level} " not in line.upper():
                continue
            if grep and grep.lower() not in line.lower():
                continue
            filtered.append(line)
        return "\n".join(filtered[-n_lines:])

    return logs_str


def _run_odoo_module_command(
    settings: Settings, team: TeamSettings, env_name: str, flag: str, *modules: str
) -> dict[str, Any]:
    if not modules:
        raise ValueError("At least one module name is required.")
    _validate_module_names(modules)

    client = get_client()
    odoo_container_name = get_resource_name(
        env_name, "odoo", settings.prefix, team.team_id
    )
    env_db = get_db_name(env_name, team.team_id)

    try:
        container = client.containers.get(odoo_container_name)
    except docker.errors.NotFound:
        raise NotFoundError(
            f"Environment '{env_name}' does not exist. Use create_environment first."
        )

    if flag == "-i":
        # The check after the install reads the database as the environment's
        # own role. Without one on record, refuse before Odoo changes anything
        # instead of reporting a finished installation as a failure.
        load_credentials(
            env_name,
            team.workspaces_dir,
            settings.db_user,
            allow_fallback=False,
        )
    if flag == "-u":
        if ALL_MODULES in modules:
            if len(modules) > 1:
                raise ValueError(
                    f"'{ALL_MODULES}' already upgrades every installed module "
                    "and cannot be combined with other module names."
                )
        else:
            _require_upgradeable_modules(settings, team, env_name, modules)

    modules_str = ",".join(modules)
    cmd = f"/entrypoint.sh odoo -d {env_db} --stop-after-init --no-http {flag} {modules_str}"

    action = "Installing" if flag == "-i" else "Upgrading"
    logger.info(
        "%s modules",
        action,
        extra={"env_name": env_name, "modules": modules_str},
    )
    exit_code, output = execute(container, cmd, seconds=3610, keep_tail=True)
    output_str = (
        output.decode("utf-8", errors="replace")
        if isinstance(output, bytes)
        else str(output)
    )

    if flag == "-i" and exit_code == 0:
        _require_installed_modules(settings, team, env_name, modules)

    return {
        "modules": list(modules),
        "exit_code": exit_code,
        "output": output_str,
    }


def _get_module_states(
    settings: Settings,
    team: TeamSettings,
    env_name: str,
    modules: tuple[str, ...],
) -> dict[str, str]:
    # The names are interpolated into SQL, so validate them here rather than
    # trusting every caller to have done it first.
    _validate_module_names(modules)
    names = ", ".join(f"'{module}'" for module in modules)
    # As the environment's own role, like every read of its database: the
    # text is fixed, but ir_module_module is the tenant's to redefine.
    result = run_internal_db_query(
        settings,
        team,
        env_name,
        f"SELECT name, state FROM ir_module_module WHERE name IN ({names})",
    )
    states: dict[str, str] = {}
    for row in result["output"].splitlines()[1:]:
        name, separator, state = row.strip().partition(",")
        if separator:
            states[name] = state
    return states


def _require_installed_modules(
    settings: Settings,
    team: TeamSettings,
    env_name: str,
    modules: tuple[str, ...],
) -> None:
    """Verify that an exit-code-0 ``odoo -i`` actually installed every module."""
    states = _get_module_states(settings, team, env_name, modules)

    unknown = [module for module in modules if module not in states]
    if unknown:
        module_list = ", ".join(unknown)
        subject = "Module" if len(unknown) == 1 else "Modules"
        verb = "was" if len(unknown) == 1 else "were"
        raise NotFoundError(
            f"{subject} {module_list} {verb} not found in environment '{env_name}' "
            "after Odoo reported a successful installation. Check the module "
            "name, addons path, and manifest validity."
        )

    not_installed = [
        f"{module} ({states[module]})"
        for module in modules
        if states[module] != "installed"
    ]
    if not_installed:
        module_list = ", ".join(not_installed)
        subject = "Module" if len(not_installed) == 1 else "Modules"
        verb = "is" if len(not_installed) == 1 else "are"
        raise PrerequisiteNotMetError(
            f"{subject} {module_list} {verb} not installed in environment "
            f"'{env_name}' after Odoo reported a successful installation."
        )


def _require_upgradeable_modules(
    settings: Settings,
    team: TeamSettings,
    env_name: str,
    modules: tuple[str, ...],
) -> None:
    """Fail before ``odoo -u`` when a requested module is not installed.

    Odoo exits successfully when ``-u`` names an unknown or uninstalled module,
    even though it does not upgrade it. Checking the database first prevents both
    direct upgrades and ``pull_and_apply(upgrade=...)`` from reporting that no-op
    as a success.
    """
    states = _get_module_states(settings, team, env_name, modules)

    unknown = [module for module in modules if module not in states]
    if unknown:
        module_list = ", ".join(unknown)
        install_arg = ",".join(unknown)
        subject = "Module" if len(unknown) == 1 else "Modules"
        verb = "is" if len(unknown) == 1 else "are"
        pronoun = "it is" if len(unknown) == 1 else "they are"
        raise NotFoundError(
            f"{subject} {module_list} {verb} unknown in environment '{env_name}' "
            f"and cannot be upgraded. If {pronoun} new, install with "
            "install_odoo_modules or "
            f"pull_and_apply(install='{install_arg}')."
        )

    not_installed = [
        f"{module} ({states[module]})"
        for module in modules
        if states[module] != "installed"
    ]
    if not_installed:
        module_list = ", ".join(not_installed)
        install_arg = ",".join(
            module for module in modules if states[module] != "installed"
        )
        subject = "Module" if len(not_installed) == 1 else "Modules"
        verb = "is" if len(not_installed) == 1 else "are"
        pronoun = "it" if len(not_installed) == 1 else "them"
        raise PrerequisiteNotMetError(
            f"{subject} {module_list} {verb} not installed and cannot be upgraded. "
            f"Install {pronoun} first with install_odoo_modules or "
            f"pull_and_apply(install='{install_arg}')."
        )


def upgrade_odoo_modules(
    settings: Settings, team: TeamSettings, env_name: str, *modules: str
) -> dict[str, Any]:
    """Upgrade *modules*, or every installed module when given ``"all"``."""
    return _run_odoo_module_command(settings, team, env_name, "-u", *modules)


def install_odoo_modules(
    settings: Settings, team: TeamSettings, env_name: str, *modules: str
) -> dict[str, Any]:
    return _run_odoo_module_command(settings, team, env_name, "-i", *modules)


_FILE_SIZE_LIMIT = 100 * 1024  # 100KB


def _read_command(
    container: Any,
    argv: list[str],
    *,
    limit: int = MAX_BYTES,
) -> tuple[int, bytes]:
    """Reject partial file data, including when a command timed out."""
    code, output = execute(container, argv, limit=limit)
    # Only test and grep distinguish a negative answer from a command failure.
    if code and not (code == 1 and argv[0] in ("test", "grep")):
        raise ExternalCommandError(argv[0], code, "Read failed. Output discarded.")
    return code, output


def read_file_in_environment(
    settings: Settings,
    team: TeamSettings,
    env_name: str,
    path: str,
    read_range: str = "",
) -> dict[str, Any]:
    client = get_client()
    odoo_container_name = get_resource_name(
        env_name, "odoo", settings.prefix, team.team_id
    )

    try:
        container = client.containers.get(odoo_container_name)
    except docker.errors.NotFound:
        raise NotFoundError(
            f"Environment '{env_name}' does not exist. Use create_environment first."
        )

    logger.info(
        "Reading file in environment",
        extra={"env_name": env_name, "path": path},
    )

    # Check if path exists and determine its type. Use argv-form `test` calls so
    # `path` is never concatenated into a shell string (no `sh -c` injection).
    if _read_command(container, ["test", "-d", path])[0] == 0:
        path_type = "DIR"
    elif _read_command(container, ["test", "-f", path])[0] == 0:
        path_type = "FILE"
    else:
        path_type = "NOTFOUND"

    if path_type == "NOTFOUND":
        return {"error": f"Path not found: {path}"}

    if path_type == "DIR":
        _, output = _read_command(container, ["ls", "-la", path])
        return {"type": "directory", "output": _decode(output)}

    try:
        _, output = _read_command(container, ["file", "--mime", "--", path])
        binary = "charset=binary" in _decode(output)
    except ExternalCommandError as exc:
        if exc.exit_code != 127:
            raise
        # Official Odoo images can lack file(1). Check a bounded raw prefix
        # for NUL bytes even when the requested range starts much later.
        _, prefix = _read_command(
            container, ["head", "-c", "8192", "--", path], limit=8192
        )
        binary = b"\x00" in prefix
    if binary:
        return {
            "error": f"Binary file, cannot display: {path}\nUse run_odoo_command for binary file operations."
        }

    # Check file size
    _, output = _read_command(container, ["stat", "-c", "%s", path])
    size_str = _decode(output).strip()
    try:
        file_size = int(size_str)
    except ValueError:
        file_size = 0

    if read_range:
        # Parse "START:END" format
        parts = read_range.split(":")
        if len(parts) != 2:
            return {
                "error": f"Invalid read_range format: '{read_range}'. Expected 'START:END' (e.g. '1:50')."
            }
        try:
            start, end = int(parts[0]), int(parts[1])
        except ValueError:
            return {
                "error": f"Invalid read_range format: '{read_range}'. START and END must be integers."
            }
        _, output = _read_command(
            container, ["sed", "-n", f"{start},{end}p", path], limit=_FILE_SIZE_LIMIT
        )
        if len(output) > _FILE_SIZE_LIMIT:
            return {
                "error": f"Requested range exceeds {_FILE_SIZE_LIMIT} bytes. Select fewer lines."
            }
        return {
            "type": "file",
            "output": _decode(output),
            "size": file_size,
            "range": read_range,
        }

    # No range — enforce size limit
    if file_size > _FILE_SIZE_LIMIT:
        size_kb = file_size // 1024
        limit_kb = _FILE_SIZE_LIMIT // 1024
        return {
            "error": (
                f"File is too large ({size_kb}KB, limit {limit_kb}KB). "
                f'Use read_range parameter to read a specific portion, e.g. read_range="1:500".'
            )
        }

    _, output = _read_command(container, ["cat", path], limit=_FILE_SIZE_LIMIT)
    return {"type": "file", "output": _decode(output), "size": file_size}


def run_command_in_environment(
    settings: Settings,
    team: TeamSettings,
    env_name: str,
    command: str,
    user: str = "odoo",
    shell: bool = True,
) -> dict[str, Any]:
    """Run *command* inside the environment's Odoo container.

    By default the command goes through ``sh -c``, so pipes, redirections,
    ``&&``, ``cd x && y`` and variable expansion behave as written. Docker's
    bare exec has no shell: it splits the string with ``shlex.split`` and runs
    argv[0] directly, which silently passes ``|``/``>``/``&&`` to the program as
    literal arguments. Pass ``shell=False`` for exact argv semantics (no
    globbing, no expansion, metacharacters stay literal).
    The command runs under a 60-minute timeout inside the container.
    """
    client = get_client()
    odoo_container_name = get_resource_name(
        env_name, "odoo", settings.prefix, team.team_id
    )

    try:
        container = client.containers.get(odoo_container_name)
    except docker.errors.NotFound:
        raise NotFoundError(
            f"Environment '{env_name}' does not exist. Use create_environment first."
        )

    logger.info(
        "Executing command in environment",
        extra={
            "env_name": env_name,
            "command": command,
            "user": user,
            "shell": shell,
        },
    )
    argv = ["sh", "-c", command] if shell else shlex.split(command)
    exit_code, output = execute(container, argv, seconds=3600, user=user)
    output_str = (
        output.decode("utf-8", errors="replace")
        if isinstance(output, bytes)
        else str(output)
    )

    return {
        "exit_code": exit_code,
        "output": output_str,
    }


# Odoo's own work factor for ``res.users`` passwords: ``pbkdf2_sha512__rounds``
# is 600_000 in ``odoo/addons/base/models/res_users.py`` on every supported
# version (hard-coded on 15.0, ``MIN_ROUNDS`` from 16.0 on). passlib treats a
# hash with any other round count as needing an update, so matching it keeps
# Odoo from rewriting the hash on the first login.
ODOO_PASSWORD_ROUNDS = 600_000
# passlib's defaults for ``pbkdf2_sha512``: a 16-byte salt and the full
# 64-byte SHA-512 digest.
_ODOO_PASSWORD_SALT_BYTES = 16
_ODOO_PASSWORD_DIGEST_BYTES = 64
# The exact shape hash_odoo_password emits — 22 and 86 characters are 16 and
# 64 bytes in unpadded base64. Nothing in this alphabet can end an SQL string
# literal (no quote, no backslash, no whitespace).
_ODOO_PASSWORD_HASH_RE = re.compile(
    r"\$pbkdf2-sha512\$[1-9][0-9]{0,9}\$[A-Za-z0-9./]{22}\$[A-Za-z0-9./]{86}"
)


def _ab64(data: bytes) -> str:
    """passlib's "adapted base64": ``.`` instead of ``+``, no ``=`` padding."""
    return base64.b64encode(data, altchars=b"./").decode("ascii").rstrip("=")


def hash_odoo_password(
    password: str,
    *,
    rounds: int = ODOO_PASSWORD_ROUNDS,
    salt: bytes | None = None,
) -> str:
    """Hash *password* the way Odoo stores it in ``res_users.password``.

    The result is passlib's ``pbkdf2_sha512`` modular-crypt string,
    ``$pbkdf2-sha512$<rounds>$<salt>$<checksum>``, which is the first scheme of
    Odoo's ``CryptContext`` on 15–20. It is computed here, in the Oduflow
    process: the environment's Odoo container belongs to the tenant, so
    whatever a ``python3`` in there prints is tenant-written text, not a hash.

    ``salt`` is for tests against known vectors; leave it out otherwise.
    """
    if salt is None:
        salt = secrets.token_bytes(_ODOO_PASSWORD_SALT_BYTES)
    checksum = hashlib.pbkdf2_hmac(
        "sha512",
        password.encode("utf-8"),
        salt,
        rounds,
        dklen=_ODOO_PASSWORD_DIGEST_BYTES,
    )
    return f"$pbkdf2-sha512${rounds}${_ab64(salt)}${_ab64(checksum)}"


def _admin_password_update_sql(hashed: str) -> str:
    """The one statement ``reset_admin_password`` runs, for a well-formed hash.

    The hash is produced by :func:`hash_odoo_password` and is checked again
    here, where it meets SQL text, so the statement can only ever carry a
    string of the hash alphabet whatever a future caller passes in.
    """
    if not _ODOO_PASSWORD_HASH_RE.fullmatch(hashed):
        raise ValueError("Refusing to store a malformed password hash.")
    return f"UPDATE res_users SET password = '{hashed}' WHERE login = 'admin'"


def reset_admin_password(
    settings: Settings, team: TeamSettings, env_name: str, new_password: str = "test"
) -> dict[str, str]:
    """Set the ``admin`` user's password in a dev environment's database.

    Nothing here trusts the environment's Odoo container, and nothing runs as
    the cluster superuser: the hash is computed in this process and the
    ``UPDATE`` runs as the environment's scoped role (which owns the database,
    as Odoo itself connects with it). An environment without a scoped role is
    refused rather than served with the cluster's own credential.
    """
    validate_env_name(env_name)
    if is_prod_env_name(env_name):
        raise ValueError(
            f"'{env_name}' is a production environment. The admin password can "
            "be reset for dev environments only."
        )
    client = get_client()
    odoo_container_name = get_resource_name(
        env_name, "odoo", settings.prefix, team.team_id
    )
    missing = NotFoundError(
        f"Environment '{env_name}' does not exist. Use create_environment first."
    )
    # Looked up for existence only — nothing is executed in this container.
    try:
        container = client.containers.get(odoo_container_name)
    except docker.errors.NotFound:
        raise missing from None
    # Defence in depth on top of team-scoped names (issue #39).
    label = container.labels.get(settings.team_label)
    if label is not None and label != team.team_id:
        raise missing

    sql = _admin_password_update_sql(hash_odoo_password(new_password))
    result = run_internal_db_query(settings, team, env_name, sql)

    logger.info(
        "Admin password reset",
        extra={"env_name": env_name},
    )
    return {
        "status": "ok",
        "login": "admin",
        "psql_output": str(result["output"]).strip(),
    }


# PostgreSQL listens on its default port inside the Docker network; the Odoo
# container reaches it the same way (HOST=<db container>, default port).
_PG_PORT = "5432"
# The unprivileged user of the Odoo image, as for run_odoo_shell.
_PSQL_CLIENT_USER = "odoo"


@dataclass(frozen=True)
class ScopedPsql:
    """Where and how to run ``psql`` for one environment's caller-supplied SQL.

    ``psql`` is a client program: its ``\\!`` opens a shell in the container
    it runs in, and its ``\\c`` reconnects from there. Inside the shared
    PostgreSQL container that means a root shell next to every team's data
    files, and a local socket whose trust auth admits any role name — the
    cluster superuser included, whichever scoped role the session began
    with. So caller-supplied SQL (the dashboard SQL console, ``run_db_query``)
    never runs there. It runs in the environment's own Odoo container, as the
    image's unprivileged user, and reaches PostgreSQL over the Docker network
    like Odoo does: every connection is password-authenticated, the only
    password supplied is the scoped role's, and ``\\!`` lands in a container
    the caller already has a shell in (``run_odoo_command``, the console).

    The password travels in ``environment`` (``PGPASSWORD``), never in
    ``argv``; it is left out of the repr so it cannot reach a log line.
    """

    container: Any
    argv: tuple[str, ...]
    user: str
    environment: dict[str, str] = field(repr=False)


def scoped_psql(
    client: Any, settings: Settings, team: TeamSettings, env_name: str
) -> ScopedPsql:
    """Resolve the :class:`ScopedPsql` for a dev environment.

    There is deliberately no fallback to the shared PostgreSQL container: an
    environment without scoped credentials, without a running Odoo container
    or (see :func:`psql_client_missing`) without a ``psql`` client is refused
    with the reason instead.
    """
    validate_env_name(env_name)
    if is_prod_env_name(env_name):
        # The host below is the dev cluster, and nothing here may exec inside
        # a production's container.
        raise ValueError(
            f"'{env_name}' is a production environment. Direct SQL access is "
            "available for dev environments only."
        )
    missing = NotFoundError(
        f"Environment '{env_name}' does not exist. Use create_environment first."
    )
    try:
        container = client.containers.get(
            get_resource_name(env_name, "odoo", settings.prefix, team.team_id)
        )
    except docker.errors.NotFound:
        raise missing from None
    # Defence in depth on top of team-scoped names (issue #39).
    label = container.labels.get(settings.team_label)
    if label is not None and label != team.team_id:
        raise missing
    # allow_fallback=False: the fallback is the cluster superuser, whose
    # password must never enter a tenant's container.
    creds = load_credentials(
        env_name,
        team.workspaces_dir,
        settings.db_user,
        allow_fallback=False,
    )
    if container.status != "running":
        raise PrerequisiteNotMetError(
            f"Environment '{env_name}' is not running. SQL runs through psql in "
            "the environment's own Odoo container, so start the environment "
            "first."
        )
    return ScopedPsql(
        container=container,
        argv=(
            "psql",
            "-h",
            settings.shared_db_container,
            "-p",
            _PG_PORT,
            "-U",
            creds["pg_user"],
            "-d",
            get_db_name(env_name, team.team_id),
        ),
        user=_PSQL_CLIENT_USER,
        environment={"PGPASSWORD": creds["pg_password"]},
    )


def psql_client_missing(env_name: str, detail: str = "") -> PrerequisiteNotMetError:
    """The error for an Odoo image that cannot run ``psql``."""
    detail = detail.strip()
    return PrerequisiteNotMetError(
        f"Environment '{env_name}': the Odoo container cannot run psql"
        + (f" ({detail})" if detail else "")
        + ". SQL access runs the psql client from the environment's own Odoo "
        "container, never inside the shared PostgreSQL container. The official "
        "Odoo images ship it; for a custom image, install the postgresql-client "
        "package (in the image, or through .oduflow/apt_packages.txt)."
    )


def require_psql_client(target: ScopedPsql, env_name: str) -> None:
    """Fail with the reason when the Odoo image ships no ``psql``.

    For the interactive console, whose PTY would otherwise just show the
    shell's ``psql: not found`` and close.
    """
    exit_code, output = execute(
        target.container, ["sh", "-c", "command -v psql"], user=target.user
    )
    if exit_code != 0:
        raise psql_client_missing(env_name, _decode(output))


def run_internal_db_query(
    settings: Settings,
    team: TeamSettings,
    env_name: str,
    query: str,
    output_format: str = "csv",
) -> dict[str, Any]:
    """Run server-built SQL as the environment's scoped role.

    ``psql`` runs inside the PostgreSQL container, so this is for queries the
    server composes from fixed text and validated or quoted values only —
    never for SQL text a caller supplies: ``psql`` in that container is a
    root shell and a trust-authenticated socket away from the whole cluster
    (see :class:`ScopedPsql`; arbitrary SQL goes through :func:`run_db_query`).
    What it offers in return is independence from the environment's Odoo
    container, so these checks work on a stopped environment.

    The role is always the environment's own, however fixed the text: its
    tables, operators and ``search_path`` are the tenant's to define, and a
    query resolves them with the rights of whoever runs it. A legacy
    environment without a credentials file therefore gets
    ``MissingCredentialsError``, not the superuser.

    ``output_format`` is ``csv`` (with a header row), ``human`` (psql's
    table) or ``tuples`` (unaligned rows only).
    """
    if query[:1] == "\\":
        # ``psql -c`` treats a string that starts with a backslash as a
        # meta-command, which would run inside the PostgreSQL container.
        raise ValueError("psql meta-commands are not allowed in internal queries.")
    client = get_client()
    env_db = get_db_name(env_name, team.team_id)

    try:
        db_container = client.containers.get(settings.shared_db_container)
    except docker.errors.NotFound:
        raise NotFoundError(
            f"Database container '{settings.shared_db_container}' is not running. "
            "System not initialized. Restart Oduflow."
        )

    creds = load_credentials(
        env_name,
        team.workspaces_dir,
        settings.db_user,
        allow_fallback=False,
    )
    layout = {"human": [], "tuples": ["-tA"]}.get(output_format, ["--csv"])
    cmd = ["psql", "-U", creds["pg_user"], "-d", env_db, *layout, "-c", query]

    logger.info(
        "Running DB query",
        extra={"env_name": env_name, "format": output_format},
    )
    exit_code, output = execute(db_container, cmd)
    output_str = (
        output.decode("utf-8", errors="replace")
        if isinstance(output, bytes)
        else str(output)
    )

    if exit_code != 0:
        raise ExternalCommandError("psql", exit_code, output_str)

    return {
        "exit_code": exit_code,
        "output": output_str,
    }


def run_db_query(
    settings: Settings,
    team: TeamSettings,
    env_name: str,
    query: str,
    output_format: str = "csv",
) -> dict[str, Any]:
    """Run arbitrary SQL as the environment's scoped role.

    ``psql`` runs in the environment's own Odoo container, not in the shared
    PostgreSQL one (see :class:`ScopedPsql`), so the environment must be
    running.
    """
    target = scoped_psql(get_client(), settings, team, env_name)
    # -X: the unprivileged user's ~/.psqlrc must not reshape the output.
    # -w: never wait at a password prompt nobody can answer.
    cmd = [*target.argv, "-X", "-w"]
    if output_format != "human":
        cmd.append("--csv")
    cmd += ["-c", query]

    logger.info(
        "Running DB query",
        extra={"env_name": env_name, "format": output_format},
    )
    exit_code, (stdout, stderr) = execute(
        target.container,
        cmd,
        user=target.user,
        environment=target.environment,
        demux=True,
    )

    # psql itself exits with 0-3; 126/127 is the runtime failing to start it.
    if exit_code != 0:
        detail = (stderr or stdout or b"").decode("utf-8", errors="replace")
        if exit_code in (126, 127):
            raise psql_client_missing(env_name, detail)
        raise ExternalCommandError("psql", exit_code, detail)

    # Client warnings on stderr must not appear as rows in successful CSV.
    output = stdout or b""
    if output_format == "human" and stderr:
        output += stderr
    return {
        "exit_code": exit_code,
        "output": output.decode("utf-8", errors="replace"),
    }


def list_installed_module_records(
    settings: Settings, team: TeamSettings, env_name: str
) -> list[dict[str, str]]:
    """Return installed module names and versions using a fixed query.

    It runs as the environment's own role, so a legacy environment without a
    credentials file is refused with ``MissingCredentialsError``.
    """
    validate_env_name(env_name)
    if is_prod_env_name(env_name):
        raise ValueError(
            f"'{env_name}' is a production environment. Use the production "
            "deployment workflow instead of dev module operations."
        )
    result = run_internal_db_query(
        settings,
        team,
        env_name,
        "SELECT name, latest_version FROM ir_module_module "
        "WHERE state = 'installed' ORDER BY name",
    )
    modules: list[dict[str, str]] = []
    for row in csv.DictReader(result.get("output", "").splitlines()):
        name = row.get("name") or ""
        if name:
            modules.append({"name": name, "version": row.get("latest_version") or ""})
    return modules


_WRITE_FILE_LIMIT = 1_000_000  # 1 MB


def write_file_in_environment(
    settings: Settings,
    team: TeamSettings,
    env_name: str,
    path: str,
    content: str,
    user: str = "odoo",
    *,
    max_bytes: int = _WRITE_FILE_LIMIT,
) -> dict[str, Any]:
    """Write a text file inside the Odoo container via tar stream."""
    import io
    import tarfile

    if len(content.encode("utf-8")) > max_bytes:
        raise ExternalCommandError(
            "write_file", 1, f"Content exceeds {max_bytes} byte limit."
        )

    client = get_client()
    odoo_container_name = get_resource_name(
        env_name, "odoo", settings.prefix, team.team_id
    )

    try:
        container = client.containers.get(odoo_container_name)
    except docker.errors.NotFound:
        raise NotFoundError(
            f"Environment '{env_name}' does not exist. Use create_environment first."
        )

    parent = path.rsplit("/", 1)[0] if "/" in path else "/"
    mkdir_code, mkdir_output = execute(container, ["mkdir", "-p", parent], user=user)
    if mkdir_code != 0:
        # Source checkouts are mounted root-owned, so the requested user may be
        # unable to create the first missing directory (commonly ``i18n``).
        # Find the highest missing directory and chown only the tree that this
        # operation creates; existing repository content must keep its owner.
        missing_root: str | None = None
        candidate = parent
        while candidate and candidate != "/":
            exists_code, _ = execute(container, ["test", "-d", candidate], user="root")
            if exists_code == 0:
                break
            missing_root = candidate
            candidate = (
                candidate.rsplit("/", 1)[0] if "/" in candidate else "/"
            ) or "/"

        if missing_root is None:
            raise ExternalCommandError("mkdir -p", mkdir_code, _decode(mkdir_output))

        root_mkdir_code, root_mkdir_output = execute(
            container, ["mkdir", "-p", parent], user="root"
        )
        if root_mkdir_code != 0:
            raise ExternalCommandError(
                "mkdir -p", root_mkdir_code, _decode(root_mkdir_output)
            )

        if user != "root":
            chown_code, chown_output = execute(
                container, ["chown", "-R", user, missing_root], user="root"
            )
            if chown_code != 0:
                raise ExternalCommandError(
                    "chown created directory", chown_code, _decode(chown_output)
                )

    data = content.encode("utf-8")
    tar_stream = io.BytesIO()
    filename = path.rsplit("/", 1)[-1] if "/" in path else path
    with tarfile.open(fileobj=tar_stream, mode="w") as tar:
        info = tarfile.TarInfo(name=filename)
        info.size = len(data)
        tar.addfile(info, io.BytesIO(data))
    tar_stream.seek(0)
    try:
        container.put_archive(parent, tar_stream)
    except docker.errors.APIError as exc:
        raise ExternalCommandError(
            "write file archive",
            1,
            f"Could not write '{path}' inside the container. "
            f"Verify that parent directory '{parent}' exists and is writable: {exc}",
        ) from exc

    if user != "root":
        chown_code, chown_output = execute(
            container, ["chown", user, path], user="root"
        )
        if chown_code != 0:
            raise ExternalCommandError(
                "chown written file", chown_code, _decode(chown_output)
            )

    logger.info(
        "File written in environment",
        extra={"env_name": env_name, "path": path, "size": len(data)},
    )
    return {"path": path, "size": len(data)}


def _finalize_shell_script(python_code: str, auto_commit: bool) -> str:
    """Append an explicit commit to *python_code* when *auto_commit* is set.

    ``odoo shell`` rolls back its cursor when the piped script finishes (see
    ``odoo/cli/shell.py``), so ORM writes are discarded unless the script
    commits itself. The cursor is captured under a private name *before* the
    user code runs and committed through that handle afterwards. Committing via
    ``env.cr`` directly would break for an otherwise-valid script that rebinds
    ``env`` (e.g. ``env = os.environ`` while writing through ``self.env``),
    silently rolling the successful writes back; ``__oduflow_cr__`` is captured
    up front and is unlikely to be shadowed. If the user code raises, execution
    never reaches the commit and Odoo rolls back — matching the documented
    "exception → rollback" contract. ``env`` is always in scope inside
    ``odoo shell``.
    """
    if not auto_commit:
        return python_code
    return (
        "__oduflow_cr__ = env.cr\n"
        + python_code.rstrip("\n")
        + "\n__oduflow_cr__.commit()\n"
    )


def run_odoo_shell(
    settings: Settings,
    team: TeamSettings,
    env_name: str,
    python_code: str,
    auto_commit: bool = True,
) -> dict[str, Any]:
    """Execute Python code in the Odoo shell context with full ORM access."""
    import io
    import tarfile

    client = get_client()
    odoo_container_name = get_resource_name(
        env_name, "odoo", settings.prefix, team.team_id
    )
    env_db = get_db_name(env_name, team.team_id)

    try:
        container = client.containers.get(odoo_container_name)
    except docker.errors.NotFound:
        raise NotFoundError(
            f"Environment '{env_name}' does not exist. Use create_environment first."
        )

    creds = load_credentials(
        env_name,
        team.workspaces_dir,
        settings.db_user,
        allow_fallback=False,
    )

    # Write Python code to temp file via tar stream (avoids shell escaping)
    script_path = "/tmp/_oduflow_shell_script.py"
    data = _finalize_shell_script(python_code, auto_commit).encode("utf-8")
    tar_stream = io.BytesIO()
    with tarfile.open(fileobj=tar_stream, mode="w") as tar:
        info = tarfile.TarInfo(name="_oduflow_shell_script.py")
        info.size = len(data)
        tar.addfile(info, io.BytesIO(data))
    tar_stream.seek(0)
    container.put_archive("/tmp", tar_stream)

    cmd = (
        f"odoo shell --no-http --stop-after-init "
        f"--db_host={settings.shared_db_container} "
        f"-r {creds['pg_user']} "
        f"--database={env_db} "
        f"< {script_path}"
    )

    logger.info(
        "Running Odoo shell",
        extra={"env_name": env_name, "code_size": len(data)},
    )
    # Pass the per-env DB password via PGPASSWORD (libpq reads it) rather than
    # `-w` on the odoo CLI, keeping it out of the container's process argv (`ps`).
    try:
        exit_code, output = execute(
            container,
            ["sh", "-c", cmd],
            seconds=3600,
            user="odoo",
            environment={"PGPASSWORD": creds["pg_password"]},
        )
    finally:
        # execute waits for the writer to exit even when the stream times out.
        execute(container, ["rm", "-f", script_path])
    output_str = (
        output.decode("utf-8", errors="replace")
        if isinstance(output, bytes)
        else str(output)
    )

    return {
        "exit_code": exit_code,
        "output": output_str,
    }


# Odoo's http.SESSION_LIFETIME default (7 days) — used only if the running Odoo
# does not expose the constant to the mint script.
_DEFAULT_SESSION_LIFETIME = 60 * 60 * 24 * 7

_SENTINEL_RE_CACHE: dict[str, "re.Pattern[str]"] = {}


def _extract_sentinel(output: str, key: str) -> str | None:
    """Return the value framed by ``__ODUFLOW_<KEY>__…__END__`` in *output*.

    ``odoo shell`` merges its banner and logging with script ``print()`` output on
    a single stream (stdout+stderr, ``demux=False``), so a printed value cannot be
    recovered by naive last-line parsing. The mint script frames each value with
    sentinels and this helper regex-extracts it. Returns ``None`` if absent.
    """
    pat = _SENTINEL_RE_CACHE.get(key)
    if pat is None:
        pat = re.compile(r"__ODUFLOW_" + re.escape(key) + r"__(.*?)__END__", re.DOTALL)
        _SENTINEL_RE_CACHE[key] = pat
    match = pat.search(output)
    return match.group(1) if match else None


def _build_connect_as_user_script(user: str, expected_uid: int | None = None) -> str:
    """Build the in-container script used by :func:`connect_as_user`.

    An empty *user* resolves the database's admin through ``base.user_admin``
    rather than a hardcoded id: the xml-id survives an archived or renamed admin,
    where ``id = 2`` would produce a misleading "user not found".

    With *expected_uid* the selector must still lead to that user, otherwise the
    script reports "not found" without creating a session.
    """
    return f"""
import traceback
try:
    _sel = {user!r}
    _uid = {expected_uid!r}
    Users = env['res.users'].sudo()
    if not _sel:
        _admin = env.ref('base.user_admin', raise_if_not_found=False)
        u = _admin.sudo() if _admin else Users.browse()
    else:
        u = Users.search([('login', '=', _sel)])
        if not u and _sel.isdigit():
            u = Users.search([('id', '=', int(_sel))], limit=1)
    if _uid is not None:
        u = u & Users.browse(_uid)
    u = u[:1]
    if not u:
        print('__ODUFLOW_ERR__NOTFOUND:' + (_sel or 'admin (base.user_admin)') + '__END__')
    else:
        user_env = env(user=u.id)
        user = user_env['res.users'].browse(u.id)
        user_context = dict(user_env['res.users'].context_get() or {{}})
        user_context['uid'] = user.id
        if hasattr(odoo.http, 'root'):
            session_api = odoo.http
            store = session_api.root.session_store
        else:
            # Odoo 20 moved the session store into a dedicated module.
            from odoo.http import session as session_api
            store = session_api.session_store()
        s = store.new()
        s.update({{
            'db': env.cr.dbname,
            'login': user.login,
            'uid': user.id,
            'session_token': user._compute_session_token(s.sid),
            'context': user_context,
        }})
        store.save(s)
        print('__ODUFLOW_SID__' + s.sid + '__END__')
        print('__ODUFLOW_LOGIN__' + user.login + '__END__')
        print('__ODUFLOW_UID__' + str(user.id) + '__END__')
        try:
            print('__ODUFLOW_TTL__' + str(int(session_api.SESSION_LIFETIME)) + '__END__')
        except Exception:
            pass
except Exception:
    print('__ODUFLOW_ERR__' + traceback.format_exc() + '__END__')
"""


def connect_as_user(
    settings: Settings,
    team: TeamSettings,
    env_name: str,
    user: str,
    *,
    expected_uid: int | None = None,
) -> dict[str, Any]:
    """Mint an Odoo login session for *user* server-side (issue #78).

    Runs a small script in ``odoo shell`` that creates a session and sets the
    exact internal state a password login produces (``db``/``login``/``uid``/
    ``session_token``/``context``), then persists it to the filesystem session
    store the live HTTP server shares (same container, same data dir). The server
    honours it on the next request carrying that ``session_id`` cookie — no
    password is created, transmitted, or stored (Odoo.sh-style "Connect as user").

    *user* is a login string or a numeric user id. A caller that resolved it
    earlier passes *expected_uid*: if *user* no longer leads to that id, no
    session is created and :class:`NotFoundError` is raised. The session id is
    returned framed-and-parsed via :func:`_extract_sentinel` because ``odoo shell`` output
    is noisy. The mint runs inside try/except and prints a sentinel-framed
    traceback on failure so drift in the internal session API — rewritten in the
    Odoo 17.0 and 20.0 HTTP stacks, across the supported 15–20 versions —
    surfaces as a debuggable error rather than a silent one.
    """
    import datetime
    import io
    import tarfile

    client = get_client()
    odoo_container_name = get_resource_name(
        env_name, "odoo", settings.prefix, team.team_id
    )
    env_db = get_db_name(env_name, team.team_id)

    try:
        container = client.containers.get(odoo_container_name)
    except docker.errors.NotFound:
        raise NotFoundError(
            f"Environment '{env_name}' does not exist. Use create_environment first."
        )

    creds = load_credentials(
        env_name,
        team.workspaces_dir,
        settings.db_user,
        allow_fallback=False,
    )

    # `env` and `odoo` are standard odoo-shell globals across 15–20. Session state
    # is written to the filesystem store (no DB commit needed); values are printed
    # sentinel-framed so they survive the merged banner/log stream.
    mint_script = _build_connect_as_user_script(user, expected_uid)

    script_basename = f"_oduflow_connect_script_{secrets.token_hex(16)}.py"
    script_path = f"/tmp/{script_basename}"
    data = mint_script.encode("utf-8")
    tar_stream = io.BytesIO()
    with tarfile.open(fileobj=tar_stream, mode="w") as tar:
        info = tarfile.TarInfo(name=script_basename)
        info.size = len(data)
        tar.addfile(info, io.BytesIO(data))
    tar_stream.seek(0)
    try:
        container.put_archive("/tmp", tar_stream)

        cmd = (
            f"odoo shell --no-http --stop-after-init "
            f"--db_host={settings.shared_db_container} "
            f"-r {creds['pg_user']} "
            f"--database={env_db} "
            f"< {script_path}"
        )
        logger.info("Minting session", extra={"env_name": env_name})
        # Password via PGPASSWORD (libpq reads it), never `-w` on the odoo CLI:
        # that would expose it in the container's process argv. Minting is a hot
        # path now that the odoo_* RPC tools re-mint per environment and user.
        exit_code, output = execute(
            container,
            ["sh", "-c", cmd],
            user="odoo",
            environment={"PGPASSWORD": creds["pg_password"]},
        )
        output_str = (
            output.decode("utf-8", errors="replace")
            if isinstance(output, bytes)
            else str(output)
        )

        err = _extract_sentinel(output_str, "ERR")
        if err is not None:
            if err.startswith("NOTFOUND:"):
                raise NotFoundError(
                    f"User '{err[len('NOTFOUND:') :]}' not found in environment "
                    f"'{env_name}'. Pass an existing login or numeric user id."
                )
            raise ExternalCommandError("odoo shell (connect_as_user)", exit_code, err)

        sid = _extract_sentinel(output_str, "SID")
        if not sid:
            # No sid and no framed error → surface the raw shell output for debugging.
            raise ExternalCommandError(
                "odoo shell (connect_as_user)", exit_code, output_str
            )

        login = _extract_sentinel(output_str, "LOGIN") or user
        uid = _extract_sentinel(output_str, "UID") or ""
        ttl_raw = _extract_sentinel(output_str, "TTL")
        try:
            ttl = int(ttl_raw) if ttl_raw else _DEFAULT_SESSION_LIFETIME
        except ValueError:
            ttl = _DEFAULT_SESSION_LIFETIME

        from oduflow.docker_ops.env_ops import get_env_base_url

        base_url, cookie_domain = get_env_base_url(settings, team, env_name, container)
        expires_at = (
            datetime.datetime.now(datetime.timezone.utc)
            + datetime.timedelta(seconds=ttl)
        ).strftime("%Y-%m-%dT%H:%M:%SZ")

        logger.info("Connected as user", extra={"env_name": env_name, "login": login})
        return {
            "sid": sid,
            "login": login,
            "uid": uid,
            "base_url": base_url,
            "cookie_domain": cookie_domain,
            "url": f"{base_url}/web",
            "expires_at": expires_at,
        }
    finally:
        execute(container, ["rm", "-f", script_path])


def resolve_env_user(
    settings: Settings, team: TeamSettings, env_name: str, user: str
) -> dict[str, Any]:
    """Resolve *user* to ``{"uid", "login"}`` without minting a session.

    Answers "would :func:`connect_as_user` find this user?" with one ``psql``
    query on the shared DB container instead of booting an Odoo registry, so a
    caller that defers the mint (the ``connect_link`` tool) can still reject a
    bad selector straight away. The rule mirrors the mint script's exactly:

    - ``""`` — the database's admin through the ``base.user_admin`` xml-id, which
      keeps pointing at the right record after the admin's login is changed to an
      email address (a literal ``login = 'admin'`` lookup does not);
    - otherwise an active user with that login, else — for an all-digit
      selector — an active user with that id.

    Raises :class:`NotFoundError` when nothing matches.
    """
    import json

    selector = user.strip()
    not_found = NotFoundError(
        f"User '{(selector or 'admin (base.user_admin)')[:200]}' not found in "
        f"environment '{env_name}'. Pass an existing login or numeric user id."
    )
    # Nothing this long, or holding a NUL, can be a login: refuse it before it
    # becomes a command line.
    if len(selector) > 512 or "\x00" in selector:
        raise not_found
    if not selector:
        sql = (
            "SELECT json_build_object('uid', u.id, 'login', u.login) "
            "FROM ir_model_data d JOIN res_users u ON u.id = d.res_id "
            "WHERE d.module = 'base' AND d.name = 'user_admin' "
            "AND d.model = 'res.users' LIMIT 1"
        )
    else:
        # The selector is caller-supplied text. It reaches SQL only as hex
        # digits, decoded server-side, so no quoting rule has to hold.
        login = (
            f"convert_from(decode('{selector.encode('utf-8').hex()}', 'hex'), 'UTF8')"
        )
        # isascii() + isdecimal(): only plain 0-9 may be spliced in as a number.
        by_id = (
            f" OR u.id = {int(selector)}"
            if selector.isascii() and selector.isdecimal()
            else ""
        )
        sql = (
            "SELECT json_build_object('uid', u.id, 'login', u.login) "
            f"FROM res_users u WHERE u.active AND (u.login = {login}{by_id}) "
            f"ORDER BY (u.login = {login}) DESC LIMIT 1"
        )

    result = run_internal_db_query(settings, team, env_name, sql, "tuples")
    out = str(result["output"]).strip()
    try:
        row = json.loads(out) if out else None
    except json.JSONDecodeError:
        raise ExternalCommandError("psql", 0, out)
    if not isinstance(row, dict) or not row.get("uid"):
        raise not_found
    return {"uid": int(row["uid"]), "login": str(row.get("login") or "")}


def list_env_users(
    settings: Settings, team: TeamSettings, env_name: str
) -> list[dict[str, Any]]:
    """Active login users of an environment (login, name, share, portal).

    Powers the dashboard's "Connect as" picker. Reads the environment database
    directly via psql on the shared DB container, so it works regardless of
    whether the Odoo HTTP server is up. ``share`` is True for both portal and
    public users; ``portal`` is True only for real portal users (members of
    ``base.group_portal``). The UI uses this to offer separate internal
    (``share`` False) and portal (``portal`` True) pickers and to exclude the
    public/anonymous user from both.

    The query names the tenant's own tables, so it runs as the environment's
    scoped role and never as the superuser: ``res_users`` may be a view over
    a function, and ``lower`` or ``<>`` an object the tenant put in
    ``public``. A legacy environment without a credentials file raises
    ``MissingCredentialsError``; ``connect_as_user`` refuses it as well. What
    comes back is the tenant's data in a shape the tenant controls, so only
    rows of the expected form are passed on.
    """
    import json

    # json_agg → a single JSON array so the value parses cleanly without CSV
    # quoting concerns (partner names may contain commas).
    # ``portal`` = membership in the base.group_portal user-type group, resolved
    # by xml_id via ir_model_data so it is stable across Odoo versions/DBs. It
    # is a strict subset of ``share`` (which also covers the public user).
    sql = (
        "SELECT COALESCE(json_agg(json_build_object("
        "'login', u.login, 'name', p.name, 'share', u.share, "
        "'portal', (u.id IN ("
        "SELECT r.uid FROM res_groups_users_rel r "
        "JOIN ir_model_data d ON d.model = 'res.groups' "
        "AND d.module = 'base' AND d.name = 'group_portal' "
        "WHERE r.gid = d.res_id))) "
        "ORDER BY u.share, lower(p.name)), '[]') "
        "FROM res_users u JOIN res_partner p ON p.id = u.partner_id "
        "WHERE u.active AND u.login IS NOT NULL AND u.login <> '__system__'"
    )
    result = run_internal_db_query(settings, team, env_name, sql, "tuples")
    try:
        rows = json.loads(str(result["output"]).strip() or "[]")
    except json.JSONDecodeError:
        return []
    if not isinstance(rows, list):
        return []
    users: list[dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("login"), str):
            continue
        name = row.get("name")
        users.append(
            {
                "login": row["login"],
                "name": name if isinstance(name, str) else "",
                "share": row.get("share") is True,
                "portal": row.get("portal") is True,
            }
        )
    return users


def search_in_environment(
    settings: Settings,
    team: TeamSettings,
    env_name: str,
    pattern: str,
    path: str = "/mnt/extra-addons",
    glob: str = "*.py",
    max_results: int = 50,
) -> dict[str, Any]:
    """Search for a pattern in files inside the Odoo container."""
    client = get_client()
    odoo_container_name = get_resource_name(
        env_name, "odoo", settings.prefix, team.team_id
    )

    try:
        container = client.containers.get(odoo_container_name)
    except docker.errors.NotFound:
        raise NotFoundError(
            f"Environment '{env_name}' does not exist. Use create_environment first."
        )

    cmd = [
        "grep",
        "-rnH",
        "-F",
        "--include",
        glob,
        "--",
        pattern,
        path,
    ]

    logger.info(
        "Searching in environment",
        extra={"env_name": env_name, "pattern": pattern, "path": path},
    )
    _, output = _read_command(container, cmd)
    output_str = _decode(output)
    lines = output_str.strip().splitlines()[:max_results] if output_str.strip() else []

    return {
        "matches": len(lines),
        "output": "\n".join(lines),
        "truncated": len(output_str.strip().splitlines()) > max_results,
    }


def http_request_to_odoo(
    settings: Settings,
    team: TeamSettings,
    env_name: str,
    path: str,
    method: str = "GET",
    body: str = "",
    headers: dict[str, str] | None = None,
    session_id: str = "",
) -> dict[str, Any]:
    """Make an HTTP request to the running Odoo instance."""
    import json  # noqa: F401
    import urllib.error
    import urllib.request

    from oduflow.docker_ops.env_ops import get_env_base_url, public_url_ssl_context

    # SSRF guard: `path` is appended to the environment's own base URL. Require a
    # single leading slash so it cannot rewrite the host — e.g. "@evil/..." would
    # turn base_url into userinfo (http://host:port@evil/...) and "//evil/" is a
    # protocol-relative host swap. Both would let a scoped token pivot the host
    # process to internal services / the cloud-metadata endpoint.
    if not path.startswith("/") or path.startswith("//"):
        raise ValueError(
            "path must be an absolute request path beginning with a single '/' "
            f"(got {path!r})."
        )

    # `get_env_base_url` returns scheme + host (+ port) with no path. The
    # browsable URL from `get_environment_info` must NOT be used here: it ends in
    # "/web?debug=1", so appending `path` buried it in the query string and every
    # request silently hit "/web" instead of the requested path.
    base_url, _cookie_domain = get_env_base_url(settings, team, env_name)

    url = f"{base_url}{path}"
    from oduflow.docker_ops.bounded import with_deadline
    from oduflow.url_safety import safe_urlopen

    req_headers = dict(headers) if headers else {}
    if any(
        k.lower()
        in {
            "host",
            "proxy-authorization",
            "transfer-encoding",
            "content-length",
            "connection",
            "upgrade",
        }
        for k in req_headers
    ):
        raise ValueError("The HTTP transport controls routing and framing headers.")
    if session_id:
        req_headers["Cookie"] = f"session_id={session_id}"

    data = body.encode("utf-8") if body else None
    req = urllib.request.Request(url, data=data, headers=req_headers, method=method)

    logger.info(
        "HTTP request to Odoo",
        extra={"env_name": env_name, "method": method, "path": path},
    )

    def request() -> dict[str, Any]:
        response: Any
        try:
            response = safe_urlopen(
                req,
                timeout=30,
                context=public_url_ssl_context(settings),
                trusted_origin=True,
            )
        except urllib.error.HTTPError as error:
            response = error
        with response:
            return {
                "status_code": response.status,
                "headers": dict(response.headers),
                "body": response.read(400_000).decode("utf-8", errors="replace")[
                    :100_000
                ],
            }

    try:
        return with_deadline(request, 30)
    except (OSError, urllib.error.URLError) as exc:
        return {"status_code": 0, "headers": {}, "body": f"Connection failed: {exc}"}


# -- Translations (i18n) --

# Locale codes reaching the `odoo -l <lang>` command line get the same treatment
# as module names above: exec_run tokenizes with shlex.split, so an unvalidated
# value could smuggle a separate Odoo CLI flag into the invocation.
_LANG_CODE_RE = re.compile(r"^[a-z]{2,3}(?:_[A-Z]{2})?(?:@[A-Za-z][A-Za-z0-9_-]*)?$")

# A module's exported catalogue is tens of KB; the cap only exists so a runaway
# export cannot be read into the server's memory in one piece.
_PO_EXPORT_LIMIT = 5 * 1024 * 1024

# Extra-addons repos are mounted read-only (see env_ops), so a generated file can
# only be written back into the environment's own main checkout.
_MAIN_ADDONS_MOUNT = "/mnt/extra-addons"


def _validate_lang_codes(langs: "list[str] | tuple[str, ...]") -> None:
    for lang in langs:
        if not _LANG_CODE_RE.match(lang or ""):
            raise ValueError(
                f"Invalid language code '{lang}': expected a locale like "
                "'pl_PL', 'sr@latin' or 'fr'."
            )


def _get_odoo_container(settings: Settings, team: TeamSettings, env_name: str) -> Any:
    client = get_client()
    name = get_resource_name(env_name, "odoo", settings.prefix, team.team_id)
    try:
        return client.containers.get(name)
    except docker.errors.NotFound:
        raise NotFoundError(
            f"Environment '{env_name}' does not exist. Use create_environment first."
        )


def _decode(output: Any) -> str:
    return (
        output.decode("utf-8", errors="replace")
        if isinstance(output, bytes)
        else str(output)
    )


def _csv_column(output: str) -> list[str]:
    """Values of a single-column ``psql --csv`` result, header dropped."""
    rows = [line.strip() for line in output.splitlines() if line.strip()]
    return rows[1:]


def _require_installed_module(
    settings: Settings, team: TeamSettings, env_name: str, module: str
) -> None:
    """Fail early when the module is not installed in this environment.

    Odoo's exporter filters on installed modules, so exporting an uninstalled one
    succeeds and produces an empty catalogue — indistinguishable from "this
    module has nothing to translate" unless we check.
    """
    # `module` has already passed _validate_module_names ([A-Za-z0-9_]), so it
    # cannot break out of the literal.
    result = run_internal_db_query(
        settings,
        team,
        env_name,
        f"SELECT state FROM ir_module_module WHERE name = '{module}'",
    )
    states = _csv_column(result["output"])
    if not states:
        raise NotFoundError(
            f"Module '{module}' is unknown in environment '{env_name}'. "
            "Run pull_and_apply first so Odoo sees it."
        )
    if states[0] != "installed":
        raise PrerequisiteNotMetError(
            f"Module '{module}' is '{states[0]}', not installed. Translations are "
            "exported from installed modules only — install it first with "
            "install_odoo_modules."
        )


def _active_langs(settings: Settings, team: TeamSettings, env_name: str) -> list[str]:
    """Language codes activated in the environment's database."""
    result = run_internal_db_query(
        settings, team, env_name, "SELECT code FROM res_lang WHERE active"
    )
    return _csv_column(result["output"])


def _i18n_basename(lang: str) -> str:
    """Odoo's own filename rule for a module's ``i18n/`` directory.

    Module loading looks for ``i18n/<get_iso_codes(lang)>.po``, which collapses a
    locale whose country repeats its language: ``pl_PL`` → ``pl``, while
    ``pt_BR`` stays as it is. Writing ``pl_PL.po`` would produce a file Odoo
    never reads.
    """
    if "_" in lang:
        base, _, country = lang.partition("_")
        if base == country.lower():
            return base
    return lang


def _export_command(
    settings: Settings,
    team: TeamSettings,
    env_name: str,
    container: Any,
    env_db: str,
    module: str,
    lang: str,
    path: str,
    token: str,
) -> tuple[Any, dict[str, Any], list[str], int | None]:
    """Build the export invocation for the environment's Odoo version.

    Odoo 19 dropped the ``--i18n-*`` server options for an ``odoo i18n``
    subcommand. That subcommand parses its own argv strictly, so it rejects the
    ``--db_*`` arguments the official image's entrypoint appends — the route
    every other module command here takes. It also accepts no connection flags
    of its own, only ``-c``, so the connection has to arrive through a config
    file; the password still travels in ``PGPASSWORD`` rather than onto disk or
    into the container's ``ps``.
    """
    major = _detect_odoo_major(container, settings.image_label)
    if major is not None and major >= 19:
        creds = load_credentials(
            env_name,
            team.workspaces_dir,
            settings.db_user,
            allow_fallback=False,
        )
        conf = f"/tmp/oduflow-i18n-{token}.conf"
        script = (
            f'{{ cat "${{ODOO_RC:-/etc/odoo/odoo.conf}}"; '
            f'echo "db_host = {settings.shared_db_container}"; '
            f'echo "db_user = {creds["pg_user"]}"; }} > {conf} && '
            f"odoo i18n export -c {conf} -d {env_db} {module} "
            f"-l {lang or 'pot'} -o {path}"
        )
        return (
            ["sh", "-c", script],
            {"environment": {"PGPASSWORD": creds["pg_password"]}},
            [path, conf],
            major,
        )

    cmd = (
        f"/entrypoint.sh odoo -d {env_db} --stop-after-init --no-http "
        f"--i18n-export={path} --modules={module}"
    )
    if lang:
        cmd += f" -l {lang}"
    return cmd, {}, [path], major


def _export_po(
    settings: Settings,
    team: TeamSettings,
    env_name: str,
    container: Any,
    module: str,
    lang: str = "",
) -> str:
    """Run Odoo's own translation export and return the generated file.

    The export always goes through the environment's configured addons path,
    which matters for more than the database connection: the exporter finds
    ``_()``/``_lt()`` terms by walking ``addons_path`` and extracting from the
    module's Python sources. Under a partial addons path those files resolve to
    no known module and are dropped, leaving a catalogue of database terms only
    — the usual reason people conclude code messages "are not exported".
    """
    env_db = get_db_name(env_name, team.team_id)
    token = secrets.token_hex(8)
    path = f"/tmp/oduflow-i18n-{token}.{'po' if lang else 'pot'}"
    cmd, kwargs, artifacts, major = _export_command(
        settings, team, env_name, container, env_db, module, lang, path, token
    )
    label = "odoo i18n export" if major and major >= 19 else "odoo --i18n-export"

    # "module" is a reserved LogRecord attribute — passing it in `extra` raises.
    logger.info(
        "Exporting translations",
        extra={"module_name": module, "lang": lang or "template"},
    )
    export_code, export_output = execute(container, cmd, seconds=3600, **kwargs)
    try:
        if export_code != 0:
            raise ExternalCommandError(label, export_code, _decode(export_output))
        size_code, size_out = execute(container, ["stat", "-c", "%s", path])
        if size_code != 0:
            raise ExternalCommandError(
                "stat exported catalogue", size_code, _decode(size_out)
            )
        size = int(_decode(size_out).strip() or 0)
        if size > _PO_EXPORT_LIMIT:
            raise ExternalCommandError(
                label,
                export_code,
                f"Exported catalogue is {size} bytes, above the "
                f"{_PO_EXPORT_LIMIT} byte limit.",
            )
        read_code, blob = execute(container, ["cat", path])
        if read_code != 0:
            raise ExternalCommandError(
                "read exported catalogue", read_code, _decode(blob)
            )
        return _decode(blob)
    finally:
        execute(container, ["rm", "-f", *artifacts])


def _find_module_dir(container: Any, module: str) -> str:
    """Directory of *module* inside the container, or "" if it is not on a mount.

    Only the ``/mnt`` addons mounts are searched: core Odoo modules live in the
    image and have nothing we could usefully write back to.
    """
    _code, output = execute(
        container,
        [
            "find",
            "/mnt",
            "-maxdepth",
            "4",
            "-type",
            "f",
            "-name",
            "__manifest__.py",
            "-path",
            f"*/{module}/__manifest__.py",
        ],
    )
    marker = f"/{module}/__manifest__.py"
    for line in _decode(output).splitlines():
        line = line.strip()
        if line.endswith(marker):
            return line[: -len("/__manifest__.py")]
    return ""


def _read_translation_catalog(container: Any, path: str) -> str | None:
    """Read one bounded PO/POT file, returning ``None`` only when absent."""
    exists_code, _ = execute(container, ["test", "-f", path])
    if exists_code != 0:
        return None

    size_code, size_out = execute(container, ["stat", "-c", "%s", path])
    if size_code != 0:
        raise ExternalCommandError(
            "stat translation catalogue", size_code, _decode(size_out)
        )
    try:
        size = int(_decode(size_out).strip())
    except ValueError as exc:
        raise ExternalCommandError(
            "stat translation catalogue", 1, _decode(size_out)
        ) from exc
    if size > _PO_EXPORT_LIMIT:
        raise ExternalCommandError(
            "read translation catalogue",
            1,
            f"Catalogue is {size} bytes, above the {_PO_EXPORT_LIMIT} byte limit.",
        )

    read_code, output = execute(container, ["cat", path])
    if read_code != 0:
        raise ExternalCommandError(
            "read translation catalogue", read_code, _decode(output)
        )
    return _decode(output)


def _host_path(
    settings: Settings, team: TeamSettings, env_name: str, container_path: str
) -> str:
    """Host-side path of a file under the main addons mount, or "" if elsewhere.

    In live-mount mode this is a path inside the developer's own checkout, so an
    agent on the same machine can open the generated file directly.
    """
    prefix = _MAIN_ADDONS_MOUNT + "/"
    if not container_path.startswith(prefix):
        return ""
    container = _get_odoo_container(settings, team, env_name)
    repo_path = container.labels.get("oduflow.local_path") or get_repo_path(
        env_name, team.workspaces_dir
    )
    return os.path.join(repo_path, container_path[len(prefix) :])


def export_module_translations(
    settings: Settings,
    team: TeamSettings,
    env_name: str,
    module: str,
    lang: str = "",
) -> dict[str, Any]:
    """Export a module's translation catalogue via Odoo's own exporter.

    Without *lang* this produces the ``.pot`` template (every translatable term,
    empty translations); with *lang* the msgstr values are filled from what the
    database currently holds.
    """
    _validate_module_names([module])
    if lang:
        _validate_lang_codes([lang])

    _require_installed_module(settings, team, env_name, module)
    container = _get_odoo_container(settings, team, env_name)
    content = _export_po(settings, team, env_name, container, module, lang)

    filename = f"{_i18n_basename(lang)}.po" if lang else f"{module}.pot"
    module_dir = _find_module_dir(container, module)
    written = ""
    read_only = False
    if module_dir.startswith(_MAIN_ADDONS_MOUNT + "/"):
        written = f"{module_dir}/i18n/{filename}"
        write_file_in_environment(
            settings,
            team,
            env_name,
            written,
            content,
            max_bytes=_PO_EXPORT_LIMIT,
        )
    elif module_dir:
        # An extra-addons repo: shared across environments and mounted read-only,
        # so the file can only travel out via the download link.
        read_only = True

    return {
        "module": module,
        "lang": lang,
        "filename": filename,
        "content": content,
        "summary": po_tools.summarize(po_tools.parse_po(content)),
        "module_dir": module_dir,
        "written_path": written,
        "host_path": (_host_path(settings, team, env_name, written) if written else ""),
        "read_only_mount": read_only,
    }


def translation_status(
    settings: Settings,
    team: TeamSettings,
    env_name: str,
    module: str,
    langs: "list[str] | None" = None,
) -> dict[str, Any]:
    """Compare a module's terms, its database translations and its ``.po`` files.

    The three differ more often than anyone expects, and the gap that costs the
    most is invisible: a ``.po`` whose entries carry no ``#:`` reference loads
    without a single warning and stores nothing. Reporting all three side by side
    turns that into something you see on the first call.
    """
    _validate_module_names([module])
    if langs:
        _validate_lang_codes(langs)

    _require_installed_module(settings, team, env_name, module)
    container = _get_odoo_container(settings, team, env_name)

    active = _active_langs(settings, team, env_name)
    targets = list(langs) if langs else [c for c in active if c != "en_US"]

    template_entries = po_tools.parse_po(
        _export_po(settings, team, env_name, container, module)
    )
    module_dir = _find_module_dir(container, module)
    pot_path = f"{module_dir}/i18n/{module}.pot" if module_dir else ""
    pot_content = _read_translation_catalog(container, pot_path) if pot_path else None
    committed_template = (
        po_tools.parse_po(pot_content) if pot_content is not None else None
    )

    template = po_tools.summarize(template_entries)
    per_lang: list[dict[str, Any]] = []
    for lang in targets:
        entry: dict[str, Any] = {"lang": lang, "active": lang in active}
        if entry["active"]:
            db_entries = po_tools.parse_po(
                _export_po(settings, team, env_name, container, module, lang)
            )
            entry["database"] = po_tools.summarize(db_entries)
        po_path = f"{module_dir}/i18n/{_i18n_basename(lang)}.po" if module_dir else ""
        file_content = (
            _read_translation_catalog(container, po_path) if po_path else None
        )
        if file_content is None:
            entry["file_path"] = ""
        else:
            file_entries = po_tools.parse_po(file_content)
            effective_entries = (
                po_tools.merge_with_template(file_entries, committed_template)
                if committed_template is not None
                else file_entries
            )
            entry["file_path"] = po_path
            entry["file"] = po_tools.summarize(file_entries)
            entry["import_effective"] = po_tools.summarize(effective_entries)
            entry["metadata_template_path"] = (
                pot_path if committed_template is not None else ""
            )
            entry["diff"] = po_tools.compare(template_entries, file_entries)
        # The caller wants a conclusion, not three catalogues to reconcile, so
        # the verdict is reached here where all three are already in hand.
        entry["status"] = po_tools.diagnose(
            template,
            active=entry["active"],
            database=entry.get("database"),
            file=entry.get("file"),
            effective=entry.get("import_effective"),
            missing=len(entry["diff"]["missing"]) if "diff" in entry else 0,
        )
        per_lang.append(entry)

    return {
        "module": module,
        "module_dir": module_dir,
        "template": template,
        "active_langs": active,
        "langs": per_lang,
    }
