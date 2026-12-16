from __future__ import annotations

"""
File I/O utilities for execsql.

Provides:

- :class:`EncodedFile` — opens files with a specific encoding and error
  handler; supports the script-, output-, and import-encoding settings.
- :class:`FileWriter` — asynchronous text-file writer thread, one per run,
  used for WRITE/TEE output to avoid blocking the main execution loop.
- :class:`Logger` — wraps a log file with timestamped write methods;
  mirrors output to stderr when ``tee_write_log`` is set.
- :class:`TempFileMgr` — registry of temporary files that are cleaned up
  on normal and abnormal exit.
- :func:`check_dir` — ensures an output directory exists (optionally
  creating it).
- :func:`file_size_date` — returns (size, mtime) for a file.
- Helper functions: ``filewriter_write``, ``filewriter_close``, etc.
"""

import atexit
import codecs
import collections
import errno
from functools import partial
import io
import os
import queue
import re
from pathlib import Path
import shutil
import stat
import tempfile
import threading
import time
import weakref
from collections.abc import Callable
from typing import Any, NamedTuple, cast

from execsql.exceptions import ErrInfo

__all__ = [
    "make_export_dirs",
    "check_dir",
    "FileWriter",
    "LostOutput",
    "EncodedFile",
    "Logger",
    "TempFileMgr",
    "filewriter_filestatus",
    "filewriter_write",
    "filewriter_open_as_new",
    "filewriter_close",
    "filewriter_close_all_after_write",
    "filewriter_end",
    "redact",
    "register_secret",
]


def make_export_dirs(outfile: str) -> None:
    if outfile.lower() != "stdout":
        output_dir = str(Path(outfile).parent)
        if output_dir != "":
            output_dir = str(Path(output_dir))
            emsg = f"Can't create, or can't access, the directory {output_dir} to use for exported data."
            try:
                os.makedirs(output_dir)
            except OSError as e:
                if e.errno != errno.EEXIST:
                    raise ErrInfo("exception", exception_msg=emsg) from e
            except Exception as e:
                raise ErrInfo("exception", exception_msg=emsg) from e


def check_dir(filename: str) -> None:
    if filename.lower() != "stdout":
        import execsql.state as _state

        conf = _state.conf
        # conf is None when called via the library API (e.g. a db factory
        # function) before run() has initialized global state.
        if conf is not None and conf.make_export_dirs:
            make_export_dirs(filename)
        else:
            dn = str(Path(filename).parent)
            if dn != "" and not Path(dn).exists():
                raise ErrInfo(type="error", other_msg=f"The directory for file '{filename}' does not exist.")


def check_zip_decompression_ratio(
    path: str | os.PathLike[str],
    *,
    max_uncompressed_mb: int = 500,
    max_ratio: int = 100,
    xml_only: bool = False,
    limit_names: tuple[str, str] | None = None,
) -> None:
    """Reject a zip-based workbook that looks like a decompression bomb.

    OOXML (``.xlsx``) is a zip archive. A maliciously crafted file
    can name a 1 GB uncompressed member that compresses to a few KB,
    so blindly handing the path to ``openpyxl.load_workbook`` lets
    the parser allocate proportional memory. This wrapper inspects
    the zip directory entries before any parsing happens and raises
    :class:`ErrInfo` when either bound is exceeded:

    * ``max_uncompressed_mb`` — sum of all members' uncompressed
      sizes (default 500 MB).
    * ``max_ratio`` — per-member uncompressed:compressed ratio
      (default 100:1; legitimate XML-heavy XLSX rarely exceeds 30:1).

    Zero disables the corresponding bound. With *xml_only*, the aggregate
    counts XML members only (ODS); compression ratios still cover every member.
    *limit_names* adds configuration setting names to rejection messages.
    No-op when *path* is not a zipfile (e.g. legacy ``.xls`` OLE-CDF).
    """
    import zipfile

    try:
        with zipfile.ZipFile(path) as zf:
            total_uncompressed = 0
            for info in zf.infolist():
                if not xml_only or info.filename.lower().endswith(".xml"):
                    total_uncompressed += info.file_size
                if max_ratio and info.file_size:
                    ratio = info.file_size / info.compress_size if info.compress_size else float("inf")
                    if ratio > max_ratio:
                        sizes = (
                            f" ({info.file_size:,} uncompressed / {info.compress_size:,} compressed bytes)"
                            if limit_names
                            else ""
                        )
                        raise ErrInfo(
                            type="error",
                            other_msg=(
                                f"Refusing to open '{path}': member '{info.filename}' has "
                                f"compression ratio {ratio:.1f}:1"
                                f"{sizes} "
                                f"(limit {max_ratio}:1"
                                f"{(' set by ' + limit_names[1]) if limit_names else ''}) - "
                                "possible zip-bomb."
                            ),
                        )
            limit_bytes = max_uncompressed_mb * 1024 * 1024
            if max_uncompressed_mb and total_uncompressed > limit_bytes:
                observed = (
                    f"{total_uncompressed:,} XML bytes" if xml_only else f"{total_uncompressed / 1024 / 1024:.0f} MB"
                )
                maximum = (
                    f"{limit_bytes:,} bytes ({max_uncompressed_mb} MiB)" if limit_names else f"{max_uncompressed_mb} MB"
                )
                raise ErrInfo(
                    type="error",
                    other_msg=(
                        f"Refusing to open '{path}': total uncompressed size "
                        f"{observed} exceeds limit {maximum}"
                        f"{(' set by ' + limit_names[0]) if limit_names else ''} - possible zip-bomb."
                    ),
                )
    except zipfile.BadZipFile:
        # Not a zip file (legacy .xls is OLE-CDF, not zip). Nothing to check.
        pass


def safe_output_path(user_path: str, root: str | os.PathLike[str] | None) -> str:
    """Resolve *user_path* and verify it lives under *root*.

    If *root* is ``None`` or empty, returns *user_path* unchanged — the
    caller has opted out of containment (current default behavior, no
    regression for users who don't set the corresponding config key).

    If *root* is set, *user_path* is joined to *root* (when relative) or
    interpreted directly (when absolute), then ``.resolve()``'d and
    verified to be at or below the resolved root. Absolute paths,
    Windows drive letters, and UNC paths that don't fall under *root*
    raise :class:`ErrInfo` rather than silently bypassing the
    boundary.

    Returns the resolved path as a string. Raises :class:`ErrInfo`
    when *user_path* escapes *root*.
    """
    if not root:
        return user_path
    root_path = Path(root).expanduser().resolve()
    candidate = Path(user_path).expanduser()
    # Reject UNC paths (//server/share or \\server\share) when a root
    # is set — these always escape a local root.
    if user_path.startswith(("//", r"\\")):
        raise ErrInfo(
            type="error",
            other_msg=f"Path '{user_path}' is outside the allowed root '{root_path}'.",
        )
    if not candidate.is_absolute():
        candidate = root_path / candidate
    resolved = candidate.resolve()
    try:
        resolved.relative_to(root_path)
    except ValueError:
        raise ErrInfo(
            type="error",
            other_msg=f"Path '{user_path}' resolves to '{resolved}', which is outside the allowed root '{root_path}'.",
        ) from None
    return str(resolved)


