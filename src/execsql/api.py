"""Public Python API for execsql.

Provides :func:`run` — the single entry point for executing SQL scripts
programmatically from Python code (notebooks, pipelines, applications).

Usage::

    from execsql import run

    # Execute a script file against SQLite
    result = run(script="pipeline.sql", dsn="sqlite:///my.db")
    print(result.success, result.commands_run)

    # Execute inline SQL
    result = run(sql="CREATE TABLE t (id INT); INSERT INTO t VALUES (1);",
                 dsn="sqlite:///my.db")

    # With substitution variables (referenced as !!$SCHEMA!! and !!$DATE!!)
    result = run(script="etl.sql",
                 dsn="postgresql://user:pass@host/db",
                 variables={"SCHEMA": "public", "DATE": "2026-01-01"})

    # Error handling
    result = run(sql="SELECT * FROM nonexistent;", dsn="sqlite:///my.db")
    if not result.success:
        for err in result.errors:
            print(f"{err.source}:{err.line}: {err.message}")
"""

from __future__ import annotations

import dataclasses
import datetime
import io
import os
import time
from pathlib import Path
from typing import Any, cast

from execsql.cli.dsn import _parse_connection_string
from execsql.config import DEFAULT_IMPORT_MAX_FIELD_CHARS, ConfigData, StatObj, WriteHooks
from execsql.exceptions import ErrInfo, ScriptExit, ScriptParseError
from execsql.state import RuntimeContext, active_context

__all__ = ["run", "ScriptResult", "ScriptError"]


# ---------------------------------------------------------------------------
# Result types
# ---------------------------------------------------------------------------


@dataclasses.dataclass(frozen=True)
class ScriptError:
    """A single error encountered during script execution.

    Attributes:
        message: Human-readable error description.
        source: Script file path or ``"<inline>"`` for an error in the
            script; ``"<config>"``, ``"<connect>"`` or ``"<output>"`` for a
            config file, connection or output file that failed.
        line: Source line number, or ``None`` if unknown.
        sql: The SQL statement that caused the error, if applicable.
    """

    message: str
    source: str = "<unknown>"
    line: int | None = None
    sql: str | None = None


@dataclasses.dataclass(frozen=True)
class ScriptResult:
    """Result of a script execution via :func:`run`.

    Attributes:
        success: ``True`` if execution completed without errors.
        commands_run: Number of attempted SQL and metacommand/control nodes,
            including a node that fails, halts or is interrupted.
        elapsed: Wall-clock execution time in seconds.
        errors: List of errors encountered (empty on success).
        variables: Final state of substitution variables, keyed by
            lower-case name without any sigil. Includes user-defined
            variables (no prefix) and system variables (the leading ``$`` is
            stripped, so ``$DATE_TAG`` appears as ``"date_tag"``). Environment (``&``),
            column-data (``@``), script-local (``~``), and script-parameter
            (``#``) variables are excluded.
    """

    success: bool
    commands_run: int
    elapsed: float
    errors: list[ScriptError]
    variables: dict[str, str]

    def raise_on_error(self) -> None:
        """Raise :class:`ExecSqlError` if the script failed.

        Convenience for callers who prefer exceptions over checking
        :attr:`success`.
        """
        if not self.success:
            msgs = "; ".join(e.message for e in self.errors[:3])
            if len(self.errors) > 3:
                msgs += f" (and {len(self.errors) - 3} more)"
            raise ExecSqlError(msgs, result=self)


class ExecSqlError(Exception):
    """Raised by :meth:`ScriptResult.raise_on_error` when a script fails.

    Note:
        This is a separate class from :class:`execsql.exceptions.ExecSqlError`,
        which is the internal base of the in-process exception hierarchy
        (``ErrInfo``, ``ConfigError``, etc.). The library API never
        propagates those — internal exceptions are caught and converted
        to :class:`ScriptError` entries on the returned :class:`ScriptResult`.
        Only ``raise_on_error()`` raises this public exception.

    Attributes:
        result: The :class:`ScriptResult` that triggered the raise. The
            full error list is available on ``result.errors``.
    """

    def __init__(self, message: str, result: ScriptResult) -> None:
        super().__init__(message)
        self.result = result


