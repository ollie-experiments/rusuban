"""The Select decks dialog."""

from aqt.qt import (
    QDialog,
    QDialogButtonBox,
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

from .export import HOME_DECK

ID = Qt.ItemDataRole.UserRole
ON, OFF, MIXED = Qt.CheckState.Checked, Qt.CheckState.Unchecked, Qt.CheckState.PartiallyChecked


class DeckDialog(QDialog):
    """Edits the set of excluded deck ids, so that new decks are always included.

    Checking a deck also checks its current subdecks.
    """

    def __init__(self, parent, col, excluded):
        super().__init__(parent)
        self.excluded = set(excluded)
        self.setWindowTitle("Rusuban")
        self.resize(560, 640)

        layout = QVBoxLayout(self)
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
        self.tree.expandAll()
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


def ask(parent, col, excluded):
    """The new list of excluded deck ids, or None if cancelled."""
    dialog = DeckDialog(parent, col, excluded)
    if not dialog.exec():
        return None
    # forget decks that no longer exist
    return sorted(dialog.excluded & {d["id"] for d in col.decks.all()})