class _WriteReceipt:
    __slots__ = ("written",)

    def __init__(self) -> None:
        self.written = False


class _TrackedWrite(str):
    """The original text plus a receipt set only after its write and flush succeed."""

    receipt: _WriteReceipt

    def __new__(cls, text: str) -> _TrackedWrite:
        value = super().__new__(cls, text)
        value.receipt = _WriteReceipt()
        return value


class LostOutput(NamedTuple):
    """Output a file never received, as the writer reports it."""

    filename: str  # "" for an error not tied to one file
    dropped: int  # writes discarded
    error: str | None  # the OS error; None for an open that timed out
    during: str  # "open", "write", "closed" (while still locked) or "writer"


class FileWriter(threading.Thread):
    # Each run owns one of these, held on its RuntimeContext and running as a
    # daemon thread.  (Upstream used a subprocess; under the ``spawn`` start
    # method that re-imported the caller's __main__, so a library caller's
    # unguarded script ran a second time, and one writer was shared by every
    # run in the process.)
    # All files that are to be written to are kept open until explicitly closed or the object is destroyed.
    # When writing to a file is requested, the file will be opened if it is not already open.  If the
    # file cannot be opened for writing, the content to be written will be queued up and opening will
    # be re-tried until a specified interval has elapsed.  The purpose is to work around file-opening
    # conflicts that result from temporary locking of output files by backup or syncing processes.
    (
        CMD_WRITE,
        CMD_CLOSE_IF_OPEN,
        CMD_CLOSE_ALL,
        CMD_GET_STATUS,
        CMD_SHUTDOWN,
        CMD_OPEN_AS_NEW,
        CMD_CLOSE_ALL_AFTER_WRITE,
        CMD_CLOSED_STATUS,
        CMD_OPEN_FAILURES,
    ) = range(9)

    class FileControl:
        STATUS_OPEN, STATUS_WAITING, STATUS_UNOPENED, STATUS_CLOSED, STATUS_OPENFAILURE, STATUS_WRITEFAILURE = range(6)
        FAILED = (STATUS_OPENFAILURE, STATUS_WRITEFAILURE)

        def __init__(
            self,
            fn: str,
            open_timeout: int,
            encoding: str = "utf-8",
            *,
            writer: FileWriter | None = None,
        ) -> None:
            self.filename = fn
            self.open_timeout = open_timeout
            self.encoding = encoding
            self._writer_ref = weakref.ref(writer) if writer is not None else None
            self._discarded = False
            self.openmode = "a"
            self.handle: io.TextIOWrapper | None = None
            self.status = self.STATUS_UNOPENED
            self.open_start_time: float | None = None
            self.output_queue: collections.deque[str] = collections.deque()
            self.close_after_write = False
            self.dropped = 0
            self.error: str | None = None
            self.abandoned = 0

        def __del__(self) -> None:
            try:
                self.close()
            except Exception:
                pass  # Best-effort cleanup at interpreter shutdown.

        @property
        def writer(self) -> FileWriter | None:
            return self._writer_ref() if self._writer_ref is not None else None

        def _stopped(self) -> bool:
            writer = self.writer
            return self._discarded or (writer is not None and writer.abandoned.is_set())

        def _retire(self, count: int) -> None:
            writer = self.writer
            if writer is not None:
                writer.completed(self.filename, count)

        def _io(self, operation: str, action: Callable[[], Any], *, cleanup: bool = False) -> Any:
            if not cleanup and self._stopped():
                return None
            writer = self.writer
            if writer is not None:
                writer.current_op = (operation, self.filename, time.monotonic())
            try:
                # Publish the operation before the final abandonment check: a
                # call reserved here is the one that may finish after timeout.
                if not cleanup and self._stopped():
                    return None
                return action()
            finally:
                if writer is not None:
                    writer.current_op = None

        def _close_handle(self, *, discard: bool = False) -> None:
            handle = self.handle
            if handle is None:
                return
            if discard or self._stopped():
                # TextIOWrapper.close() flushes. Close the raw file first when
                # abandoning a write/flush so its buffered bytes cannot escape
                # later; keep normal text encoding/newline/BOM behavior intact.
                raw = getattr(getattr(handle, "buffer", None), "raw", None)
                if raw is not None:
                    try:
                        self._io("close", raw.close, cleanup=True)
                    except Exception:
                        pass
                try:
                    self._io("close", handle.close, cleanup=True)
                except Exception:
                    pass
            else:
                self._io("close", handle.close)
                if self._stopped():
                    self._close_handle(discard=True)
            self.handle = None

        def discard(self) -> None:
            """Drop queued text and close without flushing abandoned buffers."""
            self._discarded = True
            self.dropped += len(self.output_queue)
            self._retire(len(self.output_queue))
            self.output_queue.clear()
            self.close_after_write = False
            self._close_handle(discard=True)
            if self.status not in self.FAILED:
                self.status = self.STATUS_CLOSED

        def fail(self, status: int, exc: BaseException) -> None:
            """Fail this file alone, discarding any text it cannot safely write."""
            self.status = status
            self.error = str(exc)
            self.discard()

        def write_queue(self) -> None:
            if self._stopped():
                return
            handle = self.handle
            assert handle is not None
            while self.output_queue and not self._stopped():
                message = self.output_queue.pop()
                try:
                    self._io("write", partial(handle.write, message))
                    if self._stopped():
                        self.dropped += 1
                        self._retire(1)
                        return
                    self._io("write", handle.flush)
                except Exception as exc:
                    self.dropped += 1
                    self._retire(1)
                    self.fail(self.STATUS_WRITEFAILURE, exc)
                    return
                if not self._stopped() and isinstance(message, _TrackedWrite):
                    message.receipt.written = True
                self._retire(1)
            if self.close_after_write and not self._stopped():
                self.close_after_write = False
                self.close()

        def open_as_new(self) -> None:
            self.close()
            self.openmode = "w"

        def try_open(self) -> None:
            if self._stopped():
                return
            if self.status != self.STATUS_OPEN or self.handle is None:
                if self.open_start_time is None:
                    self.open_start_time = time.time()
                if time.time() - self.open_start_time < self.open_timeout:
                    try:
                        self.handle = self._io(
                            "open",
                            lambda: open(  # noqa: SIM115
                                file=self.filename,
                                mode=self.openmode,
                                encoding=self.encoding,
                                errors="backslashreplace",
                            ),
                        )
                    except Exception as exc:
                        if self._io("open", partial(_never_opens, self.filename, exc)):
                            self.fail(self.STATUS_OPENFAILURE, exc)
                        else:
                            self.status = self.STATUS_WAITING
                    else:
                        if self.handle is not None:
                            self.status = self.STATUS_OPEN
                            self.openmode = "a"
                            self.open_start_time = None
                else:
                    self.status = self.STATUS_OPENFAILURE
                    self.dropped += len(self.output_queue)
                    self._retire(len(self.output_queue))
                    self.output_queue.clear()
                    self.close_after_write = False

        def close(self) -> None:
            if self._stopped():
                self.discard()
                return
            if self.status == self.STATUS_WAITING:
                self.abandoned += len(self.output_queue)
                self._retire(len(self.output_queue))
                self.output_queue.clear()
                self.close_after_write = False
            if self.status == self.STATUS_OPEN and self.handle is not None:
                self.write_queue()
                if self.status == self.STATUS_WRITEFAILURE:
                    return
                try:
                    self._close_handle()
                except OSError as exc:
                    self.fail(self.STATUS_WRITEFAILURE, exc)
                    return
            if self.status in self.FAILED:
                return
            self.status = self.STATUS_CLOSED
            self.openmode = "a"

        def clean_close(self) -> None:
            if self.status == self.STATUS_WAITING:
                self.close_after_write = True
            else:
                self.close()

        def write(self, content: str) -> None:
            if self._stopped() or self.status in self.FAILED:
                self.dropped += 1
                self._retire(1)
                return
            self.output_queue.appendleft(content)
            self.try_open()
            if self.status == self.STATUS_OPEN:
                self.write_queue()

    def __init__(self, file_encoding: str = "utf-8", open_timeout: int = 600) -> None:
        # open_timeout is the maximum time, in seconds, that opening will be retried
        # if a file cannot be initially opened for writing.
        # A daemon cannot hold interpreter shutdown on an abandoned I/O call.
        # Normal callers flush first, then request shutdown.
        super().__init__(name="execsql-filewriter", daemon=True)
        self.input_queue: queue.Queue[tuple[int, tuple[Any, ...]]] = queue.Queue()
        self.return_msg_queue: queue.Queue[Any] = queue.Queue()
        self.file_encoding = file_encoding
        self.open_timeout = open_timeout
        self.files: dict[str, FileWriter.FileControl] = {}
        self.abandoned = threading.Event()
        self.current_op: tuple[str, str, float] | None = None
        self.output_error: ErrInfo | None = None
        self._pending: dict[str, int] = {}
        self._pending_lock = threading.Lock()
        # Commands that raised something other than a file's own OSError,
        # reported with the failed files.
        self.errors: list[LostOutput] = []
        self.active = True
        # Functions in execvec must be in the same order as the CMD enums.
        self.execvec: tuple[Callable[..., None], ...] = (
            self.write,
            self.close_if_open,
            self.close_all,
            self.status,
            self.shutdown,
            self.open_as_new,
            self.close_all_after_write,
            self.closed_status,
            self.open_failures,
        )

    def submit(self, command: int, arguments: tuple[Any, ...]) -> None:
        """Queue a command, recording pending destinations without holding locks during I/O."""
        with self._pending_lock:
            if self.abandoned.is_set():
                raise _abandoned_writer_error(self)
            if command == self.CMD_WRITE:
                filename = arguments[0]
                self._pending[filename] = self._pending.get(filename, 0) + 1
            self.input_queue.put((command, arguments))

    def completed(self, filename: str, count: int) -> None:
        """Retire writes only after flushing them or recording their loss."""
        with self._pending_lock:
            remaining = self._pending.get(filename, 0) - count
            if remaining > 0:
                self._pending[filename] = remaining
            else:
                self._pending.pop(filename, None)

    def _resolved_write(self, requested: str, filename: str) -> None:
        """Move this write's accounting to the worker-resolved destination."""
        if requested == filename:
            return
        with self._pending_lock:
            count = self._pending.get(requested, 0)
            if not count:
                return
            if count == 1:
                del self._pending[requested]
            else:
                self._pending[requested] = count - 1
            self._pending[filename] = self._pending.get(filename, 0) + 1

    def __del__(self) -> None:
        try:
            self.close_all()
        except Exception:
            pass  # Best-effort cleanup at interpreter shutdown.

    @staticmethod
    def _on_file(fc: FileWriter.FileControl, action: Callable[[], None]) -> None:
        """Run *action* on *fc*; anything it raises fails that file alone."""
        try:
            action()
        except Exception as exc:
            fc.fail(fc.STATUS_WRITEFAILURE, exc)

    def _resolve_filename(self, filename: str) -> str:
        self.current_op = ("open", filename, time.monotonic())
        try:
            if self.abandoned.is_set():
                raise _abandoned_writer_error(self)
            return str(Path(filename).resolve())
        finally:
            self.current_op = None

    def close_all(self) -> None:
        for fc in getattr(self, "files", {}).values():
            self._on_file(fc, fc.close)

    def close_if_open(self, fn: str) -> None:
        filename = self._resolve_filename(fn)
        if filename in self.files:
            fc = self.files[filename]
            self._on_file(fc, fc.close)

    def closed_status(self) -> None:
        # Return CLOSED for anything other than OPEN or WAITING
        st = self.FileControl.STATUS_CLOSED
        for fc in self.files.values():
            if fc.status in (self.FileControl.STATUS_OPEN, self.FileControl.STATUS_WAITING):
                st = fc.status
                break
        self.return_msg_queue.put(st)

    def close_all_after_write(self) -> None:
        for fc in self.files.values():
            if fc.status != self.FileControl.STATUS_CLOSED and fc.status not in fc.FAILED:
                self._on_file(fc, fc.clean_close)

    def retry_waiting(self) -> None:
        """Re-attempt opening every file still waiting on a lock.

        Called periodically from the writer loop, so a locked file is retried
        (and its ``open_timeout`` honoured) even when the script writes nothing
        more to it.  Without this a waiting file never reached
        ``STATUS_OPENFAILURE`` and a flush waited on it forever.
        """
        for fc in self.files.values():
            if fc.status == self.FileControl.STATUS_WAITING:
                self._on_file(fc, fc.try_open)
                if fc.status == self.FileControl.STATUS_OPEN:
                    self._on_file(fc, fc.write_queue)

    def open_failures(self) -> None:
        """Report, and forget, every file whose output was lost.

        Puts a list of :class:`LostOutput` on the return queue, then the
        writer's own errors.  The failed entries are removed so a later
        write to the same path starts afresh.
        """
        failed = [
            LostOutput(
                fn,
                fc.dropped,
                fc.error,
                "open" if fc.status == fc.STATUS_OPENFAILURE else "write",
            )
            for fn, fc in self.files.items()
            if fc.status in fc.FAILED
        ]
        for lost in failed:
            del self.files[lost.filename]
        for fn, fc in self.files.items():
            if fc.abandoned:
                failed.append(LostOutput(fn, fc.abandoned, None, "closed"))
                fc.abandoned = 0
        failed += self.errors
        self.errors = []
        self.return_msg_queue.put(failed)

    def _file_control(self, filename: str) -> FileWriter.FileControl:
        """Get or create the control for a worker-resolved filename."""
        if filename not in self.files:
            self.files[filename] = self.FileControl(
                filename,
                open_timeout=self.open_timeout,
                encoding=self.file_encoding,
                writer=self,
            )
        return self.files[filename]

    def open_as_new(self, fn: str) -> None:
        fc = self._file_control(self._resolve_filename(fn))
        self._on_file(fc, fc.open_as_new)

    def status(self, fn: str) -> None:
        filename = self._resolve_filename(fn)
        if filename in self.files:
            self.return_msg_queue.put(self.files[filename].status)
        else:
            self.return_msg_queue.put(self.FileControl.STATUS_UNOPENED)

    def write(self, fn: str, content: str) -> None:
        filename = self._resolve_filename(fn)
        fc = self._file_control(filename)
        self._resolved_write(fn, filename)
        self._on_file(fc, lambda: fc.write(content))

    def shutdown(self) -> None:
        self.active = False
        self.close_all()

    def run(self) -> None:
        # Messages in the input queue consist of a 2-tuple, of which the first element
        # is a command and the second is a tuple of arguments for the function indicated
        # by that command.
        # Waiting files are retried on a timer rather than only when the queue
        # is idle: a caller polling CMD_CLOSED_STATUS keeps the queue busy.
        last_retry = time.monotonic()
        try:
            while self.active and not self.abandoned.is_set():
                try:
                    command, argtuple = self.input_queue.get(timeout=0.1)
                except queue.Empty:
                    pass
                else:
                    if self.abandoned.is_set():
                        break
                    try:
                        self.execvec[command](*argtuple)
                    except Exception as exc:
                        self._command_failed(command, argtuple, exc)
                if self.abandoned.is_set():
                    break
                if time.monotonic() - last_retry >= 0.1:
                    try:
                        self.retry_waiting()
                    except Exception as exc:
                        self.errors.append(LostOutput("", 0, str(exc), "writer"))
                    last_retry = time.monotonic()
        finally:
            if self.abandoned.is_set():
                self.active = False
                while True:
                    try:
                        self.input_queue.get_nowait()
                    except queue.Empty:
                        break
                for fc in self.files.values():
                    fc.discard()
                with self._pending_lock:
                    self._pending.clear()

    def _command_failed(self, command: int, argtuple: tuple[Any, ...], exc: Exception) -> None:
        """Record a command that raised, and still answer it if the caller waits for an answer.

        A file's own OSErrors are handled by its FileControl; this catches
        the rest, so one bad command cannot stop the thread (and with it
        every later write, to any file).
        """
        filename = argtuple[0] if argtuple and isinstance(argtuple[0], str) else ""
        dropped = 1 if command == self.CMD_WRITE else 0
        if dropped:
            self.completed(filename, dropped)
        lost = LostOutput(filename, dropped, str(exc), "writer")
        if command == self.CMD_OPEN_FAILURES:
            self.return_msg_queue.put([lost])
            return
        self.errors.append(lost)
        replies: dict[int, Any] = {
            self.CMD_GET_STATUS: self.FileControl.STATUS_CLOSED,
            self.CMD_CLOSED_STATUS: self.FileControl.STATUS_CLOSED,
        }
        if command in replies:
            self.return_msg_queue.put(replies[command])


