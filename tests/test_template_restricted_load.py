"""A template dump is tenant input and is loaded without superuser rights.

An import pulls its dump from a URL, bucket or path the caller names, and a
published environment's dump carries whatever its tenant defined. Loaded the
old way — ``psql -U <superuser> -f`` inside the shared PostgreSQL container —
any of them could ``COPY ... FROM PROGRAM``, make its own role a superuser, or
simply ``\\!`` into a root shell next to every team's data files.

These tests pin the two halves of the fix against a fake Docker: the dump's
content runs as a one-off role that owns only the database being loaded, and
it is read by a client in a throwaway container, never by a process in the
PostgreSQL container.
"""

import contextlib
import gzip
import json
import os
import re
import stat
from unittest.mock import MagicMock, patch

import pytest
from pg_helpers import psql_call

from oduflow.docker_ops import system_ops
from oduflow.errors import ExternalCommandError, PrerequisiteNotMetError
from oduflow.settings import Settings, TeamSettings

SUPERUSER = "odoo"
SUPERUSER_PASSWORD = "cluster-superuser-secret"
TPL_DB = "oduflow_template_7_prod"
OWNER = "oduflow_tplown_7"
TABLESPACE = "oduflow_team_7"
PG_IMAGE = "postgres:16.4"


class _FakeDocker:
    """The shared PostgreSQL container, the restore clients, and one ordered
    log of everything either of them is asked to do."""

    def __init__(
        self,
        *,
        clients=((0, b""),),
        database_owner=None,
        converted=None,
        toc=(0, b""),
        vector_available=False,
    ):
        self.steps: list[tuple] = []
        self.vector_available = vector_available
        self._clients = list(clients)
        # What the conversion helper writes as SQL, when one is expected.
        self._converted = converted
        self._toc = toc
        # The template database, when it already exists: its owner's name.
        self._databases = {TPL_DB: database_owner} if database_owner else {}
        self.fail_sql: dict[str, str] = {}
        # Roles that can still log in, as pg_roles lists them.
        self.login_roles: list[str] = []

        self.db = MagicMock(name="oduflow-db")
        self.db.attrs = {"Config": {"Image": PG_IMAGE}, "Mounts": []}
        self.db.exec_run.side_effect = self._exec_in_db

        self.client = MagicMock(name="docker")
        self.client.containers.get.return_value = self.db
        self.client.containers.run.side_effect = self._run_container
        self.client.containers.create.side_effect = self._inspect_archive

    # -- the PostgreSQL container ------------------------------------------

    def _exec_in_db(self, cmd, **kwargs):
        call = psql_call(cmd, SUPERUSER)
        if call is None:
            self.steps.append(("db-exec", cmd))
            return 0, b""
        role, database, sql = call
        self.steps.append(("sql", role, database, sql))
        for marker, error in self.fail_sql.items():
            if marker in sql:
                return 1, error.encode()
        return 0, self._answer(sql).encode()

    def _answer(self, sql: str) -> str:
        if sql.startswith("SELECT 1 FROM pg_catalog.pg_available_extensions"):
            return "1" if self.vector_available else ""
        if sql == "SHOW server_version_num;":
            return "160002"
        if sql.startswith("SELECT 1 FROM pg_database"):
            return "1" if sql.split("'")[1] in self._databases else ""
        if sql.startswith("SELECT 1 FROM pg_tablespace"):
            return "1"
        if "d.datdba" in sql:
            return self._databases.get(sql.split("'")[1]) or ""
        if sql.startswith("SELECT rolname FROM pg_roles WHERE rolcanlogin"):
            prefix = sql.split("'")[1]
            return "\n".join(r for r in self.login_roles if r.startswith(prefix))
        if sql.startswith("SELECT COUNT(*) FROM information_schema.tables"):
            return "412"
        created = re.match(r'CREATE DATABASE "([^"]+)" OWNER "([^"]+)"', sql)
        if created:
            self._databases[created.group(1)] = created.group(2)
        owner = re.fullmatch(r'ALTER DATABASE "([^"]+)" OWNER TO "([^"]+)";', sql)
        if owner:
            self._databases[owner[1]] = owner[2]
        dropped = re.match(r'DROP DATABASE (?:IF EXISTS )?"([^"]+)"', sql)
        if dropped:
            self._databases.pop(dropped.group(1), None)
        return ""

    # -- restore clients ---------------------------------------------------

    def _inspect_archive(self, *, image, command, **kwargs):
        assert kwargs["network_mode"] == "none"
        assert "environment" not in kwargs
        probe = MagicMock()
        status, output = self._toc
        probe.wait.return_value = {"StatusCode": status}
        probe.logs.return_value = output
        self.steps.append(("archive-toc", command))
        return probe

    def _run_container(self, image, command=None, **kwargs):
        if kwargs.get("network_mode") == "none":
            return self._run_conversion_helper(image, command, **kwargs)
        exit_code, output = self._clients.pop(0)
        self.steps.append(("client", {"image": image, "command": command, **kwargs}))
        container = MagicMock(name=kwargs.get("name"))
        container.wait.return_value = {"StatusCode": exit_code}
        container.logs.return_value = output
        container.remove.side_effect = lambda **kw: self.steps.append(
            ("client-removed", kwargs.get("name"))
        )
        return container

    def _run_conversion_helper(self, image, command, **kwargs):
        assert self._converted is not None, "no conversion was expected"
        self.steps.append(("helper", {"image": image, "command": command, **kwargs}))
        (out_dir,) = [
            host
            for host, mount in kwargs["volumes"].items()
            if mount["bind"] == "/convert/out"
        ]
        with open(os.path.join(out_dir, "dump.sql"), "wb") as fh:
            fh.write(self._converted)
        container = MagicMock(name=kwargs.get("name"))
        container.status = "exited"
        container.wait.return_value = {"StatusCode": 0}
        container.logs.return_value = b""
        container.remove.side_effect = lambda **kw: self.steps.append(
            ("helper-removed", kwargs.get("name"))
        )
        return container

    # -- views of the log --------------------------------------------------

    def sql(self, role=None):
        return [
            step[1:]
            for step in self.steps
            if step[0] == "sql" and role in (None, step[1])
        ]

    def clients(self):
        return [step[1] for step in self.steps if step[0] == "client"]

    def index(self, kind, needle=""):
        for position, step in enumerate(self.steps):
            if step[0] == kind and needle in str(step[1:]):
                return position
        raise AssertionError(f"no {kind} step containing {needle!r}: {self.steps}")


