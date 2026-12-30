"""Configuration loading from TOML with per-team isolation."""

from __future__ import annotations

import hmac
import logging
import os
import re
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

try:
    import tomllib
except ModuleNotFoundError:
    import tomli as tomllib

logger = logging.getLogger("oduflow")

TRACE: bool = False

DEFAULT_AGENT_IMAGE = "oduist/oduflow-coder:0.4.2"
DEFAULT_POSTGRES_IMAGE = "pgvector/pgvector:0.8.7-pg16-trixie"
DEFAULT_CLOUDFLARED_IMAGE = "cloudflare/cloudflared:2026.10.1"
DEFAULT_NGROK_IMAGE = "ngrok/ngrok:3.39.11-alpine-6a536c4"
_LEGACY_AGENT_IMAGE = "oduist/oduflow-coder:latest"
# Retired keys already reported: settings are re-parsed for every console
# validation and live apply, and one warning per process is enough.
_warned_retired_keys: set[str] = set()

# Local CLI calls share the stdio access context. Server startup sets this
# to the selected transport before serving MCP requests.
TRANSPORT: str = "stdio"


def secret_matches(stored: str, candidate: str) -> bool:
    """Constant-time secret comparison that tolerates any caller-supplied text.

    ``hmac.compare_digest`` rejects ``str`` arguments outside ASCII with a
    ``TypeError``. These comparisons run on raw request input (Bearer headers,
    UI passwords), so a non-ASCII value must be an ordinary mismatch, not a
    500 from the credential lookup.
    """
    return hmac.compare_digest(stored.encode("utf-8"), candidate.encode("utf-8"))


# Secrets an environment variable may supply instead of oduflow.toml. A
# non-empty variable wins over the file value; everything that reads or edits
# the file (the Server settings console, ``oduflow admin``) keeps working on
# the file and never sees the variable's value.
_TEAM_ENV_KEYS = ("ui_password", "auth_token", "production_token")
_GLOBAL_ENV_VARS: dict[tuple[str, ...], str] = {
    ("admin", "password"): "ODUFLOW_ADMIN_PASSWORD",
    ("backup", "access_key"): "ODUFLOW_BACKUP_ACCESS_KEY",
    ("backup", "secret_key"): "ODUFLOW_BACKUP_SECRET_KEY",
}

# The console password unlocks every team's secrets.
MIN_ADMIN_PASSWORD = 12


def _team_env_slug(team_id: str) -> str:
    return re.sub(r"[^A-Z0-9]", "_", team_id.upper())


def team_env_var(team_id: str, key: str) -> str:
    """``[team.acme-dev] ui_password`` -> ``ODUFLOW_TEAM_ACME_DEV_UI_PASSWORD``."""
    return f"ODUFLOW_TEAM_{_team_env_slug(team_id)}_{key.upper()}"


def env_var_for(path: tuple[str, ...]) -> str | None:
    """The variable that may replace the config value at ``path``, if any."""
    if len(path) == 3 and path[0] == "team" and path[2] in _TEAM_ENV_KEYS:
        return team_env_var(path[1], path[2])
    return _GLOBAL_ENV_VARS.get(path)


def env_value(path: tuple[str, ...]) -> str:
    """The stripped value of ``path``'s variable; empty when unset or blank."""
    var = env_var_for(path)
    return os.environ.get(var, "").strip() if var else ""


def _env_or(path: tuple[str, ...], file_value: object) -> str:
    return env_value(path) or str(file_value)


def env_overrides(raw: dict[str, Any]) -> list[tuple[tuple[str, ...], str]]:
    """``(config path, variable)`` for each value of ``raw`` taken from the
    environment. Names only: the values stay with whoever set them."""
    paths: list[tuple[str, ...]] = []
    teams = raw.get("team")
    if isinstance(teams, dict):
        for team_id in teams:
            paths.extend(("team", str(team_id), key) for key in _TEAM_ENV_KEYS)
    for path in _GLOBAL_ENV_VARS:
        # The keys only ever replace a configured [backup]; they never enable it.
        if path[0] == "backup" and not raw.get("backup"):
            continue
        paths.append(path)
    return [(path, env_var_for(path) or "") for path in paths if env_value(path)]


def _normalize_agent_image(value: object) -> str:
    image = str(value or "").strip() or DEFAULT_AGENT_IMAGE
    if image == _LEGACY_AGENT_IMAGE:
        logger.warning(
            "[agent].image %s is deprecated; using pinned image %s",
            _LEGACY_AGENT_IMAGE,
            DEFAULT_AGENT_IMAGE,
        )
        return DEFAULT_AGENT_IMAGE
    return image


# One path component of an OCI repository name; components are joined by "/".
_OCI_REPO_RE = re.compile(
    r"^[a-z0-9]+(?:[._-][a-z0-9]+)*(?:/[a-z0-9]+(?:[._-][a-z0-9]+)*)*$"
)
_REGISTRY_HOST_RE = re.compile(r"^[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?(?::[0-9]+)?$")


@dataclass(frozen=True)
class ImageRegistrySettings:
    """Image build limits and registry ([team.X.image_registry] TOML section).

    Building needs no configuration: a team without the section builds with
    these defaults. The section tunes the limits, lets an operator switch
    building off (``builds_enabled = false``) and, through
    ``repository_prefix``, enables publication — the agent can publish only
    below that prefix on ``host``, which makes it the authorization boundary.
    Credentials are optional: when ``username`` and ``token`` are set, pushes
    send request-scoped auth to the Docker API; otherwise the host Docker
    daemon's ambient credentials (``docker login``) are used.
    """

    # e.g. "acme" — namespace all published repos live under. Empty: the team
    # builds and runs images locally but cannot publish them.
    repository_prefix: str = ""
    host: str = "docker.io"
    username: str = ""
    # Registry token/password from the Oduflow config. It is sent only as
    # request-scoped Docker API auth and is never persisted in build jobs.
    token: str = field(default="", repr=False)
    build_timeout_seconds: int = 1800
    max_context_mb: int = 512
    max_log_mb: int = 16
    max_concurrent_builds: int = 2
    # Local staging images kept per team (oduflow-build/team-<id>:<build-id>);
    # older ones are untagged after each successful build. 0 disables pruning.
    keep_images: int = 10
    # Operator switch: false refuses every new build for the team — the MCP
    # tool on both endpoints and `build` on a Stack service.
    builds_enabled: bool = True


ENV_VAR_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_OPENCODE_PROVIDER_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")
# Providers that Oduflow's own agents rely on. A custom provider under one of
# these ids would take the built-in one away from OpenCode. Other ids from
# OpenCode's models.dev catalog are allowed: the generated config pins the
# provider to the declared models and variables (see _opencode_config).
_OPENCODE_BUILTIN_PROVIDERS = frozenset(
    {"anthropic", "google", "openai", "opencode", "openrouter"}
)
# Default variable names of the custom provider. Deliberately not
# OPENAI_BASE_URL / OPENAI_API_KEY: Codex and OpenCode's built-in openai
# provider read those from the same agent container.
DEFAULT_OPENCODE_BASE_URL_ENV = "OPENCODE_PROVIDER_BASE_URL"
DEFAULT_OPENCODE_API_KEY_ENV = "OPENCODE_PROVIDER_API_KEY"
_OPENCODE_PROVIDER_KEYS = frozenset(
    {"id", "name", "base_url_env", "api_key_env", "models"}
)


@dataclass(frozen=True)
class OpenCodeProviderSettings:
    """Custom OpenCode provider ([agent.opencode_provider] TOML section).

    OpenCode's built-in ``openai`` provider speaks the Responses API, which
    OpenAI-compatible gateways such as LiteLLM often do not accept. This
    provider uses OpenCode's bundled ``@ai-sdk/openai-compatible`` package
    (Chat Completions). The config holds only the NAMES of the agent
    environment variables carrying the base URL and the key; their values
    come from ``[team.X.agent_env]`` and never enter the OpenCode config.
    """

    id: str  # OpenCode provider id; models are selected as "<id>/<model>"
    models: tuple[str, ...]
    name: str = ""  # display name; empty = id
    base_url_env: str = DEFAULT_OPENCODE_BASE_URL_ENV
    api_key_env: str = DEFAULT_OPENCODE_API_KEY_ENV

    @property
    def display_name(self) -> str:
        return self.name or self.id


@dataclass(frozen=True)
class TunnelSettings:
    """One installation-wide provider for opt-in public Odoo URLs."""

    provider: str = "none"
    ngrok_authtoken: str = field(default="", repr=False)
    ngrok_domain: str = ""
    cloudflare_api_token: str = field(default="", repr=False)
    cloudflare_account_id: str = ""
    cloudflare_zone_id: str = ""
    cloudflare_domain: str = ""
    cloudflared_image: str = DEFAULT_CLOUDFLARED_IMAGE
    ngrok_image: str = DEFAULT_NGROK_IMAGE

    def validate(self) -> None:
        from oduflow.naming import validate_domain

        if self.provider not in ("none", "cloudflare_quick", "cloudflare", "ngrok"):
            raise ValueError(
                "[tunnel].provider must be none, cloudflare_quick, cloudflare or ngrok"
            )
        for name in ("ngrok_domain", "cloudflare_domain"):
            value = getattr(self, name)
            if value:
                validate_domain(value)
        if self.provider == "ngrok" and not self.ngrok_authtoken:
            raise ValueError("[tunnel].ngrok_authtoken is required for ngrok")
        if self.provider == "cloudflare":
            for name in (
                "cloudflare_api_token",
                "cloudflare_account_id",
                "cloudflare_zone_id",
                "cloudflare_domain",
            ):
                if not getattr(self, name):
                    raise ValueError(
                        f"[tunnel].{name} is required for Cloudflare Tunnel"
                    )
            for name in ("cloudflare_account_id", "cloudflare_zone_id"):
                if not re.fullmatch(r"[a-fA-F0-9]{32}", getattr(self, name)):
                    raise ValueError(
                        f"[tunnel].{name} must be a 32-character Cloudflare ID"
                    )
        for name in ("cloudflared_image", "ngrok_image"):
            if not getattr(self, name).strip():
                raise ValueError(f"[tunnel].{name} must not be empty")


