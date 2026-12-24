"""The Configure dialog: server, API key and which decks to sync."""

from pathlib import Path

from aqt import colors
from aqt.qt import (
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QPushButton,
    Qt,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    qconnect,
)
from aqt.theme import theme_manager

from .export import HOME_DECK

ID = Qt.ItemDataRole.UserRole
ON, OFF, MIXED = Qt.CheckState.Checked, Qt.CheckState.Unchecked, Qt.CheckState.PartiallyChecked


def _stylesheet():
    """Flat controls and filled checkboxes, in the colours of Anki's current theme."""
    border, strong, panel, button, accent, tick = (
        theme_manager.var(color)
        for color in (
            colors.BORDER,
            colors.BORDER_STRONG,
            colors.CANVAS_ELEVATED,
            colors.BUTTON_BG,
            colors.BUTTON_PRIMARY_BG,
            colors.BUTTON_PRIMARY_GRADIENT_END,  # darker, for the checkboxes
        )
    )
    icons = Path(__file__).parent.as_posix()
    # white whatever a theme add-on picks, except in night mode, where the text is light
    field = panel if theme_manager.night_mode else "white"
    return f"""
    QLineEdit, QPushButton {{
        border: 1px solid {border}; border-radius: 6px; min-height: 28px; margin: 0;
    }}
    QLineEdit {{ padding: 0 8px; background: {field}; }}
    QLineEdit:focus {{ border-color: {accent}; }}
    QPushButton {{ padding: 0 14px; background: {button}; }}
    QPushButton:hover {{ background: {panel}; }}
    QPushButton:focus {{ border: 2px solid {accent}; }}
    QPushButton#save {{
        background: {accent}; border-color: {accent}; color: white; font-weight: bold;
    }}
    QPushButton#save:focus {{ border: 2px solid {strong}; }}
    QTreeWidget {{ border: 1px solid {border}; border-radius: 8px; background: {field}; }}
    QTreeWidget::item {{ height: 30px; }}
    QTreeWidget::indicator {{
        width: 14px; height: 14px; border-radius: 4px; border: 1px solid {strong};
    }}
    QTreeWidget::indicator:checked, QTreeWidget::indicator:indeterminate {{
        background: {tick}; border-color: {tick};
    }}
    QTreeWidget::indicator:checked {{ image: url("{icons}/check.svg"); }}
    QTreeWidget::indicator:indeterminate {{ image: url("{icons}/dash.svg"); }}
    """