def _settings(tmp_path):
    team = TeamSettings(team_id="7", data_dir=str(tmp_path / "team_7"))
    return (
        Settings(
            base_data_dir=str(tmp_path),
            db_user=SUPERUSER,
            db_password=SUPERUSER_PASSWORD,
            teams={"7": team},
        ),
        team,
    )


def _dump(team, name, content, *, mode=0o600):
    directory = team.get_template_dir("prod")
    os.makedirs(directory, exist_ok=True)
    path = os.path.join(directory, name)
    with open(path, "wb") as fh:
        fh.write(content)
    os.chmod(path, mode)
    return path


def _reload(tmp_path, docker, dump_name, content, *, mode=0o600, **kwargs):
    settings, team = _settings(tmp_path)
    dump = _dump(team, dump_name, content, mode=mode)
    with (
        patch.object(system_ops, "get_client", return_value=docker.client),
        patch.object(system_ops, "_wait_pg_ready"),
        patch.object(system_ops, "_update_template_sizes"),
        patch.object(system_ops, "_pg_restore_jobs", return_value=4),
    ):
        result = system_ops.reload_template(
            settings, team, "prod", dump_path=dump, persist_dump=False, **kwargs
        )
    return result, dump


def _loader(docker):
    created = [
        sql
        for _role, _db, sql in docker.sql()
        if sql.startswith('CREATE ROLE "oduflow_load_')
    ]
    assert len(created) == 1
    match = re.fullmatch(
        r'CREATE ROLE "(oduflow_load_[0-9a-f]{16})" WITH LOGIN NOSUPERUSER '
        r"NOCREATEDB NOCREATEROLE NOINHERIT NOREPLICATION NOBYPASSRLS "
        r"PASSWORD '([A-Za-z0-9_-]{32})' CONNECTION LIMIT 16;",
        created[0],
    )
    assert match, created[0]
    return match.group(1), match.group(2)


# --------------------------------------------------------------------------
# who runs the dump, and where
# --------------------------------------------------------------------------