# ---------------------------------------------------------------------------
# Minimal config for library use (skips config file search)
# ---------------------------------------------------------------------------


class _LibraryConfig:
    """Lightweight configuration for :func:`run` that skips INI file search.

    Provides the same attribute interface as :class:`ConfigData` but only
    sets the defaults needed for script execution.  No filesystem I/O at
    construction time.
    """

    def __init__(self, **overrides: Any) -> None:
        # Connection (overridden by run())
        self.db_type = "l"
        self.server: str | None = None
        self.port: int | None = None
        self.db: str | None = None
        self.db_file: str | None = None
        self.username: str | None = None
        self.passwd_prompt = False
        self.use_keyring = False
        self.new_db = False
        self.access_username: str | None = None

        # Encoding
        self.script_encoding = "utf-8"
        self.output_encoding = "utf-8"
        self.import_encoding = "utf-8"
        self.db_encoding: str | None = None
        self.enc_err_disposition: str | None = None

        # Runtime
        self.user_logfile = False
        self.gui_level = 0
        self.gui_framework = "tkinter"
        self.gui_wait_on_exit = False
        self.gui_wait_on_error_halt = False
        self.write_warnings = False
        self.make_export_dirs = False
        self.tee_write_log = False
        self.log_sql = False
        self.log_datavars = False
        self.show_progress = False
        self.max_log_size_mb = 0
        self.system_cmd_timeout = 0.0

        # Data handling
        self.boolean_int = True
        self.boolean_words = False
        self.empty_strings = True
        self.exact_decimals = False
        self.only_strings = False
        self.empty_rows = True
        self.del_empty_cols = False
        self.create_col_hdrs = False
        self.trim_col_hdrs = "none"
        self.clean_col_hdrs = False
        self.fold_col_hdrs = "no"
        self.dedup_col_hdrs = False
        self.trim_strings = False
        self.replace_newlines = False
        self.scan_lines = 100
        self.import_buffer = 32 * 1024
        self.import_max_field_chars = DEFAULT_IMPORT_MAX_FIELD_CHARS
        self.import_common_cols_only = False
        self.import_row_buffer = 1000
        self.import_progress_interval = 0
        self.export_row_buffer = 1000
        self.max_int = 2147483647
        self.quote_all_text = False
        self.hdf5_text_len = 1000
        self.outfile_open_timeout = 600
        self.zip_buffer_mb = 10
        self.dao_flush_delay_secs = 5.0
        self.access_use_numeric = False

        # Output
        self.write_prefix: str | None = None
        self.write_suffix: str | None = None
        self.css_file: str | None = None
        self.css_styles: str | None = None
        self.template_processor: str | None = None
        self.gui_console_height = 25
        self.gui_console_width = 100

        # Email (needed by ON ERROR_HALT EMAIL handlers)
        self.smtp_host: str | None = None
        self.smtp_port: int | None = None
        self.smtp_username: str | None = None
        self.smtp_password: str | None = None
        self.smtp_ssl = False
        self.smtp_tls = False
        self.smtp_verify_certificate = True
        self.smtp_ca_file: str | None = None
        self.email_format = "plain"
        self.email_css: str | None = None

        # Default capabilities when no configuration file is supplied.
        self.allow_system_cmd = True
        self.allow_rm_file = True
        self.allow_serve = True

        # Includes
        self.include_req: list = []
        self.include_opt: list = []

        # Config file tracking (for compatibility)
        self.files_read: list = []

        # Apply overrides
        for k, v in overrides.items():
            setattr(self, k, v)


# ---------------------------------------------------------------------------
# Database connection from DSN
# ---------------------------------------------------------------------------