class SettingsDialog(QDialog):
    """Edits the server URL, API key and the set of excluded deck ids.

    Storing exclusions means new decks are always included.

    Checking a deck also checks its current subdecks.
    """

    def __init__(self, parent, col, server_url, api_key, excluded):
        super().__init__(parent)
        self.excluded = set(excluded)
        self.setWindowTitle("Rusuban")
        self.setStyleSheet(_stylesheet())
        self.resize(560, 720)

        layout = QVBoxLayout(self)
        form = QFormLayout()
        form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
        self.server_url = QLineEdit(server_url)
        self.api_key = QLineEdit(api_key)
        self.api_key.setEchoMode(QLineEdit.EchoMode.Password)
        self.api_key.setPlaceholderText("For this profile")
        form.addRow("Server URL", self.server_url)
        form.addRow("API key", self.api_key)
        layout.addLayout(form)
        line = QFrame()
        line.setFixedHeight(1)
        line.setStyleSheet(f"background: {theme_manager.var(colors.BORDER)};")
        layout.addWidget(line)

        heading = QLabel("Select decks to sync")
        font = heading.font()
        font.setBold(True)
        font.setPointSizeF(font.pointSizeF() * 1.3)
        heading.setFont(font)
        layout.addWidget(heading)
        intro = QLabel("Rusuban syncs selected decks. New decks you create are selected by default.")
        intro.setWordWrap(True)
        layout.addWidget(intro)

        bar = QHBoxLayout()
        self.search = QLineEdit()
        self.search.setPlaceholderText("Filter decks")
        self.search.setClearButtonEnabled(True)
        qconnect(self.search.textChanged, self._filter)
        bar.addWidget(self.search)
        for label, include in (("Include all", True), ("Exclude all", False)):
            button = QPushButton(label)
            button.setAutoDefault(False)
            qconnect(button.clicked, lambda _, include=include: self._set(self.items, include))
            bar.addWidget(button)
        layout.addLayout(bar)

        self.tree = QTreeWidget()
        self.tree.setColumnCount(2)
        self.tree.setHeaderHidden(True)
        self.tree.header().setStretchLastSection(False)
        self.tree.header().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self.tree.header().setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        layout.addWidget(self.tree)
        self._fill(col)
        self._expanded = None  # what was expanded before filtering
        qconnect(self.tree.itemChanged, self._changed)

        totals = QHBoxLayout()
        self.deck_total, self.card_total = QLabel(), QLabel()
        totals.addWidget(self.deck_total)
        totals.addStretch()
        totals.addWidget(self.card_total)
        layout.addLayout(totals)

        footer = QHBoxLayout()
        footer.addWidget(QLabel("Changes apply at the next sync."))
        footer.addStretch()
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.button(QDialogButtonBox.StandardButton.Save).setObjectName("save")
        qconnect(buttons.accepted, self.accept)
        qconnect(buttons.rejected, self.reject)
        footer.addWidget(buttons)
        layout.addLayout(footer)
        self._refresh()

    def _fill(self, col):
        own = dict(col.db.all(f"select {HOME_DECK} as deck, count() from cards group by deck"))
        # filtered decks only borrow cards, which follow their home deck
        decks = sorted(
            ((d["name"].split("::"), d["id"]) for d in col.decks.all() if not d.get("dyn")),
            key=lambda deck: [part.casefold() for part in deck[0]],
        )
        # like Anki, hide an unused Default deck
        unused = not own.get(1) and not col.decks.children(1)
        if unused and len(decks) > 1:
            decks = [deck for deck in decks if deck[1] != 1]
        by_name = {}
        self.items = []  # parents before their subdecks
        self.own_cards = {}
        for parts, deck_id in decks:
            parent = by_name.get(tuple(parts[:-1]), self.tree.invisibleRootItem())
            item = QTreeWidgetItem(parent, [parts[-1], ""])
            item.setData(0, ID, deck_id)
            item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            item.setTextAlignment(1, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            by_name[tuple(parts)] = item
            self.items.append(item)
            self.own_cards[deck_id] = own.get(deck_id, 0)
        for item in self.items:
            total = sum(self.own_cards[i.data(0, ID)] for i in self._subtree(item))
            item.setText(1, f"{total:,} card{'' if total == 1 else 's'}")

    def _subtree(self, item):
        yield item
        for index in range(item.childCount()):
            yield from self._subtree(item.child(index))

    def _changed(self, item, column):
        if column == 0:
            self._set(self._subtree(item), item.checkState(0) == ON)

    def _set(self, items, include):
        ids = {item.data(0, ID) for item in items}
        if include:
            self.excluded -= ids
        else:
            self.excluded |= ids
        self._refresh()

    def _refresh(self):
        self.tree.blockSignals(True)
        for item in self.items:
            off = [i.data(0, ID) in self.excluded for i in self._subtree(item)]
            item.setCheckState(0, OFF if all(off) else MIXED if any(off) else ON)
        self.tree.blockSignals(False)
        kept = [i for i in self.own_cards if i not in self.excluded]
        self.deck_total.setText(f"{len(kept)} of {len(self.items)} decks included")
        self.card_total.setText(
            f"{sum(self.own_cards[i] for i in kept):,} of {sum(self.own_cards.values()):,} cards"
        )

    def _filter(self, text):
        wanted = text.strip().casefold()
        if wanted and self._expanded is None:
            self._expanded = [item.isExpanded() for item in self.items]
        # subdecks first, so each parent knows whether any of them matched
        shown = set()
        for item in reversed(self.items):
            names, node = [], item
            while node:
                names.insert(0, node.text(0))
                node = node.parent()
            match = wanted in "::".join(names).casefold() or any(
                item.child(i).data(0, ID) in shown for i in range(item.childCount())
            )
            if match:
                shown.add(item.data(0, ID))
            item.setHidden(not match)
            if wanted:
                item.setExpanded(True)
        if not wanted and self._expanded is not None:
            for item, expanded in zip(self.items, self._expanded):
                item.setExpanded(expanded)
            self._expanded = None


def ask(parent, col, server_url, api_key, excluded):
    """The new (server_url, api_key, excluded), or None if cancelled."""
    dialog = SettingsDialog(parent, col, server_url, api_key, excluded)
    if not dialog.exec():
        return None
    return (
        dialog.server_url.text().strip(),
        dialog.api_key.text().strip(),
        # forget decks that no longer exist
        sorted(dialog.excluded & {d["id"] for d in col.decks.all()}),
    )