def _never_opens(filename: str, exc: BaseException) -> bool:
    """Whether an open that raised *exc* would fail however long it is retried.

    Retrying exists for files another process holds for a moment (a backup
    or sync tool's lock, which Windows reports as a PermissionError).  A
    directory in the target's place, a parent that is a file, a read-only
    filesystem or an over-long name will not change by waiting.  A missing
    parent is still retried: on a network share it can be a dropped
    connection that comes back.
    """
    if isinstance(exc, (IsADirectoryError, NotADirectoryError)):
        return True
    if isinstance(exc, OSError) and exc.errno in (errno.EROFS, errno.ENAMETOOLONG):
        return True
    return os.path.isdir(filename)  # Windows reports opening a directory as PermissionError


def _writer_stopped(fw: FileWriter) -> bool:
    """Whether *fw* was started and has ended without being shut down."""
    return fw.ident is not None and fw.active and not fw.is_alive()


def _writer_stopped_error() -> ErrInfo:
    return ErrInfo(
        "error",
        other_msg="File output lost: the file writer stopped unexpectedly; output to files could not be written.",
    )


def _active_writer() -> FileWriter | None:
    """The active run's writer if it is running, else ``None``.

    Every entry point that puts a command on a writer's queue guards on this:
    with no writer running (test contexts that bypass the CLI and
    :func:`execsql.api.run`) a queued write would never be written, and a
    wait for a reply would block forever.  A writer that was started and
    stopped without being shut down raises :class:`ErrInfo`: its run's
    output is being lost, which is an error, not "no writer configured".
    """
    import execsql.state as _state

    fw = _state.filewriter
    if fw is None or fw.ident is None:
        return None
    if fw.abandoned.is_set():
        raise _abandoned_writer_error(fw)
    if _writer_stopped(fw):
        raise _writer_stopped_error()
    return fw if fw.is_alive() else None


