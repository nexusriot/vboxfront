"""The menu bar, declared once and filled by name.

Window areas used to reach their menu by position —
`self.menuBar().actions()[1].menu()` — and to place actions by inserting
them before another action. Reordering the menus, or moving the anchor,
silently put things in the wrong place. Here every menu and every section in
it is declared up front in `MENU_LAYOUT`; areas register actions against a
`(menu, section)` name pair while they initialise, and `build()` lays the
menu bar out once all of them have. Separators come from section boundaries,
so an empty section leaves no stray line.

The same registry is what the command palette searches.
"""
from __future__ import annotations

from dataclasses import dataclass

from PyQt6.QtGui import QAction
from PyQt6.QtWidgets import QMenu, QMenuBar


#: (key, title, sections) in menu-bar order. Section order is display order.
MENU_LAYOUT: list[tuple[str, str, list[str]]] = [
    ("file", "&File", ["export", "history", "settings", "quit"]),
    ("view", "&View", ["refresh", "panes", "reports", "palette"]),
    ("media", "&Media", ["new", "transfer", "inspect", "change", "vm", "remove"]),
    ("maintenance", "Mai&ntenance", ["compact", "health", "repair", "trash"]),
    ("backup", "&Backup", ["bundles", "recovery"]),
]


@dataclass
class MenuEntry:
    menu: str
    section: str
    action: QAction


class MenuRegistry:
    def __init__(self, layout=None):
        self.layout = layout or MENU_LAYOUT
        self._sections = {key: list(sections) for key, _title, sections in self.layout}
        self._titles = {key: title for key, title, _sections in self.layout}
        self.entries: list[MenuEntry] = []
        self.menus: dict[str, QMenu] = {}

    def add(self, menu: str, section: str, *actions: QAction) -> None:
        if section not in self._sections.get(menu, ()):
            raise KeyError(f"no section {section!r} in menu {menu!r}")
        for action in actions:
            self.entries.append(MenuEntry(menu, section, action))

    def build(self, bar: QMenuBar) -> dict[str, QMenu]:
        """Create the menus; call once, after every area has registered."""
        for key, title, sections in self.layout:
            menu = bar.addMenu(title)
            first = True
            for section in sections:
                actions = [e.action for e in self.entries
                           if e.menu == key and e.section == section]
                if not actions:
                    continue
                if not first:
                    menu.addSeparator()
                first = False
                for action in actions:
                    menu.addAction(action)
            self.menus[key] = menu
        return self.menus

    def title(self, menu: str) -> str:
        return self._titles.get(menu, menu).replace("&", "")

    def actions(self) -> list[tuple[str, QAction]]:
        """(menu title, action) for every registered action, in menu order."""
        order = {key: i for i, (key, _t, _s) in enumerate(self.layout)}
        ranked = sorted(
            self.entries,
            key=lambda e: (order[e.menu], self._sections[e.menu].index(e.section)))
        return [(self.title(e.menu), e.action) for e in ranked]
