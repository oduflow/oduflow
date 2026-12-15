import pytest

from oduflow.naming import (
    TEMPLATE_SCRATCH_DB_RE,
    get_db_name,
    get_env_hostname,
    get_env_refresh_db_name,
    get_filestore_paths,
    get_repo_path,
    get_resource_name,
    get_service_container_name,
    get_service_database_name,
    get_service_database_role,
    get_template_db_name,
    get_template_scratch_db_name,
    get_workspace_path,
    is_env_refresh_db_name,
    is_legacy_env_refresh_db_name,
    is_team_env_refresh_db_name,
    parse_service_command,
    slugify_branch,
    split_team_hostname,
    validate_env_hostname,
    validate_env_name,
    validate_service_database_name,
    validate_service_name,
    validate_template_name,
)


class TestEnvironmentHostname:
    def test_short_hostname_is_normalized(self):
        assert validate_env_hostname("  Env-12 ") == "env-12"

    @pytest.mark.parametrize("value", ["", "env.example.com", "-env", "env-", "env_1"])
    def test_invalid_short_hostname_is_rejected(self, value):
        with pytest.raises(ValueError, match="Invalid environment hostname"):
            validate_env_hostname(value)

    def test_numbered_hostname_replaces_team_prefix(self):
        assert (
            get_env_hostname("feature-a", "dev.example.com", "dev3")
            == "dev3.example.com"
        )

    @pytest.mark.parametrize("label", ["qa--blue", "xn--bcher-kva"])
    def test_explicit_hostname_preserves_consecutive_hyphens(self, label):
        assert (
            get_env_hostname("main", "dev.example.com", label) == f"{label}.example.com"
        )
        assert (
            get_env_hostname("qa--blue", "dev.example.com") == "qa-blue.dev.example.com"
        )

    @pytest.mark.parametrize("name", ["___", "---", "_-.-_"])
    def test_empty_derived_label_requires_an_explicit_hostname(self, name):
        assert validate_env_name(name) == name
        with pytest.raises(ValueError, match="empty DNS label"):
            get_env_hostname(name, "dev.example.com")
        assert get_env_hostname(name, "dev.example.com", "qa") == "qa.example.com"

    def test_legacy_hostname_still_uses_branch_subdomain(self):
        assert (
            get_env_hostname("feature-a", "dev.example.com")
            == "feature-a.dev.example.com"
        )

    def test_base_domain_flattens_branch_hostname(self):
        assert (
            get_env_hostname(
                "feature-a", "oduflow.demo.example.com", "", "demo.example.com"
            )
            == "feature-a.demo.example.com"
        )

    def test_base_domain_applies_to_slot_hostname(self):
        assert (
            get_env_hostname(
                "feature-a", "oduflow.demo.example.com", "dev3", "demo.example.com"
            )
            == "dev3.demo.example.com"
        )

    @pytest.mark.parametrize("team_hostname", ["example.com", "Example.COM."])
    def test_explicit_hostname_nests_under_bare_team_domain(self, team_hostname):
        # No prefix to replace: "qa" must not become qa.com.
        assert get_env_hostname("feature-a", team_hostname, "qa") == "qa.example.com"

    @pytest.mark.parametrize(
        ("team_hostname", "expected"),
        [
            # A bare registrable domain under a multi-label public suffix:
            # stripping the first label would leave co.uk, a domain the team
            # cannot own (and ACME must never request certificates under).
            ("example.co.uk", "qa.example.co.uk"),
            ("dev.example.co.uk", "qa.example.co.uk"),
            # blogspot.com is a PSL private-section suffix: the team owns only
            # its subdomain, so the hostname is kept whole.
            ("team.blogspot.com", "qa.team.blogspot.com"),
        ],
    )
    def test_explicit_hostname_respects_public_suffixes(self, team_hostname, expected):
        assert get_env_hostname("feature-a", team_hostname, "qa") == expected

    def test_explicit_hostname_rejects_malformed_team_hostname(self):
        # A malformed team hostname must fail fast, not become part of a
        # Traefik Host() rule as an invalid FQDN.
        with pytest.raises(ValueError, match="Invalid domain"):
            get_env_hostname("feature-a", "dev..example.com", "qa")

    def test_team_hostname_splits_first_label(self):
        assert split_team_hostname("odoo.dev.example.com") == (
            "odoo",
            "dev.example.com",
        )

    def test_team_hostname_requires_parent_domain(self):
        with pytest.raises(ValueError, match="host prefix and parent domain"):
            split_team_hostname("localhost")


