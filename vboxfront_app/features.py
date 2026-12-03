"""Optional library views and recovery actions hosted by MainWindow.

Services own persistence and filesystem changes; this mixin connects them to
menus and dialogs without putting more feature flows in the window shell.
"""
from __future__ import annotations
from dataclasses import dataclass, field
import os
import shlex
import time
from PyQt6.QtGui import QAction
from PyQt6.QtWidgets import QComboBox, QInputDialog, QMessageBox, QFileDialog, QPushButton
from .persistence import (
    get_settings, user_trash_dir, snapshot_dir, load_library, add_library_path, trash_purge_days, trash_purge_gb,
)
from .recovery import OperationJournal
from .watcher import RegistryWatcher, registry_path
from .trash import TrashStore, allocated_bytes
from .reports import space_report
from .library_views import SavedFilterStore
from .operations import Operation
from .feature_dialogs import (
    TrashManagerDialog,
    RecoveryDialog,
    BatchResultsDialog,
    SnapshotComparisonDialog,
    VMStorageDialog,
    SpaceReportDialog,
)
from .snapshots import load_snapshot, compare_registry, current_rows
from .commands import attach_args, detach_args
from .compression import open_maybe_compressed
from .domain import parse_vms_list, parse_machinereadable, slot_occupant, same_file


@dataclass
class UndoGroup:
    """One user-level change and the queue entries that put it back.

    Entries are added by the forward commands' follow-ups as each succeeds, so
    a batch that stopped half-way undoes only what it did.
    """
    label: str
    entries: list = field(default_factory=list)


#: Changes remembered for undo; older ones fall off. Session-only: the
#: commands restore registry state, which a restart may have moved on from.
UNDO_LIMIT = 20


