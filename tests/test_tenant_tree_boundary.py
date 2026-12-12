"""A tree its tenant can write to is copied and re-owned without following links.

A filestore is mounted read-write into its tenant's Odoo container, so the
tenant decides what is in it — including a symbolic link such as
``aa/x -> /etc/shadow`` or a link to another team's data directory. Oduflow
handles these trees as the account it runs as, usually root, on the host:

- ``shutil.copytree`` follows links, so publishing the environment as a
  template and creating an environment (or a production) from it delivered the
  host file's content back to the tenant as an ordinary file in its filestore;
- ``os.chown`` follows links, so fixing the tree's ownership handed the host
  file to the Odoo account.

These tests pin that a link stays a link in every copy, and that ownership is
changed on the link itself.
"""

import ast
import os
import pathlib
import stat
from unittest.mock import MagicMock, patch

import pytest

from oduflow import template_generations
from oduflow.docker_ops import client as docker_client
from oduflow.docker_ops import env_ops, system_ops
from oduflow.fsutil import copy_tenant_tree
from oduflow.settings import Settings, TeamSettings

SECRET = "the host's own file"


def _tenant_tree(tmp_path, *, fifo=False):
    """A filestore whose tenant planted links out of it, and the host files
    those links name."""
    outside = tmp_path / "host"
    (outside / "team_2").mkdir(parents=True)
    (outside / "shadow").write_text(SECRET)
    (outside / "team_2" / "dump.pgdump").write_text(SECRET)
    tree = tmp_path / "filestore"
    (tree / "aa").mkdir(parents=True)
    (tree / "aa" / "attachment").write_text("an attachment")
    os.symlink(outside / "shadow", tree / "aa" / "file-link")
    os.symlink(outside / "team_2", tree / "dir-link")
    os.symlink("/nonexistent/in/the/container/only", tree / "aa" / "dangling")
    if fifo:
        os.mkfifo(tree / "aa" / "fifo")
    return tree, outside


def _assert_links_were_not_followed(copy, outside):
    """*copy* holds the tenant's links as links and nothing of the host's."""
    copy = pathlib.Path(copy)
    assert (copy / "aa" / "attachment").read_text() == "an attachment"
    for link, target in (
        (copy / "aa" / "file-link", outside / "shadow"),
        (copy / "dir-link", outside / "team_2"),
        (copy / "aa" / "dangling", "/nonexistent/in/the/container/only"),
    ):
        assert link.is_symlink(), link
        assert os.readlink(link) == str(target)
    for dirpath, _dirs, files in os.walk(copy):
        for name in files:
            path = pathlib.Path(dirpath) / name
            if not path.is_symlink():
                assert path.read_text() != SECRET, path
    # Nothing was hardlinked out of the host's files either.
    assert (outside / "shadow").stat().st_nlink == 1
    assert (outside / "team_2" / "dump.pgdump").stat().st_nlink == 1


# --------------------------------------------------------------------------
# copies
# --------------------------------------------------------------------------


def test_a_plain_copytree_would_have_followed_the_links(tmp_path):
    # The behaviour the helper exists to avoid, so the tests below mean
    # something: shutil's default delivers the host file's content.
    import shutil

    tree, _outside = _tenant_tree(tmp_path)
    (tree / "aa" / "dangling").unlink()
    shutil.copytree(tree, tmp_path / "copy")

    leaked = tmp_path / "copy" / "aa" / "file-link"
    assert not leaked.is_symlink()
    assert leaked.read_text() == SECRET
    assert (tmp_path / "copy" / "dir-link" / "dump.pgdump").read_text() == SECRET


def test_copy_tenant_tree_keeps_links_and_leaves_special_files_out(tmp_path):
    tree, outside = _tenant_tree(tmp_path, fifo=True)

    # A FIFO would block a plain copy forever; here it is not opened at all.
    copy_tenant_tree(str(tree), str(tmp_path / "copy"))

    _assert_links_were_not_followed(tmp_path / "copy", outside)
    assert not os.path.lexists(tmp_path / "copy" / "aa" / "fifo")


def test_copy_tenant_tree_merges_into_an_existing_directory(tmp_path):
    tree, outside = _tenant_tree(tmp_path)
    dest = tmp_path / "copy"
    dest.mkdir()

    copy_tenant_tree(str(tree), str(dest), dirs_exist_ok=True)

    _assert_links_were_not_followed(dest, outside)