class TestSlugifyBranch:
    def test_simple(self):
        assert slugify_branch("main") == "main"

    def test_slash(self):
        assert slugify_branch("feature/payments") == "feature-payments"

    def test_complex(self):
        assert slugify_branch("hotfix/CRM-123/fix") == "hotfix-crm-123-fix"

    def test_special_chars(self):
        assert slugify_branch("feat/hello@world!") == "feat-helloworld"

    def test_truncation(self):
        long_name = "a" * 100
        assert len(slugify_branch(long_name)) == 63

    def test_uppercase(self):
        assert slugify_branch("Feature/BRANCH") == "feature-branch"

    def test_underscores_preserved(self):
        assert slugify_branch("fix_bug") == "fix_bug"

    def test_dots_removed(self):
        assert slugify_branch("release/1.2.3") == "release-123"

    def test_empty_string(self):
        assert slugify_branch("") == ""


class TestGetDbName:
    def test_main(self):
        assert get_db_name("main") == "oduflow_1_main"

    def test_feature(self):
        assert get_db_name("feature/payments") == "oduflow_1_feature-payments"

    def test_complex(self):
        assert get_db_name("hotfix/CRM-123/fix") == "oduflow_1_hotfix-crm-123-fix"

    def test_with_team_id(self):
        assert get_db_name("main", team_id="2") == "oduflow_2_main"

    def test_feature_with_team_id(self):
        assert (
            get_db_name("feature/payments", team_id="3") == "oduflow_3_feature-payments"
        )


class TestGetResourceName:
    @pytest.mark.parametrize("name", ["feature/fix+tax", "foo bar", "foo@org", "naïve"])
    def test_rejects_environment_names_incompatible_with_docker(self, name):
        with pytest.raises(ValueError, match="set env_name explicitly"):
            validate_env_name(name)

    def test_odoo(self):
        assert (
            get_resource_name("main", "odoo", "oduflow-", "1") == "oduflow-1-main-odoo"
        )

    def test_slash_branch(self):
        assert (
            get_resource_name("feature/payments", "odoo", "oduflow-", "1")
            == "oduflow-1-feature-payments-odoo"
        )

    def test_custom_prefix(self):
        assert get_resource_name("main", "odoo", "test-", "2") == "test-2-main-odoo"


class TestServiceNaming:
    @pytest.mark.parametrize(
        "good",
        ["redis", "Odoo-MCP-server", "service_1", "service.v2", "1-service"],
    )
    def test_accepts_docker_safe_names(self, good):
        assert validate_service_name(good) == good
        assert (
            get_service_container_name(good, "oduflow-", "1") == f"oduflow-1-svc-{good}"
        )

    @pytest.mark.parametrize(
        "bad",
        [
            "",
            "Odoo MCP server",
            "-service",
            "_service",
            ".service",
            "service/name",
            "service:name",
            "service@host",
            "service\n",
        ],
    )
    def test_rejects_names_docker_would_reject(self, bad):
        with pytest.raises(ValueError, match="Invalid service name"):
            validate_service_name(bad)
        with pytest.raises(ValueError, match="Invalid service name"):
            get_service_container_name(bad, "oduflow-", "1")

    def test_error_explains_how_to_replace_spaces(self):
        with pytest.raises(ValueError) as exc_info:
            get_service_container_name("Odoo MCP server", "oduflow-", "1")

        assert str(exc_info.value) == (
            "Invalid service name 'Odoo MCP server': must start with a letter "
            "or digit and contain only letters, digits, dots, hyphens, and "
            "underscores. Spaces are not allowed; use hyphens instead (for "
            "example, 'odoo-mcp-server')."
        )