def _abspath(filename: str) -> str:
    """*filename* made absolute against the working directory as it is now.

    Capture the current directory here so a later ``CD`` cannot redirect
    queued output. Physical resolution belongs to the writer: metadata I/O
    must not block the caller. Preserve ``..`` until symlinks are resolved.
    """
    return str(Path(filename).absolute())


#: Sentinel returned by :func:`_writer_reply` when the writer died before
#: answering.
_NO_REPLY = object()


def _abandoned_writer_error(fw: FileWriter) -> ErrInfo:
    return fw.output_error or ErrInfo(
        "error",
        other_msg="File output lost: the file writer was abandoned; queued output was discarded.",
    )


def _abandon_writer(fw: FileWriter, wait: float) -> ErrInfo:
    """Stop admission immediately; the daemon may still be inside its last I/O call."""
    with fw._pending_lock:
        if fw.output_error is not None:
            return fw.output_error
        operation = fw.current_op
        fw.abandoned.set()
        pending = tuple(fw._pending)
        if operation is not None:
            phase, filename, started = operation
            elapsed = time.monotonic() - started
            where = f"in {phase} of {filename}"
        else:
            elapsed = wait
            where = "while waiting for a file writer reply"
        queued = "; queued output files: " + ", ".join(pending) if pending else ""
        fw.output_error = ErrInfo(
            "error",
            other_msg=(
                f"File output lost: the file writer has been blocked for {elapsed:.3f} seconds {where}; "
                f"output queued after it was discarded{queued}. The in-progress I/O may complete later."
            ),
        )
        return fw.output_error


