from __future__ import annotations

"""
CSV and delimited-text export for execsql.

Provides:

- :class:`LineDelimiter` — configurable line-ending constant.
- :class:`DelimitedWriter` / :class:`CsvWriter` — low-level writers used
  by the export logic.
- :class:`CsvFile` — full delimited-file reader/writer supporting custom
  delimiters, quoting, encoding, and ZIP output.
- :func:`write_delimited_file` — writes a query result set to a
  CSV/TSV/delimited text file.
"""

import codecs
import copy
import csv
import re
import sys
from collections.abc import Iterable
from itertools import chain
from typing import Any, cast

from execsql.utils.fileio import EncodedFile
from execsql.exporters.zip import ZipWriter
import execsql.state as _state
from execsql.exceptions import ErrInfo
from execsql.config import DEFAULT_IMPORT_MAX_FIELD_CHARS
from execsql.models import DataTable
from execsql.utils.errors import exception_desc
from execsql.utils.fileio import filewriter_close
from execsql.utils.strings import clean_words, dedup_words, fold_words

__all__ = [
    "LineDelimiter",
    "CsvFile",
    "CsvWriter",
    "DelimitedWriter",
    "blank_lines_as_empty_rows",
    "write_delimited_file",
]

_SPACE_DELIM_RX = re.compile(r" +")


def _field_limit_error(limit: int, field: int) -> ErrInfo:
    return ErrInfo(
        "error",
        other_msg=f"Delimited field exceeds {limit:,} characters (field {field}). "
        "Increase [input] import_max_field_chars in execsql.conf.",
    )


class LineDelimiter:
    """Encapsulates delimiter, quote character, and escape rules for a single line format."""

    def __init__(self, delim: str | None, quote: str | None, escchar: str | None) -> None:
        """Initialise the line-format constants for a given delimiter/quote pair."""
        self.delimiter = delim
        self.joinchar = delim if delim else ""
        self.quotechar = quote
        self.quote_all_text = _state.conf.quote_all_text if _state.conf else False
        self.quotedquote: str | None
        if quote:
            if escchar:
                self.quotedquote = escchar + quote
            else:
                self.quotedquote = quote + quote
        else:
            self.quotedquote = None

    def delimited(self, datarow: Any, add_newline: bool = True) -> str:
        """Format a sequence of values as a single delimited text line."""
        if self.quotechar:
            d_row = []
            for e in datarow:
                if isinstance(e, str):
                    if (
                        self.quote_all_text
                        or (self.quotechar in e)
                        or (self.delimiter is not None and self.delimiter in e)
                        or ("\n" in e)
                        or ("\r" in e)
                    ):
                        assert self.quotedquote is not None
                        d_row.append(f"{self.quotechar}{e.replace(self.quotechar, self.quotedquote)}{self.quotechar}")
                    else:
                        d_row.append(e)
                else:
                    if e is None:
                        d_row.append("")
                    else:
                        d_row.append(e)
            text = self.joinchar.join([str(d) for d in d_row])
        else:
            d_row = []
            for e in datarow:
                if e is None:
                    d_row.append("")
                else:
                    d_row.append(e)
            text = self.joinchar.join([str(d) for d in d_row])
        if add_newline:
            text = text + "\n"
        return text


class DelimitedWriter:
    """Low-level writer that formats data rows as delimited text and sends them to an open file object."""

    def __init__(self, outfile: Any, delim: str | None, quote: str | None, escchar: str | None) -> None:
        """Wrap an open file object with a :class:`LineDelimiter` for row-by-row writing."""
        self.outfile = outfile
        self.line_delimiter = LineDelimiter(delim, quote, escchar)

    def write(self, text_str: str) -> None:
        """Write a raw string directly to the underlying file object."""
        self.outfile.write(text_str)

    def writerow(self, datarow: Any) -> None:
        """Format one data row as delimited text and write it to the file."""
        self.outfile.write(self.line_delimiter.delimited(datarow))

    def writerows(self, datarows: Any) -> None:
        """Write each row in an iterable of data rows to the file."""
        for row in datarows:
            self.writerow(row)


