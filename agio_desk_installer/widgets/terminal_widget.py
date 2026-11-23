"""Cross-platform terminal widget for PySide6.

Layers:
- TerminalProcess: PTY (POSIX) / ConPTY (Windows) process wrapper.
- TerminalView: pyte-backed terminal renderer.
- TerminalWidget: composition with keyboard input, send_line(), read-only mode.
"""
from __future__ import annotations

import codecs
import os
import re
import shlex
import signal
import struct
import sys
import time
from typing import Optional

import pyte
from PySide6.QtCore import (
    QObject,
    QPointF,
    QRectF,
    QSize,
    QSocketNotifier,
    Qt,
    QTimer,
    Signal,
)
from PySide6.QtGui import (
    QColor,
    QFont,
    QFontDatabase,
    QFontMetricsF,
    QKeyEvent,
    QMouseEvent,
    QPainter,
    QWheelEvent,
)
from PySide6.QtWidgets import (
    QApplication,
    QHBoxLayout,
    QMenu,
    QVBoxLayout,
    QWidget,
)

DEFAULT_FG = "#d0d0d0"
DEFAULT_BG = "#101010"
CURSOR_COLOR = "#d0d0d0"
SELECTION_BG = "#264f78"

_ANSI_RE = re.compile(
    r"\x1B(?:"
    r"\[[0-?]*[ -/]*[@-~]"          # CSI ... final byte
    r"|\][^\x07\x1B]*(?:\x07|\x1B\\)"  # OSC ... BEL or ST
    r"|[@-Z\\-_]"                   # two-character escape
    r")"
)


def strip_ansi(text: str) -> str:
    """Remove ANSI escape sequences from decoded terminal output."""
    return _ANSI_RE.sub("", text)

ANSI_COLORS = {
    "black": "#000000",
    "red": "#cd0000",
    "green": "#00cd00",
    "brown": "#cdcd00",
    "blue": "#0000ee",
    "magenta": "#cd00cd",
    "cyan": "#00cdcd",
    "white": "#e5e5e5",
    "brightblack": "#7f7f7f",
    "brightred": "#ff0000",
    "brightgreen": "#00ff00",
    "brightbrown": "#ffff00",
    "brightyellow": "#ffff00",
    "brightblue": "#5c5cff",
    "brightmagenta": "#ff00ff",
    "brightcyan": "#00ffff",
    "brightwhite": "#ffffff",
    "bfightmagenta": "#ff00ff",
}

DEFAULT_COLORS = {
    "text": DEFAULT_FG,
    "background": DEFAULT_BG,
    "cursor": CURSOR_COLOR,
    "prompt_user": ANSI_COLORS["green"],
    "prompt_path": ANSI_COLORS["blue"],
}
DEFAULT_ANSI_COLORS = dict(ANSI_COLORS)

PROMPT_USER_ATTRS = frozenset(("green", "brightgreen"))
PROMPT_PATH_ATTRS = frozenset(("blue", "brightblue"))


def _ansi_color(name: str, fallback: str, ansi: dict[str, str]) -> QColor:
    if name in (None, "default"):
        return QColor(fallback)
    value = ansi.get(name)
    if value is None and len(name) == 6:
        value = "#" + name
    return QColor(value) if value else QColor(fallback)


def _foreground_category(char) -> tuple[str, Optional[str]]:
    """Map a pyte cell to a color category, using only its ANSI attributes."""
    fg = char.fg
    if fg in (None, "default"):
        return "text", None
    if char.bold and fg in PROMPT_USER_ATTRS:
        return "prompt_user", None
    if char.bold and fg in PROMPT_PATH_ATTRS:
        return "prompt_path", None
    return "ansi", fg


def _checked_color(value: str, name: str) -> str:
    color = QColor(value)
    if not color.isValid():
        raise ValueError(f"invalid {name} color: {value!r}")
    return color.name()