def _writer_deadline(fw: FileWriter, max_wait: float | None = None) -> tuple[float, float]:
    wait = fw.open_timeout + 5.0
    if max_wait is not None:
        wait = min(wait, max_wait)
    wait = max(0.0, wait)
    return time.monotonic() + wait, wait


def _writer_reply(fw: FileWriter, deadline: float, wait: float) -> Any:
    """Wait only until the caller's absolute deadline, checking worker liveness."""
    while True:
        if fw.abandoned.is_set():
            raise _abandoned_writer_error(fw)
        if not fw.is_alive():
            return _NO_REPLY
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise _abandon_writer(fw, wait)
        try:
            return fw.return_msg_queue.get(timeout=min(0.05, remaining))
        except queue.Empty:
            pass


def _filewriter_status(fw: FileWriter, filename: str, deadline: float, wait: float) -> int:
    fw.submit(FileWriter.CMD_GET_STATUS, (filename,))
    reply = _writer_reply(fw, deadline, wait)
    return FileWriter.FileControl.STATUS_CLOSED if reply is _NO_REPLY else cast(int, reply)


def filewriter_filestatus(filename: str) -> int:
    fw = _active_writer()
    if fw is None:
        return FileWriter.FileControl.STATUS_CLOSED
    deadline, wait = _writer_deadline(fw)
    return _filewriter_status(fw, _abspath(filename), deadline, wait)


#: Set once the first dropped write has been reported, so a script writing
#: thousands of lines warns once rather than per line.
_drop_warned = False


def _warn_write_dropped(filename: str) -> None:
    """Report, once per process, that file output is being discarded.

    Silently dropping a write is not a safe default: a script's logfile simply
    comes back empty and the run still reports success.  With no writer
    running there is nothing to hand the write to, so it is still dropped,
    but no longer without saying so.
    """
    global _drop_warned
    if _drop_warned:
        return
    _drop_warned = True
    try:
        from execsql.utils.errors import write_warning

        write_warning(
            f'no file writer is running; output to "{filename}" and any later file '
            "is discarded. Run the script through the CLI or execsql.api.run().",
            always=True,
        )
    except Exception:
        pass  # Never let the warning path break the caller.


def filewriter_write(filename: str, message: str) -> None:
    fw = _active_writer()
    if fw is None:
        _warn_write_dropped(filename)
        return
    from execsql.manifest import current

    if (manifest := current()) is not None:
        message = manifest.queued_write(filename, message)
    fw.submit(FileWriter.CMD_WRITE, (_abspath(filename), message))


def filewriter_open_as_new(filename: str) -> None:
    # FileWriter opens files in append mode ("a") by default.  This ensures that it
    # will be opened in write mode ("w") instead.  If the file is open, it will be closed.
    fw = _active_writer()
    if fw is None:
        _warn_write_dropped(filename)
        return
    fw.submit(FileWriter.CMD_OPEN_AS_NEW, (_abspath(filename),))


def filewriter_close(filename: str) -> None:
    """Release a writer-held path before synchronous output, using one bounded deadline."""
    fw = _active_writer()
    if fw is None:
        return
    filename = _abspath(filename)
    deadline, wait = _writer_deadline(fw)
    fw.submit(FileWriter.CMD_CLOSE_IF_OPEN, (filename,))
    while _filewriter_status(fw, filename, deadline, wait) == FileWriter.FileControl.STATUS_OPEN:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise _abandon_writer(fw, wait)
        time.sleep(min(0.05, remaining))


def filewriter_close_all_after_write(max_wait: float | None = None) -> None:
    """Flush and report output loss within one absolute deadline, including reply waits.

    The deadline is open_timeout + 5 seconds, capped by max_wait when supplied.
    On expiry the daemon is abandoned, not killed: its current I/O may finish
    later, but it will discard queued writes and close without flushing them.
    """
    fw = _active_writer()
    if fw is None:
        return
    deadline, wait = _writer_deadline(fw, max_wait)
    fw.submit(FileWriter.CMD_CLOSE_ALL_AFTER_WRITE, ())
    while True:
        fw.submit(FileWriter.CMD_CLOSED_STATUS, ())
        close_status = _writer_reply(fw, deadline, wait)
        if close_status is _NO_REPLY:
            raise _writer_stopped_error()
        if close_status == FileWriter.FileControl.STATUS_CLOSED:
            break
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise _abandon_writer(fw, wait)
        time.sleep(min(0.05, remaining))
    fw.submit(FileWriter.CMD_OPEN_FAILURES, ())
    failures = _writer_reply(fw, deadline, wait)
    if failures is _NO_REPLY:
        raise _writer_stopped_error()
    messages = [_lost_output_message(lost, fw.open_timeout) for lost in failures]
    if messages:
        raise ErrInfo("error", other_msg="File output lost: " + "; ".join(messages) + ".")


def _lost_output_message(lost: LostOutput, open_timeout: int) -> str:
    if lost.during == "open" and lost.error is None:
        cause = f"could not open {lost.filename} for writing within {open_timeout} seconds"
    elif lost.during == "open":
        cause = f"could not open {lost.filename} for writing ({lost.error})"
    elif lost.during == "write":
        cause = f"could not write {lost.filename} ({lost.error})"
    elif lost.during == "closed":
        cause = f"{lost.filename} was still locked by another process when it was closed"
    elif lost.filename:
        cause = f"file writer error on {lost.filename} ({lost.error})"
    else:
        cause = f"file writer error ({lost.error})"
    return f"{cause}; {lost.dropped} line(s) of output to it were discarded" if lost.dropped else cause


def filewriter_end(writer: FileWriter | None = None) -> None:
    """Request this writer's shutdown, or detach it immediately if already abandoned.

    A healthy worker closes its files and stops; a stalled one is abandoned
    after the capped join and may remain alive. Other runs' writers are left
    alone. The join is capped so an ``atexit`` handler cannot wedge
    interpreter shutdown on a writer stuck in I/O. An abandoned writer is
    detached immediately, without a second wait for its in-progress call.
    """
    import execsql.state as _state

    fw = writer if writer is not None else _state.filewriter
    if fw is None:
        return
    try:
        if fw.is_alive() and not fw.abandoned.is_set():
            fw.submit(FileWriter.CMD_SHUTDOWN, ())
            fw.join(timeout=5.0)
            if fw.is_alive():
                _abandon_writer(fw, 5.0)
    except Exception:
        pass  # Best-effort cleanup at interpreter shutdown.
    if _state.filewriter is fw:
        _state.filewriter = None