def test_an_archive_is_restored_by_the_loader_from_a_client_container(tmp_path):
    docker = _FakeDocker()

    result, dump = _reload(tmp_path, docker, "dump.pgdump", b"PGDMP...")

    loader, password = _loader(docker)
    assert result["status"] == "reloaded"
    assert result["tables"] == "412"

    # 1. The client: the cluster's own image, on the team network, as the
    #    loader — and holding nothing of the superuser's.
    (client,) = docker.clients()
    owner = os.stat(dump)
    assert client["image"] == PG_IMAGE
    assert client["entrypoint"] == "pg_restore"
    assert client["command"] == [
        "--no-owner",
        "-w",
        "-d",
        TPL_DB,
        "-j",
        "4",
        "/restore/dump",
    ]
    assert client["network"] == "oduflow-7-net"
    assert client["environment"] == {
        "PGHOST": "oduflow-db",
        "PGUSER": loader,
        "PGPASSWORD": password,
        "PGDATABASE": TPL_DB,
        "HOME": "/tmp",
    }
    assert client["volumes"] == {dump: {"bind": "/restore/dump", "mode": "ro"}}
    # A private dump is read as its owner: without capabilities nobody else can.
    assert client["user"] == f"{owner.st_uid}:{owner.st_gid}"
    assert client["cap_drop"] == ["ALL"]
    assert client["security_opt"] == ["no-new-privileges"]
    assert client["detach"] is True
    assert "privileged" not in client
    assert SUPERUSER_PASSWORD not in repr(client)
    assert password != SUPERUSER_PASSWORD

    # 2. The PostgreSQL container: server-built statements only. Nothing there
    #    reads the dump, and no restore tool runs in it.
    assert not [step for step in docker.steps if step[0] == "db-exec"]
    docker.db.put_archive.assert_not_called()
    for _role, _database, sql in docker.sql():
        assert "/restore" not in sql
        assert dump not in sql
        assert not sql.lstrip().startswith("\\")

    # 3. The order: the superuser prepares, the loader restores, the superuser
    #    hands the result to the template owner, and only then is it a template.
    order = [
        docker.index("sql", f'CREATE ROLE "{OWNER}"'),
        docker.index("sql", f'CREATE ROLE "{loader}"'),
        docker.index(
            "sql", f'CREATE DATABASE "{TPL_DB}" OWNER "{SUPERUSER}" TABLESPACE'
        ),
        docker.index("sql", f'ALTER SCHEMA public OWNER TO "{loader}"'),
        docker.index("client"),
        docker.index("client-removed"),
        docker.index("sql", f'ALTER ROLE "{loader}" PASSWORD NULL'),
        docker.index("sql", "pg_terminate_backend"),
        docker.index("sql", f'REASSIGN OWNED BY "{loader}" TO "{OWNER}"'),
        docker.index("sql", f'DROP ROLE IF EXISTS "{loader}"'),
        docker.index("sql", "information_schema.tables"),
        docker.index("sql", "datistemplate=true"),
    ]
    assert order == sorted(order)


def test_the_superuser_only_prepares_and_hands_over(tmp_path):
    docker = _FakeDocker()

    _reload(tmp_path, docker, "dump.pgdump", b"PGDMP...")

    loader, _password = _loader(docker)
    in_template_db = [sql for _role, db, sql in docker.sql(SUPERUSER) if db == TPL_DB]
    # Inside the database a dump filled, the superuser issues two utility
    # statements and no query: a query there would resolve the dump's own
    # operators and functions with superuser rights.
    assert in_template_db == [
        f'ALTER SCHEMA public OWNER TO "{loader}";',
        f'REASSIGN OWNED BY "{loader}" TO "{OWNER}"; DROP OWNED BY "{loader}";',
    ]
    # ...and the first of them runs before the dump does.
    assert docker.index("sql", "ALTER SCHEMA public") < docker.index("client")

    # Reads of the restored database go through the template owner.
    assert docker.sql(OWNER) == [
        (
            OWNER,
            TPL_DB,
            "SELECT COUNT(*) FROM information_schema.tables WHERE "
            "table_schema='public' AND table_type='BASE TABLE';",
        )
    ]
    assert {role for role, _db, _sql in docker.sql()} == {SUPERUSER, OWNER}


def test_the_template_owner_is_an_ordinary_role_without_a_password(tmp_path):
    docker = _FakeDocker()
    settings, team = _settings(tmp_path)

    assert system_ops.ensure_template_owner_role(docker.client, settings, team) == OWNER

    ((role, database, sql),) = docker.sql()
    assert (role, database) == (SUPERUSER, "postgres")
    assert f'CREATE ROLE "{OWNER}" WITH LOGIN NOSUPERUSER NOCREATEDB' in sql
    assert "NOCREATEROLE NOINHERIT NOREPLICATION NOBYPASSRLS" in sql
    # It cannot authenticate over the network: there is no password, and one
    # set later (a role may change its own) would already be expired.
    assert "PASSWORD" not in sql
    assert "VALID UNTIL 'epoch'" in sql
    # Two loads of one team may create it at the same moment.
    assert "duplicate_object OR unique_violation" in sql


def test_plain_sql_is_run_by_psql_in_the_client(tmp_path):
    docker = _FakeDocker()

    _reload(tmp_path, docker, "dump.sql", b"\\! id > /pwned\n", mode=0o644)

    (client,) = docker.clients()
    assert client["entrypoint"] == "psql"
    assert client["command"] == ["-X", "-q", "-w", "-f", "/restore/dump"]
    # A world-readable dump does not even need its owner's uid.
    assert client["user"] == "65534:65534"
    assert client["environment"]["PGUSER"] == _loader(docker)[0]
    assert not [step for step in docker.steps if step[0] == "db-exec"]


@pytest.mark.parametrize(
    ("name", "content", "pipeline"),
    [
        (
            "dump.sql.gz",
            b"-- sql",
            "set -o pipefail; gunzip -c /restore/dump | psql -X -q -w -f -",
        ),
        (
            "dump.pgdump.gz",
            b"PGDMP",
            "set -o pipefail; gunzip -c /restore/dump | "
            f"pg_restore --no-owner -w -d {TPL_DB}",
        ),
    ],
)
def test_gzipped_dumps_are_piped_inside_the_client(tmp_path, name, content, pipeline):

    docker = _FakeDocker()

    _reload(tmp_path, docker, name, gzip.compress(content))

    (client,) = docker.clients()
    assert client["entrypoint"] == "bash"
    assert client["command"] == ["-c", pipeline]
    assert client["environment"]["PGUSER"] == _loader(docker)[0]