def _output_bytes(text: str, newline: bool) -> bytes:
    return (text + ("\r\n" if newline else "")).encode("utf-8")


class TerminalProcess(QObject):
    """Run a child process behind a real pseudo-terminal."""

    dataReceived = Signal(bytes)
    finished = Signal(int)

    def __init__(self, parent: Optional[QObject] = None) -> None:
        super().__init__(parent)
        self._notifier: Optional[QSocketNotifier] = None
        self._poll = QTimer(self)
        self._poll.setInterval(100)
        self._poll.timeout.connect(self._check_finished)
        self._pid: Optional[int] = None
        self._master_fd: Optional[int] = None
        self._proc = None
        self._rows = 24
        self._cols = 80
        self._finished_emitted = False

    def start(self, cmd, rows: int, cols: int, cwd: Optional[str] = None) -> None:
        if isinstance(cmd, str):
            cmd = shlex.split(cmd, posix=(sys.platform != "win32"))
        if self.is_running():
            self.terminate()
        self._finished_emitted = False
        self._rows = max(1, int(rows))
        self._cols = max(1, int(cols))
        if sys.platform == "win32":
            self._start_windows(list(cmd), self._rows, self._cols, cwd)
        else:
            self._start_posix(list(cmd), self._rows, self._cols, cwd)

    def is_running(self) -> bool:
        return self._pid is not None or self._proc is not None

    def write(self, data: bytes) -> None:
        if not isinstance(data, (bytes, bytearray, memoryview)):
            raise TypeError("write() expects bytes")
        payload = bytes(data)
        if self._master_fd is not None:
            try:
                os.write(self._master_fd, payload)
            except OSError:
                pass
        elif self._proc is not None:
            try:
                self._proc.write(payload.decode("utf-8", "replace"))
            except (EOFError, OSError):
                pass

    def resize(self, rows: int, cols: int) -> None:
        rows = max(1, int(rows))
        cols = max(1, int(cols))
        self._rows, self._cols = rows, cols
        if self._master_fd is not None:
            import fcntl
            import termios

            try:
                packed = struct.pack("HHHH", rows, cols, 0, 0)
                fcntl.ioctl(self._master_fd, termios.TIOCSWINSZ, packed)
            except OSError:
                pass
        elif self._proc is not None:
            try:
                self._proc.setwinsize(rows, cols)
            except Exception:
                pass

    def terminate(self) -> None:
        if self._pid is not None:
            try:
                os.kill(self._pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            deadline = time.monotonic() + 0.5
            reaped = False
            while time.monotonic() < deadline:
                try:
                    pid, _ = os.waitpid(self._pid, os.WNOHANG)
                except ChildProcessError:
                    pid = self._pid
                if pid:
                    reaped = True
                    break
                time.sleep(0.02)
            if not reaped:
                try:
                    os.kill(self._pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                try:
                    os.waitpid(self._pid, 0)
                except ChildProcessError:
                    pass
            self._pid = None
        if self._proc is not None:
            try:
                self._proc.terminate(force=True)
            except Exception:
                pass
            self._cleanup_windows()
        self._close_posix_fd()
        self._stop_notifier()
        self._poll.stop()

    def fileno(self) -> int:
        if self._master_fd is not None:
            return self._master_fd
        if self._proc is not None:
            return self._proc.fileno()
        return -1

    def read(self) -> bytes:
        if self._master_fd is not None:
            try:
                return os.read(self._master_fd, 65536)
            except (BlockingIOError, OSError):
                return b""
        if self._proc is not None:
            try:
                return self._proc.read(65536).encode("utf-8", "replace")
            except (EOFError, OSError):
                return b""
        return b""

    def _start_posix(self, cmd, rows: int, cols: int, cwd: Optional[str]) -> None:
        import pty

        pid, master_fd = pty.fork()
        if pid == 0:
            try:
                if cwd:
                    os.chdir(cwd)
                os.execvpe(cmd[0], cmd, os.environ.copy())
            except BaseException as exc:
                try:
                    os.write(2, f"{exc}\n".encode("utf-8", "replace"))
                except OSError:
                    pass
                os._exit(127)
        self._pid = pid
        self._master_fd = master_fd
        os.set_blocking(master_fd, False)
        self.resize(rows, cols)
        self._notifier = QSocketNotifier(
            master_fd, QSocketNotifier.Type.Read, self
        )
        self._notifier.activated.connect(self._read_posix)
        self._poll.start()

    def _read_posix(self, *args) -> None:
        if self._master_fd is None:
            return
        try:
            data = os.read(self._master_fd, 65536)
        except BlockingIOError:
            return
        except OSError:
            self._close_posix_fd()
            self._check_finished()
            return
        if not data:
            self._close_posix_fd()
            self._check_finished()
            return
        self.dataReceived.emit(data)

    def _drain_posix(self) -> None:
        while self._master_fd is not None:
            try:
                data = os.read(self._master_fd, 65536)
            except (BlockingIOError, OSError):
                break
            if not data:
                break
            self.dataReceived.emit(data)

    def _close_posix_fd(self) -> None:
        self._stop_notifier()
        if self._master_fd is not None:
            try:
                os.close(self._master_fd)
            except OSError:
                pass
            self._master_fd = None

    def _start_windows(
        self,
        cmd,
        rows: int,
        cols: int,
        cwd: Optional[str],
    ) -> None:
        from winpty import PtyProcess

        self._proc = PtyProcess.spawn(
            cmd,
            cwd=cwd,
            dimensions=(rows, cols),
        )
        self._notifier = QSocketNotifier(
            self._proc.fileno(),
            QSocketNotifier.Type.Read,
            self,
        )
        self._notifier.activated.connect(self._read_windows)
        self._poll.start()

    def _read_windows(self, *args) -> None:
        if self._proc is None:
            return
        try:
            text = self._proc.read(65536)
        except (EOFError, OSError):
            self._close_windows_fd()
            return
        if text:
            self.dataReceived.emit(text.encode("utf-8", "replace"))

    def _drain_windows(self, idle_timeout: float = 0.1) -> None:
        if self._proc is None:
            return
        import select

        try:
            fd = self._proc.fileno()
        except Exception:
            return
        while True:
            try:
                ready, _, _ = select.select([fd], [], [], idle_timeout)
            except (OSError, ValueError):
                return
            if not ready:
                return
            try:
                text = self._proc.read(65536)
            except (EOFError, OSError):
                return
            if not text:
                return
            self.dataReceived.emit(text.encode("utf-8", "replace"))

    def _close_windows_fd(self) -> None:
        self._stop_notifier()

    def _cleanup_windows(self) -> None:
        self._close_windows_fd()
        if self._proc is not None:
            try:
                self._proc.close(force=True)
            except Exception:
                pass
            self._proc = None

    def _stop_notifier(self) -> None:
        if self._notifier is not None:
            self._notifier.setEnabled(False)
            self._notifier.deleteLater()
            self._notifier = None

    def _check_finished(self) -> None:
        if self._pid is not None:
            try:
                pid, status = os.waitpid(self._pid, os.WNOHANG)
            except ChildProcessError:
                pid, status = self._pid, 0
            if pid == 0:
                return
            self._pid = None
            if hasattr(os, "waitstatus_to_exitcode"):
                code = os.waitstatus_to_exitcode(status)
            else:
                code = status >> 8
            self._drain_posix()
            self._close_posix_fd()
            self._emit_finished(code)
            return

        if self._proc is not None:
            try:
                alive = self._proc.isalive()
            except Exception:
                alive = False
            if alive:
                return
            try:
                code = int(self._proc.exitstatus)
            except Exception:
                code = -1
            self._drain_windows()
            self._cleanup_windows()
            self._emit_finished(code)

    def _emit_finished(self, code: int) -> None:
        if self._finished_emitted:
            return
        self._finished_emitted = True
        self._poll.stop()
        self.finished.emit(code)


class _TrackedScreen(pyte.HistoryScreen):
    """HistoryScreen that counts rows dropped from the front of the stream."""

    def __init__(self, *args, **kwargs) -> None:
        self.rows_dropped = 0
        super().__init__(*args, **kwargs)

    def index(self) -> None:
        top, bottom = self.margins or (0, self.lines - 1)
        if self.cursor.y == bottom:
            history = self.history.top
            if history.maxlen == 0 or len(history) == history.maxlen:
                self.rows_dropped += 1
        super().index()


class TerminalView(QWidget):
    """Render a pyte screen with QPainter and feed it PTY bytes."""

    dataToSend = Signal(bytes)
    sizeChanged = Signal(int, int)

    def __init__(
        self,
        parent: Optional[QWidget] = None,
        max_lines: int = 2000,
    ) -> None:
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent, True)
        self._max_lines = max(0, int(max_lines))
        self._colors = dict(DEFAULT_COLORS)
        self._ansi_colors = dict(DEFAULT_ANSI_COLORS)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self._font = QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont)
        self._font.setPointSize(10)
        self._metrics = QFontMetricsF(self._font)
        self._cell_w = max(1.0, self._metrics.horizontalAdvance("M"))
        self._cell_h = max(1.0, self._metrics.lineSpacing())
        self._ascent = self._metrics.ascent()
        self._fonts = {}
        for bold in (False, True):
            for italics in (False, True):
                font = QFont(self._font)
                font.setBold(bold)
                font.setItalic(italics)
                self._fonts[(bold, italics)] = font
        self._decoder = codecs.getincrementaldecoder("utf-8")("replace")
        self._pyte = _TrackedScreen(80, 24, history=self._max_lines)
        self._stream = pyte.Stream(self._pyte)
        self._scroll_offset = 0
        self._read_only = False
        self._selection = None
        self._dragging = False
        self._rows_seen = 0

    @property
    def rows(self) -> int:
        return self._pyte.lines

    @property
    def cols(self) -> int:
        return self._pyte.columns

    @property
    def scroll_offset(self) -> int:
        return self._scroll_offset

    @property
    def read_only(self) -> bool:
        return self._read_only

    @property
    def pyte_screen(self):
        return self._pyte

    @property
    def max_lines(self) -> int:
        return self._max_lines

    def set_colors(
        self,
        text: Optional[str] = None,
        background: Optional[str] = None,
        cursor: Optional[str] = None,
        prompt_user: Optional[str] = None,
        prompt_path: Optional[str] = None,
        ansi: Optional[dict[str, str]] = None,
    ) -> None:
        updates = {}
        for name, value in (
            ("text", text),
            ("background", background),
            ("cursor", cursor),
            ("prompt_user", prompt_user),
            ("prompt_path", prompt_path),
        ):
            if value is not None:
                updates[name] = _checked_color(value, name)
        ansi_updates = {}
        for name, value in (ansi or {}).items():
            ansi_updates[name] = _checked_color(value, f"ansi.{name}")
        self._colors.update(updates)
        self._ansi_colors.update(ansi_updates)
        self.update()

    def colors(self) -> dict:
        return {**self._colors, "ansi": dict(self._ansi_colors)}

    def reset_colors(self) -> None:
        self._colors = dict(DEFAULT_COLORS)
        self._ansi_colors = dict(DEFAULT_ANSI_COLORS)
        self.update()

    def feed(self, data: bytes) -> None:
        before = len(self._pyte.history.top)
        text = self._decoder.decode(data)
        if text:
            self._stream.feed(text)
        after = len(self._pyte.history.top)
        if self._scroll_offset > 0 and after > before:
            self._scroll_offset += after - before
        self._scroll_offset = min(self._scroll_offset, after)
        dropped = self._pyte.rows_dropped - self._rows_seen
        if dropped:
            self._rows_seen = self._pyte.rows_dropped
            self._shift_selection(dropped)
        self.update()

    def append_text(self, text: str, newline: bool = True) -> None:
        """Render text as if the process had written it to the terminal."""
        self.feed(_output_bytes(text, newline))

    def text(self) -> str:
        return "\n".join(line.rstrip() for line in self._pyte.display)

    def char_at(self, row: int, col: int):
        return self._pyte.buffer[row][col]

    def _row_at(self, abs_row: int):
        offset = abs_row - self._pyte.rows_dropped
        total = len(self._pyte.history.top)
        if 0 <= offset < total:
            return self._pyte.history.top[offset]
        index = offset - total
        if 0 <= index < self._pyte.lines:
            return self._pyte.buffer.get(index)
        return None

    def _selection_bounds(self):
        if self._selection is None:
            return None
        first, second = self._selection
        if (first[0], first[1]) > (second[0], second[1]):
            first, second = second, first
        return first, second

    def _selection_columns(self, abs_row: int):
        bounds = self._selection_bounds()
        if bounds is None:
            return None
        first, second = bounds
        if abs_row < first[0] or abs_row > second[0]:
            return None
        start = first[1] if abs_row == first[0] else 0
        end = second[1] if abs_row == second[0] else self._pyte.columns - 1
        if start > end:
            return None
        return start, end

    def _shift_selection(self, dropped: int) -> None:
        if self._selection is None:
            return
        first, second = self._selection
        if min(first[0], second[0]) < self._pyte.rows_dropped:
            self._selection = None
            return
        self._selection = (
            (first[0] - dropped, first[1]),
            (second[0] - dropped, second[1]),
        )

    def selection_text(self) -> str:
        bounds = self._selection_bounds()
        if bounds is None:
            return ""
        first, second = bounds
        lines = []
        for abs_row in range(first[0], second[0] + 1):
            row = self._row_at(abs_row)
            if row is None:
                continue
            start = first[1] if abs_row == first[0] else 0
            end = second[1] if abs_row == second[0] else self._pyte.columns - 1
            text = "".join(
                row[x].data for x in range(start, min(end, self._pyte.columns - 1) + 1)
            )
            lines.append(text.rstrip())
        return "\n".join(lines)

    def clear_selection(self) -> None:
        if self._selection is not None:
            self._selection = None
            self.update()

    def select_all(self) -> None:
        first = self._pyte.rows_dropped
        last = (
            self._pyte.rows_dropped
            + len(self._pyte.history.top)
            + self._pyte.lines
            - 1
        )
        self._selection = ((first, 0), (last, self._pyte.columns - 1))
        self.update()

    def copy_selection(self) -> str:
        text = self.selection_text()
        if text:
            QApplication.clipboard().setText(text)
        return text

    def _cell_at(self, pos: QPointF) -> tuple[int, int]:
        col = int(pos.x() // self._cell_w)
        row = int(pos.y() // self._cell_h)
        col = max(0, min(self._pyte.columns - 1, col))
        row = max(0, min(self._pyte.lines - 1, row))
        total = len(self._pyte.history.top)
        offset = min(self._scroll_offset, total)
        start = total - offset
        return self._pyte.rows_dropped + start + row, col

    def _paste_clipboard(self) -> None:
        text = QApplication.clipboard().text()
        if text:
            self._scroll_offset = 0
            self.dataToSend.emit(text.encode("utf-8"))

    def _build_context_menu(self) -> QMenu:
        menu = QMenu(self)
        copy = menu.addAction("Copy")
        copy.setShortcut("Ctrl+Shift+C")
        copy.setEnabled(bool(self.selection_text()))
        copy.triggered.connect(self.copy_selection)
        paste = menu.addAction("Paste")
        paste.setEnabled(not self._read_only)
        paste.triggered.connect(self._paste_clipboard)
        menu.addSeparator()
        select_all = menu.addAction("Select All")
        select_all.triggered.connect(self.select_all)
        clear = menu.addAction("Clear")
        clear.triggered.connect(self.clear)
        return menu

    def contextMenuEvent(self, event) -> None:
        self._build_context_menu().exec(event.globalPos())

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self.setFocus()
            cell = self._cell_at(event.position())
            self._selection = (cell, cell)
            self._dragging = True
            self.update()
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        if self._dragging and event.buttons() & Qt.MouseButton.LeftButton:
            pos = event.position()
            if pos.y() < 0:
                self.scroll(1)
            elif pos.y() > self.height():
                self.scroll(-1)
            if self._selection is not None:
                self._selection = (self._selection[0], self._cell_at(pos))
            self.update()
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton and self._dragging:
            self._dragging = False
            if self._selection is not None and self._selection[0] == self._selection[1]:
                self._selection = None
            self.update()
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def scroll(self, delta: int) -> None:
        maximum = len(self._pyte.history.top)
        self._scroll_offset = max(0, min(maximum, self._scroll_offset + delta))
        self.update()

    def scroll_to_bottom(self) -> None:
        self._scroll_offset = 0
        self.update()

    def resize_screen(self, rows: int, cols: int) -> None:
        rows = max(1, int(rows))
        cols = max(1, int(cols))
        if rows == self._pyte.lines and cols == self._pyte.columns:
            return
        old_rows = self._pyte.lines
        self._pyte.resize(rows, cols)
        if rows < old_rows:
            self._selection = None
        self._scroll_offset = min(self._scroll_offset, len(self._pyte.history.top))
        self.update()
        self.sizeChanged.emit(rows, cols)

    def set_read_only(self, value: bool) -> None:
        self._read_only = bool(value)
        self.setCursor(
            Qt.CursorShape.ArrowCursor
            if self._read_only
            else Qt.CursorShape.IBeamCursor
        )
        self.update()

    def clear(self) -> None:
        self._pyte.reset()
        self._decoder.reset()
        self._scroll_offset = 0
        self._selection = None
        self._dragging = False
        self._rows_seen = self._pyte.rows_dropped
        self.update()

    def focusNextPrevChild(self, next: bool) -> bool:
        if not self._read_only:
            return False
        return super().focusNextPrevChild(next)

    def keyPressEvent(self, event: QKeyEvent) -> None:
        mods = event.modifiers()
        if (
            mods & Qt.KeyboardModifier.ControlModifier
            and mods & Qt.KeyboardModifier.ShiftModifier
            and event.key() == Qt.Key.Key_C
        ):
            self.copy_selection()
            event.accept()
            return
        if self._read_only:
            event.ignore()
            return
        data = self._key_to_bytes(event)
        if data:
            self._scroll_offset = 0
            self.dataToSend.emit(data)
            self.update()
            event.accept()
            return
        super().keyPressEvent(event)

    def _key_to_bytes(self, event: QKeyEvent) -> bytes:
        mods = event.modifiers()
        key = event.key()
        ctrl = bool(mods & Qt.KeyboardModifier.ControlModifier)
        shift = bool(mods & Qt.KeyboardModifier.ShiftModifier)
        alt = bool(mods & Qt.KeyboardModifier.AltModifier)

        if ctrl and shift and key == Qt.Key.Key_V:
            text = QApplication.clipboard().text()
            return text.encode("utf-8") if text else b""
        if (
            ctrl
            and not alt
            and int(Qt.Key.Key_A) <= key <= int(Qt.Key.Key_Z)
        ):
            return bytes([key - int(Qt.Key.Key_A) + 1])
        if ctrl and key == Qt.Key.Key_Space:
            return b"\x00"

        special = {
            Qt.Key.Key_Return: b"\r",
            Qt.Key.Key_Enter: b"\r",
            Qt.Key.Key_Backspace: b"\x7f",
            Qt.Key.Key_Tab: b"\t",
            Qt.Key.Key_Backtab: b"\x1b[Z",
            Qt.Key.Key_Escape: b"\x1b",
            Qt.Key.Key_Up: b"\x1b[A",
            Qt.Key.Key_Down: b"\x1b[B",
            Qt.Key.Key_Right: b"\x1b[C",
            Qt.Key.Key_Left: b"\x1b[D",
            Qt.Key.Key_Home: b"\x1b[H",
            Qt.Key.Key_End: b"\x1b[F",
            Qt.Key.Key_Insert: b"\x1b[2~",
            Qt.Key.Key_Delete: b"\x1b[3~",
            Qt.Key.Key_PageUp: b"\x1b[5~",
            Qt.Key.Key_PageDown: b"\x1b[6~",
            Qt.Key.Key_F1: b"\x1bOP",
            Qt.Key.Key_F2: b"\x1bOQ",
            Qt.Key.Key_F3: b"\x1bOR",
            Qt.Key.Key_F4: b"\x1bOS",
            Qt.Key.Key_F5: b"\x1b[15~",
            Qt.Key.Key_F6: b"\x1b[17~",
            Qt.Key.Key_F7: b"\x1b[18~",
            Qt.Key.Key_F8: b"\x1b[19~",
            Qt.Key.Key_F9: b"\x1b[20~",
            Qt.Key.Key_F10: b"\x1b[21~",
            Qt.Key.Key_F11: b"\x1b[23~",
            Qt.Key.Key_F12: b"\x1b[24~",
        }
        if key in special:
            return special[key]

        text = event.text()
        if alt and not ctrl and text:
            return b"\x1b" + text.encode("utf-8")
        if text:
            return text.encode("utf-8")
        return b""

    def sizeHint(self) -> QSize:
        return QSize(int(self._cell_w * 80), int(self._cell_h * 24))

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        cols = max(1, int(self.width() // self._cell_w))
        rows = max(1, int(self.height() // self._cell_h))
        self.resize_screen(rows, cols)

    def wheelEvent(self, event: QWheelEvent) -> None:
        delta = event.angleDelta().y()
        if delta:
            self.scroll(3 if delta > 0 else -3)
        event.accept()

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        try:
            painter.fillRect(self.rect(), QColor(self._colors["background"]))
            total = len(self._pyte.history.top)
            offset = min(self._scroll_offset, total)
            start = total - offset
            for y in range(self._pyte.lines):
                index = start + y
                if index < total:
                    row = self._pyte.history.top[index]
                else:
                    display_index = index - total
                    if display_index >= self._pyte.lines:
                        break
                    row = self._pyte.buffer[display_index]
                self._paint_row(
                    painter,
                    row,
                    y,
                    self._selection_columns(self._pyte.rows_dropped + index),
                )
            if (
                self._scroll_offset == 0
                and not self._read_only
                and not self._pyte.cursor.hidden
            ):
                self._paint_cursor(painter)
        finally:
            painter.end()

    def _paint_row(self, painter: QPainter, row, y: int, selection=None) -> None:
        cells = []
        text_color = self._colors["text"]
        background = self._colors["background"]
        for x in range(self._pyte.columns):
            char = row[x]
            category, ansi_name = _foreground_category(char)
            if ansi_name is not None:
                fg = _ansi_color(ansi_name, text_color, self._ansi_colors)
            else:
                fg = QColor(self._colors[category])
            bg = _ansi_color(char.bg, background, self._ansi_colors)
            if char.reverse:
                fg, bg = bg, fg
            rect = QRectF(
                x * self._cell_w,
                y * self._cell_h,
                self._cell_w,
                self._cell_h,
            )
            if char.bg != "default" or char.reverse:
                painter.fillRect(rect, bg)
            cells.append((char, fg, rect))
        if selection is not None:
            start, end = selection
            painter.fillRect(
                QRectF(
                    start * self._cell_w,
                    y * self._cell_h,
                    (end - start + 1) * self._cell_w,
                    self._cell_h,
                ),
                QColor(SELECTION_BG),
            )
        for char, fg, rect in cells:
            if not char.data:
                continue
            if char.data == " " and not (char.underscore or char.strikethrough):
                continue
            painter.setFont(self._fonts[(char.bold, char.italics)])
            painter.setPen(fg)
            baseline = y * self._cell_h + self._ascent
            painter.drawText(QPointF(rect.left(), baseline), char.data)
            if char.underscore:
                underline_y = baseline + 1
                painter.drawLine(
                    QPointF(rect.left(), underline_y),
                    QPointF(rect.right(), underline_y),
                )
            if char.strikethrough:
                middle_y = y * self._cell_h + self._cell_h / 2
                painter.drawLine(
                    QPointF(rect.left(), middle_y),
                    QPointF(rect.right(), middle_y),
                )

    def _paint_cursor(self, painter: QPainter) -> None:
        x = min(max(0, self._pyte.cursor.x), self._pyte.columns - 1)
        y = min(max(0, self._pyte.cursor.y), self._pyte.lines - 1)
        rect = QRectF(
            x * self._cell_w,
            y * self._cell_h,
            self._cell_w,
            self._cell_h,
        )
        painter.fillRect(rect, QColor(self._colors["cursor"]))
        char = self._pyte.buffer[y][x]
        if char.data:
            painter.setFont(self._fonts[(char.bold, char.italics)])
            painter.setPen(QColor(self._colors["background"]))
            baseline = y * self._cell_h + self._ascent
            painter.drawText(QPointF(x * self._cell_w, baseline), char.data)


class TerminalWidget(QWidget):
    """TerminalView + TerminalProcess with input and read-only control."""

    processFinished = Signal(int)

    def __init__(
        self,
        parent: Optional[QWidget] = None,
        max_lines: int = 2000,
    ) -> None:
        super().__init__(parent)
        self.view = TerminalView(self, max_lines=max_lines)
        self._process = TerminalProcess(self)
        self._process.dataReceived.connect(self.view.feed)
        self._process.finished.connect(self._on_finished)
        self.view.dataToSend.connect(self._process.write)
        self.view.sizeChanged.connect(self._on_size_changed)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self.view)
        self.setFocusProxy(self.view)

    @property
    def process(self) -> TerminalProcess:
        return self._process

    def start(self, cmd, cwd: Optional[str] = None) -> None:
        self._process.start(cmd, self.view.rows, self.view.cols, cwd)
        self.view.setFocus()

    def send_line(self, text: str) -> None:
        self._process.write((text + "\r").encode("utf-8"))
        self.view.scroll_to_bottom()

    def append_text(self, text: str, newline: bool = True) -> None:
        """Show text as if it were process output."""
        self._process.dataReceived.emit(_output_bytes(text, newline))

    def clear(self) -> None:
        self.view.clear()

    @property
    def max_lines(self) -> int:
        return self.view.max_lines

    def set_colors(
        self,
        text: Optional[str] = None,
        background: Optional[str] = None,
        cursor: Optional[str] = None,
        prompt_user: Optional[str] = None,
        prompt_path: Optional[str] = None,
        ansi: Optional[dict[str, str]] = None,
    ) -> None:
        self.view.set_colors(
            text=text,
            background=background,
            cursor=cursor,
            prompt_user=prompt_user,
            prompt_path=prompt_path,
            ansi=ansi,
        )

    def colors(self) -> dict:
        return self.view.colors()

    def reset_colors(self) -> None:
        self.view.reset_colors()

    def set_read_only(self, value: bool) -> None:
        self.view.set_read_only(value)

    def is_read_only(self) -> bool:
        return self.view.read_only

    def terminate(self) -> None:
        self._process.terminate()

    def _on_size_changed(self, rows: int, cols: int) -> None:
        self._process.resize(rows, cols)

    def _on_finished(self, code: int) -> None:
        self.processFinished.emit(code)