class EncodedFile:
    # A class providing an open method for an encoded file, allowing reading
    # and writing using unicode, without explicit decoding or encoding.
    def __repr__(self) -> str:
        return f"EncodedFile({self.filename!r}, {self.encoding!r})"

    def __init__(self, filename: str, file_encoding: str) -> None:
        self.filename = filename
        self.encoding = file_encoding
        self.bom_length = 0

        def detect_by_bom(path: str, default_enc: str) -> tuple:
            # Detect whether a file starts with a BOM, and if it does, return the encoding.
            # Otherwise, return the default encoding specified.
            with open(path, "rb") as f:
                raw = f.read(4)
            for enc, boms, bom_len in (
                ("utf-8-sig", (codecs.BOM_UTF8,), 3),
                ("utf_16", (codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE), 2),
                ("utf_32", (codecs.BOM_UTF32_LE, codecs.BOM_UTF32_BE), 4),
            ):
                if any(raw.startswith(bom) for bom in boms):
                    return enc, bom_len
            return default_enc, 0

        if Path(filename).exists():
            self.encoding, self.bom_length = detect_by_bom(filename, file_encoding)
        self.fo: io.TextIOWrapper | None = None

    def open(self, mode: str = "r", newline: str | None = None) -> io.TextIOWrapper:
        """Open the file in text mode.

        Args:
            mode: Any mode accepted by :func:`open`.
            newline: Passed straight to :func:`open`.  The default ``None``
                enables universal-newline translation, which rewrites every
                ``\n`` written as ``os.linesep`` — ``\r\n`` on Windows.  That
                is right for line terminators and wrong for data: a newline
                *inside* a quoted field is rewritten too, so the value read
                back is not the value exported.  Writers whose output can
                carry an embedded newline pass ``""`` to disable it.
        """
        import execsql.state as _state

        conf = _state.conf
        self.fo = cast(
            io.TextIOWrapper,
            open(  # noqa: SIM115
                file=self.filename,
                mode=mode,
                encoding=self.encoding,
                errors=conf.enc_err_disposition,
                newline=newline,
            ),
        )
        assert self.fo is not None
        return self.fo

    def close(self) -> None:
        if self.fo is not None:
            self.fo.close()
            self.fo = None

    # B11/F049: context-manager protocol so callers can use ``with
    # EncodedFile(...) as fh:`` and have the file closed automatically.
    # The previous code required every site to remember an explicit
    # close in a try/finally, which several call paths didn't do.
    def __enter__(self) -> io.TextIOWrapper:
        # Default to read mode when used directly as a context manager.
        # Callers that need a different mode should call ``open(mode)``
        # before entering the ``with`` block.
        if self.fo is None:
            self.open("r")
        assert self.fo is not None
        return self.fo

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.close()


