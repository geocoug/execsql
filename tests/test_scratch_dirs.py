"""Managed scratch directories through the CLI and Python API."""

from pathlib import Path
import subprocess
import sys

import pytest
from typer.testing import CliRunner

from execsql import run
from execsql.cli import app


def test_each_tempdir_is_unique_and_cleaned_when_api_returns():
    caller_dir = Path.cwd()
    result = run(
        sql="""\
CREATE VIEW fixtures AS SELECT 1 AS n;
-- !x! SUB_TEMPDIR first
-- !x! SUB_TEMPDIR second
-- !x! EXPORT fixtures TO "!!first!!!!$PATHSEP!!rows.csv" AS CSV
-- !x! IMPORT TO NEW scratch_rows FROM "!!first!!!!$PATHSEP!!rows.csv"
-- !x! ASSERT HASROWS(scratch_rows)
-- !x! CD "!!first!!"
""",
        dsn="sqlite:///:memory:",
    )
    result.raise_on_error()

    first = Path(result.variables["first"])
    second = Path(result.variables["second"])
    assert first.is_absolute() and second.is_absolute()
    assert first != second
    assert Path.cwd() == caller_dir
    assert not first.exists() and not second.exists()


@pytest.mark.parametrize("halt", [False, True])
def test_cli_cleans_output_root_scratch_after_exit(tmp_path, halt):
    root = tmp_path / "new export root"
    script = tmp_path / "scratch.sql"
    script.write_text(
        "CREATE VIEW fixtures AS SELECT 1 AS n;\n"
        "-- !x! SUB_TEMPDIR scratch\n"
        '-- !x! EXPORT fixtures TO "!!scratch!!!!$PATHSEP!!rows.csv" AS CSV\n'
        '-- !x! IMPORT TO NEW scratch_rows FROM "!!scratch!!!!$PATHSEP!!rows.csv"\n'
        "-- !x! ASSERT HASROWS(scratch_rows)\n"
        "-- !x! EXPORT fixtures TO keep.csv AS CSV\n"
        '-- !x! CD "!!scratch!!"\n' + ("-- !x! HALT EXIT_STATUS 1\n" if halt else ""),
        encoding="utf-8",
    )
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "execsql",
            "run",
            str(script),
            "--new-db",
            "scratch.db",
            "--output-dir",
            str(root),
            "-d",
            "y",
        ],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert result.returncode == int(halt), result.stderr
    assert sorted(path.name for path in root.iterdir()) == ["keep.csv"]


def test_repeated_cli_invocations_clean_scratch_before_return(tmp_path, monkeypatch):
    caller = tmp_path / "caller"
    caller.mkdir()
    monkeypatch.chdir(caller)
    runner = CliRunner()

    for index, exit_status in enumerate((0, 1)):
        root = tmp_path / f"output-{index}"
        root.mkdir()
        script = tmp_path / f"run-{index}.sql"
        script.write_text(
            f'-- !x! SUB_TEMPDIR scratch\n-- !x! CD "!!scratch!!"\n-- !x! HALT EXIT_STATUS {exit_status}\n',
            encoding="utf-8",
        )
        result = runner.invoke(
            app,
            ["run", str(script), "--new-db", str(tmp_path / f"db-{index}.sqlite"), "--output-dir", str(root)],
        )
        assert result.exit_code == exit_status, result.output
        assert Path.cwd() == caller.resolve()
        assert list(root.iterdir()) == []
