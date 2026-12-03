"""Dialogs that look inside images without changing them: the reclaim
estimate and the header/partition inspector. Both do their reading on a
worker thread and can be cancelled."""
from __future__ import annotations

from dataclasses import dataclass
import os

from PyQt6.QtCore import Qt, QThread, pyqtSignal
from PyQt6.QtWidgets import (
    QApplication,
    QDialog,
    QHBoxLayout,
    QLabel,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
)

from .domain import format_bytes
from .imageinfo import ImageReport, inspect_image, report_text
from .reclaim import ReclaimEstimate, estimate_reclaim, reclaim_advice
from .theme import color_css, warning_color


@dataclass
class ReclaimTarget:
    label: str
    path: str
    uuid: str = ""
    encrypted: bool = False


class ReclaimTask(QThread):
    """Estimate each target in turn; cancellable between blocks."""

    progress = pyqtSignal(int, int, int)  # target index, scanned, allocated
    estimated = pyqtSignal(int, object)  # target index, ReclaimEstimate
    done = pyqtSignal()

    def __init__(self, targets: list[ReclaimTarget], parent=None):
        super().__init__(parent)
        self.targets = targets
        self._cancelled = False

    def cancel(self):
        self._cancelled = True

    def run(self):
        for index, target in enumerate(self.targets):
            if self._cancelled:
                estimate = ReclaimEstimate(target.path, cancelled=True)
            else:
                estimate = estimate_reclaim(
                    target.path,
                    progress=lambda done, total, i=index: self.progress.emit(i, done, total),
                    cancelled=lambda: self._cancelled,
                    encrypted=target.encrypted)
            self.estimated.emit(index, estimate)
        self.done.emit()


class ReclaimDialog(QDialog):
    """How much compacting each selected VDI would give back."""

    COLUMNS = ["Disk", "Type", "Allocated", "Zero blocks", "Compact frees", "Note"]

    def __init__(self, targets: list[ReclaimTarget], parent=None, autostart: bool = True):
        super().__init__(parent)
        self.setWindowTitle("Estimate reclaimable space")
        self.resize(860, 380)
        self.targets = targets
        self.estimates: list[ReclaimEstimate | None] = [None] * len(targets)
        #: UUIDs to compact, set when the user asks for it.
        self.compact_uuids: list[str] = []
        layout = QVBoxLayout(self)
        intro = QLabel(
            "Reads each image's block map and allocated blocks — no VBoxManage "
            "call, nothing written — and counts the blocks that hold only zeros. "
            "Those are what <tt>modifymedium --compact</tt> drops.")
        intro.setWordWrap(True)
        layout.addWidget(intro)
        self.tree = QTreeWidget()
        self.tree.setHeaderLabels(self.COLUMNS)
        self.tree.setRootIsDecorated(False)
        for target in targets:
            item = QTreeWidgetItem([target.label, "", "", "", "", "waiting"])
            item.setToolTip(0, target.path)
            self.tree.addTopLevelItem(item)
        layout.addWidget(self.tree)
        self.bar = QProgressBar()
        self.bar.setRange(0, max(1, len(targets)) * 1000)
        layout.addWidget(self.bar)
        self.verdict = QLabel("")
        self.verdict.setWordWrap(True)
        layout.addWidget(self.verdict)
        row = QHBoxLayout()
        self.compact_btn = QPushButton("Compact the disks that gain")
        self.compact_btn.setEnabled(False)
        self.compact_btn.clicked.connect(self._compact)
        self.cancel_btn = QPushButton("Stop")
        self.cancel_btn.clicked.connect(self.cancel)
        self.close_btn = QPushButton("Close")
        self.close_btn.clicked.connect(self.reject)
        row.addWidget(self.compact_btn)
        row.addStretch(1)
        row.addWidget(self.cancel_btn)
        row.addWidget(self.close_btn)
        layout.addLayout(row)
        self.task = ReclaimTask(targets, self)
        self.task.progress.connect(self._progress)
        self.task.estimated.connect(self._estimated)
        self.task.done.connect(self._done)
        if autostart:
            self.task.start()

    def cancel(self):
        self.task.cancel()

    def reject(self):
        self.task.cancel()
        self.task.wait(5000)
        super().reject()

    def _progress(self, index: int, scanned: int, allocated: int):
        share = scanned * 1000 // allocated if allocated else 1000
        self.bar.setValue(index * 1000 + share)
        self.tree.topLevelItem(index).setText(5, f"reading… {scanned}/{allocated} blocks")

    def _estimated(self, index: int, estimate: ReclaimEstimate):
        self.estimates[index] = estimate
        self.bar.setValue((index + 1) * 1000)
        item = self.tree.topLevelItem(index)
        if estimate.error:
            item.setText(5, f"cannot estimate: {estimate.error}")
            item.setForeground(5, warning_color())
            return
        allocated = estimate.allocated * estimate.block_size
        item.setText(1, estimate.image_type)
        item.setText(2, format_bytes(allocated) or "0 B")
        item.setText(3, f"{estimate.zero_blocks} of {estimate.allocated}")
        item.setText(4, format_bytes(estimate.reclaimable_bytes) or "0 B")
        note = estimate.note or ("stopped early" if estimate.cancelled else "")
        if not note and estimate.reclaimable_bytes == 0:
            note = "zero the guest's free space first"
        item.setText(5, note)
        item.setToolTip(5, reclaim_advice(estimate))

    def gaining(self) -> list[ReclaimTarget]:
        return [t for t, e in zip(self.targets, self.estimates)
                if e is not None and e.reclaimable_bytes > 0 and t.uuid]

    def _done(self):
        self.cancel_btn.setEnabled(False)
        total = sum(e.reclaimable_bytes for e in self.estimates if e)
        if total:
            text = f"Compacting would give back about <b>{format_bytes(total)}</b>."
        else:
            text = reclaim_advice(next((e for e in self.estimates if e and not e.error),
                                       ReclaimEstimate("", error="nothing could be read")))
        if any(e and e.cancelled for e in self.estimates):
            text += " Stopped before the end: the figures cover what was read."
        if any(e and e.image_type == "differencing" for e in self.estimates):
            text += (" For differencing images the figure is an upper bound: a zero "
                     "block that hides data in the parent is kept.")
        self.verdict.setText(text)
        self.verdict.setStyleSheet("" if total else color_css(warning_color()))
        self.compact_btn.setEnabled(bool(self.gaining()))

    def _compact(self):
        self.compact_uuids = [t.uuid for t in self.gaining()]
        if self.compact_uuids:
            self.accept()