def test_strict_restores_stay_restricted(tmp_path):
    docker = _FakeDocker()

    _reload(tmp_path, docker, "dump.pgdump", b"PGDMP", strict=True)

    (client,) = docker.clients()
    assert client["entrypoint"] == "pg_restore"
    assert {"--no-owner", "--no-acl", "--exit-on-error"} <= set(client["command"])
    assert client["environment"]["PGUSER"] == _loader(docker)[0]


# --------------------------------------------------------------------------
# failures
# --------------------------------------------------------------------------


def test_a_failed_restore_still_retires_the_loader(tmp_path):
    docker = _FakeDocker(clients=[(1, b"pg_restore: error: could not execute query")])

    with pytest.raises(ExternalCommandError, match="could not execute query"):
        _reload(tmp_path, docker, "dump.pgdump", b"PGDMP")

    loader, _password = _loader(docker)
    statements = [sql for _role, _db, sql in docker.sql(SUPERUSER)]
    assert f'ALTER ROLE "{loader}" PASSWORD NULL;' in statements
    assert (
        f'REASSIGN OWNED BY "{loader}" TO "{OWNER}"; DROP OWNED BY "{loader}";'
        in statements
    )
    assert f'DROP ROLE IF EXISTS "{loader}";' in statements
    assert docker.index("client-removed") < docker.index("sql", "PASSWORD NULL")
    # A half-restored database is never published as a template.
    assert not any("datistemplate=true" in sql for sql in statements)


def test_a_client_that_cannot_start_still_retires_the_loader(tmp_path):
    docker = _FakeDocker()
    docker.client.containers.run.side_effect = RuntimeError("no such image")

    with pytest.raises(RuntimeError, match="no such image"):
        _reload(tmp_path, docker, "dump.pgdump", b"PGDMP")

    loader, _password = _loader(docker)
    assert (SUPERUSER, "postgres", f'DROP ROLE IF EXISTS "{loader}";') in docker.sql()


def test_a_dump_needing_superuser_rights_fails_with_the_reason(tmp_path):
    docker = _FakeDocker(
        clients=[
            (
                1,
                b"pg_restore: error: could not execute query: ERROR:  "
                b'permission denied to create extension "postgis"\n'
                b"HINT:  Must be superuser to create this extension.\n",
            )
        ]
    )

    with pytest.raises(ExternalCommandError) as failure:
        _reload(tmp_path, docker, "dump.pgdump", b"PGDMP")

    assert 'permission denied to create extension "postgis"' in failure.value.output
    assert "restricted PostgreSQL role" in failure.value.output
    assert "trusted" in failure.value.output


@pytest.mark.parametrize(
    ("dump", "source"), [("dump.sql", "/restore/dump"), ("dump.sql.gz", "<stdin>")]
)
def test_sql_statement_failure_is_not_a_successful_load(tmp_path, dump, source):

    warnings = (
        f'psql:{source}:1: ERROR:  unrecognized configuration parameter "transaction_timeout"\n'
        f'psql:{source}:2: ERROR:  must be able to SET ROLE "odoo"\n'
        f"psql:{source}:3: ERROR:  must be owner of extension plpgsql\n"
    )
    denied = 'permission denied to create extension "pg_stat_statements"'
    content = gzip.compress(b"-- sql") if dump.endswith(".gz") else b"-- sql"

    result, _ = _reload(
        tmp_path, _FakeDocker(clients=[(0, warnings.encode())]), dump, content
    )
    assert result["status"] == "reloaded"

    failed = _FakeDocker(
        clients=[(0, f"{warnings}psql:{source}:4: ERROR:  {denied}\n".encode())]
    )
    with pytest.raises(ExternalCommandError) as failure:
        _reload(tmp_path, failed, dump, content)
    assert denied in failure.value.output
    assert "restricted PostgreSQL role" in failure.value.output


@pytest.mark.parametrize("gzipped", [True, False])
def test_vector_preparation_precedes_scoped_restore_and_preserves_extension_owner(
    tmp_path, gzipped
):
    source = "<stdin>" if gzipped else "/restore/dump"
    error = f"psql:{source}:2: ERROR:  must be owner of extension vector".encode()
    dump = b"CREATE EXTENSION IF NOT EXISTS vector WITH SCHEMA public;\nCOMMENT ON EXTENSION vector IS 'vector data type';\n"
    name = "dump.sql.gz" if gzipped else "dump.sql"
    docker = _FakeDocker(clients=[(0, error)], vector_available=True)
    result, _ = _reload(
        tmp_path, docker, name, gzip.compress(dump) if gzipped else dump
    )
    assert result["status"] == "reloaded"
    loader, _ = _loader(docker)
    assert (
        docker.index("sql", "CREATE EXTENSION IF NOT EXISTS vector")
        < docker.index("sql", f'ALTER DATABASE "{TPL_DB}" OWNER TO "{loader}"')
        < docker.index("client")
    )

    other = b"-- ordinary role must still fail\nALTER EXTENSION vector UPDATE;\n"
    with pytest.raises(ExternalCommandError, match="must be owner"):
        _reload(
            tmp_path,
            _FakeDocker(clients=[(0, error)], vector_available=True),
            name,
            gzip.compress(other) if gzipped else other,
        )