class FeatureActionsMixin:
    def _init_features(self):
        self._undo_changes: list[UndoGroup] = []
        self.act_undo_change = self._action('Undo last change', self.undo_change, 'Ctrl+Shift+Z')
        self.act_undo_change.setEnabled(False)
        self.menu_registry.add('media', 'remove', self.act_undo_change)
        self._trash_store = TrashStore()
        self._trash = self._trash_store.load()
        self._auto_purge_trash()
        self._sync_undo_action()
        self._journal_error = ''
        try:
            self.operation_journal = OperationJournal(os.path.join(os.path.dirname(user_trash_dir()), 'operations.json'))
        except (OSError, ValueError, TypeError, KeyError) as e:
            self.operation_journal = None
            self._journal_error = str(e)
            self.runner.note(f'[recovery] cannot read the operation journal: {e}')
        self._active_operation = None
        reg = self.menu_registry
        self.act_recovery = self._action('Operation recovery…', self.open_recovery)
        self.act_batch_results = self._action('Batch results…', self.open_batch_results)
        self.act_compare_snapshot = self._action('Compare registry snapshot…', self.compare_snapshot)
        reg.add('file', 'history', self.act_batch_results)
        reg.add('backup', 'recovery', self.act_recovery, self.act_compare_snapshot)
        self.registry_watcher = RegistryWatcher(registry_path(), self)
        self.registry_watcher.changed.connect(self._registry_file_changed)
        self.act_auto_refresh = QAction('Auto-refresh on registry change', self)
        self.act_auto_refresh.setCheckable(True)
        self.act_auto_refresh.setToolTip(
            'Refresh when VirtualBox.xml changes — the VirtualBox GUI, a VM or '
            'another tool editing the registry')
        self.act_auto_refresh.setChecked(get_settings().value('ui/auto_refresh', True, bool))
        self.act_auto_refresh.toggled.connect(self._toggle_auto_refresh)
        reg.add('view', 'refresh', self.act_auto_refresh)
        self.registry_watcher.set_enabled(self.act_auto_refresh.isChecked())
        self.act_trash = self._action('Trash manager…', self.open_trash)
        self.act_space = self._action('Disk space report…', self.open_space_report)
        self.act_vm_storage = self._action('VM storage…', self.open_vm_storage)
        reg.add('view', 'reports', self.act_space, self.act_vm_storage)
        reg.add('maintenance', 'trash', self.act_trash)
        self._filter_store = SavedFilterStore()
        toolbar = self.filter_edit.parentWidget()
        # QToolBar owns the existing filter widget.
        self.saved_filters = QComboBox()
        self.saved_filters.setMaximumWidth(170)
        self.saved_filters.activated.connect(self.apply_saved_filter)
        toolbar.addWidget(self.saved_filters)
        save = QPushButton('Save filter…')
        save.clicked.connect(self.save_filter)
        toolbar.addWidget(save)
        delete = QPushButton('Delete filter')
        delete.clicked.connect(self.delete_filter)
        toolbar.addWidget(delete)
        self.reload_saved_filters()
        if self.operation_journal and self.operation_journal.unresolved():
            self.runner.note('[recovery] unfinished operations are available in File → Operation recovery')

    def reload_saved_filters(self):
        self.saved_filters.clear()
        self.saved_filters.addItem('Saved filters…', None)
        for name, expression in sorted(self._filter_store.load().items()):
            self.saved_filters.addItem(name, expression)

    def apply_saved_filter(self, index):
        expression = self.saved_filters.itemData(index)
        if expression is not None:
            self.filter_edit.setText(expression)

    def save_filter(self):
        name, ok = QInputDialog.getText(self, 'Save filter', 'Name for this filter:')
        if not ok or not name.strip():
            return
        if name.strip() in self._filter_store.load() and QMessageBox.question(self,
                'Replace saved filter?', f'Replace {name.strip()}?') != QMessageBox.StandardButton.Yes:
            return
        self._filter_store.save(name, self.filter_edit.text())
        self.reload_saved_filters()

    def delete_filter(self):
        name = self.saved_filters.currentText()
        if self.saved_filters.currentIndex() > 0 and QMessageBox.question(self,
                'Delete saved filter?', f'Delete {name}?') == QMessageBox.StandardButton.Yes:
            self._filter_store.delete(name)
            self.reload_saved_filters()

    def open_trash(self):
        if not self._require_idle():
            return
        TrashManagerDialog(self._trash_store, self).exec()
        self._trash = self._trash_store.load()
        self._sync_undo_action()
        self.refresh_media()

    def _open_undo_group(self, label: str) -> UndoGroup:
        return UndoGroup(label)

    def _push_undo_group(self, group: UndoGroup):
        # A group may still be empty while its commands run; earlier empty
        # ones are runs that failed before changing anything.
        self._undo_changes = [g for g in self._undo_changes if g.entries][-(UNDO_LIMIT - 1):]
        self._undo_changes.append(group)
        self._sync_undo_change_action()

    def _last_undo_group(self) -> UndoGroup | None:
        return next((g for g in reversed(self._undo_changes) if g.entries), None)

    def _sync_undo_change_action(self):
        group = self._last_undo_group()
        self.act_undo_change.setEnabled(group is not None)
        self.act_undo_change.setText(f'Undo {group.label}' if group else 'Undo last change')

    def undo_change(self):
        """Put back the most recent move, re-point or properties edit."""
        group = self._last_undo_group()
        if group is None or not self._require_idle():
            return
        listing = '\n'.join(' '.join(shlex.quote(a) for a in ['VBoxManage', *args])
                             for args in (op.args for op in group.entries))
        if QMessageBox.question(self, 'Undo', f'Undo the {group.label}? This runs:\n\n{listing}'
                                ) != QMessageBox.StandardButton.Yes:
            return
        if self._run_queue(list(group.entries), f'undo {group.label}'):
            self._undo_changes.remove(group)
        self._sync_undo_change_action()

    def trash_bytes(self) -> int:
        return sum(allocated_bytes(e.trashed) or 0 for b in self._trash_store.load() for e in b)

    def open_space_report(self):
        dlg = SpaceReportDialog(space_report(self.media, self.trash_bytes()), self)
        if dlg.exec() and dlg.compact_uuids:
            wanted = set(dlg.compact_uuids)
            disks = [r for r in self.media['disk'] if r.uuid in wanted]
            if disks and QMessageBox.question(
                    self, 'Compact', f'Compact {len(disks)} disk(s) one after another?'
            ) == QMessageBox.StandardButton.Yes:
                self._compact(disks)

    def _toggle_auto_refresh(self, on: bool):
        get_settings().setValue('ui/auto_refresh', on)
        self.registry_watcher.set_enabled(on)

    def _registry_file_changed(self):
        """VirtualBox.xml settled after a write that was not ours.

        Our own commands are followed by a refresh anyway, so a change seen
        while one runs, while a refresh is under way or just after it is ours
        and skipped — otherwise every command would refresh twice.
        """
        if (self.operations.busy or self._refreshing
                or time.monotonic() < self._watch_quiet_until):
            return
        self.runner.note('[registry] VirtualBox.xml changed outside this window; refreshing')
        self.refresh_media()

    def _auto_purge_trash(self):
        """Apply the opt-in purge rule from Settings; a no-op while it is off.

        Batches are filtered in place: a Remove still in progress holds a
        reference to its own batch list and keeps appending to it.
        """
        deleted, errors = self._trash_store.purge(trash_purge_days(), trash_purge_gb() * 1024 ** 3)
        for entry in deleted:
            self.runner.note(f'[trash] purged {entry.trashed} (was {entry.original})')
        for line in errors:
            self.runner.note(f'[trash] could not purge {line}')
        if deleted:
            for batch in self._trash:
                batch[:] = [e for e in batch if e not in deleted]
            self._sync_undo_action()

    def open_recovery(self):
        if not self._require_idle():
            return
        if self.operation_journal is None:
            QMessageBox.warning(self, 'Recovery unavailable', self._journal_error)
            return
        dlg = RecoveryDialog(self.operation_journal, self)
        dlg.exec()
        if dlg.retry:
            self._retry_operation(dlg.retry)
        self.refresh_media()

    def _retry_operation(self, op):
        if not self._require_idle():
            return
        # Backing-file safety is checked again against the current registry.
        registered = [r for rows in self.media.values() for r in rows if same_file(r.location, op.target)]
        if registered:
            QMessageBox.warning(self, 'Registered target', 'Choose a new target from the original operation dialog.')
            return
        if op.partial == op.target and os.path.lexists(op.target):
            QMessageBox.warning(self, 'Partial output exists', 'Inspect and remove the partial output before retrying.')
            return
        if op.source_archive:
            try:
                stream = open_maybe_compressed(op.source_archive)
            except (OSError, ValueError) as e:
                QMessageBox.warning(self, 'Cannot read archive', str(e))
                return
            if os.path.lexists(op.target) and not self._clear_target(op.target):
                stream.close()
                return
            self._run_single(Operation(list(op.args), stdin_stream=stream, stdin_total=op.size,
                                       library_add=('disk', op.target),
                                       archive=(op.source_archive, op.size)), plan=False)
        else:
            if os.path.lexists(op.target) and not self._clear_target(op.target):
                return
            library_add = ('disk', op.target) if op.args and op.args[0] == 'convertfromraw' else None
            self._run_single(Operation(list(op.args), library_add=library_add), plan=False)

    def _before_command(self, operation):
        """Journal a command that writes an output file, before it starts."""
        args = operation.args
        target = ''
        if args and args[0] == 'clonemedium' and '--existing' not in args and len(args) > 3:
            target = args[3]
        elif args and args[0] == 'convertfromraw' and len(args) > 2:
            target = args[2]
        if not target:
            return
        if self.operation_journal is None:
            raise OSError('Recovery journal unavailable: ' + self._journal_error)
        archive, size = operation.archive or ('', 0)
        if self._active_operation is None:
            self._active_operation = self.operation_journal.begin(args, target,
                source_archive=archive, size=size)
        else:
            op = self._active_operation
            if not same_file(op.target, target):
                raise OSError('Another output replacement is still pending')
            op.args = list(args)
            op.source_archive, op.size = archive, size
            self.operation_journal.save(op)

    def _finish_output(self, code):
        op, self._active_operation = self._active_operation, None
        if op is None:
            return code
        try:
            result = self.operation_journal.finish(op, code)
        except OSError as e:
            self.runner.note(f'[recovery] {e}; backup/partial paths remain in Operation recovery')
            return code or 1
        if result:
            self.runner.note(f'[recovery] {op.error}; partial: {op.partial or "none"}; original restored when a backup existed')
        return result

    def batch_reports(self) -> list:
        """Recent batches, newest first; the live one keeps its operations."""
        live = self.operations.report
        reports = [r for r in self.operations.store.load() if not live or r.id != live.id]
        if live:
            reports.append(live)
        return list(reversed(reports))

    def open_batch_results(self):
        reports = self.batch_reports()
        if not reports:
            QMessageBox.information(self, 'Batch results', 'No batch has run yet.')
            return
        if not self._require_idle():
            return
        dlg = BatchResultsDialog(reports, self)
        dlg.exec()
        if dlg.retry and not dlg.selected_report().restored:
            self._run_queue(dlg.retry, 'retry failed commands',
                            before_each=self.operations.last_prepare)

    def compare_snapshot(self):
        path, _ = QFileDialog.getOpenFileName(self, 'Compare registry snapshot', snapshot_dir(), 'JSON snapshots (*.json)')
        if not path:
            return
        try:
            changes = compare_registry(load_snapshot(path), current_rows(self.media))
        except (OSError, ValueError, TypeError, KeyError) as e:
            QMessageBox.warning(self, 'Cannot compare snapshot', str(e))
            return
        SnapshotComparisonDialog(changes, self).exec()

    def open_vm_storage(self):
        if not self._require_idle():
            return
        def got_vms(code, output):
            if code:
                self.runner.note(output)
                return
            vms = parse_vms_list(output)
            def got_infos(infos):
                dlg = VMStorageDialog(vms, infos, self.media, self)
                dlg.exec()
                if dlg.requested:
                    self._apply_storage_request(dlg.requested)
            self._collect_vminfo([ident for _, ident in vms], got_infos)
        self._capture(['list', 'vms'], got_vms)

    def _apply_storage_request(self, request):
        operation, slot, kind, medium = request
        def checked(code, output):
            if code:
                self.runner.note(output)
                return
            info = parse_machinereadable(output)
            current = slot_occupant(info, slot.controller, slot.port, slot.device)
            if current != slot.medium:
                QMessageBox.warning(self, 'Storage changed', 'This slot changed while the view was open. Reopen VM storage.')
                return
            args = (attach_args(slot.vm, slot.controller, slot.port, slot.device, kind, medium)
                    if operation == 'attach' else detach_args(slot.vm, slot.controller, slot.port, slot.device))
            self._run_queue([Operation(args)], f'{operation} VM storage')
        self._capture(['showvminfo', slot.vm, '--machinereadable'], checked)