def test_copy_tenant_tree_does_not_hardlink_what_a_link_names(tmp_path):
    tree, outside = _tenant_tree(tmp_path)

    copy_tenant_tree(str(tree), str(tmp_path / "copy"), copy_function=os.link)

    _assert_links_were_not_followed(tmp_path / "copy", outside)
    # Regular files are still shared with the source, which is the point.
    assert (tree / "aa" / "attachment").stat().st_nlink == 2


def test_a_file_swapped_for_a_link_during_the_copy_is_copied_as_a_link(tmp_path):
    from oduflow import fsutil

    outside = tmp_path / "shadow"
    outside.write_text(SECRET)
    swapped = tmp_path / "swapped"
    os.symlink(outside, swapped)

    fsutil._copy_without_following(str(swapped), str(tmp_path / "copied"))

    assert (tmp_path / "copied").is_symlink()


def test_every_tree_copy_goes_through_the_guarded_helper():
    """``shutil.copytree`` is called in one place, with the links kept.

    The copies of filestores live in docker_ops and template_generations; a
    new one that calls shutil directly would follow links again.
    """
    src = pathlib.Path(system_ops.__file__).resolve().parents[1]
    callers: dict[str, list[ast.Call]] = {}
    for path in src.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text())):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "copytree"
            ):
                callers.setdefault(path.relative_to(src).as_posix(), []).append(node)

    # extra_addons copies a git checkout, not a filestore, and keeps links.
    assert sorted(callers) == ["extra_addons.py", "fsutil.py"]
    for calls in callers.values():
        for call in calls:
            keywords = {kw.arg: kw.value for kw in call.keywords}
            assert isinstance(keywords.get("symlinks"), ast.Constant)
            assert keywords["symlinks"].value is True


def test_a_template_copied_into_an_environment_keeps_its_links(tmp_path):
    outside = tmp_path / "host"
    outside.mkdir()
    (outside / "shadow").write_text(SECRET)
    team = TeamSettings(
        team_id="1",
        data_dir=str(tmp_path / "team_1"),
        port_registry_path=str(tmp_path / "ports.json"),
    )
    settings = Settings(base_data_dir=str(tmp_path), teams={"1": team})
    template_fs = pathlib.Path(team.get_template_filestore_path("leak"))
    (template_fs / "aa").mkdir(parents=True)
    (template_fs / "aa" / "attachment").write_text("an attachment")
    # What publishing an environment leaves in a template: rsync -a keeps the
    # link the tenant made.
    os.symlink(outside / "shadow", template_fs / "aa" / "file-link")
    pathlib.Path(team.get_template_metadata_path("leak")).write_text(
        '{"odoo_image": "odoo:17.0", "use_overlay": false}'
    )
    odoo_volumes: dict = {}

    with (
        patch.object(env_ops, "get_odoo_uid_gid", return_value="0:0"),
        patch.object(env_ops, "chown_recursive"),
    ):
        env_ops._mount_filestore(
            MagicMock(),
            settings,
            team,
            env_name="myenv",
            env_db="myenv_db",
            odoo_image="odoo:17.0",
            odoo_volumes=odoo_volumes,
            template_name="leak",
        )

    merged = pathlib.Path(next(iter(odoo_volumes)))
    assert (merged / "aa" / "attachment").read_text() == "an attachment"
    assert (merged / "aa" / "file-link").is_symlink()
    assert os.readlink(merged / "aa" / "file-link") == str(outside / "shadow")


def test_a_retained_generation_does_not_hardlink_what_a_link_names(tmp_path):
    tree, outside = _tenant_tree(tmp_path)
    team = TeamSettings(team_id="1", data_dir=str(tmp_path / "team_1"))
    template_fs = pathlib.Path(team.get_template_filestore_path("prod"))
    template_fs.parent.mkdir(parents=True)
    os.rename(tree, template_fs)

    generation = template_generations.snapshot(team, "prod")

    retained = pathlib.Path(team.data_dir) / "template_generations" / generation
    _assert_links_were_not_followed(retained / "filestore", outside)


# --------------------------------------------------------------------------
# publishing an environment
# --------------------------------------------------------------------------


def test_a_published_snapshot_keeps_links_and_drops_special_files(tmp_path):
    tree, outside = _tenant_tree(tmp_path, fifo=True)
    dest = tmp_path / "snapshot"

    transferred = system_ops._snapshot_filestore(str(tree), str(dest), link_dests=[])

    assert transferred is not None, "rsync path expected on a dev/CI host"
    _assert_links_were_not_followed(dest, outside)
    assert not os.path.lexists(dest / "aa" / "fifo")


