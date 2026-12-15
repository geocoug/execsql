from __future__ import annotations

"""
Configuration management for execsql.

Provides three classes:

- :class:`StatObj` — lightweight status-flag container used throughout the
  metacommand runtime (halt-on-error, sql_error, dialog_canceled, etc.).
- :class:`ConfigData` — reads and merges ``execsql.conf`` INI files from
  system-, user-, script-, and working-directory locations, exposing all
  recognised options as attributes.
- :class:`WriteHooks` — thin wrapper around ``sys.stdout``/``sys.stderr``
  that lets the GUI (or tests) redirect or tee output without changing call
  sites.
"""

import os
import sys
from collections.abc import Callable
import configparser
from configparser import ConfigParser
from pathlib import Path
from typing import Protocol

from execsql.utils.spreadsheet import INPUT_LIMIT_DEFAULTS
from execsql.utils.paths import is_network_path
from execsql.exceptions import ConfigError, ConfigFileError
from execsql.utils.crypto import Encrypt
from execsql.utils.strings import is_text_encoding

__all__ = [
    "StatObj",
    "ConfigData",
    "WriteHooks",
]

DEFAULT_IMPORT_MAX_FIELD_CHARS = 1_048_576
# csv.field_size_limit takes a C long on some supported Python versions.
MAX_IMPORT_FIELD_CHARS = 2_147_483_647


def validate_text_encoding(encoding: str | None, option: str) -> None:
    """Raise a configuration error for a nonempty, unsupported text encoding."""
    if encoding and not is_text_encoding(encoding):
        raise ConfigError(f"{option} has an unsupported text encoding {encoding!r}. See execsql list encodings.")


def validate_database_encoding(db_type: str | None, encoding: str | None) -> None:
    """Check codecs used for Python text conversion by the selected adapter."""
    if db_type and db_type.lower() in ("a", "d", "o", "s"):
        validate_text_encoding(encoding, "[encoding] database / --database-encoding")


def check_explicit_config_file(config_file: str | Path | None) -> None:
    """Refuse an explicitly requested inspection config that cannot be read."""
    if config_file is None:
        return
    path = Path(config_file)
    if not path.is_file():
        raise ConfigError("Explicit configuration must be an existing readable regular file.")
    with path.open("rb"):
        pass


class _VariablePool(Protocol):
    def substitute(self, strval: str) -> tuple[str, int]: ...
    def var_name_ok(self, varname: str) -> bool: ...
    def add_substitution(self, varname: str, strval: object) -> None: ...


class StatObj:
    """Lightweight container for runtime status flags used by the metacommand engine.

    Tracks error conditions, halt-on-error policy, dialog cancellation state,
    and the current batch nesting level.
    """

    # A generic object to maintain status indicators.  These status
    # indicators are primarily those used in the metacommand
    # environment rather than for the program as a whole.
    def __init__(self) -> None:
        """Initialise all status flags to their default (non-error) values."""
        self.halt_on_err = True
        self.sql_error = False
        self.halt_on_metacommand_err = True
        self.metacommand_error = False
        self.cancel_halt = True
        self.dialog_canceled = False
        # Cumulative record of execution errors: (source, line_no, command, message).
        # Unlike sql_error/metacommand_error, this is never reset between statements.
        self.error_history: list[tuple[str, int | None, str | None, str]] = []
        # The final ScriptExit must not add its already recorded error twice.
        self.last_halting_error_id: int | None = None
        # BatchLevels is defined in the main module; defer import to avoid circular deps
        from execsql.script import BatchLevels

        self.batch = BatchLevels()


def describe_parse_error(exc: configparser.Error) -> tuple[int, str]:
    """``(line, message)`` for a :mod:`configparser` error, in words a user can act on.

    ``line`` is 0 when the error has no single line. Shared by a run, which
    stops at the first such error, and ``execsql config --validate``, which
    reports them all.
    """
    if isinstance(exc, configparser.DuplicateOptionError):
        return exc.lineno or 0, f"{exc.option} is set twice in [{exc.section}]"
    if isinstance(exc, configparser.DuplicateSectionError):
        return exc.lineno or 0, f"[{exc.section}] appears twice"
    if isinstance(exc, configparser.MissingSectionHeaderError):
        return exc.lineno, "a section header such as [connect] must come before the first option"
    if isinstance(exc, configparser.ParsingError):
        line, text = exc.errors[0]
        return line, f"cannot parse line: {text.strip()}"
    if isinstance(exc, configparser.InterpolationSyntaxError):
        return 0, f"{exc.option}: a literal % must be written %%"
    return getattr(exc, "lineno", 0) or 0, exc.message.splitlines()[0]