def test_missing_vector_reports_running_postgres_major(tmp_path):
    with pytest.raises(PrerequisiteNotMetError, match="PostgreSQL 16") as exc:
        _reload(
            tmp_path,
            _FakeDocker(),
            "dump.sql",
            b"CREATE EXTENSION IF NOT EXISTS vector WITH SCHEMA public;",
        )
    assert "oduflow-db" in str(exc.value)


@pytest.mark.parametrize("old_owner", [None, OWNER])
def test_failed_staged_restore_discards_only_incoming_database(tmp_path, old_owner):
    settings, team = _settings(tmp_path)
    docker = _FakeDocker(database_owner=old_owner, clients=[(1, b"broken archive")])
    dump = tmp_path / "dump.pgdump"
    dump.write_bytes(b"PGDMP")
    with (
        patch.object(system_ops, "get_client", return_value=docker.client),
        patch.object(system_ops, "_wait_pg_ready"),
        pytest.raises(ExternalCommandError, match="broken archive"),
    ):
        system_ops.restore_import_database(settings, team, "prod", str(dump))
    assert docker._databases == ({TPL_DB: old_owner} if old_owner else {})
    assert not os.path.exists(team.get_template_dir("prod"))


def test_an_unreadable_archive_is_converted_and_loaded_by_the_same_loader(tmp_path):
    docker = _FakeDocker(
        toc=UNREADABLE,
    )
    settings, team = _settings(tmp_path)
    converted = _dump(team, "dump.sql", b"-- converted", mode=0o644)

    with patch.object(
        system_ops,
        "_converted_sql_dump",
        return_value=contextlib.nullcontext(converted),
    ):
        result, dump = _reload(tmp_path, docker, "dump.pgdump", b"PGDMP")

    assert result["status"] == "reloaded"
    loader, _password = _loader(docker)
    (second,) = docker.clients()
    assert second["entrypoint"] == "psql"
    assert second["command"] == ["-X", "-q", "-w", "-f", "/restore/dump"]
    assert second["volumes"] == {converted: {"bind": "/restore/dump", "mode": "ro"}}
    assert second["environment"]["PGUSER"] == loader
    # The archive version is detected before PostgreSQL creates the target.
    assert docker.index("archive-toc") < docker.index("sql", "CREATE DATABASE")
    created = [
        sql
        for _role, _db, sql in docker.sql(SUPERUSER)
        if sql.startswith(f'CREATE DATABASE "{TPL_DB}"')
    ]
    assert created == [
        f'CREATE DATABASE "{TPL_DB}" OWNER "{SUPERUSER}" TABLESPACE "{TABLESPACE}" TEMPLATE template0;'
    ]
    assert not [step for step in docker.steps if step[0] == "db-exec"]


UNREADABLE = (1, b"pg_restore: error: unsupported version (1.16) in file header")


def test_the_conversion_helper_gets_neither_the_template_directory_nor_a_role(
    tmp_path,
):
    docker = _FakeDocker(toc=UNREADABLE, converted=b"-- converted")

    result, dump = _reload(tmp_path, docker, "dump.pgdump", b"PGDMP", mode=0o644)

    assert result["status"] == "reloaded"
    loader, loader_password = _loader(docker)
    (helper,) = [step[1] for step in docker.steps if step[0] == "helper"]
    template_dir = os.path.dirname(dump)
    scratch_root = str(tmp_path / "team_7" / ".dump_convert")
    # The archive, read-only, and a directory of its own — not the directory
    # the archive lies in, which holds the template's other files.
    assert helper["volumes"][dump] == {"bind": "/convert/in", "mode": "ro"}
    (out_dir,) = [h for h in helper["volumes"] if h != dump]
    assert helper["volumes"][out_dir] == {"bind": "/convert/out", "mode": "rw"}
    assert out_dir.startswith(scratch_root + os.sep)
    assert template_dir not in helper["volumes"]
    # It connects to nothing: no network, and no role's password to leak.
    assert helper["network_mode"] == "none"
    assert "network" not in helper
    assert loader_password not in str(helper)
    assert SUPERUSER_PASSWORD not in str(helper)
    assert helper["cap_drop"] == ["ALL"]
    assert helper["security_opt"] == ["no-new-privileges"]
    assert helper["read_only"] is True
    assert not helper["user"].startswith("0:")

    # Its SQL is loaded like any other dump: by the loader, from a client
    # that sees that one file read-only.
    (second,) = docker.clients()
    assert second["entrypoint"] == "psql"
    assert second["environment"]["PGUSER"] == loader
    ((sql_path, mount),) = second["volumes"].items()
    assert mount == {"bind": "/restore/dump", "mode": "ro"}
    assert sql_path == os.path.join(os.path.dirname(out_dir), "dump.sql")
    # The helper is gone before its output is used.
    assert docker.index("helper-removed") < docker.index("client", "psql")

    # A dump handed in by a caller stays that caller's: nothing is written
    # next to it, and the scratch directory is gone.
    assert os.listdir(template_dir) == ["dump.pgdump"]
    assert os.listdir(scratch_root) == []