class TestServiceDatabaseNaming:
    @pytest.mark.parametrize("good", ["worker", "worker-data", "events_2", "1db"])
    def test_accepts_stable_names(self, good):
        assert validate_service_database_name(good) == good
        assert get_service_database_name(good, "1") == f"oduflow_service_1_{good}"
        assert get_service_database_role(good, "1") == f"svc_1_{good}"

    @pytest.mark.parametrize(
        "bad", ["", "Worker", "worker.data", "worker/data", "-worker", "x" * 32]
    )
    def test_rejects_ambiguous_or_unsafe_names(self, bad):
        with pytest.raises(ValueError, match="Invalid service database name"):
            validate_service_database_name(bad)

    def test_long_team_id_gets_stable_bounded_identifiers(self):
        team_id = "customer-" + "x" * 70
        database = get_service_database_name("events", team_id)
        role = get_service_database_role("events", team_id)

        assert len(database) <= 63
        assert len(role) <= 63
        assert database == get_service_database_name("events", team_id)
        assert role == get_service_database_role("events", team_id)

    def test_underscore_in_team_id_cannot_collide_with_another_team(self):
        """``_`` separates the segments, so team ``a``/db ``b_c`` and team
        ``a_b``/db ``c`` would otherwise render to the same identifier."""
        assert get_service_database_name("b_c", "a") != get_service_database_name(
            "c", "a_b"
        )
        assert get_service_database_role("b_c", "a") != get_service_database_role(
            "c", "a_b"
        )

    def test_team_id_case_cannot_collide(self):
        """Identifiers are lower-cased, so ``A`` and ``a`` would otherwise
        render identically."""
        assert get_service_database_name("events", "A") != get_service_database_name(
            "events", "a"
        )

    def test_unambiguous_team_id_keeps_the_readable_form(self):
        assert get_service_database_name("events", "1") == "oduflow_service_1_events"
        assert get_service_database_name("events", "acme-eu") == (
            "oduflow_service_acme-eu_events"
        )

    def test_disambiguated_identifiers_stay_within_the_postgres_limit(self):
        for team_id in ("a_b", "A", "team ${x}", "customer_" + "y" * 70):
            for builder in (get_service_database_name, get_service_database_role):
                identifier = builder("events", team_id)
                assert len(identifier.encode("utf-8")) <= 63, identifier
                assert identifier == builder("events", team_id)


class TestGetWorkspacePath:
    def test_simple(self):
        assert get_workspace_path("main", "/tmp/ws") == "/tmp/ws/main"

    def test_slash(self):
        assert (
            get_workspace_path("feature/payments", "/tmp/ws")
            == "/tmp/ws/feature-payments"
        )


class TestGetRepoPath:
    def test_simple(self):
        assert get_repo_path("main", "/tmp/ws") == "/tmp/ws/main/repo"

    def test_slash(self):
        assert (
            get_repo_path("feature/payments", "/tmp/ws")
            == "/tmp/ws/feature-payments/repo"
        )


class TestGetFilestorePaths:
    def test_keys(self):
        paths = get_filestore_paths("main", "/tmp/ws")
        assert set(paths.keys()) == {"upper", "work", "merged"}

    def test_paths(self):
        paths = get_filestore_paths("main", "/tmp/ws")
        assert paths["upper"] == "/tmp/ws/main/filestore_upper"
        assert paths["work"] == "/tmp/ws/main/filestore_work"
        assert paths["merged"] == "/tmp/ws/main/filestore"

    def test_slash_branch(self):
        paths = get_filestore_paths("feature/payments", "/tmp/ws")
        assert paths["merged"] == "/tmp/ws/feature-payments/filestore"