class InspectTask(QThread):
    done = pyqtSignal(object)  # ImageReport

    def __init__(self, vbm: str, kind: str, medium: str, path: str,
                 parent=None, **options):
        super().__init__(parent)
        self.args = (vbm, kind, medium, path)
        self.options = options
        self._cancelled = False

    def cancel(self):
        self._cancelled = True

    def run(self):
        self.done.emit(inspect_image(*self.args, cancelled=lambda: self._cancelled,
                                     **self.options))


class ImageInspectorDialog(QDialog):
    """Header fields, partition table and the filesystems inside an image."""

    def __init__(self, vbm: str, kind: str, medium: str, path: str, title: str,
                 parent=None, autostart: bool = True, **options):
        super().__init__(parent)
        self.setWindowTitle(f"Inspect {title}")
        self.resize(820, 520)
        self.report: ImageReport | None = None
        layout = QVBoxLayout(self)
        self.status = QLabel("Reading the header and the first megabyte of the disk…")
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        self.header = QTreeWidget()
        self.header.setHeaderLabels(["Header field", "Value"])
        self.header.setRootIsDecorated(False)
        layout.addWidget(self.header, 2)
        self.parts = QTreeWidget()
        self.parts.setHeaderLabels(["#", "Type", "Start", "Size", "Filesystem", "Name"])
        self.parts.setRootIsDecorated(False)
        layout.addWidget(self.parts, 2)
        self.advice = QLabel("")
        self.advice.setWordWrap(True)
        self.advice.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        layout.addWidget(self.advice)
        self.commands = QPlainTextEdit()
        self.commands.setReadOnly(True)
        self.commands.setMaximumHeight(90)
        self.commands.setPlaceholderText("Read-only commands run for this report")
        layout.addWidget(self.commands, 1)
        row = QHBoxLayout()
        self.copy_btn = QPushButton("Copy report")
        self.copy_btn.setEnabled(False)
        self.copy_btn.clicked.connect(self.copy_report)
        close = QPushButton("Close")
        close.clicked.connect(self.reject)
        row.addWidget(self.copy_btn)
        row.addStretch(1)
        row.addWidget(close)
        layout.addLayout(row)
        self.task = InspectTask(vbm, kind, medium, path, self, **options)
        self.task.done.connect(self.show_report)
        if autostart:
            self.task.start()

    def reject(self):
        self.task.cancel()
        self.task.wait(5000)
        super().reject()

    def show_report(self, report: ImageReport):
        self.report = report
        self.copy_btn.setEnabled(True)
        self.header.clear()
        for key, value in report.header:
            self.header.addTopLevelItem(QTreeWidgetItem([key, value]))
        self.header.resizeColumnToContents(0)
        self.parts.clear()
        table = report.table
        for part in table.partitions if table else []:
            self.parts.addTopLevelItem(QTreeWidgetItem([
                str(part.number), part.type_name,
                format_bytes(part.start) or "0 B", format_bytes(part.size) or "0 B",
                part.filesystem, part.name]))
        for column in range(4):
            self.parts.resizeColumnToContents(column)
        lines = []
        if table:
            lines.append(table.summary())
        lines += report.problems
        self.status.setText(" ".join(lines) or "Done.")
        self.advice.setText("<br>".join(report.advice))
        self.commands.setPlainText("\n".join(report.commands))

    def copy_report(self):
        if self.report:
            QApplication.clipboard().setText(report_text(self.report))


def reclaim_target(rec, kind: str = "disk") -> ReclaimTarget:
    return ReclaimTarget(os.path.basename(rec.location) or rec.uuid, rec.location,
                         rec.uuid, rec.encryption not in ("", "disabled"))
