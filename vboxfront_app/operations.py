"""Operations: one visible VBoxManage command and everything that goes with it.

An `Operation` is the unit the window hands over to be run: the argument
list, how its secrets travel (stdin buffer, 0600 files or a streamed image),
what to do once it has *succeeded* (a follow-up, a library entry) and what to
tell the recovery journal about it (the archive it streams). Before this
type existed those pieces travelled separately — a `(args, stdin, follow-up)`
tuple for the queue, a shared `_pending_library_add` slot and a shared
`_followup` slot on the window — and a shared slot is precisely the shape of
bug where the bookkeeping of one command is applied to whichever happens to
finish next.

`OperationController` owns running them: one at a time through the
`CommandRunner`, the batch queue that stops at the first failure, plan mode,
the per-batch report, command history and the follow-ups. The window only
supplies the parts that need widgets (the plan dialog) or window state (the
recovery journal), and listens to two signals.

QtCore only: no widgets are created here.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import os
import shlex
from typing import Any, Callable

from PyQt6.QtCore import QDateTime, QObject, pyqtSignal

from .batches import BatchReport, BatchStore
from .domain import is_destructive_command
from .persistence import add_library_path, append_history, plan_mode


SECRET_PLAN_NOTE = ("<i>A password goes over standard input or through a "
                    "temporary file. It is not part of the script, and the "
                    "temporary file is removed when this closes.</i>")


@dataclass(eq=False)
class Operation:
    """One VBoxManage invocation and its bookkeeping."""

    args: list[str]
    #: A password for `readPasswordFile("stdin")`; never part of argv.
    stdin_data: bytes | None = None
    #: Runs only when this command exits 0, and only for this command.
    followup: Callable[[], None] | None = None
    #: 0600 password files, removed when the command exits (or is declined).
    secret_files: list[str] = field(default_factory=list)
    #: A binary file object streamed into stdin (`convertfromraw stdin`).
    stdin_stream: Any = None
    stdin_total: int = 0
    #: (kind, path) to add to the media library once the command succeeds.
    library_add: tuple[str, str] | None = None
    #: (source archive, size) for the recovery journal of a streamed import.
    archive: tuple[str, int] | None = None
    title: str = ""

    @property
    def command_line(self) -> str:
        return shlex.join(["VBoxManage", *self.args])

    def is_destructive(self) -> bool:
        return is_destructive_command(shlex.join(self.args))

    def has_secret(self) -> bool:
        """Whether replaying the bare argv would lack something it needs."""
        return bool(self.stdin_data or self.secret_files or self.stdin_stream is not None)

    def discard(self) -> None:
        """Release what was made for a command that will never run."""
        for path in self.secret_files:
            try:
                os.remove(path)
            except OSError:
                pass
        if self.stdin_stream is not None:
            try:
                self.stdin_stream.close()
            except (OSError, ValueError):
                pass


def as_operation(entry) -> Operation:
    """An Operation, or one made from an `(args, stdin, follow-up)` tuple."""
    if isinstance(entry, Operation):
        return entry
    args, stdin_data, followup = entry
    return Operation(list(args), stdin_data, followup)


class OperationController(QObject):
    """Runs Operations one at a time and keeps the books on each.

    `confirm_plan(ops, title, note) -> bool` is asked before anything runs in
    plan mode. `before_start(op)` may raise OSError/ValueError to refuse a
    command (the runner reports it as exit 126). `finish_hook(code) -> code`
    sees every exit first and may turn a success into a failure.
    """

    #: (operation or None, exit code) after every command, before follow-ups.
    command_finished = pyqtSignal(object, int)
    #: Nothing is running or queued any more; True when a batch just ended.
    drained = pyqtSignal(bool)
    #: A line for the status bar.
    message = pyqtSignal(str)

    def __init__(self, runner, parent=None, *, confirm_plan=None,
                 before_start=None, finish_hook=None, store: BatchStore | None = None):
        super().__init__(parent)
        self.runner = runner
        self.confirm_plan = confirm_plan or (lambda ops, title, note: True)
        self.before_start = before_start
        self.finish_hook = finish_hook
        self.store = store if store is not None else BatchStore()
        #: Operations waiting behind the running one.
        self.queue: list[Operation] = []
        #: The operation the runner is executing, if it came from here.
        self.current: Operation | None = None
        #: The latest batch's outcomes; retry works on these operations.
        self.report: BatchReport | None = None
        #: The preparation of the latest batch, reused by a retry of it.
        self.last_prepare = None
        self._prepare = None
        self._item = None
        runner.finished.connect(self._on_finished)
        runner.skip_requested.connect(self.skip_rest)
        runner.before_run = self._before_run

    # -- state -------------------------------------------------------------
    @property
    def busy(self) -> bool:
        return self.runner.is_busy() or bool(self.queue)

    # -- running -----------------------------------------------------------
    def run(self, op, *, plan: bool = True) -> bool:
        """Run one operation; in plan mode, show it first if it changes data.

        `plan=False` is for commands that only write a new file or replace
        one with a recoverable backup, and for replays already confirmed by
        typing RUN.
        """
        op = as_operation(op)
        if self.runner.is_busy():
            op.discard()
            return False
        if plan and plan_mode() and op.is_destructive():
            note = SECRET_PLAN_NOTE if (op.stdin_data or op.secret_files) else ""
            if not self.confirm_plan([op], op.title, note):
                op.discard()
                self.message.emit("Plan shown; nothing was run.")
                return False
        return self._start(op)

    def run_batch(self, ops, title: str = "", before_each=None) -> bool:
        """Run operations in turn, stopping at the first failure.

        In plan mode the whole list is shown first. `before_each(args)`
        prepares only the command about to run; False aborts the queue
        without launching it.
        """
        ops = [as_operation(o) for o in ops]
        if not ops or self.runner.is_busy():
            return False
        if plan_mode() and not self.confirm_plan(ops, title, ""):
            self.message.emit("Plan shown; nothing was run.")
            return False
        self.report = BatchReport(ops, title)
        self._save_report()
        self.last_prepare = self._prepare = before_each
        self.queue = list(ops)
        return self._start_next()

    def skip_rest(self):
        """Drop everything still queued, leaving the running command alone."""
        dropped, waiting, self.queue = len(self.queue), self.queue, []
        for op in waiting:
            op.discard()
        if self.report:
            self.report.skip_waiting()
            self._save_report()
        if dropped:
            self.runner.note(f"[queue] skipped {dropped} remaining command(s)")
            self.message.emit(f"Skipped {dropped} queued command(s).")
        self._show_queue()

    # -- internals ---------------------------------------------------------
    def _save_report(self):
        if self.report is not None:
            self.store.save(self.report)

    def _show_queue(self):
        self.runner.show_queue([op.args for op in self.queue])
        if self.queue:
            self.message.emit(f"Queue: {len(self.queue)} command(s) pending.")

    def _before_run(self, args):
        if self.before_start:
            self.before_start(self.current or Operation(list(args)))

    def _start(self, op: Operation) -> bool:
        self.current = op
        started = self.runner.run(op.args, op.stdin_data, op.secret_files,
                                  stdin_stream=op.stdin_stream,
                                  stdin_total=op.stdin_total)
        if not started and self.current is op:
            # Refused without a finished signal (the runner was busy).
            self.current = None
            op.discard()
        return started

    def _start_next(self) -> bool:
        op = self.queue.pop(0)
        self._item = self.report.start() if self.report else None
        if self._prepare and not self._prepare(op.args):
            if self._item:
                self._item.state, self._item.code = "failed", 1
                self._item = None
            if self.report:
                self.report.skip_waiting()
                self.report.finish()
                self._save_report()
            for dropped in [op, *self.queue]:
                dropped.discard()
            self.queue = []
            self._prepare = None
            self.runner.note("[queue] aborted: could not prepare the next command")
            self._show_queue()
            self.drained.emit(False)
            return False
        # Saved before launching, so a crash mid-command reads back as
        # "interrupted" rather than "never started".
        self._save_report()
        started = self._start(op)
        self._show_queue()
        return started

    def _on_finished(self, code: int):
        op, self.current = self.current, None
        if self.finish_hook:
            code = self.finish_hook(code)
        item, self._item = self._item, None
        if item:
            item.code = code
            item.state = "succeeded" if code == 0 else "failed"
            self._save_report()
        # Only what CommandRunner ran: the read-only refresh traffic goes
        # through CaptureRunner and would bury the history in `list` noise.
        if self.runner.last_command:
            append_history(
                self.runner.last_command, code,
                QDateTime.currentDateTime().toString("yyyy-MM-dd HH:mm:ss"),
            )
        self.command_finished.emit(op, code)
        if code == 0:
            if op and op.followup:
                op.followup()
            if op and op.library_add and os.path.exists(op.library_add[1]):
                add_library_path(*op.library_add)
                self.runner.note(f"[library] added {op.library_add[0]} {op.library_add[1]}")
        elif self.queue:
            self.runner.note(f"[queue] aborted, {len(self.queue)} command(s) dropped")
            for dropped in self.queue:
                dropped.discard()
            self.queue = []
            if self.report:
                self.report.skip_waiting()
                self._save_report()
            self.runner.show_queue([])

        if self.queue:
            self._start_next()
            return
        self._prepare = None
        self.runner.show_queue([])
        if item and self.report:
            self.report.finish()
            self._save_report()
            self.runner.note("[batch] " + self.report.summary() + "; File → Batch results")
        self.drained.emit(item is not None)