class CsvWriter:
    """Opens a named file (or stdout) and exposes a row-oriented delimited-text writing API."""

    def __init__(
        self,
        filename: str,
        file_encoding: str,
        delim: str | None,
        quote: str | None,
        escchar: str | None,
        append: bool = False,
    ) -> None:
        """Open a file and prepare a delimited writer with the given format settings."""
        mode = "wt" if not append else "at"
        if filename.lower() == "stdout":
            self.output = sys.stdout
        else:
            filewriter_close(filename)
            self.output = EncodedFile(filename, file_encoding).open(mode)
        self.dwriter = DelimitedWriter(self.output, delim, quote, escchar)

    def write(self, text_str: str) -> None:
        """Write a raw string to the output file."""
        self.dwriter.write(text_str)

    def writerow(self, datarow: Any) -> None:
        """Format and write a single data row."""
        self.dwriter.writerow(datarow)

    def writerows(self, datarows: Any) -> None:
        """Format and write each row in an iterable."""
        self.dwriter.writerows(datarows)

    def close(self) -> None:
        """Close the underlying output file."""
        self.output.close()
        self.output = None


class _DialectQuoteError(ErrInfo):
    def __init__(self, errors: list[tuple[int, str]], sample: str) -> None:
        super().__init__("error", other_msg=", ".join(f"{msg} in position {pos}." for pos, msg in errors))
        self.errors = errors
        self.sample = sample

    def locations(self, start_line: int) -> str:
        # The sniffed sample may have joined adjacent records when an escaped
        # quote made its quote count odd. Report the characters with errors
        # before counting an artificial newline as a bad closing quote.
        errors = [(pos, msg) for pos, msg in self.errors if self.sample[pos - 1 : pos] != "\n"] or self.errors
        locations = []
        for pos, msg in errors:
            line_no = start_line + self.sample.count("\n", 0, pos - 1)
            column = pos - (self.sample.rfind("\n", 0, pos - 1) + 1)
            locations.append(f"line {line_no}: {msg} in position {column}.")
        return " ".join(locations)


class _DelimitedEncodingError(ErrInfo):
    """A decoding failure can come from a later line than the reader requested."""