def test_a_template_reloaded_from_its_own_archive_keeps_the_sql_instead(tmp_path):
    docker = _FakeDocker(toc=UNREADABLE, converted=b"-- converted")
    settings, team = _settings(tmp_path)
    archive = _dump(team, "dump.pgdump", b"PGDMP", mode=0o644)

    with (
        patch.object(system_ops, "get_client", return_value=docker.client),
        patch.object(system_ops, "_wait_pg_ready"),
        patch.object(system_ops, "_update_template_sizes"),
    ):
        result = system_ops.reload_template(settings, team, "prod")

    assert result["status"] == "reloaded"
    template_dir = os.path.dirname(archive)
    # The cluster cannot read the archive, so the SQL takes its place.
    assert os.listdir(template_dir) == ["dump.sql"]
    with open(os.path.join(template_dir, "dump.sql"), "rb") as fh:
        assert fh.read() == b"-- converted"
    assert team.get_template_sql_path("prod") == os.path.join(template_dir, "dump.sql")
    assert os.listdir(tmp_path / "team_7" / ".dump_convert") == []


def test_sql_that_fails_to_load_is_not_kept(tmp_path):
    docker = _FakeDocker(
        clients=[(0, b'psql:/restore/dump:42: ERROR:  relation "x" does not exist')],
        toc=UNREADABLE,
        converted=b"-- converted",
    )
    settings, team = _settings(tmp_path)
    archive = _dump(team, "dump.pgdump", b"PGDMP", mode=0o644)

    with (
        patch.object(system_ops, "get_client", return_value=docker.client),
        patch.object(system_ops, "_wait_pg_ready"),
        patch.object(system_ops, "_update_template_sizes"),
        pytest.raises(ExternalCommandError) as failure,
    ):
        system_ops.reload_template(settings, team, "prod")

    assert failure.value.cmd == "psql"
    assert set(os.listdir(os.path.dirname(archive))) == {"dump.pgdump", ".incomplete"}
    with pytest.raises(PrerequisiteNotMetError, match="incomplete"):
        system_ops.require_template_ready(team, "prod")
    assert os.listdir(tmp_path / "team_7" / ".dump_convert") == []
    # The loader of the failed load is retired all the same.
    loader, _password = _loader(docker)
    assert (SUPERUSER, "postgres", f'DROP ROLE IF EXISTS "{loader}";') in docker.sql()


def test_reload_drops_the_loader_a_crashed_load_left_behind(tmp_path):
    stale = "oduflow_load_0123456789abcdef"
    docker = _FakeDocker(database_owner=stale)

    _reload(tmp_path, docker, "dump.pgdump", b"PGDMP")

    loader, _password = _loader(docker)
    assert loader != stale
    dropped_db = docker.index("sql", f'DROP DATABASE "{TPL_DB}"')
    assert dropped_db < docker.index("sql", f'ALTER ROLE "{stale}" PASSWORD NULL')
    assert dropped_db < docker.index("sql", f'DROP ROLE IF EXISTS "{stale}"')


def test_reload_leaves_the_owner_of_an_existing_template_alone(tmp_path):
    docker = _FakeDocker(database_owner=OWNER)

    _reload(tmp_path, docker, "dump.pgdump", b"PGDMP")

    assert not any(
        sql.startswith(("DROP ROLE", "ALTER ROLE")) and f'"{OWNER}"' in sql
        for _role, _db, sql in docker.sql()
    )


def test_a_loader_that_cannot_be_dropped_is_disabled(tmp_path, caplog):
    docker = _FakeDocker()
    docker.fail_sql["DROP ROLE"] = (
        'ERROR:  role "oduflow_load_0123456789abcdef" cannot be dropped because '
        "some objects depend on it"
    )
    settings, _team = _settings(tmp_path)

    system_ops._retire_template_loader(
        docker.client, settings, "oduflow_load_0123456789abcdef"
    )

    assert [sql for _role, _db, sql in docker.sql()][-1] == (
        'ALTER ROLE "oduflow_load_0123456789abcdef" NOLOGIN;'
    )
    assert "could not be dropped" in caplog.text


# --------------------------------------------------------------------------
# small parts
# --------------------------------------------------------------------------