def _parse_tunnel_section(raw: object) -> TunnelSettings:
    if not isinstance(raw, dict):
        raise ValueError("[tunnel] must be a table")
    defaults = TunnelSettings()
    values = {}
    for name in defaults.__dataclass_fields__:
        value = raw.get(name, getattr(defaults, name))
        if not isinstance(value, str):
            raise ValueError(f"[tunnel].{name} must be a string")
        values[name] = value.strip()
    values["provider"] = values["provider"].lower()
    for name in ("ngrok_domain", "cloudflare_domain"):
        if values[name]:
            from oduflow.naming import validate_domain

            values[name] = validate_domain(values[name])
    result = TunnelSettings(**values)
    result.validate()
    return result


@dataclass(frozen=True)
class TeamSettings:
    """Per-team settings (isolated workspaces, templates, credentials, ports)."""

    team_id: str
    hostname: str = "localhost"
    # The team's DNS zone (e.g. "demo.example.com"). When set, environments
    # and services live directly under it (feature.demo.example.com), the
    # dashboard hostname defaults to "oduflow.<base_domain>", and production
    # domains must be the base domain itself (apex) or a subdomain of it —
    # extra_domains cover arbitrary client-owned names. Empty = legacy layout:
    # environments/services nest under the team hostname.
    base_domain: str = ""
    auth_token: str = ""
    production_token: str = field(default="", repr=False)
    ui_password: str = ""
    port_range_start: int = 50000
    port_range_end: int = 50100
    data_dir: str = ""
    port_registry_path: str = ""
    hostname_registry_path: str = ""
    # Hard cap on managed development environments. 0 disables the cap.
    environment_slots: int = 20
    # Public hostname strategy: "branch" keeps feature.dev.example.com;
    # "slots" allocates dev1.example.com..devN.example.com in Traefik mode.
    environment_hostname_mode: str = "branch"
    # Hard cap on managed auxiliary service containers. 0 disables the cap.
    service_slots: int = 10
    allow_privileged_services: bool = False
    allow_host_mode: bool = False
    allow_external_volumes: bool = False
    # Quotas; 0 disables. db_quota_gb caps the combined size of the team's
    # PostgreSQL databases (environments + templates) and is checked before
    # operations that create a new database. disk_quota_gb caps the team's
    # data dir plus its PG tablespace via XFS project quotas (see quotas.py);
    # on filesystems without project-quota support it stays informational.
    db_quota_gb: int = 50
    disk_quota_gb: int = 0
    # Coding agent (dashboard "Agent Chat" / "Agent CLI"). Opt-in per team:
    # it is a hosting feature (clients driving their environments from the
    # browser); local developers use their own agents, so it defaults to off.
    # agent_env holds the variables injected into the team's agent container
    # (provider credentials such as CLAUDE_CODE_OAUTH_TOKEN / OPENAI_API_KEY),
    # from the [team.X.agent_env] TOML table. Config is the source of truth:
    # the container is recreated automatically when these change (see
    # env_ops._ensure_agent_container). See specs/0029-agent-console-and-chat.md.
    agent_enabled: bool = False
    agent_default: str = "claude"  # which agent consoles/chats open by default
    agent_env: dict[str, str] = field(default_factory=dict)
    # Image build limits + registry ([team.X.image_registry]); None = builds
    # use the default limits and publishing is unavailable for this team.
    image_registry: ImageRegistrySettings | None = None
    # Raw per-team ``public_scheme`` override; empty falls back to the global
    # [routing] value. Read the resolved scheme via
    # :meth:`Settings.public_scheme_for`, not this field. Lets one deployment
    # mix teams reached over plain HTTP (e.g. LAN) with teams fronted by an
    # upstream TLS terminator such as a Cloudflare tunnel (https).
    public_scheme_setting: str = ""
    # Per-team override of [lifecycle].auto_stop_hours; None inherits the
    # global value, 0 disables auto-stop for this team only. Read the resolved
    # value via :meth:`Settings.auto_stop_hours_for`, not this field.
    auto_stop_hours: int | None = None

    @property
    def workspaces_dir(self) -> str:
        return os.path.join(self.data_dir, "workspaces")

    @property
    def shared_repos_dir(self) -> str:
        return os.path.join(self.data_dir, "shared_repos")

    @property
    def shared_extra_checkouts_dir(self) -> str:
        """Persistent immutable extra-addons checkouts, keyed by repo/SHA."""
        return os.path.join(self.data_dir, "shared_extra_checkouts")

    def get_template_dir(self, template_name: str) -> str:
        # Reject names that could escape the templates directory (path
        # traversal) before they reach rmtree / file writes.
        from oduflow.naming import validate_template_name

        validate_template_name(template_name)
        return os.path.join(self.data_dir, "templates", template_name)

    def get_template_sql_path(self, template_name: str) -> str:
        tpl_dir = self.get_template_dir(template_name)
        # Canonical names first, then the ``db.dump`` names a hand-placed dump
        # may carry. Oduflow only ever writes the canonical four, so a dump it
        # persisted always wins over a leftover the operator dropped in here.
        # Format is detected from the file's contents, not its name; only the
        # ``.gz`` suffix has to be right.
        for name in (
            "dump.pgdump",
            "dump.sql",
            "dump.pgdump.gz",
            "dump.sql.gz",
            "db.dump",
            "db.dump.gz",
        ):
            path = os.path.join(tpl_dir, name)
            if os.path.isfile(path):
                return path
        return os.path.join(tpl_dir, "dump.pgdump")

    def get_template_filestore_path(self, template_name: str) -> str:
        return os.path.join(self.get_template_dir(template_name), "filestore")

    def get_template_metadata_path(self, template_name: str) -> str:
        return os.path.join(self.get_template_dir(template_name), "metadata.json")

    def get_import_staging_dir(
        self, template_name: str, *, method: str = "odoo-sh"
    ) -> str:
        """Isolate resumable transfers by method and exact template name.

        Odoo.sh treats each staged chunk directory as a completed upload.
        Neither raw downloads nor legacy shared staging prove that invariant.
        A leading dot cannot start a valid template name, so a method root
        never aliases an old upload. Encoding '/' also keeps a parent's
        cleanup from removing another template's nested staging tree.
        """
        from oduflow.naming import validate_template_name

        validate_template_name(template_name)
        if method not in ("odoo-sh", "s3", "archive", "local"):
            raise ValueError(f"Unknown template import method: {method}")
        return os.path.join(
            self.data_dir,
            "import_staging",
            "." + method,
            template_name.replace("/", "%2F"),
        )

    def list_templates(self) -> list[str]:
        """Find nested templates without walking attachment trees.

        A template directory may be a symlink, e.g. after an operator moved a
        large template to another disk. A link back to a directory on the
        current path is skipped, so a loop cannot recurse forever. A link to
        another template is listed under both names.
        """
        from oduflow.naming import validate_template_name

        templates_dir = os.path.join(self.data_dir, "templates")
        names: list[str] = []

        def visit(path: str, name: str, ancestors: frozenset[str]) -> None:
            ancestors = ancestors | {os.path.realpath(path)}
            with os.scandir(path) as entries:
                children = [
                    entry
                    for entry in entries
                    if not entry.name.startswith(".")
                    and not (name and entry.name == "filestore")
                    and entry.is_dir()
                    and os.path.realpath(entry.path) not in ancestors
                ]
            # Keep empty leaves (e.g. a template whose DB alone was loaded).
            # A directory can also hold a template and nested templates.
            if name and (not children or self._has_template_files(name)):
                names.append(name)
            for entry in children:
                child = f"{name}/{entry.name}" if name else entry.name
                try:
                    validate_template_name(child)
                except ValueError:
                    continue
                visit(entry.path, child, ancestors)

        try:
            visit(templates_dir, "", frozenset())
        except FileNotFoundError as exc:
            if exc.filename != templates_dir:
                raise
            return []
        return sorted(names)

    def _has_template_files(self, name: str) -> bool:
        return (
            os.path.isfile(self.get_template_metadata_path(name))
            or os.path.isfile(self.get_template_sql_path(name))
            or os.path.isdir(self.get_template_filestore_path(name))
        )

    def check_template_identity(self, name: str, *, moving: bool = False) -> None:
        """Refuse ambiguous DB ownership and moving a parent with descendants."""
        from oduflow.errors import ConflictError
        from oduflow.naming import get_template_db_name

        target = get_template_db_name(name, self.team_id)
        if "filestore" in name.split("/")[1:]:
            raise ConflictError(
                f"Template '{name}' would address a template filestore."
            )
        templates = self.list_templates()
        parts = name.split("/")
        for depth in range(1, len(parts)):
            parent = "/".join(parts[:depth])
            # Only its emptiness marks such a template. A nested child would
            # hide it from listings and let its deletion remove the parent.
            if parent in templates and not self._has_template_files(parent):
                raise ConflictError(
                    f"Template '{name}' would nest under template '{parent}', "
                    "which has no template files. Delete or republish "
                    f"'{parent}' first, or choose another name."
                )
        for existing in templates:
            if existing == name:
                continue
            if existing.startswith(name + "/") and (moving or name not in templates):
                raise ConflictError(
                    f"Template '{name}' contains nested template '{existing}'."
                )
            if get_template_db_name(existing, self.team_id) == target:
                raise ConflictError(
                    f"Template '{name}' maps to database '{target}' already used by '{existing}'."
                )

    def git_credentials_file(self) -> str:
        return os.path.join(self.data_dir, ".git-credentials")

    def ssh_dir(self) -> str:
        """Team SSH deploy key directory (keypair + known_hosts).

        git_ops derives this path from the credential file's directory, so it
        must stay a sibling of :meth:`git_credentials_file`.
        """
        return os.path.join(self.data_dir, "ssh")