def test_the_snapshot_rsync_leaves_devices_and_special_files_out(tmp_path):
    import subprocess

    tree, _outside = _tenant_tree(tmp_path)

    with patch.object(system_ops.subprocess, "run", wraps=subprocess.run) as run:
        system_ops._snapshot_filestore(
            str(tree), str(tmp_path / "snapshot"), link_dests=[]
        )

    cmd = run.call_args.args[0]
    assert cmd[:2] == ["rsync", "-a"]
    # After -a, which would turn both on.
    assert cmd.index("--no-devices") > cmd.index("-a")
    assert cmd.index("--no-specials") > cmd.index("-a")
    # Links are kept as links, not followed: none of the options that would.
    assert not {"-L", "--copy-links", "--copy-unsafe-links", "-k"} & set(cmd)


def test_the_full_copy_fallback_of_a_snapshot_keeps_links(tmp_path):
    tree, outside = _tenant_tree(tmp_path, fifo=True)
    dest = tmp_path / "snapshot"

    with patch.object(system_ops.shutil, "which", return_value=None):
        transferred = system_ops._snapshot_filestore(
            str(tree), str(dest), link_dests=[]
        )

    assert transferred is None
    _assert_links_were_not_followed(dest, outside)


# --------------------------------------------------------------------------
# ownership
# --------------------------------------------------------------------------


def _recorded_chowns(module):
    """Run with ``os.chown`` recorded and resolved the way the kernel would."""
    calls: list[tuple[str, bool]] = []

    def record(path, uid, gid, *, dir_fd=None, follow_symlinks=True):
        if dir_fd is not None:
            path = os.path.join(os.readlink(f"/proc/self/fd/{dir_fd}"), path)
        calls.append((str(path), follow_symlinks))

    return patch.object(module.os, "chown", side_effect=record), calls


@pytest.mark.skipif(
    not os.path.isdir("/proc/self/fd"), reason="needs /proc to name a dir_fd"
)
def test_chown_recursive_gives_links_away_as_links(tmp_path):
    tree, outside = _tenant_tree(tmp_path)
    patched, calls = _recorded_chowns(docker_client)

    with patched:
        docker_client.chown_recursive(str(tree), 101, 101, MagicMock(), "odoo:17.0")

    changed = dict(calls)
    assert set(changed) == {
        str(tree),
        str(tree / "aa"),
        str(tree / "aa" / "attachment"),
        str(tree / "aa" / "file-link"),
        str(tree / "aa" / "dangling"),
        str(tree / "dir-link"),
    }
    # Only the top, which is Oduflow's own path, is followed.
    assert [path for path, follow in calls if follow] == [str(tree)]
    # Nothing under what the links name was walked into.
    assert not [path for path in changed if path.startswith(str(outside))]


def test_chown_recursive_does_not_fail_on_a_dangling_link(tmp_path):
    # Inside the container a link such as /usr/lib/x resolves; on the host it
    # dangles, and following it used to fail the whole operation.
    tree, outside = _tenant_tree(tmp_path)
    before = (outside / "shadow").stat()

    docker_client.chown_recursive(
        str(tree), os.getuid(), os.getgid(), MagicMock(), "odoo:17.0"
    )

    after = (outside / "shadow").stat()
    assert (after.st_uid, after.st_gid, after.st_ctime_ns) == (
        before.st_uid,
        before.st_gid,
        before.st_ctime_ns,
    )


def test_chown_recursive_of_a_missing_tree_does_nothing(tmp_path):
    client = MagicMock()

    docker_client.chown_recursive(
        str(tmp_path / "absent"), 101, 101, client, "odoo:17.0"
    )

    client.containers.create.assert_not_called()


def test_the_container_chown_fallback_does_not_follow_links_either(tmp_path):
    tree, _outside = _tenant_tree(tmp_path)
    client = MagicMock()
    client.containers.create.return_value.wait.return_value = {"StatusCode": 0}

    with patch.object(docker_client.os, "chown", side_effect=PermissionError):
        docker_client.chown_recursive(str(tree), 101, 102, client, "odoo:17.0")

    kwargs = client.containers.create.call_args.kwargs
    assert kwargs["image"] == "odoo:17.0"
    assert kwargs["command"] == "chown -hR 101:102 /mnt/target"
    assert kwargs["volumes"] == {str(tree): {"bind": "/mnt/target", "mode": "rw"}}