class ConfigData:
    """Reads and merges ``execsql.conf`` INI files, exposing all options as attributes.

    Searches system, user, script-directory, and working-directory locations
    (in that order) and applies each file's settings cumulatively so that
    later files override earlier ones.
    """

    config_file_name = "execsql.conf"
    _CONNECT_SECTION = "connect"
    _ENCODING_SECTION = "encoding"
    _FILE_ENCODING_KEYS = ("script", "import", "output")
    _INPUT_SECTION = "input"
    _OUTPUT_SECTION = "output"
    _INTERFACE_SECTION = "interface"
    _CONFIG_SECTION = "config"
    _CONFIG_FILE_KEY = "config_file"
    _PLATFORM_CONFIG_KEYS = {"linux": "linux_config_file", "darwin": "macos_config_file", "nt": "win_config_file"}
    _CHAIN_KEYS = (_CONFIG_FILE_KEY, *_PLATFORM_CONFIG_KEYS.values())
    _EMAIL_SECTION = "email"
    _VARIABLES_SECTION = "variables"
    _INCLUDE_REQ_SECTION = "include_required"
    _INCLUDE_OPT_SECTION = "include_optional"
    _FORMAT_SECTION = "format"
    _LINT_SECTION = "lint"

    # Schema registry: maps attribute name -> (section, ini_key, type_label).
    # Populated by the _get_* methods on every option they read.  This is the
    # canonical source for DEBUG WRITE CONFIG / DEBUG LOG CONFIG output —
    # adding a new option below automatically makes it appear in the dump.
    _schema: dict[str, tuple[str, str, str]] = {}

    # Every (section, ini_key, attr) spelling that sets an attribute. Unlike
    # ``_schema`` this keeps aliases — ``db`` and ``database`` both set ``db``,
    # and ``enc_password`` sets ``smtp_password`` — so ``sources`` can name the
    # file whichever spelling it used.
    _option_keys: set[tuple[str, str, str]] = {("email", "enc_password", "smtp_password")}

    @classmethod
    def _register_option(cls, section: str, key: str, attr: str, type_label: str) -> None:
        """Record ``attr`` in the schema registry so config introspection sees it."""
        cls._schema[attr] = (section, key, type_label)
        cls._option_keys.add((section, key, attr))

    def _get_str(self, cp: ConfigParser, section: str, key: str, attr: str, *, required: bool = False) -> None:
        """Read a string option and set ``self.<attr>``.

        Args:
            cp: ConfigParser instance to read from.
            section: INI section name.
            key: Option key within the section.
            attr: Attribute name to set on ``self``.
            required: If ``True``, raise :class:`ConfigError` when the value is ``None``.
        """
        self._register_option(section, key, attr, "str")
        if cp.has_option(section, key):
            val = cp.get(section, key)
            if required and val is None:
                raise ConfigError(f"The {key} cannot be missing.")
            setattr(self, attr, val)

    def _get_enum(
        self,
        cp: ConfigParser,
        section: str,
        key: str,
        attr: str,
        choices: tuple,
        *,
        lower: bool = True,
    ) -> None:
        """Read a string option, validate against ``choices``, and set ``self.<attr>``.

        Args:
            cp: ConfigParser instance to read from.
            section: INI section name.
            key: Option key within the section.
            attr: Attribute name to set on ``self``.
            choices: Tuple of permitted values.
            lower: If ``True`` (default), lower-case the raw value before validation.
        """
        self._register_option(section, key, attr, "enum")
        if cp.has_option(section, key):
            val = cp.get(section, key)
            if lower:
                val = val.lower()
            if val not in choices:
                raise ConfigError(f"Invalid argument to {key}: {val}")
            setattr(self, attr, val)

    def _get_bool(self, cp: ConfigParser, section: str, key: str, attr: str) -> None:
        """Read a boolean option and set ``self.<attr>``.

        Args:
            cp: ConfigParser instance to read from.
            section: INI section name.
            key: Option key within the section.
            attr: Attribute name to set on ``self``.

        Raises:
            ConfigError: If the value cannot be parsed as a boolean.
        """
        self._register_option(section, key, attr, "bool")
        if cp.has_option(section, key):
            try:
                setattr(self, attr, cp.getboolean(section, key))
            except Exception as e:
                raise ConfigError(f"Invalid argument for {key}.") from e

    def _get_int(
        self,
        cp: ConfigParser,
        section: str,
        key: str,
        attr: str,
        *,
        multiply: int = 1,
        min_val: int | None = None,
    ) -> None:
        """Read an integer option, optionally multiply it, and set ``self.<attr>``.

        Args:
            cp: ConfigParser instance to read from.
            section: INI section name.
            key: Option key within the section.
            attr: Attribute name to set on ``self``.
            multiply: Multiply the parsed integer by this factor (default 1).
            min_val: If given, clamp the result to at least this value.

        Raises:
            ConfigError: If the value cannot be parsed as an integer.
        """
        self._register_option(section, key, attr, "int")
        if cp.has_option(section, key):
            try:
                val = cp.getint(section, key) * multiply
            except Exception as e:
                raise ConfigError(f"Invalid argument for {key}.") from e
            if min_val is not None:
                val = max(min_val, val)
            setattr(self, attr, val)

    def _get_float(
        self,
        cp: ConfigParser,
        section: str,
        key: str,
        attr: str,
        *,
        min_val: float | None = None,
    ) -> None:
        """Read a float option and set ``self.<attr>``.

        Args:
            cp: ConfigParser instance to read from.
            section: INI section name.
            key: Option key within the section.
            attr: Attribute name to set on ``self``.
            min_val: If given, raise :class:`ConfigError` when the value is below this minimum.

        Raises:
            ConfigError: If the value cannot be parsed as a float, or is below ``min_val``.
        """
        self._register_option(section, key, attr, "float")
        if cp.has_option(section, key):
            try:
                val = cp.getfloat(section, key)
            except Exception as e:
                raise ConfigError(f"Invalid argument for {key}.") from e
            if min_val is not None and val < min_val:
                raise ConfigError(f"Invalid {key}: {val}; must be >= {min_val}.")
            setattr(self, attr, val)

    def _read_known_options(self, cp: ConfigParser) -> None:
        """Apply every schema-registered option from ``cp`` to ``self``.

        Single source of truth for which options ``ConfigData`` knows about.
        Called once with an empty ``ConfigParser`` at the start of ``__init__``
        so :attr:`_schema` is populated even when no config files exist on the
        system, then again from the file-merge loop for each real config file
        (which actually sets attribute values).

        Options with special-case validation (``db_type``, ``write_prefix``,
        ``gui_level``, ``gui_framework``, ``dao_flush_delay_secs``,
        ``enc_password``, ``email_format``) stay inline in ``__init__`` to
        preserve their exact error messages and side effects.
        """
        # --- [connect] ---
        self._get_str(cp, self._CONNECT_SECTION, "server", "server", required=True)
        self._get_str(cp, self._CONNECT_SECTION, "db", "db", required=True)
        self._get_int(cp, self._CONNECT_SECTION, "port", "port")
        self._get_str(cp, self._CONNECT_SECTION, "database", "db", required=True)
        self._get_str(cp, self._CONNECT_SECTION, "db_file", "db_file", required=True)
        self._get_str(cp, self._CONNECT_SECTION, "username", "username", required=True)
        self._get_str(cp, self._CONNECT_SECTION, "access_username", "access_username")
        self._get_bool(cp, self._CONNECT_SECTION, "password_prompt", "passwd_prompt")
        self._get_bool(cp, self._CONNECT_SECTION, "use_keyring", "use_keyring")
        self._get_bool(cp, self._CONNECT_SECTION, "new_db", "new_db")
        self._get_bool(cp, self._CONNECT_SECTION, "trust_server_certificate", "trust_server_certificate")
        # --- [encoding] ---
        self._get_str(cp, self._ENCODING_SECTION, "database", "db_encoding")
        for key in self._FILE_ENCODING_KEYS:
            self._get_str(cp, self._ENCODING_SECTION, key, f"{key}_encoding", required=True)
        self._get_enum(
            cp,
            self._ENCODING_SECTION,
            "error_response",
            "enc_err_disposition",
            ("ignore", "replace", "xmlcharrefreplace", "backslashreplace"),
        )
        # --- [input] ---
        self._get_int(cp, self._INPUT_SECTION, "import_max_field_chars", "import_max_field_chars")
        if not 1 <= self.import_max_field_chars <= MAX_IMPORT_FIELD_CHARS:
            raise ConfigError(f"import_max_field_chars must be between 1 and {MAX_IMPORT_FIELD_CHARS}.")
        for name in INPUT_LIMIT_DEFAULTS:
            self._get_int(cp, self._INPUT_SECTION, name, name)
            if cp.has_option(self._INPUT_SECTION, name) and getattr(self, name) < 0:
                raise ConfigError(f"Invalid {name}: {getattr(self, name)}; must be >= 0.")
        self._get_int(cp, self._INPUT_SECTION, "max_int", "max_int")
        self._get_bool(cp, self._INPUT_SECTION, "boolean_int", "boolean_int")
        self._get_bool(cp, self._INPUT_SECTION, "boolean_words", "boolean_words")
        self._get_bool(cp, self._INPUT_SECTION, "empty_strings", "empty_strings")
        self._get_bool(cp, self._INPUT_SECTION, "exact_decimals", "exact_decimals")
        self._get_bool(cp, self._INPUT_SECTION, "only_strings", "only_strings")
        self._get_bool(cp, self._INPUT_SECTION, "empty_rows", "empty_rows")
        self._get_bool(cp, self._INPUT_SECTION, "delete_empty_columns", "del_empty_cols")
        self._get_bool(cp, self._INPUT_SECTION, "create_column_headers", "create_col_hdrs")
        self._get_enum(
            cp,
            self._INPUT_SECTION,
            "trim_column_headers",
            "trim_col_hdrs",
            ("none", "both", "left", "right"),
        )
        self._get_bool(cp, self._INPUT_SECTION, "clean_column_headers", "clean_col_hdrs")
        self._get_enum(
            cp,
            self._INPUT_SECTION,
            "fold_column_headers",
            "fold_col_hdrs",
            ("no", "lower", "upper"),
        )
        self._get_bool(cp, self._INPUT_SECTION, "dedup_column_headers", "dedup_col_hdrs")
        self._get_bool(cp, self._INPUT_SECTION, "trim_strings", "trim_strings")
        self._get_bool(cp, self._INPUT_SECTION, "replace_newlines", "replace_newlines")
        self._get_int(cp, self._INPUT_SECTION, "import_row_buffer", "import_row_buffer")
        self._get_int(cp, self._INPUT_SECTION, "import_progress_interval", "import_progress_interval")
        self._get_bool(cp, self._INPUT_SECTION, "show_progress", "show_progress")
        self._get_bool(cp, self._INPUT_SECTION, "access_use_numeric", "access_use_numeric")
        self._get_bool(cp, self._INPUT_SECTION, "import_only_common_columns", "import_common_cols_only")
        self._get_bool(cp, self._INPUT_SECTION, "import_common_columns_only", "import_common_cols_only")
        self._get_int(cp, self._INPUT_SECTION, "scan_lines", "scan_lines")
        self._get_int(cp, self._INPUT_SECTION, "import_buffer", "import_buffer", multiply=1024)
        # --- [output] ---
        self._get_bool(cp, self._OUTPUT_SECTION, "log_write_messages", "tee_write_log")
        self._get_int(cp, self._OUTPUT_SECTION, "hdf5_text_len", "hdf5_text_len")
        self._get_str(cp, self._OUTPUT_SECTION, "css_file", "css_file", required=True)
        self._get_str(cp, self._OUTPUT_SECTION, "css_styles", "css_styles", required=True)
        self._get_bool(cp, self._OUTPUT_SECTION, "make_export_dirs", "make_export_dirs")
        self._get_bool(cp, self._OUTPUT_SECTION, "quote_all_text", "quote_all_text")
        self._get_int(cp, self._OUTPUT_SECTION, "outfile_open_timeout", "outfile_open_timeout")
        self._get_int(cp, self._OUTPUT_SECTION, "export_row_buffer", "export_row_buffer")
        self._get_enum(
            cp,
            self._OUTPUT_SECTION,
            "template_processor",
            "template_processor",
            ("jinja",),
        )
        self._get_int(cp, self._OUTPUT_SECTION, "zip_buffer_mb", "zip_buffer_mb")
        # --- [interface] ---
        self._get_bool(cp, self._INTERFACE_SECTION, "write_warnings", "write_warnings")
        self._get_bool(cp, self._INTERFACE_SECTION, "support_tier_notice", "support_tier_notice")
        self._get_int(cp, self._INTERFACE_SECTION, "console_height", "gui_console_height", min_val=5)
        self._get_int(cp, self._INTERFACE_SECTION, "console_width", "gui_console_width", min_val=20)
        self._get_bool(cp, self._INTERFACE_SECTION, "console_wait_when_done", "gui_wait_on_exit")
        self._get_bool(cp, self._INTERFACE_SECTION, "console_wait_when_error_halt", "gui_wait_on_error_halt")
        # --- [config] ---
        self._get_bool(cp, self._CONFIG_SECTION, "user_logfile", "user_logfile")
        self._get_bool(cp, self._CONFIG_SECTION, "log_datavars", "log_datavars")
        self._get_bool(cp, self._CONFIG_SECTION, "log_sql", "log_sql")
        self._get_int(cp, self._CONFIG_SECTION, "max_log_size_mb", "max_log_size_mb")
        self._get_bool(cp, self._CONFIG_SECTION, "allow_system_cmd", "allow_system_cmd")
        self._get_float(cp, self._CONFIG_SECTION, "system_cmd_timeout", "system_cmd_timeout", min_val=0.0)
        self._get_bool(cp, self._CONFIG_SECTION, "allow_rm_file", "allow_rm_file")
        self._get_bool(cp, self._CONFIG_SECTION, "allow_serve", "allow_serve")
        self._get_str(cp, self._CONFIG_SECTION, "include_root", "include_root")
        self._get_str(cp, self._CONFIG_SECTION, "serve_root", "serve_root")
        self._get_str(cp, self._CONFIG_SECTION, "template_root", "template_root")
        self._get_int(cp, self._CONFIG_SECTION, "max_substitution_bytes", "max_substitution_bytes")
        # --- [email] ---
        self._get_str(cp, self._EMAIL_SECTION, "host", "smtp_host")
        self._get_int(cp, self._EMAIL_SECTION, "port", "smtp_port")
        self._get_str(cp, self._EMAIL_SECTION, "username", "smtp_username")
        self._get_str(cp, self._EMAIL_SECTION, "password", "smtp_password")
        self._get_bool(cp, self._EMAIL_SECTION, "use_ssl", "smtp_ssl")
        self._get_bool(cp, self._EMAIL_SECTION, "use_tls", "smtp_tls")
        self._get_bool(cp, self._EMAIL_SECTION, "verify_certificate", "smtp_verify_certificate")
        self._get_str(cp, self._EMAIL_SECTION, "ca_file", "smtp_ca_file")
        self._get_str(cp, self._EMAIL_SECTION, "message_css", "email_css")
        # --- [format] and [lint]: read by `execsql format` / `execsql lint`; a run ignores them ---
        self._get_int(cp, self._FORMAT_SECTION, "indent", "format_indent")
        self._get_bool(cp, self._FORMAT_SECTION, "leading_comma", "format_leading_comma")
        self._get_bool(cp, self._FORMAT_SECTION, "sql", "format_sql")
        self._get_bool(cp, self._FORMAT_SECTION, "rewrite_sql", "format_rewrite_sql")
        self._get_str(cp, self._LINT_SECTION, "select", "lint_select")
        self._get_str(cp, self._LINT_SECTION, "ignore", "lint_ignore")
        self._get_bool(cp, self._LINT_SECTION, "strict", "lint_strict")

        # Register options whose loading lives inline in __init__ (because they
        # need special-case validation or side effects) so they still appear in
        # DEBUG WRITE CONFIG.
        self._register_option(self._CONNECT_SECTION, "db_type", "db_type", "enum")
        self._register_option(self._INTERFACE_SECTION, "write_prefix", "write_prefix", "str")
        self._register_option(self._INTERFACE_SECTION, "write_suffix", "write_suffix", "str")
        self._register_option(self._INTERFACE_SECTION, "gui_level", "gui_level", "int")
        self._register_option(self._INTERFACE_SECTION, "gui_framework", "gui_framework", "enum")
        self._register_option(self._CONFIG_SECTION, "dao_flush_delay_secs", "dao_flush_delay_secs", "float")
        self._register_option(self._EMAIL_SECTION, "email_format", "email_format", "enum")

    def __init__(
        self,
        script_path: str,
        variable_pool: _VariablePool,
        *,
        config_file: str | None = None,
        start_dir: str | None = None,
        local_only: bool = False,
    ) -> None:
        """Load and merge all discoverable execsql.conf files for the given script path.

        Args:
            script_path: Directory of the running script; used to locate a
                script-adjacent ``execsql.conf``.
            variable_pool: Substitution-variable registry used to expand
                ``config_file`` path values and to populate ``[variables]``
                sections.
            config_file: Optional explicit config file path (from ``--config``).
                Loaded after the implicit search paths so its values take
                precedence over system, user, script, and working-directory
                config files.
            start_dir: The directory a run starts in: its ``execsql.conf`` is
                read, and relative ``config_file`` paths (``--config`` and
                ``[config]`` chains) resolve against it.  Defaults to the
                working directory.  The language server passes each
                workspace folder, so it never changes the process's directory.
            local_only: Skip a ``config_file`` chain or ``[include_*]`` path
                written as a network path (:func:`~execsql.utils.paths.is_network_path`)
                without touching it.  The static tools pass it: they read
                config files a cloned repository may supply.
        """
        self._start_dir = start_dir
        self._local_only = local_only
        self._set_defaults()
        current_script = str(Path(sys.argv[0]).resolve())
        from collections import deque

        config_queue: deque[str] = deque(self._search_paths(script_path, config_file, start_dir))
        self.files_read: list = []
        # Warm the schema registry by running the option reader against an
        # empty ConfigParser. cp.has_option() is False for everything so no
        # attribute values change, but every _get_* call registers its
        # (section, ini_key, attr) tuple in ConfigData._schema. This means
        # DEBUG WRITE CONFIG / DEBUG LOG CONFIG see the full option set even
        # when no execsql.conf files exist on the system.
        self._read_known_options(ConfigParser())
        # What each registered option holds before any file is read, and the
        # last file that set it: together they let ``execsql config`` say
        # where every value came from.
        self.defaults: dict[str, object] = {attr: getattr(self, attr) for attr in self._schema}
        self.sources: dict[str, str] = {}
        while config_queue:
            configfile = config_queue.popleft()
            if len(self.files_read) >= self._MAX_CONFIG_CHAIN:
                break
            if configfile not in self.files_read and Path(configfile).is_file():
                self.files_read.append(configfile)
                cp = ConfigParser()
                try:
                    cp.read(configfile)
                    chained_files = self._apply_file(cp, variable_pool, current_script)
                except ConfigError as exc:
                    raise ConfigFileError(f"{configfile}: {exc}") from exc
                except configparser.Error as exc:
                    line, text = describe_parse_error(exc)
                    where = f"{configfile}, line {line}" if line else configfile
                    raise ConfigFileError(f"{where}: {text}") from exc
                for chained in chained_files:
                    config_queue.appendleft(chained)
                for section, key, attr in self._option_keys:
                    if cp.has_option(section, key):
                        self.sources[attr] = configfile

    def validate_file_encoding(self, key: str) -> None:
        """Validate the effective codec for an input or output used by the caller."""
        attr = f"{key}_encoding"
        try:
            validate_text_encoding(getattr(self, attr), f"[encoding] {key}")
        except ConfigError as exc:
            if source := self.sources.get(attr):
                raise ConfigFileError(f"{source}: {exc}") from exc
            raise

    #: Where relative paths resolve; ``None`` is the working directory.
    _start_dir: str | None = None
    #: Whether paths written as network paths are skipped (see ``__init__``).
    _local_only: bool = False

    #: Guard against circular config_file references.
    _MAX_CONFIG_CHAIN = 20

    def _set_defaults(self) -> None:
        """Give every option its built-in default, before any file is read."""
        self.db_type: str | None = "l"
        self.server: str | None = None
        self.port: int | None = None
        self.db: str | None = None
        self.username: str | None = None
        self.access_username: str | None = None
        self.db_password: str | None = None
        self.passwd_prompt = True
        self.use_keyring = True
        self.db_file: str | None = None
        self.new_db = False
        self.trust_server_certificate = False
        self.user_logfile = False
        self.db_encoding: str | None = None
        self.script_encoding = "utf8"
        self.output_encoding = "utf8"
        self.import_encoding = "utf8"
        self.enc_err_disposition: str | None = None
        self.import_common_cols_only = False
        for name, default in INPUT_LIMIT_DEFAULTS.items():
            setattr(self, name, default)
        self.max_int = 2147483647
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
        self.access_use_numeric = False
        self.scan_lines = 100
        self.hdf5_text_len = 1000
        self.write_warnings = False
        self.support_tier_notice = True
        self.write_prefix: str | None = None
        self.write_suffix: str | None = None
        self.gui_level: int = 0
        self.gui_framework = "tkinter"
        self.gui_wait_on_exit = False
        self.gui_wait_on_error_halt = False
        self.gui_console_height = 25
        self.gui_console_width = 100
        self.import_buffer = 32 * 1024
        self.import_max_field_chars = DEFAULT_IMPORT_MAX_FIELD_CHARS
        self.css_file: str | None = None
        self.css_styles: str | None = None
        self.make_export_dirs = False
        self.outfile_open_timeout = 600
        self.quote_all_text = False
        self.import_row_buffer = 1000
        self.import_progress_interval = 0
        self.show_progress = False
        self.export_row_buffer = 1000
        self.template_processor: str | None = None
        self.tee_write_log = False
        self.log_datavars = True
        self.log_sql = False
        self.max_log_size_mb = 0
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
        self.include_req: list = []
        self.include_opt: list = []
        self.export_output_dir: str | None = None
        self.dao_flush_delay_secs = 5.0
        self.allow_system_cmd = True
        self.system_cmd_timeout = 0.0
        # B05: path-containment controls. ``*_root`` keys, when set, force
        # the corresponding handler to confine resolved paths under the
        # named root and reject anything that escapes via ``..``,
        # absolute paths, drive letters, or UNCs. ``allow_*`` toggles
        # disable the handler entirely (symmetric with allow_system_cmd).
        self.include_root: str | None = None
        self.serve_root: str | None = None
        self.template_root: str | None = None
        self.allow_rm_file = True
        self.allow_serve = True
        # B17/F013: byte ceiling on substitute_vars() expansion to
        # defeat exponential-expansion bombs. None = use the engine
        # default (10 MB).
        self.max_substitution_bytes: int | None = None
        self.zip_buffer_mb = 10
        # [format] and [lint]: the defaults `execsql format` and `execsql lint`
        # use when neither a flag nor a config file says otherwise.
        self.format_indent = 4
        self.format_leading_comma = False
        self.format_sql = True
        self.format_rewrite_sql = False
        self.lint_select: str | None = None
        self.lint_ignore: str | None = None
        self.lint_strict = False

    @classmethod
    def _search_paths(cls, script_path: str, config_file: str | None, start_dir: str | None = None) -> list[str]:
        """The files a run reads, lowest precedence first: system, user, script dir, working dir, ``--config``.

        Files that ``[config] config_file`` and its OS-specific variants chain
        to are found while reading, by :meth:`_apply_file`.
        """
        if os.name == "posix":
            sys_config_file = str(Path("/etc") / cls.config_file_name)
        else:
            sys_config_file = str(Path(os.path.expandvars(r"%APPDATA%")) / cls.config_file_name)
        user_config_file = str(Path("~/.config").expanduser() / cls.config_file_name)
        script_config_file = str(Path(script_path) / cls.config_file_name)
        start = Path(start_dir or ".")
        startdir_config_file = str(start.resolve() / cls.config_file_name)
        if startdir_config_file != script_config_file:
            config_files = [sys_config_file, user_config_file, script_config_file, startdir_config_file]
        else:
            config_files = [sys_config_file, user_config_file, startdir_config_file]
        if config_file:
            config_files.append(str((start / config_file).resolve()))
        return config_files

    @classmethod
    def _active_chain_keys(cls, cp: ConfigParser) -> list[str]:
        """Configured links in queue insertion order, before reading their values."""
        platform = sys.platform if sys.platform in ("linux", "darwin") else os.name
        platform_key = cls._PLATFORM_CONFIG_KEYS.get(platform)
        return [key for key in (cls._CONFIG_FILE_KEY, platform_key) if key and cp.has_option(cls._CONFIG_SECTION, key)]

    @classmethod
    def _read_chain_option(
        cls,
        cp: ConfigParser,
        key: str,
        variable_pool: _VariablePool,
        *,
        start_dir: str | None = None,
        local_only: bool = False,
    ) -> tuple[str, str]:
        """Return the configured link value and its resolved target."""
        value = cp.get(cls._CONFIG_SECTION, key)
        target = cls._chain_target(
            value,
            variable_pool,
            expand_home=key != cls._CONFIG_FILE_KEY or os.name == "posix",
            start_dir=start_dir,
            local_only=local_only,
        )
        return value, target

    @classmethod
    def _chain_target(
        cls,
        value: str,
        variable_pool: _VariablePool,
        *,
        expand_home: bool,
        start_dir: str | None = None,
        local_only: bool = False,
    ) -> str:
        """Resolve a ``config_file``-style value to the file it names.

        A leading ``~`` is expanded when *expand_home* is true, substitution
        variables are replaced, and a directory means the ``execsql.conf``
        inside it. The result may not exist; callers decide what that means.
        With *local_only*, a value that is a network path once substituted
        gives ``""`` without being touched.
        """
        conffile = value
        if expand_home and conffile and conffile[0] == "~":
            if len(conffile) == 1:
                conffile = str(Path("~").expanduser())
            elif len(conffile) > 1 and conffile[1] == os.sep:
                conffile = str(Path("~").expanduser() / conffile[2:])
        conffile = variable_pool.substitute(conffile)[0]
        if local_only and is_network_path(conffile):
            return ""
        if start_dir and not Path(conffile).is_absolute():
            conffile = str(Path(start_dir) / conffile)
        if not Path(conffile).is_file():
            conffile = str(Path(conffile) / cls.config_file_name)
        return conffile

    def _skips(self, path: str) -> bool:
        """Whether *path* is left untouched: a network path when ``local_only``."""
        return self._local_only and is_network_path(path)

    def _apply_file(self, cp: ConfigParser, variable_pool: _VariablePool, current_script: str) -> list[str]:
        """Apply one parsed config file to ``self``; return the files it chains to.

        Raises :class:`ConfigError` on the first invalid value. The chained
        files are in the order the caller must push them to the front of its
        queue. ``execsql config --validate`` calls this once per option, on a
        fresh instance, so validation and a run apply exactly the same rules.
        """
        chained: list[str] = []
        # --- [connect] ---
        if cp.has_option(self._CONNECT_SECTION, "db_type"):
            t = cp.get(self._CONNECT_SECTION, "db_type").lower()
            if t not in ("a", "d", "f", "k", "l", "m", "o", "p", "s"):
                raise ConfigError(f"Invalid database type: {t}")
            self.db_type = t
        self._read_known_options(cp)
        # write_prefix / write_suffix have special "clear" → None handling
        if cp.has_option(self._INTERFACE_SECTION, "write_prefix"):
            try:
                self.write_prefix = cp.get(self._INTERFACE_SECTION, "write_prefix")
            except Exception as e:
                raise ConfigError("Invalid or missing argument to write_prefix.") from e
            if self.write_prefix.lower() == "clear":
                self.write_prefix = None
        if cp.has_option(self._INTERFACE_SECTION, "write_suffix"):
            try:
                self.write_suffix = cp.get(self._INTERFACE_SECTION, "write_suffix")
            except Exception as e:
                raise ConfigError("Invalid or missing argument to write_suffix.") from e
            if self.write_suffix.lower() == "clear":
                self.write_suffix = None
        # gui_level is an integer enum — keep inline to preserve exact error message
        if cp.has_option(self._INTERFACE_SECTION, "gui_level"):
            self.gui_level = cp.getint(self._INTERFACE_SECTION, "gui_level")
            if self.gui_level not in (0, 1, 2, 3):
                raise ConfigError(f"Invalid GUI level: {self.gui_level}")
        # gui_framework has a specific error message — keep inline
        if cp.has_option(self._INTERFACE_SECTION, "gui_framework"):
            fw = cp.get(self._INTERFACE_SECTION, "gui_framework").lower()
            if fw not in ("tkinter", "textual"):
                raise ConfigError("gui_framework must be 'tkinter' or 'textual'.")
            self.gui_framework = fw
        # --- [config] ---
        for key in self._active_chain_keys(cp):
            _, target = self._read_chain_option(
                cp,
                key,
                variable_pool,
                start_dir=self._start_dir,
                local_only=self._local_only,
            )
            if target and Path(target).is_file():
                chained.append(target)
        # dao_flush_delay_secs has a specific error message — keep inline
        if cp.has_option(self._CONFIG_SECTION, "dao_flush_delay_secs"):
            self.dao_flush_delay_secs = cp.getfloat(self._CONFIG_SECTION, "dao_flush_delay_secs")
            if self.dao_flush_delay_secs < 5.0:
                raise ConfigError(
                    f"Invalid DAO flush delay: {self.dao_flush_delay_secs}; must be >= 5.0.",
                )
        # --- [email] ---
        # enc_password has special decryption logic — keep inline
        if cp.has_option(self._EMAIL_SECTION, "enc_password"):
            import warnings

            warnings.warn(
                "enc_password provides obfuscation only, not encryption. "
                "Use keyring or environment variables for credential storage.",
                DeprecationWarning,
                stacklevel=1,
            )
            self.smtp_password = Encrypt().decrypt(cp.get(self._EMAIL_SECTION, "enc_password"))
        # email_format has a specific error message — keep inline
        if cp.has_option(self._EMAIL_SECTION, "email_format"):
            fmt = cp.get(self._EMAIL_SECTION, "email_format").lower()
            if fmt not in ("plain", "html"):
                raise ConfigError(f"Invalid email format: {fmt}")
            self.email_format = fmt
        if cp.has_section(self._VARIABLES_SECTION) and variable_pool:
            varsect = cp.items(self._VARIABLES_SECTION)
            for sub, repl in varsect:
                if not variable_pool.var_name_ok(sub):
                    raise ConfigError(f"Invalid variable name: {sub}")
                variable_pool.add_substitution(sub, repl)
        if cp.has_section(self._INCLUDE_REQ_SECTION):
            imp_items = cp.items(self._INCLUDE_REQ_SECTION)
            ord_items = sorted([(int(i[0]), i[1]) for i in imp_items], key=lambda x: x[0])
            newfiles = [str(Path(f[1]).resolve()) for f in ord_items if not self._skips(f[1])]
            u_files = []
            for f in newfiles:
                if not (f in u_files or f in self.include_req or f in self.include_opt) and f != current_script:
                    if not Path(f).exists():
                        raise ConfigError(f"Required include file {f} does not exist.")
                    u_files.append(f)
            self.include_req.extend(u_files)
        if cp.has_section(self._INCLUDE_OPT_SECTION):
            imp_items = cp.items(self._INCLUDE_OPT_SECTION)
            ord_items = sorted([(int(i[0]), i[1]) for i in imp_items], key=lambda x: x[0])
            newfiles = [str(Path(f[1]).resolve()) for f in ord_items if not self._skips(f[1])]
            u_files = []
            for f in newfiles:
                if (
                    not (f in u_files or f in self.include_req or f in self.include_opt)
                    and f != current_script
                    and Path(f).exists()
                ):
                    u_files.append(f)
            self.include_opt.extend(u_files)
        return chained