_HHMM_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")
_KEEP_PAIR_RE = re.compile(r"^\d+:\d+$")


@dataclass(frozen=True)
class BackupSettings:
    """S3 backup configuration for production hosting ([backup] TOML section).

    Presence of the section (bucket + access_key + secret_key) enables the
    whole backup subsystem: WAL-G continuous archiving of the production
    PostgreSQL cluster, scheduled per-production snapshots (pg_dump +
    filestore chunkstore revision), and retention/prune. Everything beyond
    the three required keys has sensible defaults.
    """

    bucket: str
    access_key: str
    secret_key: str
    # Empty endpoint = AWS S3. Set for MinIO / Cloudflare R2 / other
    # S3-compatible stores (implies path-style addressing).
    endpoint: str = ""
    region: str = ""
    prefix: str = "oduflow"
    # Daily schedules, server-local time "HH:MM".
    snapshot_time: str = "02:00"
    basebackup_time: str = "03:30"
    # Snapshot retention: "interval_days:older_than_days" pairs, duplicacy
    # -keep style, largest age first. Default: keep everything younger than
    # 7 days, one per day up to 30 days, one per week up to 180 days, and one
    # per 30 days beyond that, indefinitely (add "0:365" to drop snapshots
    # older than a year entirely).
    keep: tuple[str, ...] = ("30:180", "7:30", "1:7")
    # Number of WAL-G base backups retained (wal-g delete retain FULL n).
    walg_keep_full: int = 7
    pitr_timeout_seconds: int = 6 * 3600
    # Concurrent chunk uploads (HEAD+PUT) during filestore snapshots;
    # 1 = sequential. Also sets the snapshot's in-flight plaintext budget
    # (max(64 MiB, threads x 4 MiB average chunk)), i.e. the extra memory a
    # running snapshot costs the server process.
    upload_threads: int = 16


@dataclass(frozen=True)
class ExtraRoute:
    """A static Traefik route: an external hostname forwarded to an arbitrary
    upstream URL for a service Oduflow does not manage (from a ``[route.*]``
    TOML section). Traefik mode only. See specs/0034-external-traefik-routes.md.
    """

    name: str  # from the [route.<name>] key; used as the router/service id
    host: str  # the incoming Host header to match (e.g. "api.example.com")
    url: str  # upstream URL (e.g. "http://127.0.0.1:3000")


