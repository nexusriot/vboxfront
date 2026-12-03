"""MainWindow actions. Running commands through the OperationController, VM info
collection and registry snapshots.

Mixed into `window.MainWindow`; methods use its widgets, runner and helpers.
"""

from __future__ import annotations

from PyQt6.QtWidgets import QApplication

from .app_dialogs import PlanDialog
from .constants import LONG_OPERATION_SECONDS
from .domain import format_duration, parse_machinereadable
from .operations import Operation, OperationController
from .persistence import snapshot_dir, write_registry_snapshot


class CommandQueueMixin:
    def _snapshot_registry(self, reason: str):
        """Write the registry aside before something destructive runs.

        Never a reason to stop: a snapshot that cannot be written is noted
        and the operation goes ahead, because refusing to delete a medium
        because a log file failed would be the worse behaviour.
        """
        path = write_registry_snapshot(self.media, reason)
        if path:
            self.runner.note(f"[snapshot] registry saved to {path}")
        else:
            self.runner.note(
                f"[snapshot] could not write a registry snapshot to "
                f"{snapshot_dir()}; continuing anyway"
            )

    def _notify_long_operation(self, code: int):
        """Flag up a command that ran long enough for the user to look away.

        No tray icon and no desktop notification service: the window itself
        asks for attention, which works the same everywhere and needs nothing
        installed.
        """
        verdict = "finished" if code == 0 else f"failed (exit {code})"
        elapsed = format_duration(self.runner.elapsed_seconds())
        self.runner.note(f"[done] {verdict} after {elapsed}")
        self.statusBar().showMessage(f"Command {verdict} after {elapsed}.")
        QApplication.alert(self)

    def _init_operations(self):
        """Hand command execution to an OperationController.

        The window keeps what needs widgets or window state: the plan dialog,
        the recovery journal hooks, the long-operation alert and the refresh
        once everything has run.
        """
        self.operations = OperationController(
            self.runner, self,
            confirm_plan=self._confirm_plan,
            before_start=self._before_command,
            finish_hook=self._finish_output,
        )
        self.operations.message.connect(self.statusBar().showMessage)
        self.operations.command_finished.connect(self._operation_finished)
        self.operations.drained.connect(self._operations_drained)

    def _confirm_plan(self, ops: list[Operation], title: str, note: str) -> bool:
        dlg = PlanDialog([op.args for op in ops], title, self, note=note)
        return dlg.exec() == PlanDialog.RUN and self._require_idle()

    def _run_single(self, args, stdin_data: bytes | None = None,
                    secret_files: list[str] | None = None, title: str = "",
                    *, followup=None, library_add=None, plan: bool = True,
                    **kwargs) -> bool:
        """Run one visible command; in plan mode, show it first if it changes data.

        "Changes data" is `is_destructive_command`, the rule the history replay
        already uses. `args` may also be a ready-made Operation. A declined
        command never runs its follow-up and its password files are removed.
        """
        if isinstance(args, Operation):
            op = args
        else:
            op = Operation(list(args), stdin_data, followup,
                           list(secret_files or []), library_add=library_add,
                           title=title, **kwargs)
        return self.operations.run(op, plan=plan)

    def _run_queue(self, entries, title: str = "", before_each=None) -> bool:
        """Run operations one after another, stopping at the first failure.

        In plan mode the list is shown first. before_each(args) prepares only
        the command about to run; returning False aborts the queue.
        """
        if not entries or not self._require_idle():
            return False
        return self.operations.run_batch(entries, title, before_each)

    def skip_queue(self):
        """Drop everything still queued, leaving the running command alone."""
        self.operations.skip_rest()

    def _operation_finished(self, _op, code: int):
        # Our own command just ran, so whatever the next refresh finds
        # changed is explained and should not be reported as drift.
        self._expect_change = True
        if self.runner.elapsed_seconds() >= LONG_OPERATION_SECONDS:
            self._notify_long_operation(code)

    def _operations_drained(self, _was_batch: bool):
        self._sync_undo_change_action()
        # Most operations change the registry; refresh quietly.
        self.refresh_media()

    def _collect_vminfo(self, vm_uuids: list[str], done):
        """Read `showvminfo` for several VMs in turn, then hand over the lot.

        Sequential rather than parallel for the same reason the refresh chain
        is: one VBoxSVC, and a burst of clients against it is how the service
        gets wedged.
        """
        infos: dict[str, dict[str, str]] = {}
        pending = list(vm_uuids)

        def step():
            if not pending:
                done(infos)
                return
            uuid = pending.pop(0)

            def got(code: int, output: str):
                if code == 0:
                    infos[uuid] = parse_machinereadable(output)
                step()

            if not self._capture(["showvminfo", uuid, "--machinereadable"], got):
                done(infos)

        step()