class TestGetTemplateDbName:
    def test_named(self):
        assert get_template_db_name("prod") == "oduflow_template_1_prod"

    def test_custom_name(self):
        assert (
            get_template_db_name("myproject-v17") == "oduflow_template_1_myproject-v17"
        )

    def test_slash(self):
        assert get_template_db_name("client/prod") == "oduflow_template_1_client-prod"

    def test_with_team_id(self):
        assert get_template_db_name("prod", team_id="2") == "oduflow_template_2_prod"

    def test_named_with_team_id(self):
        assert (
            get_template_db_name("myproject-v17", team_id="3")
            == "oduflow_template_3_myproject-v17"
        )

    @pytest.mark.parametrize(
        "bad",
        [
            "../etc",
            "client/../prod",
            "/abs",
            "client/",  # trailing slash -> empty segment
            "..",
            ".",
            ".hidden",
            "a b",  # whitespace
            "a;b",
            "a'b",
            'a"b',
            "a`b",
            "x'; DROP DATABASE oduflow_1_main; --",
            "",
            "a" * 64,  # too long
        ],
    )
    def test_rejects_dangerous_names(self, bad):
        # Path-traversal / SQL-identifier break-out must be refused (issue #38).
        with pytest.raises(ValueError, match="Invalid template name"):
            get_template_db_name(bad)
        with pytest.raises(ValueError, match="Invalid template name"):
            validate_template_name(bad)

    @pytest.mark.parametrize(
        "good", ["prod", "client/prod", "myproject-v17", "v17.0", "a", "A_b-c.d"]
    )
    def test_accepts_valid_names(self, good):
        assert validate_template_name(good) == good


class TestProdNaming:
    @pytest.mark.parametrize("good", ["erp", "erp-main", "a", "x1", "client2-erp"])
    def test_accepts_valid_prod_names(self, good):
        from oduflow.naming import prod_env_name, validate_prod_name

        assert validate_prod_name(good) == good
        assert prod_env_name(good) == f"prod-{good}"

    @pytest.mark.parametrize(
        "bad",
        [
            "",
            "ERP",  # uppercase
            "-erp",  # leading dash
            # A prod name is also a DNS label: "erp-" would build the invalid
            # default domain "erp-.<base_domain>" and fail validate_domain for
            # a domain the user never typed.
            "erp-",  # trailing dash
            "erp/main",  # slash
            "erp_main",  # underscore
            "a b",
            "a" * 32,  # too long
            "erp;drop",
            "../etc",
        ],
    )
    def test_rejects_bad_prod_names(self, bad):
        from oduflow.naming import validate_prod_name

        with pytest.raises(ValueError, match="Invalid production name"):
            validate_prod_name(bad)

    def test_prod_env_name_feeds_existing_helpers(self):
        # The derived internal name flows through the shared naming chain
        # unchanged: dashes survive slugification, so DB/container names stay
        # aligned with the prod-{name} namespace.
        from oduflow.naming import prod_env_name

        env = prod_env_name("erp")
        assert get_db_name(env, "2") == "oduflow_2_prod-erp"
        assert get_resource_name(env, "odoo", "oduflow-", "2") == (
            "oduflow-2-prod-erp-odoo"
        )
        assert get_workspace_path(env, "/data/ws") == "/data/ws/prod-erp"