class CsvFile(EncodedFile):
    """Full delimited-file reader/writer with automatic format diagnosis.

    Supports custom delimiters, quoting, encoding, junk-header skipping,
    column-type inference, and ZIP output via :class:`CsvWriter`.
    """

    def __init__(self, csvfname: str, file_encoding: str, junk_header_lines: int = 0) -> None:
        """Open a CSV file path for later reading or writing."""
        super().__init__(csvfname, file_encoding)
        self.csvfname = csvfname
        self.junk_header_lines = junk_header_lines
        self.lineformat_set = False  # Indicates whether delimiter, quotechar, and escapechar have been set
        self.delimiter: str | None = None
        self.quotechar: str | None = None
        self.escapechar: str | None = None
        self.parse_errors: list[str] = []
        self.table_data: DataTable | None = None  # Set by 'evaluate_column_types()'
        self.blank_cols: list[int] = []  # Indexes of blank column headers--columns may be deleted

    def __repr__(self) -> str:
        return f"CsvFile({self.csvfname!r}, {self.encoding!r})"

    def openclean(self, mode: str) -> Any:
        """Return an opened file object with the configured number of junk header lines skipped."""
        # Returns an opened file object with junk headers stripped.
        f = self.open(mode)
        try:
            for _ in range(self.junk_header_lines):
                f.readline()
        except UnicodeDecodeError as e:
            f.close()
            raise self.decoding_error(e) from e
        return f

    def lineformat(self, delimiter: str | None, quotechar: str | None, escapechar: str | None) -> None:
        """Explicitly set the delimiter, quote character, and escape character."""
        # Specifies the format of a line.
        self.delimiter = delimiter
        self.quotechar = quotechar
        self.escapechar = escapechar
        self.lineformat_set = True

    class CsvLine:
        """Represent a single CSV line for delimiter diagnosis and parsing."""

        escchar = "\\"

        def __init__(self, line_text: str) -> None:
            """Store the raw line text and prepare delimiter-count storage."""
            self.text = line_text
            self.delim_counts: dict[str, int] = {}
            self.item_errors: list[tuple[int, str]] = []  # A list of error messages.

        def __str__(self) -> str:
            return "; ".join(
                [
                    f"Text: <<{self.text}>>",
                    "Delimiter counts: <<{}>>".format(
                        ", ".join([f"{k}: {self.delim_counts[k]}" for k in self.delim_counts]),
                    ),
                ],
            )

        def count_delim(self, delim: str) -> None:
            """Count occurrences of the given delimiter in the line text."""
            # If the delimiter is a space, consider multiple spaces to be equivalent
            # to a single delimiter, split on the space(s), and consider the delimiter
            # count to be one fewer than the items returned.
            if delim == " ":
                self.delim_counts[delim] = max(0, len(_SPACE_DELIM_RX.split(self.text)) - 1)
            else:
                self.delim_counts[delim] = self.text.count(delim)

        def delim_count(self, delim: str) -> int:
            """Return the previously counted occurrence total for the given delimiter."""
            return self.delim_counts[delim]

        def _well_quoted(self, element: str, qchar: str | None):
            # A well-quoted element has either no quotes, a quote on each end and none
            # in the middle, or quotes on both ends and every internal quote is either
            # doubled or escaped.
            # Returns a tuple of three booleans; the first indicates whether the element is
            # well-quoted, the second indicates whether the quote character is used
            # at all, and the third indicates whether the escape character is used.
            if qchar is None or qchar not in element:
                return (True, False, False)
            if len(element) == 0:
                return (True, False, False)
            if element[0] == qchar and element[-1] == qchar and qchar not in element[1:-1]:
                return (True, True, False)
            # The element has quotes; if it doesn't have one on each end, it is not well-quoted.
            if not (element[0] == qchar and element[-1] == qchar):
                return (False, True, False)
            e = element[1:-1]
            # If there are no quotes left after removing doubled quotes, this is well-quoted.
            if qchar not in e.replace(qchar + qchar, ""):
                return (True, True, False)
            # if there are no quotes left after removing escaped quotes, this is well-quoted.
            if qchar not in e.replace(self.escchar + qchar, ""):
                return (True, True, True)
            return (False, True, False)

        def record_format_error(self, pos_no: int, errmsg: str) -> None:
            """Append a parse error message annotated with its character position."""
            self.item_errors.append((pos_no, errmsg))

        def items(self, delim: str | None, qchar: str | None) -> Any:
            """Parse the line into a list of items, splitting on unquoted delimiters."""
            # Parses the line into a list of items, breaking it at delimiters that are not
            # within quoted stretches.
            self.item_errors = []
            if qchar is None:
                if delim is None:
                    return self.text
                if delim == " ":
                    return re.split(r" +", self.text)
                else:
                    return self.text.split(delim)
            elements = []  # The list of items on the line that will be returned.
            eat_multiple_delims = delim == " "
            _IN_QUOTED, _ESCAPED, _QUOTE_IN_QUOTED, _IN_UNQUOTED, _BETWEEN, _DELIMITED = range(6)
            esc_buf = [""]
            current_element = [""]

            def in_quoted():
                if c == self.escchar:
                    esc_buf[0] = c
                    return _ESCAPED
                elif c == qchar:
                    esc_buf[0] = c
                    return _QUOTE_IN_QUOTED
                else:
                    current_element[0] += c
                    return _IN_QUOTED

            def escaped():
                if c == delim:
                    current_element[0] += esc_buf[0]
                    esc_buf[0] = ""
                    elements.append(current_element[0])
                    current_element[0] = ""
                    return _BETWEEN
                else:
                    current_element[0] += esc_buf[0]
                    esc_buf[0] = ""
                    current_element[0] += c
                    return _IN_QUOTED

            def quote_in_quoted():
                if c == qchar:
                    current_element[0] += esc_buf[0]
                    esc_buf[0] = ""
                    current_element[0] += c
                    return _IN_QUOTED
                elif c == delim:
                    current_element[0] += esc_buf[0]
                    esc_buf[0] = ""
                    elements.append(current_element[0])
                    current_element[0] = ""
                    return _DELIMITED
                else:
                    current_element[0] += esc_buf[0]
                    esc_buf[0] = ""
                    current_element[0] += c
                    self.record_format_error(i + 1, "Unexpected character following a closing quote")
                    return _IN_QUOTED

            def in_unquoted():
                if c == delim:
                    elements.append(current_element[0])
                    current_element[0] = ""
                    return _DELIMITED
                else:
                    current_element[0] += c
                    return _IN_UNQUOTED

            def between():
                if c == qchar:
                    current_element[0] += c
                    return _IN_QUOTED
                elif c == delim:
                    elements.append(current_element[0])
                    current_element[0] = ""
                    return _DELIMITED
                else:
                    current_element[0] += c
                    return _IN_UNQUOTED

            def delimited():
                if c == qchar:
                    current_element[0] += c
                    return _IN_QUOTED
                elif c == delim:
                    if not eat_multiple_delims:
                        elements.append(current_element[0])
                        current_element[0] = ""
                    return _DELIMITED
                else:
                    current_element[0] += c
                    return _IN_UNQUOTED

            exec_vector = [in_quoted, escaped, quote_in_quoted, in_unquoted, between, delimited]
            state = _BETWEEN
            for i, c in enumerate(self.text):  # noqa: B007
                state = exec_vector[state]()
            if len(esc_buf[0]) > 0:
                current_element[0] += esc_buf[0]
            if len(current_element[0]) > 0:
                elements.append(current_element[0])
            if len(self.item_errors) > 0:
                raise _DialectQuoteError(self.item_errors, self.text)
            return elements

        def well_quoted_line(self, delim: str | None, qchar: str | None):
            """Return a tuple of (all-well-quoted, quote-usage-count, uses-escape-char)."""
            # Returns a tuple of boolean, int, and boolean
            wq = [self._well_quoted(el, qchar) for el in self.items(delim, qchar)]
            return (all(b[0] for b in wq), sum([b[1] for b in wq]), any(b[2] for b in wq))

    def diagnose_delim(
        self,
        linestream: Any,
        possible_delimiters: list[str] | None = None,
        possible_quotechars: list[str] | None = None,
    ):
        """Analyse a line stream and return the detected (delimiter, quote char, escape char) tuple."""
        # Returns a tuple consisting of the delimiter, quote character, and escape
        # character for quote characters within elements of a line.  All may be None.
        conf = _state.conf
        if not possible_delimiters:
            possible_delimiters = ["\t", ",", ";", "|", chr(31)]
        if not possible_quotechars:
            possible_quotechars = ['"', "'"]
        lines = []
        numbered_lines = enumerate(linestream, self.junk_header_lines + 1)
        for _i in range(conf.scan_lines if conf.scan_lines and conf.scan_lines > 0 else 1000000):
            try:
                start_line, ln = next(numbered_lines)
            except StopIteration:
                break
            # A quoted field may contain a newline — RFC 4180 allows it, and
            # execsql's own CSV writer produces it.  Read on until the quotes
            # balance, so diagnosis sees one logical record rather than two
            # physical lines whose delimiter counts disagree; an odd count made
            # the real delimiter look inconsistent and it was rejected.
            while ln.count('"') % 2 == 1:
                try:
                    _, continuation = next(numbered_lines)
                    ln += continuation
                except StopIteration:
                    break
            while len(ln) > 0 and ln[-1] in ("\n", "\r"):
                ln = ln[:-1]
            if len(ln) > 0:
                lines.append((start_line, self.CsvLine(ln)))
        if len(lines) == 0:
            raise ErrInfo(type="error", other_msg="CSV diagnosis error: no lines read")
        for _, ln in lines:
            for d in possible_delimiters:
                ln.count_delim(d)
        delim_stats = {}
        for d in possible_delimiters:
            dcounts = [ln.delim_count(d) for _, ln in lines]
            min_count = min(dcounts)
            delim_stats[d] = (min_count, dcounts.count(min_count))
        no_delim = []
        for k in delim_stats:
            if delim_stats[k][0] == 0:
                no_delim.append(k)
        for k in no_delim:
            del delim_stats[k]

        def all_well_quoted(delim, qchar):
            wq = []
            for start_line, ln in lines:
                try:
                    wq.append(ln.well_quoted_line(delim, qchar))
                except _DialectQuoteError as e:
                    raise ErrInfo("error", other_msg=f"{self.csvfname}: {e.locations(start_line)}") from e
            return (
                all(b[0] for b in wq),
                sum([b[1] for b in wq]),
                self.CsvLine.escchar if any(b[2] for b in wq) else None,
            )

        def eval_quotes(delim):
            ok_quotes = {}
            for q in possible_quotechars:
                allwq = all_well_quoted(delim, q)
                if allwq[0]:
                    ok_quotes[q] = (allwq[1], allwq[2])
            if len(ok_quotes) == 0:
                return (delim, None, None)
            else:
                max_use = max([v[0] for v in ok_quotes.values()])
                if max_use == 0:
                    return (delim, None, None)
                for q in ok_quotes:
                    if ok_quotes[q][0] == max_use:
                        return (delim, q, ok_quotes[q][1])

        if len(delim_stats) == 0:
            return eval_quotes(None)
        else:
            if len(delim_stats) > 1 and " " in delim_stats:
                del delim_stats[" "]
            if len(delim_stats) == 1:
                return eval_quotes(list(delim_stats)[0])
            delim_wts = {}
            for d in delim_stats:
                delim_wts[d] = delim_stats[d][0] ** 2 * delim_stats[d][1]
            delim_order = sorted(delim_wts, key=lambda d: delim_wts[d], reverse=True)
            for d in delim_order:
                quote_check = eval_quotes(d)
                if quote_check[0] and quote_check[1]:
                    return quote_check
            return (delim_order[0], None, None)
        raise ErrInfo(
            type="error",
            other_msg="CSV diagnosis coding error: an untested set of conditions are present",
        )

    def evaluate_line_format(self) -> None:
        """Scan the file to auto-detect the delimiter, quote character, and escape character."""
        # Scans the file to determine the delimiter, quote character, and escapechar.
        if not self.lineformat_set:
            f = self.openclean("rt")
            try:
                self.delimiter, self.quotechar, self.escapechar = self.diagnose_delim(f)
            except UnicodeDecodeError as e:
                raise self.decoding_error(e) from e
            finally:
                f.close()
            self.lineformat_set = True

    def _record_format_error(self, pos_no: int, errmsg: str) -> None:
        self.parse_errors.append(f"{errmsg} in position {pos_no}")

    def read_and_parse_line(
        self,
        f: Any,
        field_limit: int = DEFAULT_IMPORT_MAX_FIELD_CHARS,
        *,
        standard_prefix: Iterable[str] | None = None,
    ) -> list:
        """Read one record, replaying any standard CSV lines consumed by csv.reader."""
        # Returns a list of line elements, parsed according to the established delimiter and quotechar.
        elements = []
        eat_multiple_delims = self.delimiter == " "
        _START, _IN_QUOTED, _ESCAPED, _QUOTE_IN_QUOTED, _IN_UNQUOTED, _BETWEEN, _DELIMITED, _END = range(8)
        esc_buf = [""]
        current_element: list[str] = []
        standard = standard_prefix is not None

        def start():
            if c == self.quotechar:
                return _IN_QUOTED
            elif c == self.delimiter:
                elements.append(None)
                return _DELIMITED
            elif c == "\n":
                return _END
            else:
                current_element.append(c)
                return _IN_UNQUOTED

        def in_quoted():
            if c == self.escapechar:
                esc_buf[0] = c
                return _ESCAPED
            elif c == self.quotechar:
                esc_buf[0] = c
                return _QUOTE_IN_QUOTED
            else:
                current_element.append(c)
                return _IN_QUOTED

        def escaped():
            if c == self.quotechar:
                esc_buf[0] = ""
                current_element.append(c)
                return _IN_QUOTED
            elif c == self.delimiter:
                current_element.append(esc_buf[0])
                esc_buf[0] = ""
                current_element.append(c)
                return _IN_QUOTED
            else:
                current_element.append(esc_buf[0])
                esc_buf[0] = ""
                current_element.append(c)
                return _IN_QUOTED

        def quote_in_quoted():
            if c == self.quotechar:
                esc_buf[0] = ""
                current_element.append(c)
                return _IN_QUOTED
            elif c == self.delimiter:
                esc_buf[0] = ""
                elements.append("".join(current_element))
                current_element.clear()
                return _DELIMITED
            elif c == "\n":
                esc_buf[0] = ""
                elements.append("".join(current_element))
                current_element.clear()
                return _END
            else:
                esc_buf[0] = ""
                # csv.reader(strict=False) appends a suffix after a closing quote.
                if not standard:
                    elements.append("".join(current_element) or None)
                    self._record_format_error(i, "Unexpected character following a closing quote")
                current_element.append(c)
                return _IN_UNQUOTED

        def in_unquoted():
            if c == self.delimiter:
                elements.append("".join(current_element) or None)
                current_element.clear()
                return _DELIMITED
            elif c == "\n":
                elements.append("".join(current_element) or None)
                current_element.clear()
                return _END
            elif not standard and c == self.quotechar:
                elements.append("".join(current_element) or None)
                current_element.clear()
                return _IN_QUOTED
            else:
                current_element.append(c)
                return _IN_UNQUOTED

        def between():
            if c == self.quotechar:
                return _IN_QUOTED
            elif c == self.delimiter:
                current_element.clear()
                return _DELIMITED
            elif c == "\n":
                return _END
            else:
                current_element.append(c)
                self._record_format_error(i, "Unexpected character following a closing quote")
                return _IN_UNQUOTED

        def delimited():
            if c == self.quotechar:
                return _IN_QUOTED
            elif c == self.delimiter:
                if not eat_multiple_delims:
                    elements.append("".join(current_element) or None)
                    current_element.clear()
                return _DELIMITED
            elif c == "\n":
                return _END
            else:
                current_element.append(c)
                return _IN_UNQUOTED

        def end():
            if len(esc_buf[0]) > 0 and prev_state == _ESCAPED:
                current_element.append(esc_buf[0])
            if standard:
                if c == "" and prev_state in (_IN_QUOTED, _QUOTE_IN_QUOTED, _IN_UNQUOTED):
                    elements.append("".join(current_element) or None)
            elif current_element:
                value = "".join(current_element)
                elements.append(value[:-1] if prev_state == _QUOTE_IN_QUOTED else value)
            if prev_state == _DELIMITED:
                elements.append(None)
            return None

        exec_vector = [start, in_quoted, escaped, quote_in_quoted, in_unquoted, between, delimited, end]
        state = _START
        prev_state = None
        i = 0
        self.parse_errors = []
        self._record_newlines = 0
        if standard_prefix is None:
            characters = iter(lambda: f.read(1), "")
        else:
            characters = chain.from_iterable(chain(standard_prefix, f))
        while state != _END:
            c = next(characters, "")
            if c == "\x00" and standard and sys.version_info < (3, 11):
                # Python 3.10's csv.reader rejects NUL anywhere in a record.
                raise csv.Error("line contains NUL")
            if c == "\n":
                self._record_newlines += 1
                i = 0
            if c == "":
                if standard:
                    prev_state = state
                state = _END
            else:
                i += 1
                prev_state = state
                state = exec_vector[state]()
                if len(current_element) > field_limit:
                    raise _field_limit_error(field_limit, len(elements) + 1)
        end()
        # At EOF a pending escape can add a final character to the field.
        if elements and isinstance(elements[-1], str) and len(elements[-1]) > field_limit:
            raise _field_limit_error(field_limit, len(elements))
        # An empty result is either a blank line or the end of the file; the
        # reader needs to know which.
        self._at_eof = c == ""
        if len(self.parse_errors) > 0:
            raise ErrInfo("error", other_msg=", ".join(self.parse_errors))
        return elements

    def _can_use_fast_csv_reader(self) -> bool:
        """Return True if the detected format is compatible with Python's csv module."""
        # The csv module handles comma/tab delimiters with doubled-quote escaping.
        # It cannot handle: space-delimiter collapsing, escape chars, or no delimiter.
        if self.delimiter is None or self.delimiter == " ":
            return False
        return self.escapechar is None

    def reader(self) -> Any:
        """Yield parsed rows from the file as lists of field values."""
        conf = _state.conf
        self.evaluate_line_format()
        field_limit = getattr(conf, "import_max_field_chars", DEFAULT_IMPORT_MAX_FIELD_CHARS)
        try:
            if self._can_use_fast_csv_reader():
                yield from self._fast_reader(conf, field_limit)
            else:
                yield from self._slow_reader(conf, field_limit)
        except UnicodeDecodeError as e:
            raise self.decoding_error(e) from e

    def _fast_reader(self, conf: Any, field_limit: int) -> Any:
        """Read using Python's csv module (fast path for standard delimited formats)."""
        f = self.openclean("rt")
        try:
            assert self.delimiter is not None
            lines = iter(f)
            record_lines: list[str] = []

            def track_lines() -> Iterable[str]:
                for line in lines:
                    record_lines.append(line)
                    yield line

            tracked_lines = track_lines()
            csv_reader = csv.reader(
                tracked_lines,
                delimiter=self.delimiter,
                quotechar=self.quotechar,
                doublequote=True,
                strict=False,
            )

            def raw() -> Any:
                line_no = self.junk_header_lines + 1
                while True:
                    record_lines.clear()
                    try:
                        try:
                            elements = next(csv_reader, None)
                        except csv.Error as e:
                            if not str(e).startswith("field larger than field limit"):
                                raise
                            # Replay the consumed prefix and track the additional
                            # physical lines so the next record starts at the right line.
                            elements = self.read_and_parse_line(
                                tracked_lines,
                                field_limit,
                                standard_prefix=tuple(record_lines),
                            )
                        else:
                            if elements is None:
                                return
                            for field, value in enumerate(elements, 1):
                                if len(value) > field_limit:
                                    raise _field_limit_error(field_limit, field)
                    except (ErrInfo, csv.Error) as e:
                        raise self._record_error(e, line_no) from e
                    line_no += len(record_lines)
                    yield [value or None for value in elements]

            yield from self._rows(raw(), conf)
        finally:
            f.close()

    def _slow_reader(self, conf: Any, field_limit: int) -> Any:
        """Read using the character-at-a-time state machine (fallback for non-standard formats)."""
        f = self.openclean("rt")

        def raw() -> Any:
            line_no = self.junk_header_lines + 1
            while True:
                try:
                    elements = self.read_and_parse_line(f, field_limit)
                except ErrInfo as e:
                    raise self._record_error(e, line_no) from e
                if not elements and self._at_eof:
                    return
                line_no += self._record_newlines
                yield elements

        try:
            yield from self._rows(raw(), conf)
        finally:
            f.close()

    def decoding_error(self, error: UnicodeDecodeError) -> ErrInfo:
        """Locate a decoding error independently of the text stream's read-ahead."""
        try:
            line_no = self._first_undecodable_line()
        except (OSError, UnicodeError):
            line_no = None  # The input may have changed since the original read.
        location = f"{self.csvfname} (line {line_no})" if line_no is not None else self.csvfname
        return _DelimitedEncodingError(
            "error",
            other_msg=f"{location}: Cannot decode input as {self.encoding}: {error.reason}.",
        )

    def _first_undecodable_line(self) -> int | None:
        decoder = codecs.getincrementaldecoder(self.encoding)(_state.conf.enc_err_disposition or "strict")
        line_no = 1
        after_cr = False

        def count_lines(text: str) -> None:
            nonlocal line_no, after_cr
            if text:
                line_no += text.count("\n") + text.count("\r") - text.count("\r\n")
                if after_cr and text.startswith("\n"):
                    line_no -= 1
                after_cr = text.endswith("\r")

        with open(self.csvfname, "rb") as source:
            while chunk := source.read(8192):
                state = decoder.getstate()
                try:
                    count_lines(decoder.decode(chunk))
                except UnicodeDecodeError:
                    # Keep the successful prefix of the failing chunk, including
                    # newline characters split across decoder input boundaries.
                    decoder.setstate(state)
                    for byte in chunk:
                        try:
                            count_lines(decoder.decode(bytes((byte,))))
                        except UnicodeDecodeError:
                            return line_no
                    return None
            try:
                decoder.decode(b"", final=True)
            except UnicodeDecodeError:
                return line_no
        return None

    def _record_error(self, error: ErrInfo | csv.Error, line_no: int) -> ErrInfo:
        detail = error.other if isinstance(error, ErrInfo) else str(error)
        return ErrInfo("error", other_msg=f"{self.csvfname} (record starts on line {line_no}): {detail}")

    def _rows(self, raw: Any, conf: Any) -> Any:
        """Yield parsed rows, turning a blank line inside the data into an empty row.

        A blank line (no fields at all) is an all-``None`` row as wide as the
        header, so ``CONFIG EMPTY_ROWS`` decides whether it is loaded, as it
        does for a row of empty fields.  Blank lines with no data after them
        end the file, as they always have, so a trailing newline does not add
        an empty row.
        """
        width = None
        pending_blank = 0
        for elements in raw:
            if not elements:
                if width is not None:
                    pending_blank += 1
                continue
            if width is None:
                width = len(elements)
            for _ in range(pending_blank):
                yield self._without_blank_cols([None] * width, conf)
            pending_blank = 0
            yield self._without_blank_cols(elements, conf)

    def _without_blank_cols(self, elements: list, conf: Any) -> list:
        if conf.del_empty_cols and len(self.blank_cols) > 0:
            blanks = copy.copy(self.blank_cols)
            while len(blanks) > 0:
                b = blanks.pop()
                del elements[b]
        return elements

    def _colhdrs(self, inf: Any) -> list[str]:
        conf = _state.conf
        try:
            colnames = next(inf)
        except _DelimitedEncodingError:
            raise
        except ErrInfo as e:
            e.other = f"Can't read column header line from {self.filename}.  {e.other or ''}"
            raise
        except Exception as e:
            raise ErrInfo(
                type="exception",
                exception_msg=exception_desc(),
                other_msg=f"Can't read column header line from {self.filename}",
            ) from e
        if any(x is None or len(x) == 0 for x in colnames):
            if conf.del_empty_cols:
                self.blank_cols = [
                    i for i in range(len(colnames)) if colnames[i] is None or len(colnames[i].strip()) == 0
                ]
                blanks = copy.copy(self.blank_cols)
                while len(blanks) > 0:
                    b = blanks.pop()
                    del colnames[b]
            else:
                if conf.create_col_hdrs:
                    for i in range(len(colnames)):
                        if colnames[i] is None or len(colnames[i]) == 0:
                            colnames[i] = f"Col{i + 1}"
                else:
                    raise ErrInfo(
                        type="error",
                        other_msg=f"The input file {self.csvfname} has missing column headers.",
                    )
        if conf.clean_col_hdrs:
            colnames = clean_words(colnames)
        if conf.fold_col_hdrs != "no":
            colnames = fold_words(colnames, conf.fold_col_hdrs)
        if conf.dedup_col_hdrs:
            colnames = dedup_words(colnames)
        return cast(list[str], colnames)

    def column_headers(self) -> list[str]:
        """Return the first row of the file as a list of column header strings."""
        if not self.lineformat_set:
            self.evaluate_line_format()
        inf = self.reader()
        return self._colhdrs(inf)

    def data_table_def(self) -> Any:
        """Return a :class:`DataTable` describing the file's columns and types."""
        if self.table_data is None:
            self.evaluate_column_types()
        assert self.table_data is not None
        return self.table_data

    def evaluate_column_types(self) -> None:
        """Scan the file and populate ``table_data`` with inferred column types."""
        if not self.lineformat_set:
            self.evaluate_line_format()
        inf = self.reader()
        colnames = self._colhdrs(inf)
        self.table_data = DataTable(colnames, inf)

    def create_table(self, database_type: Any, schemaname: str | None, tablename: str, pretty: bool = False) -> str:
        """Generate a CREATE TABLE SQL statement for this file's inferred schema."""
        assert self.table_data is not None
        return self.table_data.create_table(database_type, schemaname, tablename, pretty)