def _connect_from_dsn(
    dsn: str,
    new_db: bool = False,
    *,
    prompt_password: bool = True,
    encoding: str | None = None,
) -> Any:
    """Create a database connection from a DSN URL string.

    Returns a :class:`~execsql.db.base.Database` subclass instance.
    With *prompt_password* false, use supplied or driver credentials without
    interactive password/keyring lookup.
    """
    from execsql.db.factory import (
        db_Access,
        db_Dsn,
        db_DuckDB,
        db_Firebird,
        db_MySQL,
        db_Oracle,
        db_Postgres,
        db_SQLite,
        db_SqlServer,
    )

    encoding_options: dict[str, Any] = {"encoding": encoding} if encoding is not None else {}
    params = _parse_connection_string(dsn)
    db_type = params["db_type"]
    server = params["server"]
    db_name = params["db"]
    db_file = params["db_file"]
    user = params["user"]
    password = params["password"]
    port = params["port"]

    if db_type == "l":
        file = db_file or ":memory:"
        # In-memory databases are always "new"
        return db_SQLite(file, new_db=new_db or file == ":memory:", **encoding_options)
    elif db_type == "k":
        file = db_file or ":memory:"
        return db_DuckDB(file, new_db=new_db or file == ":memory:", **encoding_options)
    elif db_type == "p":
        return db_Postgres(
            server or "localhost",
            db_name,
            user=user,
            pw_needed=prompt_password,
            password=password,
            **encoding_options,
            port=port or 5432,
            new_db=new_db,
        )
    elif db_type == "m":
        return db_MySQL(
            server or "localhost",
            db_name,
            user=user,
            pw_needed=prompt_password,
            password=password,
            **encoding_options,
            port=port or 3306,
        )
    elif db_type == "s":
        return db_SqlServer(
            server or "localhost",
            db_name,
            user=user,
            pw_needed=prompt_password,
            password=password,
            **encoding_options,
            port=port,
            trust_server_certificate=params["trust_server_certificate"],
        )
    elif db_type == "o":
        return db_Oracle(
            server or "localhost",
            db_name,
            user=user,
            pw_needed=prompt_password,
            password=password,
            **encoding_options,
            port=port or 1521,
        )
    elif db_type == "f":
        return db_Firebird(
            server or "localhost",
            db_name or db_file,
            user=user,
            pw_needed=prompt_password,
            password=password,
            **encoding_options,
            port=port or 3050,
        )
    elif db_type == "a":
        return db_Access(db_file, **encoding_options)
    elif db_type == "d":
        return db_Dsn(db_name, user=user, password=password, **encoding_options)
    else:
        raise ValueError(f"Unsupported database type: {db_type!r}")


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def run(
    script: str | Path | None = None,
    *,
    sql: str | None = None,
    dsn: str | None = None,
    connection: Any = None,
    variables: dict[str, str] | None = None,
    config_file: str | Path | None = None,
    encoding: str = "utf-8",
    halt_on_error: bool = True,
    new_db: bool = False,
    allow_system_cmd: bool | None = None,
    allow_rm_file: bool | None = None,
    allow_serve: bool | None = None,
) -> ScriptResult:
    """Execute a SQL script and return the result.

    Exactly one of *script* or *sql* must be provided.  Exactly one of
    *dsn* or *connection* must be provided.

    Args:
        script: Path to a ``.sql`` script file.
        sql: Inline SQL/metacommand string to execute.
        dsn: Database connection URL (e.g. ``"sqlite:///my.db"``,
            ``"postgresql://user:pass@host/db"``).
        connection: A pre-existing :class:`~execsql.db.base.Database`
            instance.  ``run()`` will NOT close this connection on exit.
            Connections opened by the script with CONNECT are run-owned:
            their pending work is rolled back and they are closed on exit,
            including under AUTOCOMMIT OFF. Commit their work in the script
            before it ends if it must be kept.
            What an interrupted SQL statement, metacommand or ``END BATCH``
            did is rolled back before the interrupt is re-raised: an SQL
            statement rolls back its connection's open transaction, and a
            metacommand everything not yet committed on each connection
            with autocommit on (under AUTOCOMMIT OFF, a metacommand's writes
            stay with what the script holds).  An interrupt that ends the run
            also rolls back everything else not yet committed on each
            connection with autocommit on.  Work the database had already
            committed when the interrupt arrived stays committed.  A
            ``SystemExit`` from a signal handler is rolled back the same way,
            and the run returns a failed result.
        variables: Substitution variables as ``{"NAME": "value"}``.
            Keys without a ``$`` prefix get one added automatically, so
            ``{"SCHEMA": "public"}`` is referenced as ``!!$SCHEMA!!``.
        config_file: Optional execsql configuration file to load. Configured
            variables and startup includes apply before the main script runs.
        encoding: Script file encoding (default ``"utf-8"``).
        halt_on_error: If ``True`` (default), stop on the first SQL
            error.  If ``False``, capture errors and continue.
        new_db: If ``True``, create the database if it does not exist
            (SQLite, PostgreSQL, DuckDB).
        allow_system_cmd: If ``False``, the SYSTEM_CMD metacommand is
            disabled and will raise an error if encountered. Matches the
            ``--no-system-cmd`` CLI flag and the ``allow_system_cmd``
            config option. None (default) inherits the configured value,
            or True without a config file; explicit True overrides a restriction.
        allow_rm_file: If ``False``, the RM_FILE metacommand is disabled
            and will raise an error if encountered. Matches the
            ``--no-rm-file`` CLI flag and the ``allow_rm_file`` config
            option. None (default) inherits the configured value;
            an explicit boolean overrides it.
        allow_serve: If ``False``, the SERVE metacommand is disabled and
            will raise an error if encountered. Matches the ``--no-serve``
            CLI flag and the ``allow_serve`` config option. None (default)
            inherits the configured value; an explicit boolean overrides it.

    Returns:
        A :class:`ScriptResult` with execution outcome, timing, errors,
        and final variable state.  A script that cannot be read, a bad
        *config_file*, and a *dsn* that cannot be parsed or opened all
        return ``success=False`` rather than raising. A blocked background
        output writer adds an error with source ``<output>`` and is abandoned
        at its flush deadline. Its current I/O may finish later; queued
        output is discarded and no further opens or writes are started.

    Raises:
        ValueError: If the argument combination is invalid (e.g. both
            *script* and *sql* provided, or neither *dsn* nor *connection*).
        ExecSqlError: Only if the caller explicitly calls
            :meth:`ScriptResult.raise_on_error`.
    """
    # ------------------------------------------------------------------
    # Validate arguments
    # ------------------------------------------------------------------
    if script is not None and sql is not None:
        raise ValueError("Provide either 'script' or 'sql', not both.")
    if script is None and sql is None:
        raise ValueError("Either 'script' or 'sql' must be provided.")
    if dsn is not None and connection is not None:
        raise ValueError("Provide either 'dsn' or 'connection', not both.")
    if dsn is None and connection is None:
        raise ValueError("Either 'dsn' or 'connection' must be provided.")

    # ------------------------------------------------------------------
    # Parse the script into an AST
    # ------------------------------------------------------------------
    from execsql.script.parser import parse_script, parse_string

    try:
        if script is not None:
            tree = parse_script(str(script), encoding=encoding)
        else:
            assert sql is not None
            tree = parse_string(sql, source_name="<inline>")
    except (ErrInfo, OSError) as exc:
        return _failed(
            _error_text(exc),
            exc.source if isinstance(exc, ScriptParseError) else (str(script) if script else "<inline>"),
            exc.line if isinstance(exc, ScriptParseError) else None,
        )

    # ------------------------------------------------------------------
    # Build an isolated RuntimeContext
    # ------------------------------------------------------------------
    ctx = RuntimeContext()

    # Substitution variables
    from execsql.script.variables import SubVarSet

    subvars = SubVarSet()

    # Seed essential built-in variables
    dt_now = datetime.datetime.now()
    subvars.add_substitution("$SCRIPT_START_TIME", dt_now.strftime("%Y-%m-%d %H:%M"))
    subvars.add_substitution("$DATE_TAG", dt_now.strftime("%Y%m%d"))
    subvars.add_substitution("$DATETIME_TAG", dt_now.strftime("%Y%m%d_%H%M"))
    subvars.add_substitution("$LAST_SQL", "")
    subvars.add_substitution("$LAST_ERROR", "")
    subvars.add_substitution("$ERROR_MESSAGE", "")
    subvars.add_substitution("$LAST_ROWCOUNT", None)
    subvars.add_substitution("$PATHSEP", os.sep)
    subvars.add_substitution("$STARTING_PATH", os.getcwd() + os.sep)
    import platform

    subvars.add_substitution("$HOSTNAME", platform.node())

    # Configuration
    conf: Any
    if config_file is not None:
        # Load a real ConfigData with the explicit config file
        if not Path(config_file).is_file():
            return _failed(f"Config file {str(config_file)!r} does not exist.", "<config>")
        script_dir = str(Path(script).resolve().parent) if script else os.getcwd()
        try:
            conf = ConfigData(script_dir, subvars, config_file=str(config_file))
            conf.validate_file_encoding("import")
            conf.validate_file_encoding("output")
        except Exception as exc:
            return _failed(_error_text(exc), "<config>")
        conf.script_encoding = encoding
    else:
        conf = _LibraryConfig(script_encoding=encoding)

    # User-supplied variables
    if variables:
        for name, value in variables.items():
            key = name if name.startswith("$") else f"${name}"
            subvars.add_substitution(key, str(value))

    # ------------------------------------------------------------------
    # Initialize state
    # ------------------------------------------------------------------
    from execsql.metacommands import DISPATCH_TABLE
    from execsql.metacommands.conditions import CONDITIONAL_TABLE

    ctx.subvars = subvars
    ctx.status = StatObj()
    ctx.status.halt_on_err = halt_on_error
    if allow_system_cmd is not None:
        conf.allow_system_cmd = allow_system_cmd
    if allow_rm_file is not None:
        conf.allow_rm_file = allow_rm_file
    if allow_serve is not None:
        conf.allow_serve = allow_serve
    ctx.conf = conf

    from execsql.script.preparation import prepare_script

    tree = prepare_script(tree, conf.include_req, conf.include_opt)

    # Route WRITE output through run-local buffers.
    stdout_buf = io.StringIO()
    stderr_buf = io.StringIO()
    ctx.output = WriteHooks(stdout_buf.write, stderr_buf.write)

    # No log file for library use
    ctx.exec_log = cast(Any, _NoOpLogger())

    with active_context(ctx):
        # Initialize singletons (CounterVars, Timer, DatabasePool, BatchLevels, etc.)
        from execsql.state import initialize

        initialize(conf, DISPATCH_TABLE, CONDITIONAL_TABLE)

        # ------------------------------------------------------------------
        # Connect to database
        # ------------------------------------------------------------------
        owns_connection = connection is None
        # Everything from here on runs inside try/finally so an owned
        # connection is closed and temp files removed however run() exits,
        # including KeyboardInterrupt in a notebook.
        try:
            if dsn is not None:
                try:
                    db = _connect_from_dsn(dsn, new_db=new_db)
                except Exception as exc:
                    return _failed(_error_text(exc), "<connect>")
            else:
                db = connection

            assert db is not None
            assert ctx.dbs is not None
            ctx.dbs.add("initial", db)
            ctx.subvars.add_substitution("$CURRENT_DBMS", db.type.dbms_id)
            ctx.subvars.add_substitution("$CURRENT_DATABASE", db.name())
            ctx.subvars.add_substitution("$SYSTEM_CMD_EXIT_STATUS", "0")

            # ------------------------------------------------------------------
            # Execute
            # ------------------------------------------------------------------
            from execsql.script.executor import _roll_back_after_interrupt, execute

            errors: list[ScriptError] = []
            t0 = time.perf_counter()

            # WRITE ... TO <file> and TEE hand their output to a FileWriter, and
            # fileio drops every write when none is running.  This run gets its
            # own, so concurrent runs never share files or a halt.
            _start_filewriter(ctx, conf)

            try:
                execute(tree, ctx=ctx)
            except SystemExit as exc:
                # exit_now() raises ScriptExit; any other SystemExit (a signal
                # handler's) interrupted the run.  Either is reported as an error.
                if not isinstance(exc, ScriptExit):
                    _roll_back_after_interrupt(ctx)
                _capture_errors(ctx, errors, exc.code, interrupted=not isinstance(exc, ScriptExit))
            except ErrInfo as exc:
                errors.append(
                    ScriptError(
                        message=exc.errmsg(),
                        source=_last_source(ctx, exc),
                        line=_last_line(ctx, exc),
                        sql=getattr(exc, "command_text", None),
                    ),
                )
            except Exception as exc:
                errors.append(ScriptError(message=str(exc), source="<runtime>"))
            except BaseException:
                _roll_back_after_interrupt(ctx)
                raise

            # Execution errors are captured before error-halt handlers run.
            # Unreported termination and output errors above happened last.
            if ctx.status is not None:
                errors[:0] = [
                    ScriptError(message=err_msg, source=err_source, line=err_line, sql=err_cmd)
                    for err_source, err_line, err_cmd, err_msg in ctx.status.error_history
                ]

            elapsed = time.perf_counter() - t0

            # Flush and close every file the script wrote, so the caller can read
            # them the moment run() returns.  Output to a file that could not be
            # opened is reported as an error. A blocked writer is abandoned;
            # healthy writers are stopped below.
            from execsql.utils.fileio import filewriter_close_all_after_write

            try:
                filewriter_close_all_after_write()
            except ErrInfo as exc:
                if ctx.halt_output_error is not exc:
                    errors.append(ScriptError(message=exc.errmsg(), source="<output>"))
            except Exception:
                pass  # Best-effort: a failed flush must not mask a script error.

            # ------------------------------------------------------------------
            # Collect results
            # ------------------------------------------------------------------
            final_vars = {}
            if ctx.subvars is not None:
                for name, value in ctx.subvars.substitutions:
                    # Include user vars and $-prefixed system vars
                    # Skip environment (&), column (@), local (~), parameter (#) vars
                    if not name or name[0] in ("&", "@", "~", "#"):
                        continue
                    key = name.lstrip("$")
                    final_vars[key] = str(value) if value is not None else ""
        finally:
            if ctx.filewriter is not None:
                from execsql.utils.fileio import filewriter_end

                filewriter_end(ctx.filewriter)
            if ctx.dbs is not None:
                try:
                    if owns_connection:
                        ctx.dbs.closeall()
                    else:
                        ctx.dbs.closeall(except_db=connection)
                except Exception:
                    pass
            if ctx.cd_from is not None:  # the script ran CD: the caller's directory is theirs
                try:
                    os.chdir(ctx.cd_from)
                except OSError:
                    pass  # it no longer exists
            if ctx.tempfiles is not None:
                ctx.tempfiles.remove_all()

    return ScriptResult(
        success=len(errors) == 0,
        commands_run=ctx.cmds_run,
        elapsed=elapsed,
        errors=errors,
        variables=final_vars,
    )


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def _start_filewriter(ctx: RuntimeContext, conf: Any) -> None:
    """Give this run its own FileWriter thread, held on *ctx*.

    ``WRITE ... TO <file>`` and ``TEE`` hand their output to the active run's
    writer, and every entry point in :mod:`execsql.utils.fileio` drops the
    write when none is running.  A writer per run keeps concurrent runs from
    sharing open files or reply queues, and a halt in one run (which stops
    its writer) from discarding another run's output. Healthy writers stop
    before run() returns; a blocked daemon is abandoned with an output error.
    """
    from execsql.utils.fileio import FileWriter

    ctx.filewriter = FileWriter(
        file_encoding=conf.output_encoding,
        open_timeout=getattr(conf, "outfile_open_timeout", 10),
    )
    ctx.filewriter.start()