class TestValidateDomain:
    @pytest.mark.parametrize("domain", ["{}.com", "www.{}.com", "example.{}"])
    def test_dns_labels_are_limited_to_63_characters(self, domain):
        from oduflow.naming import validate_domain

        valid = domain.format("a" * 63)
        assert validate_domain(valid) == valid
        with pytest.raises(ValueError, match="Invalid domain"):
            validate_domain(domain.format("a" * 64))

    def test_normalizes_case_whitespace_and_trailing_dot(self):
        from oduflow.naming import validate_domain

        assert validate_domain("  ERP.Example.COM.  ") == "erp.example.com"

    @pytest.mark.parametrize(
        "bad",
        [
            "",
            "   ",
            ".",
            "https://erp.example.com",
            "erp.example.com:8069",
            "erp.example.com/path",
            "*.example.com",
            "erp example.com",
        ],
    )
    def test_rejects_non_hostnames(self, bad):
        from oduflow.naming import validate_domain

        with pytest.raises(ValueError, match="Invalid domain"):
            validate_domain(bad)

    def test_length_boundary_is_253(self):
        # A 253-char FQDN is the DNS maximum and must be accepted; 254 must not.
        from oduflow.naming import validate_domain

        # 63 + 63 + 63 + 61 chars + 3 dots = 253 (63 is the per-label maximum).
        longest = ".".join(["a" * 63, "a" * 63, "a" * 63, "a" * 61])
        assert len(longest) == 253
        assert validate_domain(longest) == longest

        too_long = longest + "a"
        assert len(too_long) == 254
        with pytest.raises(ValueError, match="Invalid domain"):
            validate_domain(too_long)

    def test_trailing_dot_is_stripped_before_the_length_check(self):
        # The root dot is not part of the name, so a 253-char name written as an
        # absolute FQDN (254 chars incl. the dot) is still valid.
        from oduflow.naming import validate_domain

        absolute = ".".join(["a" * 63, "a" * 63, "a" * 63, "a" * 61]) + "."
        assert len(absolute) == 254
        assert validate_domain(absolute) == absolute.rstrip(".")


class TestSanitizeRepoUrl:
    def test_strips_userinfo_but_keeps_host_and_port(self):
        from oduflow.naming import sanitize_repo_url

        assert (
            sanitize_repo_url("https://user:pat@git.example.com:8443/acme/repo.git")
            == "https://git.example.com:8443/acme/repo.git"
        )

    def test_at_sign_inside_the_password_is_still_fully_stripped(self):
        # A PAT or password may itself contain '@'; only the LAST '@' separates
        # userinfo from the host, so everything before it must go.
        from oduflow.naming import sanitize_repo_url

        assert (
            sanitize_repo_url("https://user:p@ss@git.example.com/acme/repo.git")
            == "https://git.example.com/acme/repo.git"
        )

    def test_url_without_credentials_is_untouched(self):
        from oduflow.naming import sanitize_repo_url

        url = "https://git.example.com/acme/repo.git"
        assert sanitize_repo_url(url) == url

    def test_empty_input_passes_through(self):
        from oduflow.naming import sanitize_repo_url

        assert sanitize_repo_url("") == ""


class TestRedactUrlCredentials:
    """Guards the scrubber applied to git stderr before it reaches an agent."""

    def test_redacts_through_last_at_sign_in_authority(self):
        from oduflow.naming import redact_url_credentials

        text = "fatal: https://user:p@ss@host:8443/path@ref"
        assert redact_url_credentials(text) == "fatal: https://***@host:8443/path@ref"

    def test_redacts_credentials_embedded_in_free_text(self):
        from oduflow.naming import redact_url_credentials

        text = (
            "fatal: could not read from "
            "https://user:ghp_secret@github.com/acme/repo.git\n"
        )
        redacted = redact_url_credentials(text)

        assert "ghp_secret" not in redacted
        assert "user" not in redacted
        assert "https://***@github.com/acme/repo.git" in redacted

    def test_redacts_every_occurrence(self):
        from oduflow.naming import redact_url_credentials

        text = "a https://u:p1@host/x b ssh://u:p2@host/y"
        redacted = redact_url_credentials(text)

        assert "p1" not in redacted and "p2" not in redacted
        assert redacted == "a https://***@host/x b ssh://***@host/y"

    def test_leaves_credential_free_urls_alone(self):
        from oduflow.naming import redact_url_credentials

        text = "cloning https://github.com/acme/repo.git"
        assert redact_url_credentials(text) == text

    def test_empty_input_passes_through(self):
        from oduflow.naming import redact_url_credentials

        assert redact_url_credentials("") == ""