@dataclass(frozen=True)
class Settings:
    """Global settings + per-team isolation."""

    # Server
    bind_host: str = "0.0.0.0"
    port: int = 8000
    trace: bool = False
    disable_telemetry: bool = False
    # Undocumented, off by default: lets the coding agents working against this
    # instance report friction with the Oduflow MCP tools themselves. While
    # off, the submit_agent_feedback tool is not even listed. See
    # oduflow.agent_feedback.
    agent_feedback: bool = False
    allow_local_path: bool = True
    # Allow starting the HTTP transport with no MCP authentication. Off by
    # default so /mcp is never served unauthenticated by accident (#37); set
    # true only when fronting Oduflow with your own auth proxy.
    allow_insecure_http: bool = False
    # Deployment-wide Server settings console (/admin, [admin] password). It
    # edits oduflow.toml itself — every team's tokens included — so it has its
    # own credential, never a team ui_password. Empty = console disabled. See
    # specs/0077-server-settings-console.md.
    admin_password: str = field(default="", repr=False)

    # Routing
    routing_mode: str = "port"
    tunnel: TunnelSettings = field(default_factory=TunnelSettings)
    acme_email: str = ""
    # Whether Traefik terminates TLS itself. True (default): Traefik listens on
    # :443 and redirects HTTP->HTTPS; routing_tls_auto selects certificate issuance. False:
    # Traefik listens on plain HTTP :80 only, no redirect and no ACME — for
    # running behind a TLS-terminating upstream (e.g. a Cloudflare tunnel) that
    # already serves HTTPS. Public URLs stay https:// (the upstream provides the
    # certificate) unless ``public_scheme`` says otherwise. Ignored in port mode.
    routing_tls: bool = True
    # True only for ``tls = true``: every Oduflow-managed route automatically
    # gets the Let's Encrypt resolver. False for ``tls = {}``: the resolver is
    # still declared when ``acme_email`` is set (see :attr:`acme_enabled`), but
    # only routes that reference it explicitly (operator drop-in dynamic
    # config) use it; managed routes serve Traefik's default certificate.
    routing_tls_auto: bool = True
    # Raw ``[routing] public_scheme`` value; read the resolved
    # :attr:`public_scheme` property instead of this field. Empty (default)
    # derives the scheme from the routing mode: ``https`` in traefik mode
    # (Traefik terminates TLS itself, or an upstream does when ``tls = false``)
    # and ``http`` in port mode. Set it explicitly to ``"http"`` when nothing
    # terminates TLS in front of a ``tls = false`` deployment — otherwise every
    # URL Oduflow hands out points at an https:// endpoint nobody serves.
    public_scheme_setting: str = ""
    # Static extra routes (traefik mode): each forwards an external hostname to
    # an arbitrary upstream URL for a service Oduflow does not manage. Parsed
    # from ``[route.*]`` TOML sections. For anything more complex than
    # host→URL, drop your own dynamic-config file into the Traefik dynamic
    # directory instead (see docs/traefik.md).
    extra_routes: tuple[ExtraRoute, ...] = ()

    # Database
    db_user: str = "odoo"
    db_password: str = "odoo"
    postgres_image: str = DEFAULT_POSTGRES_IMAGE
    # True when oduflow.toml sets [database].image. Only an explicit image may
    # upgrade an existing cluster; a changed default must never do it.
    postgres_image_explicit: bool = False

    # Storage
    base_data_dir: str = ""
    overlay_threshold_mb: int = 50
    docker_log_max_size_mb: int = 100
    docker_log_max_files: int = 5
    # System cron owns synchronization processes. In Docker mount this host
    # directory and set cron_container to the existing Oduflow container name.
    template_cron_dir: str = "/etc/cron.d"
    # Empty: the user running Oduflow natively (the only one allowed), or root
    # as the host user that runs `docker exec` (template_sync._cron_user).
    template_cron_user: str = ""
    template_cron_container: str = ""

    # Coding agent — deployment-wide bits only; enabling the agent and its
    # credentials are per team (TeamSettings.agent_*). When enabled for a team,
    # a single agent container (Claude Code + OpenAI Codex + OpenCode) serves all
    # of its environments: one git checkout per environment on a persistent volume,
    # driving environments only through the Oduflow MCP server. Container and
    # volume names are derived per team in naming.py.
    # See specs/0029-agent-console-and-chat.md.
    agent_image: str = DEFAULT_AGENT_IMAGE
    agent_claude_model: str = ""  # optional; empty = CLI default
    agent_codex_model: str = ""  # optional; empty = CLI default
    agent_opencode_model: str = ""  # optional provider/model; empty = CLI default
    # Optional custom OpenAI-compatible provider for OpenCode; None = OpenCode
    # resolves providers on its own (see OpenCodeProviderSettings).
    agent_opencode_provider: OpenCodeProviderSettings | None = None

    # Lifecycle: automatic stop of idle environments and cleanup of stopped
    # ones (see oduflow.reaper). 0 disables either behavior. Protected
    # environments are always exempt. auto-delete is DESTRUCTIVE (drops the
    # database and workspace), so it is opt-in (defaults to 0); auto-stop is
    # non-destructive and enabled by default.
    auto_stop_hours: int = 48
    auto_delete_hours: int = 0
    # Purge the kept leftovers (database, workspace) of a soft-deleted
    # production N hours after its deletion, unless it was re-created in the
    # meantime. DESTRUCTIVE and opt-in (defaults to 0 = keep forever); an
    # immediate purge is always available via
    # `oduflow cleanup --purge-deleted-productions --force`.
    prod_purge_hours: int = 0

    # Shared Docker resource names
    shared_network: str = "oduflow-net"
    shared_db_container: str = "oduflow-db"
    shared_db_volume: str = "oduflow-db-data"
    traefik_container: str = "oduflow-traefik"
    traefik_acme_volume: str = "oduflow-traefik-acme"

    # Production hosting ([production] TOML section — strict opt-in).
    # Productions themselves are created at runtime via MCP/UI and live in
    # per-team registries (productions.json), not in TOML. The production
    # PostgreSQL cluster is physically separate from the dev one and is
    # provisioned lazily (first production or existing container).
    prod_enabled: bool = False
    prod_odumcp_repo_url: str = "https://github.com/oduflow/oduflow-client-addons.git"
    prod_db_container: str = "oduflow-prod-db"
    prod_db_volume: str = "oduflow-prod-db-data"
    prod_walg_version: str = ""  # empty = version pinned in walg.py
    prod_workers_cap: int = 8  # upper bound for auto-tuned Odoo workers
    # Seconds a production gets to become healthy after a deploy, rollback,
    # reconfigure, restore, Stack apply or recovery start/restart. Workers-mode productions with many modules
    # can take several minutes to start serving.
    prod_health_timeout: int = 180
    # [production.wal]: cluster-wide disk protection, independent of backups.
    wal_upload_timeout: int = 120
    wal_warn_after: int = 120
    wal_stall_after: int = 300
    wal_stop_free_gb: float = 2.0
    wal_resume_free_gb: float = 4.0
    wal_stop_within: int = 300
    wal_warn_queue_gb: float = 2.0
    wal_critical_queue_gb: float = 8.0

    # Backup subsystem ([backup] TOML section); None = backups disabled.
    backup: BackupSettings | None = None

    # Docker labels
    prefix: str = "oduflow-"
    branch_label: str = "oduflow.branch"
    team_label: str = "oduflow.team"
    managed_label: str = "oduflow.managed"
    system_label: str = "oduflow.system"
    repo_label: str = "oduflow.repo"
    image_label: str = "oduflow.image"

    # Config location. etc_dir holds files that containers bind-mount, so like
    # base_data_dir it must be a path the Docker daemon can see; see
    # resolve_etc_dir().
    etc_dir: str = ""
    toml_path: str = ""

    # Teams
    teams: dict[str, TeamSettings] = field(default_factory=dict)

    def get_team(self, team_id: str) -> TeamSettings:
        if team_id not in self.teams:
            raise ValueError(f"Team '{team_id}' not found in configuration.")
        return self.teams[team_id]

    def get_team_by_token(self, token: str) -> TeamSettings | None:
        if not token:
            return None
        for team in self.teams.values():
            if team.auth_token and secret_matches(team.auth_token, token):
                return team
        return None

    def get_team_by_production_token(self, token: str) -> TeamSettings | None:
        if token:
            for team in self.teams.values():
                if team.production_token and secret_matches(
                    team.production_token, token
                ):
                    return team
        return None

    def get_team_by_hostname(self, hostname: str) -> TeamSettings | None:
        if not hostname:
            return None
        try:
            authority = urlsplit(f"//{hostname.strip()}")
            # Reading .port validates malformed or out-of-range port values.
            _ = authority.port
        except ValueError:
            return None
        if (
            authority.username is not None
            or authority.password is not None
            or authority.path
            or authority.query
            or authority.fragment
            or authority.hostname is None
        ):
            return None
        hostname = authority.hostname.lower()
        for team in self.teams.values():
            if team.hostname.lower() == hostname:
                return team
        return None

    @property
    def acme_enabled(self) -> bool:
        """Whether the Let's Encrypt resolver is declared in Traefik at all.

        This only says the resolver (and its certificate store) exists — with
        ``tls = {}`` nothing assigns it to managed routes, so a declared
        resolver does not mean any particular domain got a trusted
        certificate. Route auto-assignment is :attr:`uses_acme`.
        """
        return (
            self.routing_mode == "traefik"
            and self.routing_tls
            and bool(self.acme_email.strip())
        )

    @property
    def uses_acme(self) -> bool:
        """Whether managed routes automatically request Let's Encrypt certs."""
        return (
            self.routing_mode == "traefik"
            and self.routing_tls
            and self.routing_tls_auto
        )

    @property
    def uses_default_tls_cert(self) -> bool:
        """Whether Traefik serves HTTPS with its built-in default certificate.

        True for ``tls = {}``: TLS is on but managed routes never reference a
        resolver — even when one is declared (:attr:`acme_enabled`) it only
        serves routes the operator wired up explicitly — so unless the
        operator supplies a certificate through Traefik's own dynamic config
        the served certificate is Traefik's self-signed default. Oduflow's
        internal probes of its own public URLs consult this to decide whether
        certificate verification can succeed at all.
        """
        return (
            self.routing_mode == "traefik"
            and self.routing_tls
            and not self.routing_tls_auto
        )

    @property
    def public_scheme(self) -> str:
        """URL scheme ("http"/"https") for the public URLs Oduflow hands out.

        Every dashboard link, MCP endpoint, share link and reported environment
        URL is built with this scheme. It is deliberately independent of
        ``routing_tls``: that flag only says whether *Traefik* terminates TLS,
        and a ``tls = false`` deployment is normally fronted by an upstream
        terminator (e.g. a Cloudflare tunnel) that still serves https. An
        operator who runs plain HTTP end to end sets ``[routing]
        public_scheme = "http"`` to override the derived default. Team-scoped
        URLs go through :meth:`public_scheme_for`, which lets a ``[team.X]
        public_scheme`` override this deployment-wide value.
        """
        if self.public_scheme_setting:
            return self.public_scheme_setting
        return "https" if self.routing_mode == "traefik" else "http"

    def public_scheme_for(self, team: TeamSettings) -> str:
        """Resolved URL scheme for one team's public URLs.

        A ``[team.X] public_scheme`` overrides the global ``[routing]`` value,
        so one deployment can hand out http:// links for a LAN-only team and
        https:// links for a team fronted by an upstream TLS terminator (e.g. a
        Cloudflare tunnel) at the same time.
        """
        return team.public_scheme_setting or self.public_scheme

    def auto_stop_hours_for(self, team: TeamSettings) -> int:
        """Resolved idle hours before one team's environments are auto-stopped.

        A ``[team.X] auto_stop_hours`` overrides the global ``[lifecycle]``
        value; ``0`` (either level) disables auto-stop.
        """
        if team.auto_stop_hours is not None:
            return team.auto_stop_hours
        return self.auto_stop_hours

    @property
    def auto_stop_enabled(self) -> bool:
        """True when any team resolves to a positive auto-stop threshold."""
        return any(self.auto_stop_hours_for(t) > 0 for t in self.teams.values())

    @property
    def any_public_scheme_https(self) -> bool:
        """Whether any team's resolved public scheme is https.

        Derived from the resolved per-team values only (``validate`` guarantees
        at least one team, and a team without an override already resolves to
        the global value). The raw global default must not vote on its own:
        when every team overrides to http, no URL Oduflow hands out is https
        and forwarded-header trust must stay off.
        """
        return any(self.public_scheme_for(t) == "https" for t in self.teams.values())

    @property
    def oauth_enabled(self) -> bool:
        # Every authenticated HTTP deployment serves OAuth on the hostname of
        # the team reached by the request.
        return any(t.auth_token for t in self.teams.values())

    def get_team_by_ui_password(self, password: str) -> TeamSettings | None:
        if not password:
            return None
        for team in self.teams.values():
            if team.ui_password and secret_matches(team.ui_password, password):
                return team
        return None

    def _validate_public_scheme(self, value: str, prefix: str = "") -> None:
        """The wire-reality rules for a public_scheme value (global or team).

        The scheme must match what actually answers on the wire: with Traefik
        terminating TLS, :80 redirects to :443, so http:// links would bounce
        (POSTs drop body/Authorization) and leak tokens on the first plaintext
        hop; in port mode nothing can terminate TLS on the published
        per-environment ports, so https:// links (and the internal probes built
        from them) would fail the handshake outright.
        """
        if value not in ("", "http", "https"):
            raise ValueError(f"{prefix}public_scheme must be 'http' or 'https'")
        if value == "http" and self.routing_mode == "traefik" and self.routing_tls:
            raise ValueError(
                f"{prefix}public_scheme = 'http' requires tls = false: with "
                "TLS enabled Traefik redirects :80 to :443, so http:// links "
                "would not work"
            )
        if value == "https" and self.routing_mode == "port":
            raise ValueError(
                f"{prefix}public_scheme = 'https' is not supported in port "
                "mode: published environment ports serve plain HTTP"
            )

    def validate(self) -> None:
        self.tunnel.validate()
        if not self.teams:
            raise ValueError(
                "No [team.*] sections found in configuration. "
                "At least one team is required."
            )

        validate_team_ids(self.teams)
        if type(self.port) is not int or not 1 <= self.port <= 65535:
            raise ValueError("[server] port must be an integer from 1 to 65535")
        for key in ("docker_log_max_size_mb", "docker_log_max_files"):
            value = getattr(self, key)
            if type(value) is not int or value < 1:
                raise ValueError(f"[storage] {key} must be a positive integer")
        for key in ("auto_stop_hours", "auto_delete_hours", "prod_purge_hours"):
            hours = getattr(self, key)
            if type(hours) is not int or hours < 0:
                raise ValueError(
                    f"[lifecycle] {key} must be an integer >= 0 (0 disables)"
                )
        if self.routing_mode not in ("port", "traefik"):
            raise ValueError("routing_mode must be 'port' or 'traefik'")

        self._validate_public_scheme(self.public_scheme_setting)

        if self.uses_acme:
            if not self.acme_email:
                raise ValueError(
                    "acme_email must be set when routing_mode=traefik and "
                    "routing tls = true (ACME) is enabled"
                )

        # A hostname is the stable routing and OAuth identity of a team in every
        # mode. Requiring it explicitly avoids a hidden global fallback and makes
        # host-relative OAuth safe to enable behind any TLS-terminating proxy.
        seen_team_hosts: dict[str, str] = {}
        for team in self.teams.values():
            if not team.hostname:
                raise ValueError(
                    f"Team '{team.team_id}': hostname must be set explicitly."
                )
            _validate_hostname(team.hostname, f"Team '{team.team_id}': hostname")
            if team.base_domain:
                if self.routing_mode != "traefik":
                    raise ValueError(
                        f"Team '{team.team_id}': base_domain requires "
                        "routing_mode=traefik"
                    )
                from oduflow.naming import validate_domain

                try:
                    validate_domain(team.base_domain)
                except ValueError as exc:
                    raise ValueError(
                        f"Team '{team.team_id}': invalid base_domain: {exc}"
                    ) from exc
            normalized_host = team.hostname.lower()
            if normalized_host in seen_team_hosts:
                raise ValueError(
                    f"Teams '{seen_team_hosts[normalized_host]}' and "
                    f"'{team.team_id}' have duplicate hostname "
                    f"'{team.hostname}'."
                )
            seen_team_hosts[normalized_host] = team.team_id
            # Per-team public_scheme obeys the same wire-reality rules as the
            # global one: it changes only the URLs handed out, not what Traefik
            # serves, so it must still match what actually answers on that
            # hostname.
            self._validate_public_scheme(
                team.public_scheme_setting, prefix=f"Team '{team.team_id}': "
            )
            # The end is exclusive, so 65536 lets the allocator use 65535.
            if (
                type(team.port_range_start) is not int
                or type(team.port_range_end) is not int
                or not 1 <= team.port_range_start < team.port_range_end <= 65536
            ):
                raise ValueError(
                    f"Team '{team.team_id}': invalid port range "
                    f"{team.port_range_start}-{team.port_range_end}. "
                    "Expected 1 <= start < end <= 65536 (end exclusive)."
                )
            if team.db_quota_gb < 0 or team.disk_quota_gb < 0:
                raise ValueError(
                    f"Team '{team.team_id}': quotas must be >= 0 (0 disables)"
                )
            if team.auto_stop_hours is not None and team.auto_stop_hours < 0:
                raise ValueError(
                    f"Team '{team.team_id}': auto_stop_hours must be >= 0 (0 disables)"
                )
            if team.environment_slots < 0:
                raise ValueError(
                    f"Team '{team.team_id}': environment_slots must be >= 0 "
                    "(0 disables)"
                )
            if team.environment_hostname_mode not in ("branch", "slots"):
                raise ValueError(
                    f"Team '{team.team_id}': environment_hostname_mode must be "
                    "'branch' or 'slots'"
                )
            if team.service_slots < 0:
                raise ValueError(
                    f"Team '{team.team_id}': service_slots must be >= 0 (0 disables)"
                )
            if team.environment_hostname_mode == "slots":
                if self.routing_mode != "traefik":
                    raise ValueError(
                        f"Team '{team.team_id}': environment_hostname_mode='slots' "
                        "requires routing_mode=traefik"
                    )
                if team.environment_slots <= 0:
                    raise ValueError(
                        f"Team '{team.team_id}': environment_hostname_mode='slots' "
                        "requires environment_slots > 0"
                    )
                from oduflow.naming import split_team_hostname

                try:
                    split_team_hostname(team.hostname)
                except ValueError as exc:
                    raise ValueError(
                        f"Team '{team.team_id}': environment_hostname_mode='slots' "
                        "requires a hostname such as 'dev.example.com'"
                    ) from exc

        # Base domains are exclusive team zones: environment, service and
        # production names are allocated inside them, so no duplicates, and
        # no other team may place its hostname or base domain in the zone —
        # that is how one team is prevented from squatting names that would
        # route into another team's zone.
        # Local import: domains.py imports Settings, and the zone-containment
        # rule must have exactly one definition or config-time validation and
        # run-time claim checks can disagree.
        from oduflow.domains import in_zone

        zones: dict[str, str] = {}
        for team in self.teams.values():
            if not team.base_domain:
                continue
            if team.base_domain in zones:
                raise ValueError(
                    f"Teams '{zones[team.base_domain]}' and '{team.team_id}' "
                    f"have duplicate base_domain '{team.base_domain}'."
                )
            zones[team.base_domain] = team.team_id
        for team in self.teams.values():
            for zone, owner in zones.items():
                if owner == team.team_id:
                    continue
                for label, value in (
                    ("hostname", team.hostname.lower()),
                    ("base_domain", team.base_domain),
                ):
                    if value and in_zone(value, zone):
                        raise ValueError(
                            f"Team '{team.team_id}': {label} '{value}' lies "
                            f"inside team '{owner}' base_domain '{zone}'."
                        )

        # Validate static extra routes ([route.*]). They only make sense in
        # traefik mode (port mode has no shared reverse proxy) and must forward
        # a real hostname to an http(s) upstream. Hostnames must be unique
        # across routes and team hostnames so a Host rule never routes two ways.
        if self.extra_routes and self.routing_mode != "traefik":
            raise ValueError("[route.*] sections require routing.mode = 'traefik'.")
        seen_hosts = {t.hostname.lower() for t in self.teams.values()}
        for route in self.extra_routes:
            if not route.host:
                raise ValueError(f"Route '{route.name}': host must be set.")
            _validate_hostname(route.host, f"Route '{route.name}': host")
            if not route.url:
                raise ValueError(f"Route '{route.name}': url must be set.")
            if not route.url.startswith(("http://", "https://")):
                raise ValueError(
                    f"Route '{route.name}': url must start with http:// or https://"
                )
            try:
                upstream = urlsplit(route.url)
                # Reading .port validates nonnumeric and out-of-range values.
                if (
                    not upstream.hostname
                    or upstream.port == 0
                    or upstream.netloc.endswith(":")
                    or "\\" in upstream.netloc
                    or any(c.isspace() for c in route.url)
                ):
                    raise ValueError
            except ValueError:
                raise ValueError(
                    f"Route '{route.name}': url must include a valid upstream "
                    "host and optional port in the range 1..65535."
                ) from None
            normalized_route_host = route.host.lower()
            if normalized_route_host in seen_hosts:
                raise ValueError(
                    f"Route '{route.name}': host '{route.host}' collides with "
                    "another route or team hostname."
                )
            seen_hosts.add(normalized_route_host)

        # Validate that team port ranges do not overlap. The default range is
        # identical for every team, so two teams that never set an explicit
        # port_range would draw host ports from the same pool and collide.
        ranges = sorted(
            (
                (t.port_range_start, t.port_range_end, t.team_id)
                for t in self.teams.values()
            ),
            key=lambda r: r[0],
        )
        for (a_start, a_end, a_id), (b_start, b_end, b_id) in zip(ranges, ranges[1:]):
            # Ranges are half-open [start, end); they overlap when the next
            # range starts before the previous one ends.
            if b_start < a_end:
                raise ValueError(
                    f"Teams '{a_id}' and '{b_id}' have overlapping port ranges "
                    f"({a_start}-{a_end} and {b_start}-{b_end}). "
                    "Set a distinct [team.*] port_range for each team."
                )

        # Distinct team ids can fold to one variable name (acme-dev, acme_dev):
        # refuse a variable that would silently apply to several teams.
        by_slug: dict[str, list[str]] = {}
        for team_id in self.teams:
            by_slug.setdefault(_team_env_slug(team_id), []).append(team_id)
        for ids in by_slug.values():
            if len(ids) < 2:
                continue
            for key in _TEAM_ENV_KEYS:
                var = team_env_var(ids[0], key)
                if os.environ.get(var, "").strip():
                    raise ValueError(
                        f"{var} is ambiguous: teams "
                        + ", ".join(f"'{i}'" for i in sorted(ids))
                        + " all map to it. Rename a team or keep that "
                        "secret in oduflow.toml."
                    )

        # Validate uniqueness of auth tokens
        tokens = [t.auth_token for t in self.teams.values() if t.auth_token]
        if len(tokens) != len(set(tokens)):
            raise ValueError("Duplicate auth_token values across teams.")

        production_tokens = [
            t.production_token for t in self.teams.values() if t.production_token
        ]
        if any(
            len(token) < 32
            or len(token) > 512
            or not token.isascii()
            or any(c.isspace() for c in token)
            for token in production_tokens
        ):
            raise ValueError(
                "production_token must be 32..512 ASCII characters without whitespace."
            )
        if len(set(tokens + production_tokens)) != len(tokens + production_tokens):
            raise ValueError(
                "production_token must be distinct from all dev and production tokens."
            )

        # Validate uniqueness of UI passwords
        passwords = [t.ui_password for t in self.teams.values() if t.ui_password]
        if len(passwords) != len(set(passwords)):
            raise ValueError("Duplicate ui_password values across teams.")

        # The console enforces this for passwords it writes; a variable bypasses
        # the console, so check it here.
        if env_value(("admin", "password")) and (
            len(self.admin_password) < MIN_ADMIN_PASSWORD
        ):
            raise ValueError(
                f"ODUFLOW_ADMIN_PASSWORD must be at least {MIN_ADMIN_PASSWORD} "
                "characters."
            )

        # The console credential unlocks every team's secrets, so it must never
        # double as a team credential that a team member already knows.
        if self.admin_password and self.admin_password in (
            set(passwords) | set(tokens) | set(production_tokens)
        ):
            raise ValueError(
                "[admin] password must differ from every team ui_password, "
                "auth_token and production_token."
            )

        if self.prod_workers_cap < 1:
            raise ValueError("[production] workers_cap must be >= 1")
        if self.prod_health_timeout < 1:
            raise ValueError("[production] health_timeout must be >= 1")

        if self.backup is not None:
            b = self.backup
            for label, value in (
                ("snapshot_time", b.snapshot_time),
                ("basebackup_time", b.basebackup_time),
            ):
                if not _HHMM_RE.match(value):
                    raise ValueError(
                        f"[backup] {label} must be 'HH:MM' (24h), got {value!r}"
                    )
            for pair in b.keep:
                if not _KEEP_PAIR_RE.match(pair):
                    raise ValueError(
                        "[backup] keep entries must be 'interval_days:age_days' "
                        f"pairs, got {pair!r}"
                    )
            if b.walg_keep_full < 1:
                raise ValueError("[backup] walg_keep_full must be >= 1")

    @staticmethod
    def from_toml(path: str) -> Settings:
        settings = Settings.from_raw(load_toml_dict(path), path)
        global TRACE  # noqa: PLW0603
        TRACE = settings.trace
        return settings

    @staticmethod
    def from_raw(raw: dict[str, Any], path: str) -> Settings:
        """Build Settings from an already parsed oduflow.toml document.

        Pure: unlike :meth:`from_toml` it does not touch the process-wide
        TRACE flag, so the Server settings console can dry-run a candidate
        document through exactly the parser the server boots with.
        """
        for section in (
            "admin",
            "server",
            "routing",
            "database",
            "storage",
            "lifecycle",
            "agent",
            "production",
            "backup",
            "template_sync",
            "team",
            "route",
        ):
            if section in raw and not isinstance(raw[section], dict):
                raise ValueError(f"[{section}] must be a table")

        server = raw.get("server", {})
        _check_scalar_types(
            server,
            "[server]",
            booleans=(
                "trace",
                "disable_telemetry",
                "agent_feedback",
                "allow_local_path",
                "allow_insecure_http",
            ),
            integers=("port",),
        )
        routing = raw.get("routing", {})
        admin = raw.get("admin", {})
        tls = routing.get("tls", True)
        if not isinstance(tls, bool) and not (isinstance(tls, dict) and not tls):
            raise ValueError("[routing].tls must be true, false, or {}")
        database = raw.get("database", {})
        storage = raw.get("storage", {})
        lifecycle = raw.get("lifecycle", {})
        _check_scalar_types(
            lifecycle,
            "[lifecycle]",
            integers=("auto_stop_hours", "auto_delete_hours", "prod_purge_hours"),
        )
        agent = raw.get("agent", {})
        production = raw.get("production", {})
        if "postgres_image" in production:
            raise ValueError(
                "[production].postgres_image is no longer supported. "
                "Remove it from oduflow.toml and set [database].image instead; "
                "both development and production use that image."
            )
        if "odumcp_ref" in production and "odumcp_ref" not in _warned_retired_keys:
            _warned_retired_keys.add("odumcp_ref")
            logger.warning(
                "[production].odumcp_ref is ignored: the OduMCP addon branch "
                "follows each production's Odoo version (e.g. 18.0). Remove it "
                "from oduflow.toml."
            )
        wal = production.get("wal", {})
        if not isinstance(wal, dict):
            raise ValueError("[production.wal] must be a table")
        wal_values = {
            "wal_upload_timeout": int(wal.get("upload_timeout", 120)),
            "wal_warn_after": int(wal.get("warn_after", 120)),
            "wal_stall_after": int(wal.get("stall_after", 300)),
            "wal_stop_free_gb": float(wal.get("stop_free_gb", 2)),
            "wal_resume_free_gb": float(wal.get("resume_free_gb", 4)),
            "wal_stop_within": int(wal.get("stop_within", 300)),
            "wal_warn_queue_gb": float(wal.get("warn_queue_gb", 2)),
            "wal_critical_queue_gb": float(
                wal["critical_queue_gb"]
                if "critical_queue_gb" in wal
                else wal.get("stop_queue_gb", 8)
            ),
        }
        if any(not 0 < value < 1e9 for value in wal_values.values()):
            raise ValueError("[production.wal] thresholds must be positive and finite")
        if wal_values["wal_critical_queue_gb"] <= wal_values["wal_warn_queue_gb"]:
            raise ValueError(
                "[production.wal] critical_queue_gb (legacy stop_queue_gb) "
                "must exceed warn_queue_gb"
            )
        if wal_values["wal_resume_free_gb"] <= wal_values["wal_stop_free_gb"]:
            raise ValueError("[production.wal] resume_free_gb must exceed stop_free_gb")
        if wal_values["wal_stall_after"] < wal_values["wal_warn_after"]:
            raise ValueError("[production.wal] stall_after must be >= warn_after")
        prod_enabled = production.get("enabled", False)
        if not isinstance(prod_enabled, bool):
            raise ValueError("[production] enabled must be true or false")
        if "oauth" in raw:
            raise ValueError(
                "[oauth] has been removed; OAuth is enabled automatically from "
                "each [team.*] hostname and auth_token."
            )
        if "oauth_base_url" in server:
            raise ValueError(
                "[server].oauth_base_url has been removed; OAuth is enabled "
                "automatically from each [team.*] hostname and auth_token."
            )
        routing_mode = str(routing.get("mode", "port")).strip().lower()
        if "hostname" in routing:
            logger.warning(
                "[routing].hostname is ignored; set hostname explicitly in "
                "every [team.*] section."
            )

        bind_value = server.get("bind")
        legacy_host = server.get("host")
        if bind_value is not None and legacy_host is not None:
            bind_text = str(bind_value).strip()
            legacy_text = str(legacy_host).strip()
            if bind_text != legacy_text:
                raise ValueError(
                    "[server].bind and legacy [server].host disagree; keep only "
                    "bind or set both to the same value."
                )
        if legacy_host is not None:
            logger.warning("[server].host is deprecated; use [server].bind instead.")
        bind_host = str(
            bind_value
            if bind_value is not None
            else legacy_host
            if legacy_host is not None
            else "0.0.0.0"
        ).strip()
        if not bind_host:
            raise ValueError("[server].bind must not be empty.")
        backup = _parse_backup_section(raw.get("backup", {}))
        opencode_model = str(agent.get("opencode_model", "")).strip()
        opencode_provider = _parse_opencode_provider_section(
            agent.get("opencode_provider", {}), opencode_model
        )

        etc_dir = resolve_etc_dir(str(storage.get("etc_dir", "")).strip(), path)
        base_data_dir = _resolve_data_dir(storage.get("data_dir", ""))

        # Parse teams
        teams_raw = raw.get("team", {})
        if not teams_raw:
            raise ValueError(
                "No [team.*] sections found in TOML config. "
                "At least one team is required (e.g. [team.1])."
            )

        teams: dict[str, TeamSettings] = {}
        validate_team_ids({str(key): value for key, value in teams_raw.items()})
        for team_id_raw, team_cfg in teams_raw.items():
            team_id = str(team_id_raw)
            if not isinstance(team_cfg, dict):
                raise ValueError(f"[team.{team_id}] must be a table")
            team_data_dir = os.path.join(base_data_dir, f"team_{team_id}")

            port_range = team_cfg.get("port_range", [50000, 50100])
            if (
                not isinstance(port_range, list)
                or len(port_range) != 2
                or any(type(port) is not int for port in port_range)
            ):
                raise ValueError(
                    f"Team '{team_id}': port_range must be two integers [start, end]"
                )
            port_start, port_end = port_range

            raw_base_domain = str(team_cfg.get("base_domain", ""))
            base_domain = (
                re.sub(r"^https?://", "", raw_base_domain).strip().lower().rstrip(".")
            )

            hostname = _parse_hostname(
                team_cfg.get("hostname", ""), f"Team '{team_id}': hostname"
            )
            if not hostname and base_domain:
                # The dashboard's default home in a team zone. An explicit
                # hostname still wins.
                hostname = f"oduflow.{base_domain}"

            agent_env_raw = team_cfg.get("agent_env", {})
            if not isinstance(agent_env_raw, dict):
                raise ValueError(
                    f"Team '{team_id}': agent_env must be a table "
                    f"([team.{team_id}.agent_env]), got {agent_env_raw!r}"
                )

            image_registry_raw = team_cfg.get("image_registry", {})
            if not isinstance(image_registry_raw, dict):
                raise ValueError(
                    f"Team '{team_id}': image_registry must be a table "
                    f"([team.{team_id}.image_registry]), got {image_registry_raw!r}"
                )
            image_registry = _parse_image_registry_section(team_id, image_registry_raw)

            _check_scalar_types(
                team_cfg,
                f"Team '{team_id}':",
                booleans=(
                    "allow_privileged_services",
                    "allow_host_mode",
                    "allow_external_volumes",
                    "agent_enabled",
                ),
                integers=(
                    "auto_stop_hours",
                    "environment_slots",
                    "service_slots",
                    "db_quota_gb",
                    "disk_quota_gb",
                ),
            )
            teams[team_id] = TeamSettings(
                team_id=team_id,
                hostname=hostname,
                base_domain=base_domain,
                auth_token=_env_or(
                    ("team", team_id, "auth_token"), team_cfg.get("auth_token", "")
                ),
                production_token=_env_or(
                    ("team", team_id, "production_token"),
                    team_cfg.get("production_token", ""),
                ),
                ui_password=_env_or(
                    ("team", team_id, "ui_password"), team_cfg.get("ui_password", "")
                ).strip(),
                port_range_start=port_start,
                port_range_end=port_end,
                data_dir=team_data_dir,
                port_registry_path=os.path.join(team_data_dir, "ports.json"),
                hostname_registry_path=os.path.join(team_data_dir, "hostnames.json"),
                environment_slots=team_cfg.get("environment_slots", 20),
                environment_hostname_mode=str(
                    team_cfg.get("environment_hostname_mode", "branch")
                )
                .strip()
                .lower()
                or "branch",
                service_slots=team_cfg.get("service_slots", 10),
                allow_privileged_services=team_cfg.get(
                    "allow_privileged_services", False
                ),
                allow_host_mode=team_cfg.get("allow_host_mode", False),
                allow_external_volumes=team_cfg.get("allow_external_volumes", False),
                db_quota_gb=team_cfg.get("db_quota_gb", 50),
                disk_quota_gb=team_cfg.get("disk_quota_gb", 0),
                agent_enabled=team_cfg.get("agent_enabled", False),
                agent_default=str(team_cfg.get("agent_default", "claude"))
                .strip()
                .lower()
                or "claude",
                agent_env={str(k): str(v) for k, v in agent_env_raw.items()},
                image_registry=image_registry,
                public_scheme_setting=str(team_cfg.get("public_scheme", ""))
                .strip()
                .lower(),
                auto_stop_hours=team_cfg.get("auto_stop_hours"),
            )

        # Parse static extra routes ([route.<name>] → host + upstream url).
        routes_raw = raw.get("route", {})
        if not isinstance(routes_raw, dict):
            raise ValueError(
                "[route.*] sections must be tables (e.g. [route.legacy-api])."
            )
        extra_routes: list[ExtraRoute] = []
        for route_name_raw, route_cfg in routes_raw.items():
            route_name = str(route_name_raw)
            if not isinstance(route_cfg, dict):
                raise ValueError(
                    f"Route '{route_name}': must be a table ([route.{route_name}])"
                )
            host = _parse_hostname(
                route_cfg.get("host", ""), f"Route '{route_name}': host"
            )
            extra_routes.append(
                ExtraRoute(
                    name=route_name,
                    host=host,
                    url=str(route_cfg.get("url", "")).strip(),
                )
            )

        return Settings(
            bind_host=bind_host,
            port=server.get("port", 8000),
            trace=server.get("trace", False),
            disable_telemetry=server.get("disable_telemetry", False),
            agent_feedback=server.get("agent_feedback", False),
            allow_local_path=server.get("allow_local_path", True),
            allow_insecure_http=server.get("allow_insecure_http", False),
            admin_password=_env_or(
                ("admin", "password"), admin.get("password", "")
            ).strip(),
            routing_mode=routing_mode,
            tunnel=_parse_tunnel_section(raw.get("tunnel", {})),
            acme_email=str(routing.get("acme_email", "")).strip(),
            routing_tls=tls is not False,
            routing_tls_auto=tls is True,
            public_scheme_setting=str(routing.get("public_scheme", "")).strip().lower(),
            extra_routes=tuple(extra_routes),
            db_user=str(database.get("user", "odoo")),
            db_password=str(database.get("password", "odoo")),
            postgres_image=str(database.get("image", DEFAULT_POSTGRES_IMAGE)),
            postgres_image_explicit="image" in database,
            base_data_dir=base_data_dir,
            overlay_threshold_mb=int(storage.get("overlay_threshold_mb", 50)),
            docker_log_max_size_mb=storage.get(
                "docker_log_max_size_mb", Settings.docker_log_max_size_mb
            ),
            docker_log_max_files=storage.get(
                "docker_log_max_files", Settings.docker_log_max_files
            ),
            template_cron_dir=str(
                raw.get("template_sync", {}).get("cron_dir", "/etc/cron.d")
            ),
            template_cron_user=str(raw.get("template_sync", {}).get("cron_user", "")),
            template_cron_container=str(
                raw.get("template_sync", {}).get("cron_container", "")
            ),
            agent_image=_normalize_agent_image(agent.get("image")),
            agent_claude_model=str(agent.get("claude_model", "")).strip(),
            agent_codex_model=str(agent.get("codex_model", "")).strip(),
            agent_opencode_model=opencode_model,
            agent_opencode_provider=opencode_provider,
            auto_stop_hours=lifecycle.get("auto_stop_hours", 48),
            auto_delete_hours=lifecycle.get("auto_delete_hours", 0),
            prod_purge_hours=lifecycle.get("prod_purge_hours", 0),
            prod_enabled=prod_enabled,
            prod_odumcp_repo_url=str(
                production.get(
                    "odumcp_repo_url",
                    "https://github.com/oduflow/oduflow-client-addons.git",
                )
            ),
            prod_walg_version=str(production.get("walg_version", "")).strip(),
            prod_workers_cap=int(production.get("workers_cap", 8)),
            prod_health_timeout=int(production.get("health_timeout", 180)),
            wal_upload_timeout=int(wal_values["wal_upload_timeout"]),
            wal_warn_after=int(wal_values["wal_warn_after"]),
            wal_stall_after=int(wal_values["wal_stall_after"]),
            wal_stop_free_gb=wal_values["wal_stop_free_gb"],
            wal_resume_free_gb=wal_values["wal_resume_free_gb"],
            wal_stop_within=int(wal_values["wal_stop_within"]),
            wal_warn_queue_gb=wal_values["wal_warn_queue_gb"],
            wal_critical_queue_gb=wal_values["wal_critical_queue_gb"],
            backup=backup,
            etc_dir=etc_dir,
            toml_path=path,
            teams=teams,
        )