def test_transferred_paths_are_given_away_without_following_links(tmp_path):
    root = tmp_path / "filestore"
    (root / "aa").mkdir(parents=True)
    (root / "aa" / "attachment").write_text("an attachment")
    # A link that stays inside the tree passes the containment check.
    os.symlink("attachment", root / "aa" / "inner-link")
    patched, calls = _recorded_chowns(system_ops)

    with patched:
        system_ops._chown_filestore(
            str(root),
            ["aa/attachment", "aa/inner-link"],
            101,
            102,
            MagicMock(),
            "odoo:19.0",
        )

    assert dict(calls) == {
        str(root): True,
        str(root / "aa" / "attachment"): False,
        str(root / "aa" / "inner-link"): False,
    }
    assert stat.S_ISLNK(os.lstat(root / "aa" / "inner-link").st_mode)


# --- The same tree, read rather than copied -------------------------------
#
# Oduflow reads a handful of files out of a repository checkout and hands what
# it read to the tenant: .oduflow/apt_packages.txt becomes apt-get arguments
# whose output is returned, .oduflow/odoo.conf is merged and copied into the
# container, and a sanitize .py script's whole text becomes the argument of
# `python3 -c` inside the tenant's own container, where an earlier script of
# the same repository can read it off the process arguments. A link out of the
# checkout therefore delivered any file the host account can read.


def _checkout(tmp_path):
    """A repository checkout with a link out of it, and the host file it names."""
    outside = tmp_path / "host"
    outside.mkdir()
    (outside / "oduflow.toml").write_text(f"auth_token = '{SECRET}'\n")
    repo = tmp_path / "workspaces" / "feature-x" / "repo"
    (repo / ".oduflow").mkdir(parents=True)
    (repo / "shared").mkdir()
    return repo, outside


class TestReadTenantFile:
    def test_a_link_out_of_the_tree_is_refused(self, tmp_path):
        from oduflow.fsutil import TenantPathError, read_tenant_file

        repo, outside = _checkout(tmp_path)
        target = repo / ".oduflow" / "apt_packages.txt"
        os.symlink(outside / "oduflow.toml", target)

        with pytest.raises(TenantPathError) as exc:
            read_tenant_file(str(target), str(repo))
        # The message names what was asked for, never what it resolved to.
        assert SECRET not in str(exc.value)
        assert str(outside) not in str(exc.value)

    def test_a_link_inside_the_tree_is_followed(self, tmp_path):
        """Used in practice: a sanitize folder points at shared steps."""
        from oduflow.fsutil import read_tenant_file

        repo, _ = _checkout(tmp_path)
        (repo / "shared" / "step.sql").write_text("DELETE FROM res_partner;\n")
        link = repo / ".oduflow" / "step.sql"
        os.symlink(os.path.join("..", "shared", "step.sql"), link)

        assert read_tenant_file(str(link), str(repo)) == "DELETE FROM res_partner;\n"

    def test_a_plain_file_is_read_as_text(self, tmp_path):
        from oduflow.fsutil import read_tenant_file

        repo, _ = _checkout(tmp_path)
        path = repo / ".oduflow" / "apt_packages.txt"
        path.write_bytes(b"# \xff\r\npoppler-utils\r")

        assert read_tenant_file(str(path), str(repo)) == "# \ufffd\npoppler-utils\n"

    @pytest.mark.parametrize("kind", ["fifo", "directory", "device"])
    def test_only_a_regular_file_is_read(self, tmp_path, kind):
        """A FIFO would block the create, a device would return a disk."""
        from oduflow.fsutil import TenantPathError, read_tenant_file

        repo, _ = _checkout(tmp_path)
        if kind == "fifo":
            path = repo / ".oduflow" / "pipe"
            os.mkfifo(path)
        elif kind == "directory":
            path = repo / "shared"
        else:
            path = repo / ".oduflow" / "zero"
            os.symlink("/dev/zero", path)

        with pytest.raises(TenantPathError, match="not a regular file"):
            read_tenant_file(str(path), str(repo))

    def test_an_oversized_file_is_refused_without_being_read(self, tmp_path):
        """A sparse file costs the tenant no disk and no quota.

        ``truncate -s 100G .oduflow/apt_packages.txt`` inside the container
        would otherwise be pulled into the host process whole on the next
        create or pull_and_apply, taking every team's server down with it.
        """
        from oduflow import fsutil
        from oduflow.fsutil import TenantPathError, read_tenant_file

        repo, _ = _checkout(tmp_path)
        path = repo / ".oduflow" / "apt_packages.txt"
        with open(path, "wb") as handle:
            handle.truncate(fsutil.MAX_TENANT_FILE_BYTES + 1)

        with pytest.raises(TenantPathError, match="larger than"):
            read_tenant_file(str(path), str(repo))

    def test_growth_after_fstat_is_checked_in_bytes(self, tmp_path, monkeypatch):
        from oduflow import fsutil

        repo, _ = _checkout(tmp_path)
        path = repo / ".oduflow" / "odoo.conf"
        monkeypatch.setattr(fsutil, "MAX_TENANT_FILE_BYTES", 4)
        path.write_bytes("éé".encode())
        before_growth = path.stat()
        assert fsutil.read_tenant_file(str(path), str(repo)) == "éé"

        # Simulate growth between fstat and read. Three characters take five bytes.
        path.write_bytes("éé!".encode())
        with (
            patch("oduflow.fsutil.os.fstat", return_value=before_growth),
            pytest.raises(fsutil.TenantPathError, match="larger than"),
        ):
            fsutil.read_tenant_file(str(path), str(repo))

    def test_the_refusal_names_the_path_inside_the_checkout_only(self, tmp_path):
        """The message is shown (TenantPathError is a FlowError), so it must
        not carry the host's workspace layout."""
        from oduflow.errors import FlowError
        from oduflow.fsutil import TenantPathError, read_tenant_file

        assert issubclass(TenantPathError, FlowError)
        repo, outside = _checkout(tmp_path)
        os.symlink(outside / "oduflow.toml", repo / ".oduflow" / "apt_packages.txt")

        with pytest.raises(TenantPathError) as exc:
            read_tenant_file(str(repo / ".oduflow" / "apt_packages.txt"), str(repo))

        assert "'.oduflow/apt_packages.txt'" in str(exc.value)
        assert str(repo) not in str(exc.value)