class TestParseServiceCommand:
    def test_splits_with_shell_quoting(self):
        assert parse_service_command('server /data --address ":9001"') == [
            "server",
            "/data",
            "--address",
            ":9001",
        ]

    def test_empty_means_no_override(self):
        assert parse_service_command("") == []
        assert parse_service_command("   ") == []

    def test_unbalanced_quote_is_rejected(self):
        with pytest.raises(ValueError, match="Invalid command"):
            parse_service_command("server '/data")


def test_template_scratch_names_are_bounded_and_reserved():
    from oduflow.naming import (
        TEMPLATE_SCRATCH_DB_RE,
        get_template_db_name,
        get_template_scratch_db_name,
    )

    incoming = get_template_scratch_db_name("shop/main", "import", "import")
    previous = get_template_scratch_db_name("shop/main", "import", "previous")
    for name in (incoming, previous):
        assert name.startswith("oduflow$tpl_")
        assert TEMPLATE_SCRATCH_DB_RE.fullmatch(name)
        assert len(name.encode()) <= 63
    assert incoming != previous
    assert incoming != get_template_scratch_db_name("shop/other", "import", "import")
    assert incoming != get_template_scratch_db_name("shop/main", "import_", "import")
    assert not TEMPLATE_SCRATCH_DB_RE.fullmatch(get_template_db_name("shop", "1"))
    for stage in ("import", "previous"):
        assert len(get_template_scratch_db_name("shop", "é" * 24, stage).encode()) <= 63
    with pytest.raises(ValueError):
        get_template_scratch_db_name("shop", "1", "other")


@pytest.mark.parametrize("length", [16, 17, 18, 19])
def test_production_restore_names_never_alias_live_database(length):
    from oduflow.naming import get_restore_db_names, prod_env_name

    team = "t" * length
    name = "a" * 31
    live = get_db_name(prod_env_name(name), team)
    staged, old = get_restore_db_names(team, name)
    assert len({db.encode()[:63] for db in (live, staged, old)}) == 3
    assert all(len(db.encode()) <= 63 for db in (live, staged, old))
    assert get_restore_db_names(team + "x", name) != (staged, old)


def test_postgres_truncation_is_used_for_ownership_and_locking():
    from oduflow.locking import template_lock_key
    from oduflow.naming import pg_identifier

    assert pg_identifier("a" * 62 + "é") == "a" * 62
    assert get_db_name("a" * 53 + "b") == get_db_name("a" * 53)
    assert get_template_db_name("a" * 44 + "x") == get_template_db_name("a" * 44)
    assert template_lock_key("1", "customer/base") == template_lock_key(
        "1", "customer-base"
    )
    assert template_lock_key("1", "a" * 44 + "x") == template_lock_key(
        "1", "a" * 44 + "y"
    )