def test_restore_client_user_follows_the_dump_permissions(tmp_path):
    dump = tmp_path / "dump.sql"
    dump.write_text("-- sql")

    dump.chmod(0o640)
    owner = dump.stat()
    assert not owner.st_mode & stat.S_IROTH
    assert (
        system_ops._restore_client_user(str(dump)) == f"{owner.st_uid}:{owner.st_gid}"
    )

    dump.chmod(0o644)
    assert system_ops._restore_client_user(str(dump)) == "65534:65534"


def test_restore_client_image_falls_back_to_the_configured_one():
    container = MagicMock()
    container.attrs = {"Config": {"Image": "postgres:17"}}
    assert system_ops._container_image(container, "postgres:16") == "postgres:17"
    assert system_ops._container_image(MagicMock(), "postgres:16") == "postgres:16"


def test_skipped_ownership_statements_are_folded_into_one_line():
    output = "\n".join(
        [
            'psql:/restore/dump:41: ERROR:  must be able to SET ROLE "odoo"',
            'psql:/restore/dump:57: ERROR:  must be member of role "odoo"',
            'psql:/restore/dump:90: ERROR:  relation "x" does not exist',
        ]
    )

    summary = system_ops._summarize_restore_output(output)

    assert summary.splitlines() == [
        'psql:/restore/dump:90: ERROR:  relation "x" does not exist',
        "2 ownership statement(s) in the dump were not applied: "
        "the template keeps one owner.",
    ]
    assert system_ops._summarize_restore_output("") == ""


def test_the_manifest_is_read_as_the_template_owner(tmp_path):
    docker = _FakeDocker()
    settings, team = _settings(tmp_path)

    system_ops._read_template_manifest_from_db(docker.client, settings, team, TPL_DB)

    assert [(role, db) for role, db, _sql in docker.sql()] == [
        (OWNER, TPL_DB),
        (SUPERUSER, "postgres"),
        (OWNER, TPL_DB),
    ]
    # The one superuser statement does not touch the restored database.
    assert docker.sql(SUPERUSER) == [(SUPERUSER, "postgres", "SHOW server_version;")]


# --------------------------------------------------------------------------
# after the clone: the superuser inside a database a template filled
# --------------------------------------------------------------------------


def test_post_clone_superuser_blocks_pin_their_search_path(tmp_path):
    # With "public" on the path, an operator such as public.!~~(name, name)
    # from a template dump is a better match for `rolname NOT LIKE '...'` than
    # the built-in one, and would run with superuser rights.
    docker = _FakeDocker()
    settings, _team = _settings(tmp_path)

    system_ops.reassign_db_ownership(
        docker.client, settings, "oduflow_7_feature", "u_7_feature"
    )
    system_ops.drop_signaling_sequences(docker.client, settings, "oduflow_7_feature")

    blocks = [sql for _role, _db, sql in docker.sql() if "DO $$" in sql]
    assert len(blocks) == 2
    for block in blocks:
        body = block.split("BEGIN", 1)[1].lstrip()
        assert body.startswith("SET LOCAL search_path = pg_catalog;")
    # Nothing is dropped or re-owned by a name that depends on the path.
    assert "quote_ident" not in "".join(blocks)
    assert "format('DROP SEQUENCE IF EXISTS %I.%I', r.nspname, r.relname)" in blocks[1]
    assert "n.nspname = 'public'" in blocks[1]
    # The only other statement there is a utility one.
    assert [sql for _role, _db, sql in docker.sql() if "DO $$" not in sql] == [
        'ALTER SCHEMA public OWNER TO "u_7_feature";'
    ]


def test_module_versions_of_a_clone_are_read_as_the_environment_role(tmp_path):
    from oduflow.docker_ops import env_ops

    docker = _FakeDocker()
    settings, _team = _settings(tmp_path)

    with patch.object(env_ops, "_exec_sql", return_value="{}") as sql:
        upgrades, error = env_ops._template_module_upgrades(
            docker.client,
            settings,
            "oduflow_7_feature",
            {},
            None,
            "feature",
            db_user="u_7_feature",
        )

    assert (upgrades, error) == ({}, None)
    sql.assert_called_once()
    assert sql.call_args.kwargs == {"db": "oduflow_7_feature", "user": "u_7_feature"}


# --------------------------------------------------------------------------
# what an interrupted or failed import leaves behind
# --------------------------------------------------------------------------


def test_a_loader_left_by_a_crash_before_it_owned_the_database_is_retired(tmp_path):
    # The server died while the superuser prepared the database: the loader
    # owned nothing yet, so only its name ties it to the database.
    prefix = system_ops._template_loader_prefix(TPL_DB)
    stale = f"{prefix}beef"
    docker = _FakeDocker()
    docker.login_roles = [stale, system_ops._template_loader_prefix("other") + "0000"]

    _reload(tmp_path, docker, "dump.pgdump", b"PGDMP")

    loader, _password = _loader(docker)
    assert loader.startswith(prefix) and loader != stale
    sql = [statement for _role, _db, statement in docker.sql(SUPERUSER)]
    assert f'ALTER ROLE "{stale}" PASSWORD NULL;' in sql
    assert f'DROP ROLE IF EXISTS "{stale}";' in sql
    assert sql.index(f'DROP ROLE IF EXISTS "{stale}";') < next(
        i for i, statement in enumerate(sql) if statement.startswith("CREATE ROLE")
    )
    # Another database's loader belongs to a load that may still be running.
    assert not any("other" in statement for statement in sql)