class TestAptPackagesFile:
    @staticmethod
    def _install(repo):
        container = MagicMock()
        container.exec_run.return_value = (0, b"done")
        return env_ops._install_apt_packages(container, str(repo)), container

    def test_a_link_out_of_the_checkout_leaks_nothing(self, tmp_path):
        repo, outside = _checkout(tmp_path)
        os.symlink(outside / "oduflow.toml", repo / ".oduflow" / "apt_packages.txt")

        log, container = self._install(repo)

        assert "WARNING" in log
        assert SECRET not in log
        container.exec_run.assert_not_called()

    def test_multiple_packages_per_line(self, tmp_path):
        repo, _ = _checkout(tmp_path)
        (repo / ".oduflow" / "apt_packages.txt").write_text(
            "  # build dependencies\nlibpq-dev build-essential\n\n git\tlibc6:i386\n"
        )

        log, container = self._install(repo)

        packages = "libpq-dev build-essential git libc6:i386"
        assert log == f"[APT] Installed: {packages}"
        assert container.exec_run.call_args_list[-1].args[0] == (
            f"apt-get install -y {packages}"
        )

    def test_an_option_among_package_names_is_refused(self, tmp_path):
        repo, _ = _checkout(tmp_path)
        (repo / ".oduflow" / "apt_packages.txt").write_text(
            "poppler-utils\nlibpq-dev -o APT::Get::AllowUnauthenticated=true\n"
        )

        log, container = self._install(repo)

        assert "WARNING" in log
        container.exec_run.assert_not_called()

    @pytest.mark.parametrize(
        "line",
        [
            "poppler-utils",
            "libpq-dev",
            "python3-dev=3.11.2-6",
            "nodejs/stable",
            # Architecture-qualified names are ordinary apt syntax.
            "libc6:i386",
        ],
    )
    def test_real_package_specs_still_install(self, tmp_path, line):
        repo, _ = _checkout(tmp_path)
        (repo / ".oduflow" / "apt_packages.txt").write_text(f"# a comment\n{line}\n")

        log, container = self._install(repo)

        assert log == f"[APT] Installed: {line}"
        assert container.exec_run.call_args_list[-1].args[0] == (
            f"apt-get install -y {line}"
        )