class WriteHooks:
    """Thin wrapper around stdout/stderr that supports GUI or test-harness redirection.

    Each output hook is a callable that accepts a single string.  When a hook
    is ``None`` the default ``sys.stdout`` or ``sys.stderr`` is used.
    """

    def __repr__(self) -> str:
        return f"WriteHooks({self.write_func!r}, {self.err_func!r})"

    def __init__(
        self,
        standard_output_func: Callable[[str], object] | None = None,
        error_output_func: Callable[[str], object] | None = None,
    ) -> None:
        """Store optional hook callables; ``None`` means use the default stream.

        Args:
            standard_output_func: Callable to receive standard-output text, or
                ``None`` to use ``sys.stdout``.
            error_output_func: Callable to receive error-output text, or
                ``None`` to use ``sys.stderr``.
        """
        # Arguments should be functions that take a single string and
        # write it to the desired destination.  Both stdout and stderr can be hooked.
        # If a hook function is not specified, the default of stdout or stderr will
        # be used.
        # The purpose is to allow writing to be redirected to a GUI.
        self.write_func = standard_output_func
        self.err_func = error_output_func
        self.tee_stderr = True

    def reset(self) -> None:
        """Reset both output hooks to ``None``, restoring stdout/stderr behaviour."""
        # Resets output to stdout and stderr.
        self.write_func = None
        self.err_func = None

    def redir_stdout(self, standard_output_func: Callable[[str], object]) -> None:
        """Replace the standard-output hook with the given callable."""
        self.write_func = standard_output_func

    def redir_stderr(self, error_output_func: Callable[[str], object], tee: bool = True) -> None:
        """Replace the error-output hook and optionally keep tee-to-stderr behaviour."""
        self.err_func = error_output_func
        self.tee_stderr = tee

    def write(self, strval: str) -> None:
        """Write a string to the standard-output hook, or to sys.stdout if unset."""
        if self.write_func:
            self.write_func(strval)
        else:
            sys.stdout.write(strval)
            sys.stdout.flush()

    def write_err(self, strval: str) -> None:
        """Write an error string to the error-output hook, or to sys.stderr if unset."""
        if not strval.endswith("\n"):
            strval += "\n"
        if self.err_func:
            self.err_func(strval)
            if self.tee_stderr:
                sys.stderr.write(strval)
                sys.stderr.flush()
        else:
            sys.stderr.write(strval)
            sys.stderr.flush()