class Logger:
    # A custom logger for execsql that writes several different types of messages to a log file.
    log_file: io.TextIOWrapper | None = None
    _COMMON_SECRET_PATTERNS = (
        re.compile(r"(?i)(://[^/\s:@]+:)([^@\s]+)(@)"),
        re.compile(r"(?i)\b(password|passwd|token|secret|api[_-]?key|private[_-]?key|webhook)(\s*[=:]\s*)([^\s,;]+)"),
        re.compile(r"\bsk-(?:live|test)-[A-Za-z0-9_-]+\b"),
        re.compile(r"\bAKIA[A-Z0-9]{12,}\b"),
        re.compile(r"\bgh[pousr]_[A-Za-z0-9_]{20,}\b"),
        re.compile(r"\beyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\b"),
    )

    def __repr__(self) -> str:
        return f"Logger({self.script_file_name!r}, {self.db_name!r}, {self.server_name!r}, {self.cmdline_options!r}, {self.log_file_name!r})"

    def __init__(
        self,
        script_file_name: str,
        db_name: str,
        server_name: str | None,
        cmdline_options: dict,
        user_logfile: bool = False,
        log_file_name: str | None = None,
    ) -> None:
        import getpass
        from execsql.utils.errors import exception_desc, exit_now, file_size_date

        # For Access and SQLite, 'db_name' should be the file name and 'server_name' should be null.
        self.script_file_name = script_file_name
        self.db_name = db_name
        self.server_name = server_name
        self.cmdline_options = cmdline_options
        self._redaction_values: list[str] = []
        # Of those, the -a / --var values: masked in the log, not in the manifest.
        self._argument_values: set[str] = set()
        if log_file_name:
            self.log_file_name = log_file_name
        else:
            if user_logfile:
                self.log_file_name = str(Path("~/execsql.log").expanduser())
            else:
                self.log_file_name = str(Path(os.getcwd()) / "execsql.log")
        self._rotate_if_needed()
        f_exists = Path(self.log_file_name).is_file()
        if f_exists:
            try:
                os.chmod(self.log_file_name, os.stat(self.log_file_name).st_mode | stat.S_IWRITE)
            except Exception:
                # Ignore exception; if the file is not set to writeable, opening it will raise an exception.
                pass
        try:
            import execsql.state as _state

            ef = EncodedFile(self.log_file_name, _state.logfile_encoding)
            self.log_file = ef.open("a")
        except Exception:
            errmsg = f"Can't open log file {self.log_file_name}"
            e = ErrInfo("exception", exception_msg=exception_desc(), other_msg=errmsg)
            exit_now(1, e, errmsg)
        # B12/F017: tighten log file mode to 0o600 on POSIX. The log
        # captures substituted SQL, -a values, env vars, and DSN URLs;
        # the default umask (typically 022) leaves it world-readable.
        if os.name == "posix":
            try:
                os.chmod(self.log_file_name, 0o600)
            except Exception:
                pass  # Best-effort hardening; don't break logging if chmod fails.
        if not f_exists:
            self.writelog(
                "# Execsql log.\n# The first value on each line is the record type.\n"
                "# The second value is the run identifier.\n# See the documentation for details.\n",
            )
        import datetime as _datetime

        _now = _datetime.datetime.now()
        self.run_start = _now
        self._run_clock = time.monotonic()
        self._run_context = _state.get_context()
        self.warning_count = 0
        self.run_id = _now.strftime("%Y%m%d_%H%M_%S_") + f"{_now.microsecond // 1000:03d}"
        self.user = getpass.getuser()
        sz: int
        dt: str
        abs_script: str
        if script_file_name and Path(script_file_name).is_file():
            sz, dt = file_size_date(script_file_name)
            abs_script = str(Path(script_file_name).resolve())
        else:
            sz, dt = 0, ""
            abs_script = script_file_name or "<inline>"
        msg = "run\t{}\t{}\t{}\t{}\t{}\t{}\n".format(
            self.run_id,
            abs_script,
            dt,
            sz,
            self.user,
            ", ".join([f"{k}: {cmdline_options[k]}" for k in cmdline_options]),
        )
        self.writelog(self._redact(msg) or "")
        if server_name:
            msg = f"run_db_server\t{self.run_id}\t{self._redact(server_name)}\t{self._redact(db_name)}\n"
        else:
            msg = f"run_db_file\t{self.run_id}\t{self._redact(db_name)}\n"
        self.writelog(msg)
        self.seq_no = 0
        atexit.register(self.close)
        self.exit_type = "unknown"
        self.exit_scriptfile: str | None = None
        self.exit_lno: int | None = None
        self.exit_description: str | None = None
        self._exit_written = False
        atexit.register(self.log_exit)

    def _ts(self) -> str:
        import datetime as _datetime

        return _datetime.datetime.now().isoformat(timespec="seconds")

    def add_redaction_value(self, value: str | None, *, argument: bool = False) -> None:
        """Mask *value* in every later log record.

        *argument* marks an ``-a`` / ``--var`` value: it may be a secret, so
        the log masks it, but it is just as often part of a path, so the
        ``--manifest`` JSON (``redact(..., arguments=False)``) does not.  A
        value registered both ways is a secret.
        """
        if value is None:
            return
        value = str(value)
        if not value:
            return
        if not argument:
            self._argument_values.discard(value)
        if value in self._redaction_values:
            return
        self._redaction_values.append(value)
        if argument:
            self._argument_values.add(value)

    def _redact(self, msg: str | None, *, arguments: bool = True) -> str | None:
        """*msg* with registered secrets and common secret shapes replaced by ``***``.

        Every record applies it to its free-text fields (messages, names,
        paths), never to a whole line: a registered value can be as short as
        a ``-a 2024`` argument, which would otherwise mask timestamps and
        sequence numbers.
        """
        if msg is None:
            return None
        redacted = str(msg)
        for value in sorted(self._redaction_values, key=len, reverse=True):
            if arguments or value not in self._argument_values:
                redacted = redacted.replace(value, "***")
        for pattern in self._COMMON_SECRET_PATTERNS:
            if pattern.pattern.startswith("(?i)(://"):
                redacted = pattern.sub(r"\1***\3", redacted)
            elif "password|passwd|token" in pattern.pattern:
                redacted = pattern.sub(r"\1\2***", redacted)
            else:
                redacted = pattern.sub("***", redacted)
        return redacted

    def _rotate_if_needed(self) -> None:
        try:
            import execsql.state as _state

            max_mb = getattr(_state.conf, "max_log_size_mb", 0) if _state.conf else 0
        except Exception:
            max_mb = 0
        if max_mb > 0 and Path(self.log_file_name).is_file():
            size_mb = Path(self.log_file_name).stat().st_size / (1024 * 1024)
            if size_mb >= max_mb:
                rotated = self.log_file_name + ".1"
                try:
                    if Path(rotated).exists():
                        os.remove(rotated)
                    os.rename(self.log_file_name, rotated)
                except Exception:
                    pass  # Log rotation is best-effort; file may be locked.

    def writelog(self, msg: str) -> None:
        if self.log_file is not None:
            self.log_file.write(msg)

    def close(self) -> None:
        if self.log_file:
            self.log_file.close()
            self.log_file = None

    def log_db_connect(self, db: Any) -> None:
        self.seq_no += 1
        msg = f"connect\t{self.run_id}\t{self.seq_no}\t{self._ts()}\t{self._redact(db.name())}\n"
        self.writelog(msg)

    def log_action_export(self, line_no: int, query_name: str, export_file_name: str) -> None:
        self.seq_no += 1
        description = self._redact(f"Query {query_name} exported to {export_file_name}")
        msg = f"action\t{self.run_id}\t{self.seq_no}\t{self._ts()}\texport\t{line_no}\t{description}\n"
        self.writelog(msg)

    def log_status_exception(self, msg: str | None) -> None:
        msg = self._redact(None if not msg else msg.replace("\n", ""))
        self.seq_no += 1
        wmsg = f"status\t{self.run_id}\t{self.seq_no}\t{self._ts()}\texception\t{msg or ''}\n"
        self.writelog(wmsg)

    def log_status_error(self, msg: str | None) -> None:
        msg = self._redact(None if not msg else msg.replace("\n", ""))
        self.seq_no += 1
        wmsg = f"status\t{self.run_id}\t{self.seq_no}\t{self._ts()}\terror\t{msg or ''}\n"
        self.writelog(wmsg)

    def log_status_info(self, msg: str | None) -> None:
        msg = self._redact(None if not msg else msg.replace("\n", ""))
        self.seq_no += 1
        wmsg = f"status\t{self.run_id}\t{self.seq_no}\t{self._ts()}\tinfo\t{msg or ''}\n"
        self.writelog(wmsg)

    def log_transfer(
        self,
        operation: str,
        outcome: str,
        fields: dict[str, str],
        *,
        rows: int | None = None,
        count_name: str = "rows_loaded",
        duration: float | None = None,
    ) -> None:
        """Write ordinary info records with redacted, single-line transfer details."""
        details = "; ".join(f"{key}={self._redact(value)!r}" for key, value in fields.items())
        if outcome != "started":
            details += f"; {count_name}={rows if rows is not None else 'unknown'}"
        if duration is not None:
            details += f"; duration={duration:.3f}s"
        self.seq_no += 1
        self.writelog(f"status\t{self.run_id}\t{self.seq_no}\t{self._ts()}\tinfo\t{operation} {outcome}: {details}\n")
        if self.log_file is not None:
            self.log_file.flush()

    def log_status_warning(self, msg: str | None) -> None:
        self.warning_count += 1
        msg = self._redact(None if not msg else msg.replace("\n", ""))
        self.seq_no += 1
        wmsg = f"status\t{self.run_id}\t{self.seq_no}\t{self._ts()}\twarning\t{msg or ''}\n"
        self.writelog(wmsg)

    def log_sql_query(self, sql: str, db_name: str, line_no: int | None = None) -> None:
        """Log an executed SQL statement for audit purposes."""
        cleaned = self._redact(sql.replace("\n", " ").replace("\t", " ")) or ""
        if len(cleaned) > 2000:
            cleaned = cleaned[:2000] + "..."
        self.seq_no += 1
        lno = line_no if line_no is not None else 0
        wmsg = f"sql\t{self.run_id}\t{self.seq_no}\t{self._ts()}\t{db_name}\t{lno}\t{cleaned}\n"
        self.writelog(wmsg)

    def log_user_msg(self, msg: str | None) -> None:
        msg = self._redact(None if not msg else msg.replace("\n", ""))
        if msg != "":
            self.seq_no += 1
            wmsg = f"user_msg\t{self.run_id}\t{self.seq_no}\t{self._ts()}\tinfo\t{msg}\n"
            self.writelog(wmsg)

    def log_exit_end(self, script_file_name: str | None = None, line_no: int | None = None) -> None:
        # Save values to be used by exit() function triggered on program exit
        self.exit_type = "end_of_script"
        self.exit_scriptfile = script_file_name
        self.exit_lno = line_no
        self.exit_description = None

    def log_exit_halt(self, script_file_name: str, line_no: int, msg: str | None = None) -> None:
        # Save values to be used by exit() function triggered on program exit
        self.exit_type = "halt"
        self.exit_scriptfile = script_file_name
        self.exit_lno = line_no
        self.exit_description = None if not msg else msg.replace("\n", "")

    def log_exit_interrupted(self) -> None:
        # Save values to be used by exit() function triggered on program exit
        self.exit_type = "interrupted"
        self.exit_scriptfile = None
        self.exit_lno = None
        self.exit_description = None

    def log_exit_terminated(self) -> None:
        # Save values to be used by exit() function triggered on program exit
        self.exit_type = "terminated"
        self.exit_scriptfile = None
        self.exit_lno = None
        self.exit_description = None

    def log_exit_error(self, msg: str | None) -> None:
        # Save values to be used by exit() function triggered on program exit
        self.exit_type = "error"
        self.exit_scriptfile = None
        self.exit_lno = None
        self.exit_description = self._redact(None if not msg else msg.replace("\n", ""))

    def log_exit(self, exit_status: int | None = None) -> None:
        """Write the summary and final ``exit`` once; ``atexit`` is the fallback for an unclassified exit."""
        if self._exit_written:
            return
        from execsql.utils.transfers import finish_active_transfer

        finish_active_transfer(self, "interrupted" if self.exit_type in ("interrupted", "terminated") else "failed")
        self._exit_written = True
        elapsed = time.monotonic() - self._run_clock
        if exit_status is None:
            exit_status = {"end_of_script": 0, "interrupted": 130, "terminated": 143}.get(self.exit_type)
        ctx = self._run_context
        errors = len(ctx.status.error_history) if ctx.status is not None else 0
        if ctx.halt_output_error is not None:
            errors += 1
        if self.exit_type in ("interrupted", "terminated", "unknown"):
            outcome = self.exit_type
        elif exit_status == 0:
            outcome = "completed_with_errors" if errors else "success"
        elif self.exit_type == "halt":
            outcome = "halted"
        else:
            outcome = "failed"
        # Only generated metadata: argument/secret replacement must not hide counts or timestamps.
        self.seq_no += 1
        summary = (
            f"Run finished: {outcome}; exit={exit_status if exit_status is not None else 'unknown'}; "
            f"attempted={ctx.cmds_run}; errors={errors}; warnings={self.warning_count}; duration={elapsed:.3f}s"
        )
        self.writelog(f"status\t{self.run_id}\t{self.seq_no}\t{self._ts()}\tinfo\t{summary}\n")
        wmsg = "exit\t{}\t{}\t{}({})\t{}\t{:.1f}s\n".format(
            self.run_id,
            self.exit_type,
            self._redact(self.exit_scriptfile) or "",
            str(self.exit_lno or ""),
            self._redact(self.exit_description) or "",  # a HALT MESSAGE can hold any variable's value
            elapsed,
        )
        self.writelog(wmsg)