def _check_scalar_types(
    raw: dict[str, Any],
    label: str,
    *,
    booleans: tuple[str, ...] = (),
    integers: tuple[str, ...] = (),
) -> None:
    """Keep TOML types intact: bool("false") and int(1.75) change policy."""
    for key in booleans:
        if key in raw and not isinstance(raw[key], bool):
            raise ValueError(f"{label} {key} must be a boolean")
    for key in integers:
        if key in raw and type(raw[key]) is not int:
            raise ValueError(f"{label} {key} must be an integer")


def _parse_hostname(value: object, label: str) -> str:
    """Accept an origin pasted into a hostname field, including its root slash."""
    if not isinstance(value, str):
        raise ValueError(f"{label} must be a plain hostname")
    host = re.sub(r"^https?://", "", value.strip(), flags=re.IGNORECASE)
    return host.removesuffix("/").removesuffix(".")


def _validate_hostname(host: str, label: str) -> None:
    # Single labels such as localhost are valid on developer machines.
    from oduflow.naming import validate_domain, validate_env_hostname

    try:
        normalized = (
            validate_domain(host) if "." in host else validate_env_hostname(host)
        )
    except ValueError:
        raise ValueError(f"{label} must be a plain hostname") from None
    if normalized != host.lower():
        raise ValueError(f"{label} must be a plain hostname")


