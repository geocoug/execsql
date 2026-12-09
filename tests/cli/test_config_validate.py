"""``execsql config --validate``: every problem in every config file a run reads."""

from __future__ import annotations

import json
import sys

import pytest
from typer.testing import CliRunner

from execsql.cli import app
from execsql.config import ConfigData
from execsql.config_validation import _line_numbers, known_options, validate_config
from execsql.exceptions import ConfigError
from execsql.script.variables import SubVarSet

runner = CliRunner()


@pytest.fixture
def work(tmp_path, monkeypatch):
    """A working directory and home with no execsql.conf in either."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.chdir(work)
    return work


def _validate(*args: str):
    result = runner.invoke(app, ["config", "--validate", "--output-format", "json", *args])
    return result.exit_code, json.loads(result.output)


def _problems(work, text: str) -> list[tuple[int | None, str, str]]:
    (work / "execsql.conf").write_text(text)
    _code, data = _validate()
    return [(p["line"], p["severity"], p["message"]) for p in data["problems"]]


class TestFiles:
    def test_no_config_files(self, work):
        result = runner.invoke(app, ["config", "--validate"])
        assert result.exit_code == 0
        assert "No config files found." in result.output

    def test_clean_file(self, work):
        (work / "execsql.conf").write_text("[connect]\nserver = db.example\ndb_type = p\n")
        result = runner.invoke(app, ["config", "--validate"])
        assert result.exit_code == 0
        assert "No problems found (1 config file checked)." in result.output

    def test_script_directory_file_is_checked(self, work):
        sub = work / "sub"
        sub.mkdir()
        (sub / "execsql.conf").write_text("[connect]\ndb_type = q\n")
        (sub / "etl.sql").write_text("")
        assert _validate()[1]["files_checked"] == []
        code, data = _validate(str(sub / "etl.sql"))
        assert code == 1
        assert data["files_checked"] == [str(sub / "execsql.conf")]

    def test_config_option_file_is_checked(self, work):
        extra = work / "ci.conf"
        extra.write_text("[connect]\ndb_type = q\n")
        code, data = _validate("--config", str(extra))
        assert code == 1
        assert data["problems"][0]["file"] == str(extra)

    def test_chained_file_is_checked(self, work):
        chained = work / "shared.conf"
        chained.write_text("[connect]\ndb_type = q\n")
        (work / "execsql.conf").write_text(f"[config]\nconfig_file = {chained}\n")
        code, data = _validate()
        assert code == 1
        assert data["files_checked"] == [str(work / "execsql.conf"), str(chained)]
        assert data["problems"][0]["file"] == str(chained)

    def test_missing_chained_file_is_a_warning(self, work):
        problems = _problems(work, "[config]\nconfig_file = /no/such/place.conf\n")
        assert problems == [(2, "warning", "config_file = /no/such/place.conf: no such file; a run skips it")]

    @pytest.mark.skipif(sys.platform == "win32", reason="checks a non-Windows host")
    def test_another_platforms_chain_key_is_not_checked(self, work):
        assert _problems(work, "[config]\nwin_config_file = C:\\nowhere\\execsql.conf\n") == []

    def test_unset_interpolation_in_an_inactive_inherited_link_is_ignored(self, work):
        inactive_key = "macos_config_file" if sys.platform == "win32" else "win_config_file"
        config = work / "execsql.conf"
        config.write_text(f"[DEFAULT]\n{inactive_key} = %(missing)s\n[config]\n")
        conf = ConfigData(str(work), SubVarSet())

        code, data = _validate()

        assert code == 0
        assert data["files_checked"] == conf.files_read == [str(config)]
        assert data["problems"] == []

    def test_chain_does_not_see_its_own_file_variables(self, work):
        config = work / "execsql.conf"
        config.write_text(
            "[DEFAULT]\nconfig_file = !!target!!\n[config]\n"
            "[connect]\ndb_type = d\ndb = example\n"
            "[encoding]\ndatabase = invalid-codec\n"
            "[variables]\ntarget = alternate.conf\n",
        )
        (work / "alternate.conf").write_text("[connect]\ndb_type = l\n")
        conf = ConfigData(str(work), SubVarSet())

        code, data = _validate()
        result = runner.invoke(app, ["run", "-c", "select 1;"])

        assert code == result.exit_code == 1
        assert data["files_checked"] == conf.files_read == [str(config)]
        assert [p["line"] for p in data["problems"]] == [2, 8]
        assert "unsupported text encoding 'invalid-codec'" in data["problems"][1]["message"]
        assert isinstance(result.exception, ConfigError)
        assert "unsupported text encoding 'invalid-codec'" in str(result.exception)

    def test_chain_can_use_an_inherited_variable_from_an_earlier_file(self, work):
        config = work / "execsql.conf"
        config.write_text("[DEFAULT]\ntarget = selected.conf\n[variables]\n[config]\nconfig_file = bridge.conf\n")
        bridge = work / "bridge.conf"
        bridge.write_text("[config]\nconfig_file = !!target!!\n[variables]\ntarget = other.conf\n")
        (work / "selected.conf").write_text("[connect]\ndb_type = d\n[encoding]\ndatabase = invalid-codec\n")
        (work / "other.conf").write_text("[connect]\ndb_type = l\n")
        conf = ConfigData(str(work), SubVarSet())

        code, data = _validate()

        assert code == 1
        assert data["files_checked"] == conf.files_read == [str(config), "bridge.conf", "selected.conf"]
        (problem,) = data["problems"]
        assert problem["file"] == "selected.conf"
        assert problem["line"] == 4

    def test_chain_preserves_inherited_variable_definition_order(self, work):
        config = work / "execsql.conf"
        config.write_text("[DEFAULT]\nfirst = alpha\n[variables]\nsecond = beta\n[config]\nconfig_file = bridge.conf\n")
        bridge = work / "bridge.conf"
        bridge.write_text("[config]\nconfig_file = !!x_!!first!!_y!!-!!z_!!second!!_q!!.conf\n")
        selected = work / "!!x_alpha_y!!-!!z_!!second!!_q!!.conf"
        selected.write_text("[connect]\ndb_type = l\n")
        alternate = work / "!!x_!!first!!_y!!-!!z_beta_q!!.conf"
        alternate.write_text("[connect]\ndb_type = d\n[encoding]\ndatabase = utf8mb4\n")
        conf = ConfigData(str(work), SubVarSet())

        code, data = _validate()

        assert code == 0
        assert data["files_checked"] == conf.files_read == [str(config), bridge.name, selected.name]
        assert data["problems"] == []

    def test_line_numbers_ignore_unicode_separator_inside_a_value(self):
        text = "[variables]\n  message = first\u2028  output = second\n  other = value\n"

        assert _line_numbers(text) == ({"variables": 1}, {("variables", "message"): 2, ("variables", "other"): 3})


class TestUnknownNames:
    def test_misspelled_key(self, work):
        assert _problems(work, "[connect]\nsever = db.example\n") == [
            (2, "warning", "unknown key 'sever' in [connect]; did you mean 'server'?"),
        ]

    def test_unknown_key_without_a_near_match(self, work):
        assert _problems(work, "[connect]\nflavour = mint\n") == [
            (2, "warning", "unknown key 'flavour' in [connect]; a run ignores it"),
        ]

    def test_key_in_the_wrong_section(self, work):
        assert _problems(work, "[interface]\nscan_lines = 5\n") == [
            (2, "warning", "scan_lines belongs in [input], not [interface]"),
        ]

    def test_misspelled_section(self, work):
        assert _problems(work, "[conect]\nserver = a\n") == [
            (1, "warning", "unknown section [conect]; did you mean [connect]?"),
        ]

    def test_section_names_are_case_sensitive(self, work):
        """A run reads [connect]; [Connect] is silently ignored, so say so."""
        assert _problems(work, "[Connect]\nserver = a\n") == [
            (1, "warning", "unknown section [Connect]; did you mean [connect]?"),
        ]

    def test_free_form_sections_accept_any_key(self, work):
        assert _problems(work, "[variables]\nregion = west\n") == []

    def test_warnings_alone_exit_zero(self, work):
        (work / "execsql.conf").write_text("[connect]\nsever = a\n")
        assert _validate()[0] == 0


class TestValues:
    def test_invalid_value(self, work):
        assert _problems(work, "[connect]\nserver = a\ndb_type = q\n") == [
            (3, "error", "db_type = q: Invalid database type: q"),
        ]

    def test_a_password_is_never_printed(self, work):
        secret = "s3cr3t-not-base64!!"
        (work / "execsql.conf").write_text(f"[email]\nenc_password = {secret}\n")
        for fmt in ("text", "json"):
            result = runner.invoke(app, ["config", "--validate", "--output-format", fmt])
            assert result.exit_code == 1
            assert secret not in result.output
            assert "enc_password = ***" in result.output

    def test_every_error_is_reported_not_just_the_first(self, work):
        problems = _problems(work, "[connect]\ndb_type = q\nport = abc\n[interface]\ngui_level = 9\n")
        assert [(line, severity) for line, severity, _ in problems] == [(2, "error"), (3, "error"), (5, "error")]

    def test_missing_required_include(self, work):
        missing = work / "no" / "such" / "file.sql"
        problems = _problems(work, f"[include_required]\n1 = {missing}\n")
        # A run resolves the path, so the message names the resolved file
        # (on Windows, with a drive letter).
        assert problems == [
            (2, "error", f"1 = {missing}: Required include file {missing.resolve()} does not exist."),
        ]

    def test_include_keys_must_be_numbers(self, work):
        (work / "a.sql").write_text("")
        problems = _problems(work, f"[include_optional]\nfirst = {work / 'a.sql'}\n")
        assert problems == [
            (2, "error", f"first = {work / 'a.sql'}: keys in [include_optional] must be numbers, not 'first'"),
        ]

    def test_invalid_variable_name(self, work):
        problems = _problems(work, "[variables]\nbad name = 1\n")
        assert [(line, severity) for line, severity, _ in problems] == [(2, "error")]

    def test_unknown_lint_rule_code(self, work):
        assert _problems(work, "[lint]\nignore = V002, Z9\n") == [
            (2, "error", "ignore = V002, Z9: unknown rule code or prefix: 'Z9'"),
        ]

    def test_format_indent_must_be_a_number(self, work):
        assert _problems(work, "[format]\nindent = two\n") == [
            (2, "error", "indent = two: Invalid argument for indent."),
        ]

    def test_invalid_inherited_file_encoding_names_the_default_line(self, work):
        problems = _problems(work, "[DEFAULT]\n  output = utf-8-bogus\n[encoding]\n")
        assert len(problems) == 1
        line, severity, message = problems[0]
        assert (line, severity) == (2, "error")
        assert "[encoding] output has an unsupported text encoding" in message

    def test_file_encoding_overrides_invalid_default(self, work):
        assert _problems(work, "[DEFAULT]\noutput = utf-8-bogus\n[encoding]\noutput = utf-8\n") == []

    def test_file_encoding_uses_the_effective_config_value(self, work):
        config = work / "execsql.conf"
        config.write_text("[encoding]\noutput = invalid-codec\n")
        override = work / "override.conf"
        override.write_text("[encoding]\noutput = utf-8\n")

        code, data = _validate("--config", str(override))

        assert code == 0
        assert data["problems"] == []

    @pytest.mark.parametrize(("db_type", "fails"), [("D", True), ("m", False)])
    def test_database_encoding_uses_the_effective_backend(self, work, db_type, fails):
        (work / "execsql.conf").write_text("[encoding]\n  database = utf8mb4\n")
        override = work / "override.conf"
        override.write_text(f"[connect]\n  db_type = {db_type}\n")

        result, data = _validate("--config", str(override))

        if fails:
            assert result == 1
            (problem,) = data["problems"]
            assert problem["file"] == str(work / "execsql.conf")
            assert problem["line"] == 2
            assert "unsupported text encoding 'utf8mb4'" in problem["message"]
        else:
            assert result == 0
            assert data["problems"] == []

    @pytest.mark.skipif(sys.platform not in ("linux", "darwin", "win32"), reason="No platform-specific config key")
    @pytest.mark.parametrize("inherit_general_file", [False, True])
    def test_database_encoding_follows_config_chain_precedence(self, work, inherit_general_file):
        platform_key = {"linux": "linux", "darwin": "macos", "win32": "win"}[sys.platform]
        general_link = "config_file = general.conf\n"
        platform_link = f"[config]\n{platform_key}_config_file = platform.conf\n"
        links = "[DEFAULT]\n" + general_link + platform_link if inherit_general_file else platform_link + general_link
        (work / "execsql.conf").write_text(links + "[encoding]\ndatabase = utf8mb4\n")
        (work / "general.conf").write_text("[connect]\ndb_type = m\n")
        (work / "platform.conf").write_text("[connect]\ndb_type = d\n")

        conf = ConfigData(str(work), SubVarSet())
        result, data = _validate()

        assert conf.db_type == "m"
        assert result == 0
        assert data["files_checked"] == conf.files_read
        assert data["problems"] == []

    def test_bare_percent(self, work):
        assert _problems(work, "[connect]\nserver = 50%\n") == [(2, "error", "server: a literal % must be written %%")]

    def test_escaped_percent_is_fine(self, work):
        assert _problems(work, "[connect]\nserver = 50%%\n") == []

    @pytest.mark.parametrize(
        ("section", "key", "value"),
        [
            ("connect", "db_type", "p"),
            ("connect", "db_type", "q"),
            ("connect", "port", "5432"),
            ("connect", "port", "abc"),
            ("connect", "new_db", "yes"),
            ("connect", "new_db", "maybe"),
            ("interface", "gui_level", "2"),
            ("interface", "gui_level", "9"),
            ("interface", "gui_framework", "textual"),
            ("interface", "gui_framework", "qt"),
            ("config", "dao_flush_delay_secs", "10"),
            ("config", "dao_flush_delay_secs", "1"),
            ("email", "email_format", "html"),
            ("email", "email_format", "rtf"),
            ("encoding", "script", "latin1"),
        ],
    )
    def test_validation_agrees_with_a_run(self, work, section, key, value):
        """--validate reports an error exactly when loading the config for a run fails."""
        (work / "execsql.conf").write_text(f"[{section}]\n{key} = {value}\n")
        try:
            ConfigData(str(work), SubVarSet())
        except ConfigError:
            run_fails = True
        else:
            run_fails = False
        _files, problems = validate_config(str(work), SubVarSet())
        assert any(p.severity == "error" for p in problems) is run_fails


class TestUnreadableFiles:
    def test_no_section_header(self, work):
        assert _problems(work, "server = a\n") == [
            (1, "error", "a section header such as [connect] must come before the first option"),
        ]

    def test_duplicate_key(self, work):
        assert _problems(work, "[connect]\nserver = a\nserver = b\n") == [
            (3, "error", "server is set twice in [connect]"),
        ]

    def test_duplicate_section(self, work):
        assert _problems(work, "[connect]\nserver = a\n[connect]\nport = 1\n") == [
            (3, "error", "[connect] appears twice"),
        ]


class TestCommand:
    def test_text_output(self, work):
        (work / "execsql.conf").write_text("[connect]\nsever = a\ndb_type = q\n")
        result = runner.invoke(app, ["config", "--validate"])
        assert result.exit_code == 1
        out = " ".join(result.output.split())
        assert "2 warning unknown key 'sever' in [connect]; did you mean 'server'?" in out
        assert "3 error db_type = q: Invalid database type: q" in out
        assert "Found 2 problems in 1 file: 1 error, 1 warning (1 config file checked)" in out

    def test_json_shape(self, work):
        (work / "execsql.conf").write_text("[connect]\nsever = a\n")
        _code, data = _validate()
        assert data == {
            "files_checked": [str(work / "execsql.conf")],
            "problems": [
                {
                    "file": str(work / "execsql.conf"),
                    "line": 2,
                    "severity": "warning",
                    "message": "unknown key 'sever' in [connect]; did you mean 'server'?",
                },
            ],
        }

    def test_init_and_validate_cannot_be_combined(self):
        assert runner.invoke(app, ["config", "--init", "--validate"]).exit_code == 2


def test_known_options_cover_every_registered_key():
    known = known_options()
    for section, key, _attr in ConfigData._option_keys:
        assert key in known[section]
    assert {"config_file", "linux_config_file", "macos_config_file", "win_config_file"} <= known["config"]


class TestRunErrors:
    """A run stops at the first bad file entry; the error names the file and the line where known."""

    def test_invalid_value_names_the_file(self, work):
        from execsql.exceptions import ConfigFileError

        (work / "execsql.conf").write_text("[connect]\ndb_type = q\n")
        with pytest.raises(ConfigFileError, match=r"execsql\.conf: Invalid database type: q"):
            ConfigData(str(work), SubVarSet())

    def test_duplicate_key_names_file_and_line(self, work):
        from execsql.exceptions import ConfigFileError

        (work / "execsql.conf").write_text("[connect]\nserver = a\nserver = b\n")
        with pytest.raises(ConfigFileError, match=r"execsql\.conf, line 3: server is set twice in \[connect\]"):
            ConfigData(str(work), SubVarSet())

    def test_bare_percent_names_the_key(self, work):
        from execsql.exceptions import ConfigFileError

        (work / "execsql.conf").write_text("[connect]\nserver = 50%\n")
        with pytest.raises(ConfigFileError, match="server: a literal % must be written %%"):
            ConfigData(str(work), SubVarSet())

    def test_is_still_a_config_error(self, work):
        (work / "execsql.conf").write_text("[connect]\ndb_type = q\n")
        with pytest.raises(ConfigError):
            ConfigData(str(work), SubVarSet())