def blank_lines_as_empty_rows(f: Any, delimiter: str, quotechar: str | None, columns: int, chunk_size: int) -> Any:
    """Yield the text of *f* in chunks of about *chunk_size*, with each blank line inside the data made an empty row.

    For a reader of the raw file, such as PostgreSQL's COPY, which rejects a
    blank line.  The line becomes *columns* empty fields (``,,`` for three),
    matching what the row-by-row reader loads; blank lines at the end of the
    file are dropped, as there.  A blank line inside a quoted value is part
    of that value and is kept: quote characters are counted, and a doubled
    quote (the only escape a raw CSV reader is given) counts twice.
    """
    empty_row = delimiter * (columns - 1) + "\n"
    in_quotes = False
    pending_blank = 0
    buf: list[str] = []
    size = 0
    for line in f:
        if not in_quotes and line in ("\n", "\r\n"):
            pending_blank += 1
            continue
        if pending_blank:
            buf.append(empty_row * pending_blank)
            size += len(empty_row) * pending_blank
            pending_blank = 0
        if quotechar and line.count(quotechar) % 2:
            in_quotes = not in_quotes
        buf.append(line)
        size += len(line)
        if size >= chunk_size:
            yield "".join(buf)
            buf, size = [], 0
    if buf:
        yield "".join(buf)