def _import_with_metadata(tmp_path, docker, metadata):
    settings, team = _settings(tmp_path)
    dump = _dump(team, "dump.pgdump", b"PGDMP")
    path = team.get_template_metadata_path("prod")
    with open(path, "w") as fh:
        json.dump(metadata, fh)
    with (
        patch.object(system_ops, "get_client", return_value=docker.client),
        patch.object(system_ops, "_wait_pg_ready"),
        patch.object(system_ops, "_pg_restore_jobs", return_value=4),
    ):
        try:
            return system_ops.restore_import_database(settings, team, "prod", dump)
        finally:
            with open(path) as fh:
                docker.metadata = json.load(fh)


_PUBLISHED = {
    "odoo_version": "18.0",
    "source_dump_etag": '"abc"',
    "sync_snapshot": "snapshot-1",
}


def test_an_import_stages_in_an_isolated_database_and_preserves_metadata(tmp_path):
    docker = _FakeDocker(database_owner=OWNER)
    result = _import_with_metadata(tmp_path, docker, _PUBLISHED)
    assert result["template_db"] == TPL_DB
    incoming = system_ops.get_template_scratch_db_name("prod", "7", "import")
    assert set(docker._databases) == {incoming, TPL_DB}
    assert docker.metadata == _PUBLISHED
    assert not any("RENAME TO" in sql for _, _, sql in docker.sql())


@pytest.mark.parametrize("uploaded_filestore", [False, True])
def test_a_failed_fresh_finalize_returns_only_the_upload(tmp_path, uploaded_filestore):
    from oduflow.docker_ops import env_ops

    settings, team = _settings(tmp_path)
    staging = tmp_path / "staging"
    staging.mkdir()
    dump = staging / "dump.sql.gz"
    dump.write_bytes(b"uploaded dump")
    fs = staging / "filestore"
    if uploaded_filestore:
        fs.mkdir()
    client = MagicMock()
    directory = team.get_template_dir("prod")

    with (
        patch.object(system_ops, "_exec_sql", return_value=""),
        patch.object(system_ops, "_db_exists", return_value=False),
        patch.object(
            env_ops,
            "remount_template_overlays",
            return_value=contextlib.nullcontext(env_ops.RemountResult([])),
        ),
        pytest.raises(RuntimeError, match="metadata"),
        system_ops.publish_imported_template(
            client,
            settings,
            team,
            "prod",
            reload_db=True,
            dump=str(dump),
            filestore=str(fs) if uploaded_filestore else None,
        ),
    ):
        os.makedirs(os.path.join(directory, "filestore"), exist_ok=True)
        with open(os.path.join(directory, "metadata.json"), "w") as fh:
            fh.write("{}")
        raise RuntimeError("could not write metadata")

    assert dump.read_bytes() == b"uploaded dump"
    assert fs.is_dir() is uploaded_filestore
    assert not os.path.exists(directory)


@pytest.mark.parametrize("gzipped", [False, True])
def test_multiline_vector_comment_uses_a_sql_statement_boundary(tmp_path, gzipped):
    from oduflow.docker_ops import pgvector

    lines = [
        b"CREATE EXTENSION vector WITH SCHEMA public;",
        b"COPY public.sample (id, body) FROM stdin;",
        b"COMMENT ON EXTENSION vector IS 'inside COPY data';",
        rb"\.",
        b"DO $$",
        b"COMMENT ON EXTENSION vector IS 'inside a function';",
        b"$$;",
        b"COMMENT ON EXTENSION vector IS 'semicolon;",
        b"an escaped quote: '' and more';",
        b"COMMENT ON TABLE public.vector IS 'normal comment';",
        b"ALTER EXTENSION vector UPDATE;",
    ]
    content = b"\n".join(lines) + b"\n"
    path = tmp_path / ("dump.sql.gz" if gzipped else "dump.sql")
    path.write_bytes(gzip.compress(content) if gzipped else content)
    assert pgvector.only_dump_comments(str(path), {9}, gzipped=gzipped)
    for wrong_line in (3, 6, 8, 10, 11):
        assert not pgvector.only_dump_comments(str(path), {wrong_line}, gzipped=gzipped)


def test_non_public_vector_is_rejected_before_removing_the_live_database(tmp_path):
    docker = _FakeDocker(database_owner=OWNER, vector_available=True)
    with pytest.raises(PrerequisiteNotMetError, match=r"addons.*public"):
        _reload(
            tmp_path,
            docker,
            "dump.sql",
            b"CREATE EXTENSION IF NOT EXISTS vector WITH SCHEMA addons;",
        )
    assert docker._databases == {TPL_DB: OWNER}
    assert not docker.clients()