def register_secret(value: str | None) -> None:
    """Keep *value* out of the active run's log from now on.

    Called wherever a secret enters the run — a password typed at a prompt,
    one read from a config file, DSN or keyring, a decrypted value — so a
    later SQL statement, ``SYSTEM_CMD`` or error message that contains it is
    logged with ``***`` instead.  A no-op when the run has no log.
    """
    import execsql.state as _state

    add = getattr(_state.exec_log, "add_redaction_value", None)
    if add is not None:
        add(value)


def redact(text: str, *, arguments: bool = True) -> str:
    """*text* with the active run's registered secrets and common secret shapes replaced by ``***``.

    With *arguments* false, ``-a`` / ``--var`` values are left as they are
    (see :meth:`Logger.add_redaction_value`).
    """
    import execsql.state as _state

    redactor = getattr(_state.exec_log, "_redact", None)
    return (redactor(text, arguments=arguments) or "") if redactor is not None else text


class TempFileMgr:
    def __repr__(self) -> str:
        return "TempFileMgr()"

    def __init__(self) -> None:
        # Initialize a list of temporary file names.
        self.temp_file_names: list = []
        self._temp_dirs: dict[Path, tuple[int, int]] = {}
        # One process-wide exit hook cleans every live manager; registering a
        # hook per instance would add one for every execsql.run() call.
        _live_tempfile_mgrs.add(self)

    def new_temp_fn(self) -> str:
        # Create a temp file securely via mkstemp (avoids TOCTOU race).
        fd, fn = tempfile.mkstemp()
        os.close(fd)
        self.temp_file_names.append(fn)
        return fn

    def new_temp_dir(self, parent: str | None = None) -> str:
        """Create an owned directory beneath the supplied root or OS temp directory."""
        root = Path(parent or tempfile.gettempdir()).resolve()
        path = Path(tempfile.mkdtemp(prefix="execsql-", dir=root))
        info = path.lstat()
        self._temp_dirs[path] = (info.st_dev, info.st_ino)
        return str(path)

    def remove_all(self) -> None:
        for fn in self.temp_file_names:
            if Path(fn).exists():
                try:
                    # This may fail if the user has it open; let it go.
                    os.unlink(fn)
                except Exception:
                    pass
        self.temp_file_names = []
        self.remove_temp_dirs()

    @property
    def has_temp_dirs(self) -> bool:
        return bool(self._temp_dirs)

    def remove_temp_dirs(self, original_cwd: str | None = None) -> None:
        if not self._temp_dirs:
            return
        try:
            cwd = Path.cwd().resolve()
        except OSError:
            cwd = None
        for path, identity in self._temp_dirs.items():
            try:
                info = path.lstat()
                if stat.S_ISDIR(info.st_mode) and (info.st_dev, info.st_ino) == identity:
                    # Windows holds the working directory open until we leave it.
                    if cwd is not None and cwd.is_relative_to(path):
                        if original_cwd is not None:
                            try:
                                os.chdir(original_cwd)
                            except OSError:
                                os.chdir(path.parent)
                        else:
                            os.chdir(path.parent)
                        cwd = Path.cwd().resolve()
                        if cwd.is_relative_to(path):
                            os.chdir(path.parent)
                            cwd = path.parent
                    shutil.rmtree(path)
            except OSError:
                pass  # Best-effort cleanup, as for SUB_TEMPFILE.
        self._temp_dirs.clear()


_live_tempfile_mgrs: weakref.WeakSet[TempFileMgr] = weakref.WeakSet()


@atexit.register
def _remove_all_temp_files() -> None:
    for mgr in list(_live_tempfile_mgrs):
        mgr.remove_all()