class TestEnvRefreshDatabaseNames:
    """An environment refresh's scratch databases live in the team's own
    environment namespace (quota, tablespace) without ever colliding with an
    environment database."""

    TOKEN = "0123456789abcdef"

    def test_both_stages_share_one_token_inside_the_team_prefix(self):
        staged = get_env_refresh_db_name("1", "sync", self.TOKEN)
        backup = get_env_refresh_db_name("1", "previous", self.TOKEN)
        assert staged == "oduflow_1_.sync_0123456789abcdef"
        assert backup == "oduflow_1_.previous_0123456789abcdef"
        for name in (staged, backup):
            # The team's quota and tablespace prefix covers them...
            assert name.startswith("oduflow_1_")
            # ...and no team is named out of the way to get there.
            assert not name.startswith("oduflow_sync_")
            assert len(name.encode()) <= 63

    def test_names_fit_the_identifier_limit_or_are_refused(self):
        for length in (1, 10, 28, 36):
            team = "t" * length
            names = [
                get_env_refresh_db_name(team, stage, self.TOKEN)
                for stage in ("sync", "previous")
            ]
            for name in names:
                assert len(name.encode()) <= 63
                assert is_env_refresh_db_name(name)
            # The budget comes from the longest stage, so the pair of a
            # refresh is recognisable as a pair however short the token got.
            assert {name.rsplit("_", 1)[1] for name in names} == {
                self.TOKEN[: len(names[0].rsplit("_", 1)[1])]
            }
        # Truncating further would stop telling two refreshes apart.
        with pytest.raises(ValueError, match="identifier limit"):
            get_env_refresh_db_name("t" * 37, "sync", self.TOKEN)

    def test_stage_and_token_are_validated(self):
        with pytest.raises(ValueError, match="stage"):
            get_env_refresh_db_name("1", "staged", self.TOKEN)
        with pytest.raises(ValueError, match="hex"):
            get_env_refresh_db_name("1", "sync", "not-hex")
        with pytest.raises(ValueError, match="at least 8 hex"):
            get_env_refresh_db_name("1", "sync", "abc")

    @pytest.mark.parametrize(
        "env_name",
        [
            "sync",
            "previous",
            # slugify_branch keeps "_" and "-", so a branch can reach the
            # shape of the name an underscore separator would have produced.
            "_sync_" + "0" * 32,
            "_previous_" + "0" * 16,
            "-sync-0123456789abcdef",
            # ...but never the dot this naming uses.
            ".sync_0123456789abcdef",
            "19.0",
        ],
    )
    def test_no_branch_can_produce_a_refresh_database_name(self, env_name):
        for team in ("1", "sync", "previous"):
            env_db = get_db_name(env_name, team)
            assert not is_env_refresh_db_name(env_db)
            assert not is_team_env_refresh_db_name(env_db, team)
            assert env_db != get_env_refresh_db_name(team, "sync", self.TOKEN)
            assert env_db != get_env_refresh_db_name(team, "previous", self.TOKEN)

    def test_legacy_names_are_recognised_but_owned_by_no_team(self):
        legacy = ["oduflow_sync_" + "a" * 32, "oduflow_previous_" + "b" * 32]
        for name in legacy:
            assert is_env_refresh_db_name(name)
            assert is_legacy_env_refresh_db_name(name)
            # A team called "sync" shares its environment prefix with them
            # and must not take them for its own.
            for team in ("sync", "previous", "1"):
                assert not is_team_env_refresh_db_name(name, team)
        # Shapes that only look legacy are not claimed either.
        for name in ("oduflow_sync_" + "a" * 31, "oduflow_sync_" + "A" * 32):
            assert not is_env_refresh_db_name(name)

    def test_a_name_belongs_to_exactly_one_team(self):
        mine = get_env_refresh_db_name("a", "sync", self.TOKEN)
        theirs = get_env_refresh_db_name("a_", "sync", self.TOKEN)
        assert mine != theirs
        assert is_team_env_refresh_db_name(mine, "a")
        assert not is_team_env_refresh_db_name(mine, "a_")
        assert is_team_env_refresh_db_name(theirs, "a_")
        assert not is_team_env_refresh_db_name(theirs, "a")
        assert not is_legacy_env_refresh_db_name(mine)

    def test_the_two_scratch_namespaces_stay_apart(self):
        """A template import has its own scratch databases (``__import``)."""
        refresh = get_env_refresh_db_name("template_x", "previous", self.TOKEN)
        imported = get_template_scratch_db_name("shop", "1", "previous")
        assert not TEMPLATE_SCRATCH_DB_RE.match(refresh)
        assert not is_env_refresh_db_name(imported)