def _parse_image_registry_section(
    team_id: str, raw: dict[str, object]
) -> ImageRegistrySettings | None:
    """Parse a [team.X.image_registry] TOML section.

    Absent/empty section → None (builds use the default limits and nothing can
    be published). A present section must be valid — misconfigured image
    publishing should fail at startup, not at the first agent build. Without
    ``repository_prefix`` the section only tunes the build limits or, with
    ``builds_enabled = false``, switches building off.
    """
    if not raw:
        return None
    prefix = str(raw.get("repository_prefix", "")).strip().strip("/")
    if prefix and not _OCI_REPO_RE.match(prefix):
        raise ValueError(
            f"Team '{team_id}': image_registry repository_prefix {prefix!r} is "
            "not a valid lowercase OCI repository namespace."
        )
    host = str(raw.get("host", "docker.io")).strip().lower() or "docker.io"
    if not _REGISTRY_HOST_RE.match(host) or "/" in host:
        raise ValueError(
            f"Team '{team_id}': image_registry host {host!r} must be a plain "
            "registry hostname (optionally with :port), without scheme or path."
        )
    username = str(raw.get("username", "")).strip()
    token = str(raw.get("token", "")).strip()
    if bool(username) != bool(token):
        raise ValueError(
            f"Team '{team_id}': image_registry username and token must be "
            "set together (explicit credentials) or both omitted (use the host "
            "Docker daemon's own `docker login` credentials)."
        )
    if username and not prefix:
        raise ValueError(
            f"Team '{team_id}': image_registry credentials need "
            "repository_prefix (the registry namespace published images live "
            "under, e.g. 'acme'). Remove them to build without publishing."
        )
    timeout = int(str(raw.get("build_timeout_seconds", 1800)))
    max_context_mb = int(str(raw.get("max_context_mb", 512)))
    max_log_mb = int(str(raw.get("max_log_mb", 16)))
    max_concurrent_builds = int(str(raw.get("max_concurrent_builds", 2)))
    keep_images = int(str(raw.get("keep_images", 10)))
    builds_enabled = raw.get("builds_enabled", True)
    if not isinstance(builds_enabled, bool):
        raise ValueError(
            f"Team '{team_id}': image_registry builds_enabled must be true or false"
        )
    if timeout <= 0:
        raise ValueError(
            f"Team '{team_id}': image_registry build_timeout_seconds must be > 0"
        )
    if max_context_mb <= 0:
        raise ValueError(f"Team '{team_id}': image_registry max_context_mb must be > 0")
    if max_log_mb <= 0:
        raise ValueError(f"Team '{team_id}': image_registry max_log_mb must be > 0")
    if max_concurrent_builds <= 0:
        raise ValueError(
            f"Team '{team_id}': image_registry max_concurrent_builds must be > 0"
        )
    if keep_images < 0:
        raise ValueError(
            f"Team '{team_id}': image_registry keep_images must be >= 0 "
            "(0 disables pruning)"
        )
    return ImageRegistrySettings(
        repository_prefix=prefix,
        host=host,
        username=username,
        token=token,
        build_timeout_seconds=timeout,
        max_context_mb=max_context_mb,
        max_log_mb=max_log_mb,
        max_concurrent_builds=max_concurrent_builds,
        keep_images=keep_images,
        builds_enabled=builds_enabled,
    )


