"""MainWindow actions that read images without changing them: the reclaim
estimate before compacting, and the header/partition inspector."""
from __future__ import annotations

import os

from PyQt6.QtWidgets import QInputDialog, QLineEdit, QMessageBox

from .domain import parse_capacity_mb
from .inspect_dialogs import ImageInspectorDialog, ReclaimDialog, reclaim_target
from .persistence import vboxmanage_path


class InspectActionsMixin:
    def _init_inspect(self):
        self.act_reclaim = self._action("Estimate reclaimable space…",
                                        self.estimate_reclaim_selected)
        self.act_reclaim.setToolTip(
            "Count the zero blocks compacting would drop, by reading the VDI "
            "itself — nothing is run or written")
        self.act_inspect = self._action("Inspect header and partitions…",
                                        self.inspect_selected, "Ctrl+Shift+I")
        self.act_inspect.setToolTip(
            "Container header, partition table and filesystems, read-only")
        self.menu_registry.add("maintenance", "compact", self.act_reclaim)
        self.menu_registry.add("media", "inspect", self.act_inspect)

    def estimate_reclaim_selected(self):
        disks = self._require_selection_multi()
        if not disks:
            return
        if self.current_kind() != "disk":
            return
        usable = [d for d in disks if d.fmt.upper() == "VDI" and d.location
                  and os.path.isfile(d.location)]
        skipped = len(disks) - len(usable)
        if not usable:
            QMessageBox.information(
                self, "Estimate reclaimable space",
                "Only VDI images whose file is present can be estimated: the "
                "estimate reads the VDI block map.")
            return
        if skipped:
            self.runner.note(f"[reclaim] skipped {skipped} medium(s) that are not "
                             "VDI files on this machine")
        dlg = ReclaimDialog([reclaim_target(d) for d in usable], self)
        if dlg.exec() and dlg.compact_uuids and self._require_idle():
            wanted = set(dlg.compact_uuids)
            self._compact([d for d in self.media["disk"] if d.uuid in wanted])

    def inspect_selected(self):
        m = self._require_selection()
        if not m:
            return
        vbm = vboxmanage_path()
        if not vbm:
            QMessageBox.warning(self, "Inspect", "VBoxManage was not found.")
            return
        kind = self.current_kind()
        encrypted = m.encryption not in ("", "disabled")
        password = ""
        if encrypted:
            password, ok = QInputDialog.getText(
                self, "Password",
                f"{os.path.basename(m.location) or m.uuid} is encrypted. Its password "
                "lets the partitions be read; Cancel shows the header only.",
                QLineEdit.EchoMode.Password)
            if not ok:
                password = ""
        path = m.location if m.location and os.path.isfile(m.location) else ""
        capacity = (parse_capacity_mb(m.capacity) or 0) * 1024 * 1024
        ImageInspectorDialog(vbm, kind, m.uuid, path,
                             os.path.basename(m.location) or m.uuid, self,
                             capacity=capacity, password=password,
                             encrypted=encrypted).exec()
