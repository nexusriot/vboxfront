"""Command palette: every menu action, found by typing part of its name.

The menus hold more than fifty actions. The palette searches the same
`MenuRegistry` the menu bar is built from, so anything that has a menu entry
is reachable here and nothing has to be registered twice. Each row shows the
menu it lives in and its shortcut, which is how the palette teaches the
menus rather than replacing them. A disabled action is listed greyed out and
cannot be triggered — the same rule as its menu entry.

Matching is a subsequence match: "cmpall" finds "Compact all VDIs". Matches
at word starts and runs of consecutive letters score higher. Recently used
actions come first while nothing is typed.
"""
from __future__ import annotations

import json

from PyQt6.QtCore import Qt, QTimer
from PyQt6.QtGui import QAction, QKeySequence
from PyQt6.QtWidgets import (
    QDialog,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QVBoxLayout,
)

from .persistence import get_settings


RECENT_KEY = "ui/palette_recent"
RECENT_LIMIT = 8


def clean_label(text: str) -> str:
    """An action's text as it reads: no mnemonic ampersand, no ellipsis."""
    return text.replace("&&", "\0").replace("&", "").replace("\0", "&").rstrip("…").strip()


def palette_score(query: str, text: str) -> int | None:
    """How well `query` matches `text` as a subsequence; None when it does not.

    Every query character must appear in order. Each match scores a point,
    more at the start of a word and more again right after the previous
    match, and an early first match is preferred.
    """
    query = "".join(query.lower().split())
    if not query:
        return 0
    lowered = text.lower()
    score, pos, previous = 0, 0, -2
    first = None
    for ch in query:
        found = lowered.find(ch, pos)
        if found < 0:
            return None
        if first is None:
            first = found
        score += 1
        if found == 0 or not lowered[found - 1].isalnum():
            score += 5
        if found == previous + 1:
            score += 3
        previous, pos = found, found + 1
    return score * 10 - (first or 0)


def load_recent() -> list[str]:
    raw = get_settings().value(RECENT_KEY, "", str)
    try:
        recent = json.loads(raw) if raw else []
    except ValueError:
        return []
    return [str(r) for r in recent if isinstance(r, str)]


def remember_recent(label: str) -> None:
    recent = [label] + [r for r in load_recent() if r != label]
    get_settings().setValue(RECENT_KEY, json.dumps(recent[:RECENT_LIMIT]))


class CommandPalette(QDialog):
    """Type to filter, Enter or a double-click to run, Escape to close."""

    def __init__(self, entries: list[tuple[str, QAction]], parent=None):
        super().__init__(parent)
        self.setWindowTitle("Command palette")
        self.resize(560, 420)
        self.chosen: QAction | None = None
        # One entry per action: an action can sit in a menu and a toolbar.
        seen, self._entries = set(), []
        for menu, action in entries:
            if id(action) in seen or not action.text():
                continue
            seen.add(id(action))
            self._entries.append((menu, action))
        layout = QVBoxLayout(self)
        self.search = QLineEdit()
        self.search.setPlaceholderText("Type a command — e.g. resize, health, cmpall")
        self.search.textChanged.connect(self._refilter)
        self.search.installEventFilter(self)
        layout.addWidget(self.search)
        self.list = QListWidget()
        self.list.itemActivated.connect(self._choose)
        layout.addWidget(self.list)
        self.hint = QLabel("<i>Enter runs the highlighted command. Greyed-out "
                           "commands do not apply to the current selection.</i>")
        self.hint.setWordWrap(True)
        layout.addWidget(self.hint)
        self._refilter("")

    def eventFilter(self, obj, event):
        # Arrow keys in the search box move through the list.
        if obj is self.search and event.type() == event.Type.KeyPress:
            key = event.key()
            if key in (Qt.Key.Key_Down, Qt.Key.Key_Up, Qt.Key.Key_PageDown, Qt.Key.Key_PageUp):
                self.list.setFocus()
                self.list.keyPressEvent(event)
                self.search.setFocus()
                return True
            if key in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
                item = self.list.currentItem()
                if item is not None:
                    self._choose(item)
                return True
        return super().eventFilter(obj, event)

    def matches(self, query: str) -> list[tuple[str, QAction]]:
        """Entries matching `query`, best first."""
        if not query.strip():
            recent = load_recent()
            rank = {label: i for i, label in enumerate(recent)}
            return sorted(self._entries,
                          key=lambda e: rank.get(clean_label(e[1].text()), len(rank)))
        scored = []
        for index, (menu, action) in enumerate(self._entries):
            label = clean_label(action.text())
            score = palette_score(query, label)
            if score is None:
                # The menu name helps tell apart, e.g., "maintenance compact".
                score = palette_score(query, f"{menu} {label}")
                if score is None:
                    continue
                score -= 50
            scored.append((-score, not action.isEnabled(), index, menu, action))
        scored.sort(key=lambda t: t[:3])
        return [(menu, action) for *_rest, menu, action in scored]

    def _refilter(self, query: str):
        self.list.clear()
        for menu, action in self.matches(query):
            label = clean_label(action.text())
            if action.isCheckable():
                label += " (on)" if action.isChecked() else " (off)"
            shortcut = action.shortcut().toString(QKeySequence.SequenceFormat.NativeText)
            text = f"{label}    — {menu}" + (f"    [{shortcut}]" if shortcut else "")
            item = QListWidgetItem(text)
            item.setData(Qt.ItemDataRole.UserRole, action)
            if action.toolTip() and action.toolTip() != action.text():
                item.setToolTip(action.toolTip())
            if not action.isEnabled():
                item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEnabled)
            self.list.addItem(item)
        for row in range(self.list.count()):
            if self.list.item(row).flags() & Qt.ItemFlag.ItemIsEnabled:
                self.list.setCurrentRow(row)
                break

    def _choose(self, item: QListWidgetItem):
        action = item.data(Qt.ItemDataRole.UserRole)
        if action is None or not action.isEnabled():
            return
        self.chosen = action
        self.accept()


class PaletteMixin:
    """Ctrl+Shift+P on the main window."""

    def _init_palette(self):
        self.act_palette = self._action("Command palette…", self.open_palette, "Ctrl+Shift+P")
        self.menu_registry.add("view", "palette", self.act_palette)

    def open_palette(self):
        entries = [e for e in self.menu_registry.actions() if e[1] is not self.act_palette]
        dlg = CommandPalette(entries, self)
        if dlg.exec() and dlg.chosen is not None:
            action = dlg.chosen
            remember_recent(clean_label(action.text()))
            # After the palette has closed, so a dialog the action opens is
            # not parented to a window on its way out.
            QTimer.singleShot(0, action.trigger)