def _capture_errors(
    ctx: RuntimeContext,
    errors: list[ScriptError],
    exit_code: Any,
    *,
    interrupted: bool = False,
) -> None:
    """Record termination and lost output not already captured in error history.

    ``exit_now()`` snapshots execution errors before handlers run. An explicit
    HALT or an external SystemExit still needs its own termination diagnostic.
    """
    err = None if interrupted else ctx.halt_error
    if err is None and interrupted:
        msg = "Script interrupted by SystemExit" + (
            f" with exit status {exit_code}." if type(exit_code) is int else "."
        )
    elif err is None:
        msg = f"Script halted by HALT with exit status {exit_code}."
    else:
        msg = err.errmsg()
    sql = None
    lc = ctx.last_command
    if err is not None and lc is not None and lc.command_type == "sql" and ctx.subvars is not None:
        sql = ctx.subvars.varvalue("$LAST_ERROR") or None
    successful_halt = not interrupted and err is None and exit_code == 0
    if not successful_halt and (err is None or ctx.status is None or ctx.status.last_halting_error_id != id(err)):
        errors.append(
            ScriptError(
                message=msg,
                source=_last_source(ctx, err),
                line=_last_line(ctx, err),
                sql=sql,
            ),
        )
    if ctx.halt_output_error is not None:
        errors.append(ScriptError(message=ctx.halt_output_error.errmsg(), source="<output>"))