class TestRepoOdooConf:
    def test_a_link_out_of_the_checkout_is_refused(self, tmp_path):
        """Any INI file with an [options] section would otherwise be merged
        and copied into the tenant's container — a production's odoo.conf and
        its admin_passwd among them."""
        from oduflow.extra_addons import generate_odoo_conf
        from oduflow.fsutil import TenantPathError

        repo, outside = _checkout(tmp_path)
        (outside / "prod.conf").write_text(f"[options]\nadmin_passwd = {SECRET}\n")
        conf = repo / ".oduflow" / "odoo.conf"
        os.symlink(outside / "prod.conf", conf)
        team = TeamSettings(team_id="1", data_dir=str(tmp_path))

        base, root = env_ops._dev_base_conf_path(team, str(repo))
        assert (base, root) == (str(conf), str(repo))
        with pytest.raises(TenantPathError):
            generate_odoo_conf(
                base, str(tmp_path / "out.conf"), [], base_conf_root=root
            )
        assert not (tmp_path / "out.conf").exists()

    def test_the_repos_own_conf_is_still_used(self, tmp_path):
        from oduflow.extra_addons import generate_odoo_conf

        repo, _ = _checkout(tmp_path)
        (repo / ".oduflow" / "odoo.conf").write_text("[options]\nworkers = 0\n")
        team = TeamSettings(team_id="1", data_dir=str(tmp_path))

        base, root = env_ops._dev_base_conf_path(team, str(repo))
        generate_odoo_conf(base, str(tmp_path / "out.conf"), [], base_conf_root=root)

        assert "workers = 0" in (tmp_path / "out.conf").read_text()

    def test_the_team_conf_carries_no_tenant_root(self, tmp_path):
        """The operator owns it, so it is read without the containment check."""
        repo, _ = _checkout(tmp_path)
        team = TeamSettings(team_id="1", data_dir=str(tmp_path))

        base, root = env_ops._dev_base_conf_path(team, str(repo))

        assert root == ""
        assert str(repo) not in base


class TestSanitizeScripts:
    @staticmethod
    def _run(repo, **kwargs):
        from oduflow import sanitizer

        runner = MagicMock()
        runner.exec_run.return_value = (0, b"ok")
        # Without the scoped role the runner bails out with a warning of its
        # own, which would make every assertion below pass for the wrong
        # reason.
        with patch.object(
            sanitizer,
            "load_credentials",
            return_value={"pg_user": "u1", "pg_password": "s3cret"},
        ):
            logs = sanitizer._run_scripts_from_dir(
                str(repo / ".oduflow" / "odoo_sanitize"),
                "repo",
                MagicMock(),
                Settings(base_data_dir="/tmp/x"),
                TeamSettings(team_id="1", data_dir="/tmp/x"),
                "db",
                "feature-x",
                runner=runner,
                **kwargs,
            )
        return logs, runner

    def test_a_py_script_linked_out_of_the_checkout_leaks_nothing(self, tmp_path):
        repo, outside = _checkout(tmp_path)
        scripts = repo / ".oduflow" / "odoo_sanitize"
        scripts.mkdir()
        os.symlink(outside / "oduflow.toml", scripts / "01_leak.py")

        logs, runner = self._run(repo, tenant_root=str(repo))

        assert any("resolves outside the repository" in line for line in logs)
        assert not any(SECRET in line for line in logs)
        runner.exec_run.assert_not_called()

    def test_a_sql_script_linked_out_of_the_checkout_leaks_nothing(self, tmp_path):
        repo, outside = _checkout(tmp_path)
        scripts = repo / ".oduflow" / "odoo_sanitize"
        scripts.mkdir()
        os.symlink(outside / "oduflow.toml", scripts / "01_leak.sql")

        with patch("oduflow.sanitizer._exec_sql") as exec_sql:
            logs, _ = self._run(repo, tenant_root=str(repo))

        assert any("resolves outside the repository" in line for line in logs)
        assert not any(SECRET in line for line in logs)
        exec_sql.assert_not_called()

    def test_a_script_linked_inside_the_checkout_still_runs(self, tmp_path):
        repo, _ = _checkout(tmp_path)
        scripts = repo / ".oduflow" / "odoo_sanitize"
        scripts.mkdir()
        (repo / "shared" / "wipe.py").write_text("print('wiped')\n")
        os.symlink(os.path.join("..", "..", "shared", "wipe.py"), scripts / "10.py")

        logs, runner = self._run(repo, tenant_root=str(repo))

        assert runner.exec_run.call_args.args[0] == [
            "python3",
            "-c",
            "print('wiped')\n",
        ]
        assert any("Executed 10.py" in line for line in logs)