def _parse_opencode_provider_section(
    raw: object, opencode_model: str
) -> OpenCodeProviderSettings | None:
    """Parse the [agent.opencode_provider] TOML section.

    Absent/empty section → None (OpenCode config unchanged). A present section
    must be complete: a broken provider should fail at startup or on save in
    the settings console, not as an opaque error in the first agent session.
    Only variable names are accepted, so a URL or key cannot end up in the
    config OpenCode receives.
    """
    if not raw:
        return None
    if not isinstance(raw, dict):
        raise ValueError("[agent.opencode_provider] must be a table")
    unknown = sorted(set(raw) - _OPENCODE_PROVIDER_KEYS)
    if unknown:
        raise ValueError(
            f"[agent.opencode_provider]: unknown key(s) {', '.join(unknown)}. "
            "Allowed: id, name, base_url_env, api_key_env, models. The base URL "
            "and the key are not stored here: put them in [team.X.agent_env] "
            "and name those variables in base_url_env / api_key_env."
        )
    provider_id = str(raw.get("id", "")).strip()
    if not provider_id:
        raise ValueError(
            "[agent.opencode_provider] requires id (the OpenCode provider id, "
            "e.g. 'litellm'; models are selected as '<id>/<model>'). Remove the "
            "section to disable the custom provider."
        )
    if not _OPENCODE_PROVIDER_ID_RE.match(provider_id):
        raise ValueError(
            f"[agent.opencode_provider] id {provider_id!r} must contain only "
            "lowercase letters, digits, '-' and '_'."
        )
    if provider_id in _OPENCODE_BUILTIN_PROVIDERS:
        raise ValueError(
            f"[agent.opencode_provider] id {provider_id!r} is a built-in "
            "OpenCode provider; choose another id (e.g. 'litellm')."
        )
    env_names: dict[str, str] = {}
    for key, default in (
        ("base_url_env", DEFAULT_OPENCODE_BASE_URL_ENV),
        ("api_key_env", DEFAULT_OPENCODE_API_KEY_ENV),
    ):
        value = str(raw.get(key, default)).strip()
        if not ENV_VAR_NAME_RE.match(value):
            raise ValueError(
                f"[agent.opencode_provider] {key} must be an environment "
                f"variable name (e.g. {default}), not a value; got {value!r}."
            )
        env_names[key] = value
    models_raw = raw.get("models")
    if not isinstance(models_raw, list) or not all(
        isinstance(m, str) for m in models_raw
    ):
        raise ValueError(
            "[agent.opencode_provider] models must be a list of model ids, "
            'e.g. models = ["glm-5.3"].'
        )
    models = tuple(m.strip() for m in models_raw)
    if not models:
        raise ValueError("[agent.opencode_provider] models must not be empty.")
    if any(not m or any(c.isspace() for c in m) for m in models):
        raise ValueError(
            "[agent.opencode_provider] model ids must be non-empty and contain "
            "no whitespace."
        )
    if len(set(models)) != len(models):
        raise ValueError("[agent.opencode_provider] models contains duplicates.")
    # OpenCode splits "<provider>/<model>" at the first slash, so gateway model
    # ids such as "openai/gpt-4o" stay intact.
    model_provider, _, model_id = opencode_model.partition("/")
    if model_provider == provider_id and not model_id:
        raise ValueError(
            f"[agent] opencode_model {opencode_model!r} must be "
            f"'<provider>/<model>', e.g. '{provider_id}/{models[0]}'."
        )
    if model_provider == provider_id and model_id not in models:
        raise ValueError(
            f"[agent] opencode_model {opencode_model!r} names provider "
            f"{provider_id!r}, but {model_id!r} is not in "
            "[agent.opencode_provider] models."
        )
    return OpenCodeProviderSettings(
        id=provider_id,
        models=models,
        name=str(raw.get("name", "")).strip(),
        base_url_env=env_names["base_url_env"],
        api_key_env=env_names["api_key_env"],
    )