def _failed(message: str, source: str, line: int | None = None) -> ScriptResult:
    """A result for a run that failed before any of the script ran."""
    return ScriptResult(
        success=False,
        commands_run=0,
        elapsed=0.0,
        errors=[ScriptError(message=message, source=source, line=line)],
        variables={},
    )


def _error_text(exc: BaseException) -> str:
    """The message of *exc*: the full text for an :class:`ErrInfo`, else ``str()``."""
    return exc.errmsg() if isinstance(exc, ErrInfo) else str(exc)


def _last_source(ctx: RuntimeContext, err: ErrInfo | None = None) -> str:
    """The source file of *err*, as its report gives it, else of the last executed command.

    An error can name a line other than the statement on record: an ELSEIF,
    ANDIF or ORIF condition, or a loop condition evaluated after its body.
    """
    if isinstance(err, ScriptParseError):
        return err.source
    if err is not None and err.script_file and err.script_line_no:
        return err.script_file
    lc = ctx.last_command
    if lc is not None and hasattr(lc, "source"):
        return cast(str, lc.source)
    return "<unknown>"


def _last_line(ctx: RuntimeContext, err: ErrInfo | None = None) -> int | None:
    """The line of *err*, as its report gives it, else of the last executed command (see :func:`_last_source`)."""
    if isinstance(err, ScriptParseError):
        return err.line
    if err is not None and err.script_file and err.script_line_no:
        return err.script_line_no
    lc = ctx.last_command
    if lc is not None and hasattr(lc, "line_no"):
        return cast(int | None, lc.line_no)
    return None


class _NoOpLogger:
    """Minimal logger that silently discards all messages.

    Satisfies the full ``exec_log`` (Logger) interface without writing
    to disk.  All methods are no-ops.
    """

    run_id: str = "library"

    def __getattr__(self, name: str) -> Any:
        """Return a no-op callable for any unimplemented log method."""
        if name.startswith("log_"):
            return lambda *args, **kwargs: None
        raise AttributeError(f"_NoOpLogger has no attribute {name!r}")

    def close(self) -> None:
        pass