class TestRepoGitMetadataIsNotTenantWritable:
    """ENV-01: the host runs git in this checkout, and git honours the
    repository's own config and hooks."""

    def test_the_git_directory_is_mounted_read_only_over_the_writable_tree(
        self, tmp_path
    ):
        repo = tmp_path / "repo"
        (repo / ".git").mkdir(parents=True)
        volumes = {str(repo): {"bind": "/mnt/extra-addons", "mode": "rw"}}

        env_ops.add_repo_git_mount(volumes, str(repo), "/mnt/extra-addons")

        assert volumes[str(repo / ".git")] == {
            "bind": "/mnt/extra-addons/.git",
            "mode": "ro",
        }
        # The working tree stays writable — that is the point of the mount.
        assert volumes[str(repo)]["mode"] == "rw"

    def test_a_checkout_without_git_metadata_gets_no_mount(self, tmp_path):
        """Docker would create the directory; a live-mounted path may have none."""
        repo = tmp_path / "repo"
        repo.mkdir()
        volumes = {str(repo): {"bind": "/mnt/extra-addons", "mode": "rw"}}

        env_ops.add_repo_git_mount(volumes, str(repo), "/mnt/extra-addons")

        assert list(volumes) == [str(repo)]

    @pytest.mark.parametrize(
        "module_name", ["docker_ops/env_ops.py", "docker_ops/production_ops.py"]
    )
    def test_every_read_write_repo_mount_adds_it(self, module_name):
        """Both the dev environment and a production mount the main repository
        read-write, and the host runs git in both."""
        source = (
            pathlib.Path(__file__).resolve().parent.parent
            / "src"
            / "oduflow"
            / module_name
        ).read_text()
        assert source.count('{"bind": "/mnt/extra-addons", "mode": "rw"}') == 1
        assert "add_repo_git_mount(odoo_volumes, repo_path" in source

    def test_an_update_backfills_the_mount_onto_carried_over_binds(self):
        """update_environment rebuilds from the old container's bind list, so
        an environment created before the shadow existed would never get it."""
        volumes = {
            "/srv/oduflow/workspaces/feature-x/repo": {
                "bind": "/mnt/extra-addons",
                "mode": "rw",
            },
            "/srv/oduflow/addons/other": {
                "bind": "/mnt/extra-addons-other",
                "mode": "ro",
            },
        }

        with patch.object(env_ops.os.path, "isdir", return_value=True):
            env_ops.backfill_repo_git_mount(volumes)

        assert volumes["/srv/oduflow/workspaces/feature-x/repo/.git"] == {
            "bind": "/mnt/extra-addons/.git",
            "mode": "ro",
        }
        # The read-only extra checkouts are not touched.
        assert "/srv/oduflow/addons/other/.git" not in volumes

    def test_update_environment_calls_the_backfill(self):
        source = (pathlib.Path(env_ops.__file__)).read_text()
        update = source[source.index("def update_environment(") :]
        assert "backfill_repo_git_mount(volumes)" in update


class TestHostGitRefusesTheRepositorysConfig:
    def test_the_hardening_entries_are_in_every_host_git_environment(self):
        from oduflow.extra_addons import GIT_ENV
        from oduflow.git_ops import base_git_env, git_env_for_team

        for env in (base_git_env(), git_env_for_team("/creds"), GIT_ENV):
            entries = _git_config_entries(env)
            assert entries["core.hooksPath"] == "/dev/null"
            assert entries["core.fsmonitor"] == "false"
            assert entries["protocol.ext.allow"] == "never"

    def test_an_added_entry_does_not_displace_the_hardening(self):
        from oduflow.git_ops import git_config_env

        entries = _git_config_entries(git_config_env(("credential.helper", "store")))

        assert entries["credential.helper"] == "store"
        assert entries["core.hooksPath"] == "/dev/null"


def _git_config_entries(env):
    """The {key: value} pairs git would apply from GIT_CONFIG_COUNT/KEY_n/VALUE_n."""
    count = int(env["GIT_CONFIG_COUNT"])
    return {
        env[f"GIT_CONFIG_KEY_{i}"]: env[f"GIT_CONFIG_VALUE_{i}"] for i in range(count)
    }