def _parse_backup_section(backup_raw: dict[str, object]) -> BackupSettings | None:
    """Parse the [backup] TOML section into BackupSettings.

    Absent/empty section → None (backups disabled). A partially configured
    section (some of bucket/access_key/secret_key missing) is a hard error —
    silently disabled backups would be worse than a startup failure.
    """
    if not backup_raw:
        return None
    bucket = str(backup_raw.get("bucket", "")).strip()
    access_key = _env_or(
        ("backup", "access_key"), backup_raw.get("access_key", "")
    ).strip()
    secret_key = _env_or(
        ("backup", "secret_key"), backup_raw.get("secret_key", "")
    ).strip()
    if not (bucket and access_key and secret_key):
        raise ValueError(
            "[backup] section requires all of: bucket, access_key, secret_key "
            "(remove the section entirely to disable backups)."
        )
    keep_raw = backup_raw.get("keep", ["30:180", "7:30", "1:7"])
    if not isinstance(keep_raw, list):
        raise ValueError(f"[backup] keep must be a list of strings, got {keep_raw!r}")
    return BackupSettings(
        bucket=bucket,
        access_key=access_key,
        secret_key=secret_key,
        endpoint=str(backup_raw.get("endpoint", "")).strip(),
        region=str(backup_raw.get("region", "")).strip(),
        prefix=str(backup_raw.get("prefix", "oduflow")).strip().strip("/") or "oduflow",
        snapshot_time=str(backup_raw.get("snapshot_time", "02:00")).strip(),
        basebackup_time=str(backup_raw.get("basebackup_time", "03:30")).strip(),
        keep=tuple(str(p).strip() for p in keep_raw),
        walg_keep_full=int(str(backup_raw.get("walg_keep_full", 7))),
        pitr_timeout_seconds=max(
            60, int(str(backup_raw.get("pitr_timeout_seconds", 21600)))
        ),
        upload_threads=max(1, int(str(backup_raw.get("upload_threads", 16)))),
    )


def load_toml_dict(path: str) -> dict[str, Any]:
    """Parse oduflow.toml into a plain dict (no Settings construction)."""
    with open(path, "rb") as f:
        data: dict[str, Any] = tomllib.load(f)
    return data


def find_toml() -> str:
    """Locate oduflow.toml: ODUFLOW_TOML > /etc/oduflow > ~/.oduflow/conf."""
    explicit = os.getenv("ODUFLOW_TOML", "").strip()
    if explicit:
        if os.path.isfile(explicit):
            return explicit
        raise FileNotFoundError(f"ODUFLOW_TOML={explicit} does not exist.")

    candidates = [
        "/etc/oduflow/oduflow.toml",
        os.path.join(os.path.expanduser("~"), ".oduflow", "conf", "oduflow.toml"),
    ]
    for path in candidates:
        if os.path.isfile(path):
            return path

    raise FileNotFoundError(
        "oduflow.toml not found. Searched:\n"
        + "\n".join(f"  - {c}" for c in candidates)
        + "\nCreate one or set ODUFLOW_TOML environment variable."
    )


def resolve_etc_dir(explicit: str, toml_path: str) -> str:
    """Resolve the config directory: explicit > directory of the loaded TOML.

    The config dir holds files that get bind-mounted into containers
    (``postgresql.conf``, ``postgresql-prod.conf``, ``traefik-dynamic/``). The
    Docker daemon resolves a bind source on the *host*, so when Oduflow runs in
    a container the dir must be a path the daemon can see too — which is why it
    is configurable, exactly like ``[storage].data_dir``.

    With nothing configured it is the directory of the ``oduflow.toml`` that
    actually loaded. For both lookup locations of :func:`find_toml` that is the
    same answer the old writability probe gave (``/etc/oduflow`` or
    ``~/.oduflow/conf``), so existing installations are unaffected; and setting
    ``ODUFLOW_TOML`` to a daemon-visible path relocates the whole config dir on
    its own. Without a TOML path at all (nothing loaded yet) it falls back to
    the first-run probe that bootstrap uses to place a new ``oduflow.toml``.
    """
    if explicit:
        return explicit
    if toml_path:
        return os.path.dirname(os.path.abspath(toml_path))
    return _resolve_etc_dir()


def validate_team_ids(teams: dict[str, TeamSettings]) -> None:
    """Keep legacy IDs where their Docker and SQL prefixes are unambiguous."""
    for name in teams:
        if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,30}", name) or name.split("_")[
            0
        ] in {"template", "service"}:
            raise ValueError(
                f"Invalid or reserved team ID '{name}'. Use lowercase letters and digits."
            )
        for other in teams:
            if name == "team_" + other or name.startswith((other + "-", other + "_")):
                raise ValueError(
                    f"Ambiguous team IDs '{name}' and '{other}' share a resource prefix."
                )


def validate_etc_dir(etc_dir: str) -> None:
    """Fail early when the config dir is unusable.

    Oduflow generates ``postgresql.conf`` and Traefik's dynamic config into
    it, and the containers mount those paths, so a missing or read-only dir
    would surface much later as a crash-looping ``oduflow-db``. Raises
    ValueError with the fix spelled out.
    """
    if not os.path.isdir(etc_dir):
        raise ValueError(
            f"Config directory {etc_dir} does not exist. Create it, or point "
            "[storage].etc_dir (or ODUFLOW_TOML) at an existing directory."
        )
    if not os.access(etc_dir, os.W_OK):
        raise ValueError(
            f"Config directory {etc_dir} is not writable by this user. Oduflow "
            "generates postgresql.conf and Traefik's dynamic config there; fix "
            "its permissions or set [storage].etc_dir to a writable directory."
        )


# Files and directories the config dir owns. Listed so an upgrade that moves
# the dir can say what it left behind.
_ETC_DIR_ARTIFACTS: tuple[str, ...] = (
    "license.key",
    "postgresql.conf",
    "postgresql-prod.conf",
    "traefik-dynamic",
    "branding",
    ".instance_id",
)


def warn_if_legacy_etc_dir(etc_dir: str) -> list[str]:
    """Warn when the pre-``etc_dir`` location still holds config files.

    Until the config dir became configurable it was *always* the writability
    probe's answer (``/etc/oduflow`` or ``~/.oduflow/conf``), no matter where
    ``oduflow.toml`` lived. An installation that points ``ODUFLOW_TOML``
    elsewhere therefore moves its config dir on upgrade, which would otherwise
    silently orphan ``license.key`` (the instance reads as unlicensed), the
    branding assets, the telemetry instance id and any hand-tuned
    ``postgresql.conf`` or Traefik drop-in. Returns the orphaned names; never
    raises.
    """
    try:
        legacy = _resolve_etc_dir()
        if os.path.abspath(legacy) == os.path.abspath(etc_dir):
            return []
        orphaned = [
            name
            for name in _ETC_DIR_ARTIFACTS
            if os.path.exists(os.path.join(legacy, name))
            and not os.path.exists(os.path.join(etc_dir, name))
        ]
    except OSError:
        return []
    if orphaned:
        logger.warning(
            "Config directory is %s, but %s still holds %s from an earlier "
            "Oduflow version — those files are now ignored (the license reads "
            "as unlicensed, PostgreSQL/Traefik tuning is regenerated). Move "
            'them into %s, or set [storage].etc_dir = "%s".',
            etc_dir,
            legacy,
            ", ".join(orphaned),
            etc_dir,
            legacy,
        )
    return orphaned


_cached_etc_dir: str | None = None


def _resolve_etc_dir() -> str:
    """First-run default for the config dir: /etc/oduflow or ~/.oduflow/conf.

    Used only when no ``oduflow.toml`` has been loaded yet — by the bootstrap
    that writes the first config, and as the last resort of
    :func:`resolve_etc_dir`. Once a config exists, its own directory is the
    config dir (cached, probing ``os.access`` once).
    """
    global _cached_etc_dir
    if _cached_etc_dir is not None:
        return _cached_etc_dir
    default = "/etc/oduflow"
    if os.access(default, os.W_OK) or os.access(os.path.dirname(default), os.W_OK):
        _cached_etc_dir = default
    else:
        _cached_etc_dir = os.path.join(os.path.expanduser("~"), ".oduflow", "conf")
        logger.debug(
            "Default %s is not writable, falling back to %s", default, _cached_etc_dir
        )
    return _cached_etc_dir


_cached_data_dir: str | None = None


def _resolve_data_dir(explicit: str) -> str:
    """Resolve base data directory: explicit > /srv/oduflow > ~/.oduflow/data (cached)."""
    global _cached_data_dir
    if explicit:
        return explicit
    if _cached_data_dir is not None:
        return _cached_data_dir
    default = "/srv/oduflow"
    parent = os.path.dirname(default)
    if os.access(parent, os.W_OK) or (
        os.path.isdir(default) and os.access(default, os.W_OK)
    ):
        _cached_data_dir = default
    else:
        _cached_data_dir = os.path.join(os.path.expanduser("~"), ".oduflow", "data")
        logger.debug(
            "Default %s is not writable, falling back to %s", default, _cached_data_dir
        )
    return _cached_data_dir