def write_delimited_file(
    outfile: str,
    filefmt: str,
    column_headers: list[str],
    rowsource: Any,
    file_encoding: str = "utf8",
    append: bool = False,
    zipfile: str | None = None,
) -> None:
    """Write a query result set to a CSV, TSV, or other delimited text file."""
    delim = None
    quote = None
    escchar = None
    if filefmt.lower() == "csv":
        delim = ","
        quote = '"'
        escchar = None
    elif filefmt.lower() in ("tab", "tsv"):
        delim = "\t"
        quote = None
        escchar = None
    elif filefmt.lower() in ("tabq", "tsvq"):
        delim = "\t"
        quote = '"'
        escchar = None
    elif filefmt.lower() in ("unitsep", "us"):
        delim = chr(31)
        quote = None
        escchar = None
    elif filefmt.lower() == "plain":
        delim = " "
        quote = ""
        escchar = None
    elif filefmt.lower() == "latex":
        delim = "&"
        quote = ""
        escchar = None
    line_delimiter = LineDelimiter(delim, quote, escchar)
    ofile: Any
    if zipfile is not None:
        ofile = ZipWriter(zipfile, outfile, append)
        fdesc = f"{outfile} in {zipfile}"
    else:
        fmode = "w" if not append else "a"
        filewriter_close(outfile)
        # newline="": a delimited field may legitimately contain a newline, and
        # universal-newline translation would rewrite it to \r\n on Windows,
        # changing the exported value.  Row terminators stay "\n" on every
        # platform, so the same query now produces the same bytes everywhere.
        ofile = EncodedFile(outfile, file_encoding).open(mode=fmode, newline="")
        fdesc = outfile
    try:
        if not (filefmt.lower() == "plain" or (append and zipfile is None)):
            datarow = line_delimiter.delimited(column_headers)
            ofile.write(datarow)
        buf: list[str] = []
        flush_every = getattr(_state.conf, "export_row_buffer", 1000) if _state.conf else 1000
        for rec in rowsource:
            try:
                buf.append(line_delimiter.delimited(rec))
            except ErrInfo:
                raise
            except Exception as e:
                raise ErrInfo(
                    "exception",
                    exception_msg=exception_desc(),
                    other_msg=f"Can't write output to file {fdesc}.",
                ) from e
            if len(buf) >= flush_every:
                ofile.write("".join(buf))
                buf.clear()
        if buf:
            ofile.write("".join(buf))
    finally:
        ofile.close()
