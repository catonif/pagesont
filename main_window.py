"""
Main window for the Pagesont PAGE XML editor.

Houses:
  - QTreeView showing the region/line hierarchy
  - PageView for the image + annotation overlays
  - PropertiesPanel with an editable form (segmentation) or proofread view (text)

Wires signals between the view, tree, and panel to keep them in sync.
"""

import difflib
import math
import unicodedata
import uuid
from pathlib import Path

from PyQt6.QtCore import Qt, pyqtSignal, QEvent, QSignalBlocker, QTimer
from PyQt6.QtGui import QAction, QIcon, QTextCharFormat, QColor, QGuiApplication, QShortcut, QKeySequence, QIntValidator, QFontMetricsF, QTextDocument
from PyQt6.QtWidgets import (
    QMainWindow, QSplitter, QTreeView, QWidget, QVBoxLayout,
    QFormLayout, QLabel, QLineEdit, QTextEdit, QPushButton,
    QFileDialog, QMessageBox, QHBoxLayout,
    QStackedWidget, QScrollArea, QApplication, QDialog,
    QDialogButtonBox, QDoubleSpinBox, QCheckBox, QSpinBox,
    QComboBox,
)
from PyQt6.QtGui import QStandardItemModel, QStandardItem

from page_model import PageDocument, PageRegion, PageTextLine
from page_view import PageView
from page_model import (
    format_points, parse_points, clean_points,
    split_polygon, split_line_geometry, line_belongs_to_half,
)
from preferences import load_preferences, save_preferences, Preferences, config_path


# Custom data role for storing model objects in QStandardItem
DATA_ROLE = Qt.ItemDataRole.UserRole + 1

# Text-format styles for diff highlighting in the proofread view
DIFF_INSERT = QTextCharFormat()
DIFF_INSERT.setBackground(QColor("#c8e6c9"))   # green
DIFF_DELETE = QTextCharFormat()
DIFF_DELETE.setBackground(QColor("#ffcdd2"))   # red
DIFF_REPLACE = QTextCharFormat()
DIFF_REPLACE.setBackground(QColor("#ffe0b2"))  # orange

# Directory with all the icons.
ICON_DIR = Path(__file__).resolve().parent / "icons"

def create_button(func, text, icon, stylesheet=False):
    btn = QPushButton(icon, text)
    if stylesheet:
        btn.setStyleSheet(stylesheet)
    btn.clicked.connect(func)
    return btn

BTN_ICON_SIMPLIFY = QIcon(str(ICON_DIR / "circles_ext.svg"))
BTN_TEXT_SIMPLIFY = "Simplify polygon (M)"
BTN_ICON_NEWLINE = QIcon(str(ICON_DIR / "variable_add.svg"))
BTN_TEXT_NEWLINE = "New line (N)"
BTN_ICON_NEWREGION = QIcon(str(ICON_DIR / "post_add.svg"))
BTN_TEXT_NEWREGION = "New region (Shift+N)"
BTN_ICON_MERGELINES = QIcon(str(ICON_DIR / "cell_merge.svg"))
BTN_TEXT_MERGELINES = "Merge with next line (Ctrl+M)"
BTN_ICON_MOVEUP = QIcon(str(ICON_DIR / "arrow_upward.svg"))
BTN_TEXT_MOVEUP = "Move up (Ctrl+Up)"
BTN_ICON_MOVEDOWN = QIcon(str(ICON_DIR / "arrow_downward.svg"))
BTN_TEXT_MOVEDOWN = "Move down (Ctrl+Down)"
BTN_TEXT_MOVEREGIONUP = "Move up (Ctrl+Shift+Up)"
BTN_TEXT_MOVEREGIONDOWN = "Move down (Ctrl+Shift+Down)"
BTN_ICON_MOVETO = QIcon(str(ICON_DIR / "low_priority.svg"))
BTN_TEXT_MOVETO = "Move to index (Ctrl+G)"
BTN_ICON_CHANGEREGION = QIcon(str(ICON_DIR / "move_down.svg"))
BTN_TEXT_CHANGEREGION = "Change region (Ctrl+Shift+G)"
BTN_ICON_DELETELINE = QIcon(str(ICON_DIR / "delete_forever.svg"))
BTN_TEXT_DELETELINE = "Delete line (Ctrl+K)"
BTN_ICON_DELETEREGION = BTN_ICON_DELETELINE
BTN_TEXT_DELETEREGION = "Delete region (Ctrl+Shift+K)"
BTN_ICON_CLEANREGIONS = QIcon(str(ICON_DIR / "mop.svg"))
BTN_TEXT_CLEANREGIONS = "Delete all empty regions"
BTN_ICON_SPLIT = QIcon(str(ICON_DIR / "content_cut.svg"))
BTN_TEXT_SPLITLINE = "Split line"
BTN_TEXT_SPLITREGION = "Split region"

# ======================================================================
# PropertiesPanel — right-side sidebar
# ======================================================================

class PropertiesPanel(QWidget):
    """
    Shows two stacked pages:
      - A form for editing a selected region or line (segmentation mode)
      - A proofread view listing all lines with OCR text + corrected-text fields (text mode)

    Signals
    -------
    changed(obj)                   — emitted when a property is edited
    proofread_focus_changed(line)  — emitted when cursor moves in a corrected-text field
    merge_line_requested(line)
    move_line_requested(line, direction)
    delete_line_requested(line)
    new_line_requested(region)
    """

    changed = pyqtSignal(object)
    proofread_focus_changed = pyqtSignal(object)
    merge_line_requested = pyqtSignal(object)
    move_line_requested = pyqtSignal(object, str)
    move_region_requested = pyqtSignal(object, str)
    move_to_index_requested = pyqtSignal(object, str)
    change_region_index_requested = pyqtSignal(object, str)
    delete_line_requested = pyqtSignal(object)
    delete_region_requested = pyqtSignal(object)
    new_line_requested = pyqtSignal(object)
    new_region_requested = pyqtSignal()
    clean_regions_requested = pyqtSignal()
    split_line_requested = pyqtSignal(object)
    split_region_requested = pyqtSignal(object)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._data_obj = None
        self._proofread_widgets = {}   # line.id -> {'ocr': QTextEdit, 'corr': QTextEdit}
        self._proofread_list = []      # ordered list of line entries
        self._focused_line = None      # line whose corrected field most recently had focus

        layout = QVBoxLayout(self)
        layout.setContentsMargins(4, 4, 4, 4)

        self.stack = QStackedWidget()
        layout.addWidget(self.stack)

        self._build_form_page()

        self._proofread_page = None  # lazily created

    # ---- Form page (segmentation mode) ----------------------------------

    def _build_form_page(self):
        """Build the editable form shown when a region or line is selected."""
        page = QWidget()
        inner = QVBoxLayout(page)
        inner.setContentsMargins(0, 0, 0, 0)

        self.info_label = QLabel("Select an item")
        self.info_label.setWordWrap(True)
        inner.addWidget(self.info_label)

        self.form = QFormLayout()
        inner.addLayout(self.form)

        inner.addStretch()

        self.buttons_layout = QVBoxLayout()
        inner.addLayout(self.buttons_layout)

        self.stack.addWidget(page)

    # ---- Proofread page (text mode) -------------------------------------

    def _ensure_proofread_page(self):
        """Create the proofread scroll-area page on first use."""
        if self._proofread_page:
            return
        self._proofread_page = QWidget()
        layout = QVBoxLayout(self._proofread_page)
        layout.setContentsMargins(0, 0, 0, 0)

        self._proofread_scroll = QScrollArea()
        self._proofread_scroll.setWidgetResizable(True)
        layout.addWidget(self._proofread_scroll)

        self.stack.addWidget(self._proofread_page)

    def show_proofread(self, lines):
        """
        Populate the proofread view with all lines.

        Each line gets a read-only OCR text box and an editable corrected-text
        box below it.  Diff highlighting shows changes in real time.
        """
        self._ensure_proofread_page()
        self._data_obj = None
        self._proofread_widgets = {}
        self._proofread_list = []
        self._focused_line = None

        content = QWidget()
        vbox = QVBoxLayout(content)
        vbox.setSpacing(0)

        for i, line in enumerate(lines):
            # --- OCR text (read-only) ---
            ocr_edit = QTextEdit()
            ocr_edit.setPlainText(line.text)
            ocr_edit.setReadOnly(True)
            ocr_edit.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
            vbox.addWidget(ocr_edit)

            # --- Corrected text (editable) ---
            corr_edit = QTextEdit()
            corr_edit.setPlaceholderText("Type corrected text here...")
            corr_edit.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
            vbox.addWidget(corr_edit)

            self._proofread_widgets[line.id] = {
                'ocr': ocr_edit,
                'corr': corr_edit,
            }
            self._proofread_list.append({
                'line': line,
                'ocr': ocr_edit,
                'corr': corr_edit,
            })
            corr_edit.installEventFilter(self)

            # Wire up diff-highlighting and height auto-adjust
            corr_edit.textChanged.connect(lambda e=corr_edit: self._normalise_content(e, self.prefs))
            corr_edit.textChanged.connect(lambda o=ocr_edit, c=corr_edit: self._highlight_diff(o, c))
            corr_edit.textChanged.connect(lambda e=corr_edit: self._adjust_edit_height(e))
            corr_edit.cursorPositionChanged.connect(lambda l=line: self.proofread_focus_changed.emit(l))

        vbox.addStretch()

        if self._proofread_scroll.widget():
            old = self._proofread_scroll.widget()
            old.deleteLater()
        self._proofread_scroll.setWidget(content)
        self.stack.setCurrentWidget(self._proofread_page)

        # Focus the first editable corrected-text field
        if self._proofread_list:
            self._proofread_list[0]['corr'].setFocus()

        self.update_proofread()

    def update_proofread(self):
        """
        Update the proofread view after settings change.
        """

        for entry in self._proofread_list:
            entry["ocr"].setStyleSheet(
                f"QTextEdit {{ background-color: #eee; border: 0; padding: 2px; font-family: monospace; font-size: {self.font_size}pt; }}"
            )
            entry["corr"].setStyleSheet(
                f"QTextEdit {{ background-color: #fff; border: 0; padding: 2px; font-family: monospace; font-size: {self.font_size}pt; }}"
            )
            self._update_ocr_visibility(entry)

        self.adjust_all_heights()

    def adjust_all_heights(self):
        for entry in self._proofread_list:
            self._adjust_edit_height(entry["ocr"])
            self._adjust_edit_height(entry["corr"])

    def proofread_content_width(self, extra_chars=2):
        """
        Return the viewport width needed to show every proofread line unwrapped.

        The width covers the longest OCR and corrected-text line, plus a little
        room for the caret and *extra_chars* characters — useful when the OCR
        text is missing a character or two that still has to be typed in.
        """
        if not self._proofread_list:
            return 0
        needed = 0.0
        char_width = 0.0
        margin = 0.0
        for entry in self._proofread_list:
            for key in ("ocr", "corr"):
                edit = entry[key]
                metrics = QFontMetricsF(edit.font())
                char_width = max(char_width, metrics.horizontalAdvance("0"))
                margin = max(margin, edit.document().documentMargin() * 2)
                # Lay the whole text out without wrapping; idealWidth then
                # reports the width of its longest line.
                probe = QTextDocument()
                probe.setDefaultFont(edit.font())
                probe.setDocumentMargin(0)
                probe.setPlainText(edit.toPlainText())
                probe.setTextWidth(-1)
                needed = max(needed, probe.idealWidth())
        return math.ceil(needed + margin + char_width * extra_chars + 4)

    def hide_proofread(self):
        self.stack.setCurrentIndex(0)

    def _center_on_widget(self, widget):
        """Scroll the proofread area so *widget* is as close to vertically centred as possible."""
        if not self._proofread_scroll or not widget:
            return
        sb = self._proofread_scroll.verticalScrollBar()
        view_h = self._proofread_scroll.viewport().height()
        if view_h <= 0:
            return
        content = self._proofread_scroll.widget()
        y = 0
        cur = widget
        while cur is not None and cur is not content:
            y += cur.pos().y()
            cur = cur.parentWidget()
        target = y + widget.height() / 2 - view_h / 2
        sb.setValue(max(sb.minimum(), min(sb.maximum(), int(target))))

    def scroll_to_line(self, line_id):
        w = self._proofread_widgets.get(line_id)
        if w:
            self._center_on_widget(w['corr'])

    def focus_line(self, line_id):
        w = self._proofread_widgets.get(line_id)
        if w:
            w['corr'].setFocus()

    def is_first_edit_focused(self):
        return bool(self._proofread_list) and self._proofread_list[0]['corr'].hasFocus()

    @property
    def current_line(self):
        """The line whose corrected-text field most recently had focus (or the first)."""
        if self._focused_line is not None:
            return self._focused_line
        if self._proofread_list:
            return self._proofread_list[0]['line']
        return None

    def save_proofread_texts(self, model):
        """
        Copy corrected text from the proofread widgets back into the model's
        line.text fields.
        """
        for region in model.regions:
            for line in region.lines:
                w = self._proofread_widgets.get(line.id)
                if w:
                    text = w['corr'].toPlainText()
                    if text:
                        line.text = text

    # ---- Diff highlighting -------------------------------------------------

    def _highlight_diff(self, ocr_edit, corr_edit):
        """Apply coloured backgrounds to show insert/delete/replace diffs."""
        s = difflib.SequenceMatcher(None, ocr_edit.toPlainText(), corr_edit.toPlainText())

        ocr_selections = []
        corr_selections = []

        def highlight_selection(textedit, selections, format, start, end):
            if start >= end:
                return
            selection = QTextEdit.ExtraSelection()
            selection.format = format
            cursor = textedit.textCursor()
            cursor.setPosition(start)
            cursor.setPosition(end, cursor.MoveMode.KeepAnchor)
            selection.cursor = cursor
            selections.append(selection)

        for tag, ocr_start, ocr_end, corr_start, corr_end in s.get_opcodes():
            if tag == 'equal':
                continue
            if tag == 'delete':
                highlight_selection(ocr_edit, ocr_selections, DIFF_DELETE, ocr_start, ocr_end)
            elif tag == 'insert':
                highlight_selection(corr_edit, corr_selections, DIFF_INSERT, corr_start, corr_end)
            elif tag == 'replace':
                d = min(ocr_end - ocr_start, corr_end - corr_start)
                highlight_selection(ocr_edit, ocr_selections, DIFF_REPLACE, ocr_start, ocr_start + d)
                highlight_selection(corr_edit, corr_selections, DIFF_REPLACE, corr_start, corr_start + d)
                highlight_selection(ocr_edit, ocr_selections, DIFF_DELETE, ocr_start + d, ocr_end)
                highlight_selection(corr_edit, corr_selections, DIFF_INSERT, corr_start + d, corr_end)

        ocr_edit.setExtraSelections(ocr_selections)
        corr_edit.setExtraSelections(corr_selections)

    def _adjust_edit_height(self, edit):
        """Auto-grow the corrected-text edit to fit its content."""
        doc = edit.document()
        doc.setTextWidth(edit.viewport().width())
        h = int(doc.size().height()) + edit.frameWidth()
        edit.setFixedHeight(h)

    def _normalise_content(self, edit, prefs):
        """Applies Unicode normalisation to the content of a text edit."""
        if prefs.normalisation != "None":
            text = edit.toPlainText()
            normalised_text = unicodedata.normalize(prefs.normalisation, text)
            if text != normalised_text:
                cursor_pos = edit.textCursor().position()
                text_before = text[:cursor_pos]
                normalised_before = unicodedata.normalize(prefs.normalisation, text_before)
                new_cursor_pos = len(normalised_before)
                edit.blockSignals(True)
                edit.setText(normalised_text)
                edit.blockSignals(False)
                cursor = edit.textCursor()
                cursor.setPosition(new_cursor_pos)
                edit.setTextCursor(cursor)

    def _update_ocr_visibility(self, entry):
        """Hide the static OCR box when its text matches the editable one and
        the editable box is not focused; show it again once focused."""
        if not self.hide_duplicate_textedit:
            entry['ocr'].setVisible(True)
            return
        ocr = entry['ocr']
        corr = entry['corr']
        if corr.hasFocus():
            ocr.setVisible(True)
            return
        ocr.setVisible(corr.toPlainText() != ocr.toPlainText())

    # ---- Enter-key navigation in proofread mode ---------------------------

    def eventFilter(self, obj, event):
        """
        Enter (without Shift) in a corrected-text field moves focus to the
        next line's corrected field.  Shift+Enter inserts a newline.
        Also tracks which line's field currently has focus.
        """
        if event.type() == QEvent.Type.FocusIn:
            for entry in self._proofread_list:
                if entry['corr'] is obj:
                    self._focused_line = entry['line']
                    self._update_ocr_visibility(entry)
                    self.proofread_focus_changed.emit(entry['line'])
                    break
        elif event.type() == QEvent.Type.FocusOut:
            for entry in self._proofread_list:
                if entry['corr'] is obj:
                    self._update_ocr_visibility(entry)
                    break
        if event.type() == QEvent.Type.KeyPress:
            key = event.key()
            if not (event.modifiers() & Qt.KeyboardModifier.ShiftModifier):
                move_amount = 0
                if key in (Qt.Key.Key_Return, Qt.Key.Key_Enter, Qt.Key.Key_Down):
                    move_amount = 1
                elif key == Qt.Key.Key_Up:
                    move_amount = -1
                if move_amount != 0:
                    for i, entry in enumerate(self._proofread_list):
                        if entry['corr'] is obj:
                            if 0 <= i + move_amount < len(self._proofread_list):
                                target = self._proofread_list[i + move_amount]['corr']
                                target.setFocus()
                                self._center_on_widget(target)
                            return True
        return super().eventFilter(obj, event)

    # ---- Form helpers ------------------------------------------------------

    def _add_row(self, label, widget):
        self.form.addRow(label, widget)
        return widget

    def _add_text_row(self, label, value, slot):
        edit = QLineEdit(value)
        edit.editingFinished.connect(slot)
        self._add_row(label, edit)
        return edit

    def _clear(self):
        """Remove all widgets from the form and buttons layout."""
        self._data_obj = None
        self.info_label.setText("Select an item")
        while self.form.count():
            item = self.form.takeAt(0)
            if item.widget():
                item.widget().deleteLater()
        while self.buttons_layout.count():
            item = self.buttons_layout.takeAt(0)
            if item.widget():
                item.widget().deleteLater()

    # ---- Show region form --------------------------------------------------

    def show_region(self, region):
        self._clear()
        self._data_obj = region
        self.info_label.setText(f"<b>TextRegion</b> [{region.id}]")

        type_edit = self._add_text_row("Type:", region.type, lambda: self._set_region_type(region, type_edit.text()))
        self._add_row("Coords:", QLabel(f"{len(region.coords)} points"))
        self._add_row("Lines:", QLabel(str(len(region.lines))))
        text_edit = self._add_text_row("Text:", region.text, lambda: self._set_region_text(region, text_edit.text()))

        self.buttons_layout.addWidget(create_button(
            lambda: self._clean_coords(region.coords),
            BTN_TEXT_SIMPLIFY,
            BTN_ICON_SIMPLIFY
        ))

        self.buttons_layout.addWidget(create_button(
            lambda: self.split_region_requested.emit(region),
            BTN_TEXT_SPLITREGION,
            BTN_ICON_SPLIT
        ))

        move_widget = QWidget()
        move_layout = QHBoxLayout(move_widget)
        move_layout.setContentsMargins(0, 0, 0, 0)
        move_layout.addWidget(create_button(
            lambda: self.move_region_requested.emit(region, "up"),
            BTN_TEXT_MOVEREGIONUP,
            BTN_ICON_MOVEUP
        ))
        move_layout.addWidget(create_button(
            lambda: self.move_region_requested.emit(region, "down"),
            BTN_TEXT_MOVEREGIONDOWN,
            BTN_ICON_MOVEDOWN
        ))
        self.buttons_layout.addWidget(move_widget)

        self.buttons_layout.addWidget(create_button(
            lambda: self.new_line_requested.emit(region),
            BTN_TEXT_NEWLINE,
            BTN_ICON_NEWLINE
        ))

        self.buttons_layout.addWidget(create_button(
            lambda: self.new_region_requested.emit(),
            BTN_TEXT_NEWREGION,
            BTN_ICON_NEWREGION
        ))

        self.buttons_layout.addWidget(create_button(
            lambda: self.delete_region_requested.emit(region),
            BTN_TEXT_DELETEREGION,
            BTN_ICON_DELETEREGION,
            "QPushButton { color: red; }"
        ))

    # ---- Show line form ----------------------------------------------------

    def show_line(self, line, region=None):
        self._clear()
        self._data_obj = line
        self.info_label.setText(f"<b>TextLine</b> [{line.id}]")

        coords_edit = self._add_text_row("Coords:", format_points(line.coords), lambda: self._set_line_coords(line, coords_edit.text()))
        baseline_edit = self._add_text_row("Baseline:", format_points(line.baseline), lambda: self._set_line_baseline(line, baseline_edit.text()))
        text_edit = self._add_text_row("Text:", line.text, lambda: self._set_line_text(line, text_edit.text()))

        self.buttons_layout.addWidget(create_button(
            lambda: self._clean_coords(line.coords),
            BTN_TEXT_SIMPLIFY,
            BTN_ICON_SIMPLIFY
        ))

        self.buttons_layout.addWidget(create_button(
            lambda: self.split_line_requested.emit(line),
            BTN_TEXT_SPLITLINE,
            BTN_ICON_SPLIT
        ))

        self.buttons_layout.addWidget(create_button(
            lambda: self.merge_line_requested.emit(line),
            BTN_TEXT_MERGELINES,
            BTN_ICON_MERGELINES
        ))

        move_widget = QWidget()
        move_layout = QHBoxLayout(move_widget)
        move_layout.setContentsMargins(0, 0, 0, 0)
        move_layout.addWidget(create_button(
            lambda: self.move_line_requested.emit(line, "up"),
            BTN_TEXT_MOVEUP,
            BTN_ICON_MOVEUP
        ))
        move_layout.addWidget(create_button(
            lambda: self.move_line_requested.emit(line, "down"),
            BTN_TEXT_MOVEDOWN,
            BTN_ICON_MOVEDOWN
        ))
        self.buttons_layout.addWidget(move_widget)

        move_to_widget = QWidget()
        move_to_layout = QHBoxLayout(move_to_widget)
        move_to_layout.setContentsMargins(0, 0, 0, 0)
        self.move_to_edit = QLineEdit()
        self.move_to_edit.setPlaceholderText("Line index")
        self.move_to_edit.setValidator(QIntValidator(1, 99999))
        self.move_to_edit.returnPressed.connect(
            lambda: self.move_to_index_requested.emit(line, self.move_to_edit.text()))
        move_to_layout.addWidget(self.move_to_edit)
        move_to_layout.addWidget(create_button(
            lambda: self.move_to_index_requested.emit(line, self.move_to_edit.text()),
            BTN_TEXT_MOVETO,
            BTN_ICON_MOVETO
        ))
        self.buttons_layout.addWidget(move_to_widget)

        change_region_widget = QWidget()
        change_region_layout = QHBoxLayout(change_region_widget)
        change_region_layout.setContentsMargins(0, 0, 0, 0)
        self.change_region_edit = QLineEdit()
        self.change_region_edit.setPlaceholderText("Region index")
        self.change_region_edit.setValidator(QIntValidator(1, 99999))
        self.change_region_edit.returnPressed.connect(
            lambda: self.change_region_index_requested.emit(line, self.change_region_edit.text()))
        change_region_layout.addWidget(self.change_region_edit)
        change_region_layout.addWidget(create_button(
            lambda: self.change_region_index_requested.emit(line, self.change_region_edit.text()),
            BTN_TEXT_CHANGEREGION,
            BTN_ICON_CHANGEREGION
        ))
        self.buttons_layout.addWidget(change_region_widget)

        self.buttons_layout.addWidget(create_button(
            lambda: self.delete_line_requested.emit(line),
            BTN_TEXT_DELETELINE,
            BTN_ICON_DELETELINE,
            "QPushButton { color: red; }"
        ))

        if region is not None:
            self.buttons_layout.addWidget(create_button(
                lambda: self.new_line_requested.emit(region),
                BTN_TEXT_NEWLINE,
                BTN_ICON_NEWLINE
            ))

    def show_nothing(self):
        self.stack.setCurrentIndex(0)
        self._clear()
        self.buttons_layout.addWidget(create_button(
            lambda: self.new_region_requested.emit(),
            BTN_TEXT_NEWREGION,
            BTN_ICON_NEWREGION
        ))
        self.buttons_layout.addWidget(create_button(
            lambda: self.clean_regions_requested.emit(),
            BTN_TEXT_CLEANREGIONS,
            BTN_ICON_CLEANREGIONS,
            "QPushButton { color: red; }"
        ))

    # ---- Property setters (called from form editing) -----------------------

    def _set_region_type(self, region, value):
        region.type = value
        self.changed.emit(region)

    def _set_region_text(self, region, value):
        region.text = value
        self.changed.emit(region)

    def _set_line_coords(self, line, value):
        try:
            line.coords = parse_points(value)
            self.changed.emit(line)
        except Exception:
            pass

    def _set_line_baseline(self, line, value):
        try:
            line.baseline = parse_points(value)
            self.changed.emit(line)
        except Exception:
            pass

    def _set_line_text(self, line, value):
        line.text = value
        self.changed.emit(line)

    def _clean_coords(self, pts):
        cleaned = clean_points(pts, tolerance=self.simplify_tolerance)
        if len(cleaned) != len(pts):
            pts[:] = cleaned
            self.changed.emit(self._data_obj)



# ======================================================================
# SettingsDialog — preferences dialog
# ======================================================================

class SettingsDialog(QDialog):
    """Dialog to regulate page-editor preferences."""

    def __init__(self, prefs, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Settings")
        self.prefs = prefs

        self.font_spin = QSpinBox()
        self.font_spin.setRange(6, 48)
        self.font_spin.setValue(prefs.font_size)

        self.normalisation_dropdown = QComboBox()
        self.normalisation_dropdown.addItems(["None", "NFD", "NFC"])
        self.normalisation_dropdown.setCurrentText(prefs.normalisation)

        self.hide_dup_check = QCheckBox("Hide the OCR text field when it matches corrected text")
        self.hide_dup_check.setChecked(prefs.hide_duplicate_textedit)

        self.tolerance_spin = QDoubleSpinBox()
        self.tolerance_spin.setRange(0.0, 100.0)
        self.tolerance_spin.setDecimals(2)
        self.tolerance_spin.setSingleStep(0.5)
        self.tolerance_spin.setValue(prefs.simplify_tolerance)

        self.simplify_on_open_check = QCheckBox(
            "Simplify all line polygons when a document is opened"
        )
        self.simplify_on_open_check.setChecked(prefs.simplify_on_open)

        self.line_width_spin = QDoubleSpinBox()
        self.line_width_spin.setRange(0.5, 12.0)
        self.line_width_spin.setDecimals(1)
        self.line_width_spin.setSingleStep(0.5)
        self.line_width_spin.setSuffix(" px")
        self.line_width_spin.setValue(prefs.line_width)

        self.handle_size_spin = QSpinBox()
        self.handle_size_spin.setRange(4, 40)
        self.handle_size_spin.setSingleStep(1)
        self.handle_size_spin.setSuffix(" px")
        self.handle_size_spin.setValue(prefs.handle_size)

        self.folder_edit = QLineEdit(prefs.save_text_folder)
        self.folder_edit.setPlaceholderText("Ctrl+T exports plain text here")

        self.save_to_config = QCheckBox(
            "Save these settings to a config file in the current working directory"
        )
        self.save_to_config.setChecked(False)

        seg_header = QLabel("<b>Segmentation options</b>")
        seg_form = QFormLayout()
        seg_form.addRow("Polygon simplify threshold:", self.tolerance_spin)
        seg_form.addRow("", self.simplify_on_open_check)
        seg_form.addRow("Line thickness:", self.line_width_spin)
        seg_form.addRow("Vertex handle / dot size:", self.handle_size_spin)

        text_header = QLabel("<b>Check text options</b>")
        text_form = QFormLayout()
        text_form.addRow("Unicode normalisation:", self.normalisation_dropdown)
        text_form.addRow("Save text folder:", self.folder_edit)
        text_form.addRow("Font size:", self.font_spin)
        text_form.addRow("", self.hide_dup_check)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 12, 16, 12)
        layout.setSpacing(8)
        layout.addWidget(seg_header)
        layout.addLayout(seg_form)
        layout.addSpacing(8)
        layout.addWidget(text_header)
        layout.addLayout(text_form)
        layout.addSpacing(8)
        layout.addWidget(self.save_to_config)
        layout.addWidget(buttons)

    def build_preferences(self):
        return Preferences(
            font_size=self.font_spin.value(),
            normalisation=self.normalisation_dropdown.currentText(),
            hide_duplicate_textedit=self.hide_dup_check.isChecked(),
            simplify_tolerance=self.tolerance_spin.value(),
            simplify_on_open=self.simplify_on_open_check.isChecked(),
            separator=self.prefs.separator,
            sequences=self.prefs.sequences,
            save_text_folder=self.folder_edit.text().strip(),
            handle_size=self.handle_size_spin.value(),
            line_width=self.line_width_spin.value(),
        )



# ======================================================================
# MainWindow — orchestrates everything
# ======================================================================

class MainWindow(QMainWindow):
    def __init__(self, mode="segmentation"):
        super().__init__()
        self._mode = mode
        self.resize(1400, 900)

        self.doc = PageDocument()
        self._current_obj = None
        self._split_target = None
        self._update_title()

        # Load preferences from a config file in the cwd if present
        self.prefs = load_preferences()

        self._build_menu()
        self._build_ui()
        self._apply_preferences()
        if mode == "segmentation":
            self._build_segmentation_shortcuts()

    # ---- Preferences --------------------------------------------------------

    def _apply_preferences(self):
        """Apply the in-memory preferences to the UI."""
        self.properties.font_size = self.prefs.font_size
        self.properties.simplify_tolerance = self.prefs.simplify_tolerance
        self.properties.hide_duplicate_textedit = self.prefs.hide_duplicate_textedit
        self.page_view.set_handle_size(self.prefs.handle_size)
        self.page_view.set_line_width(self.prefs.line_width)
        # self.properties.normalisation = self.prefs.normalisation
        self.properties.prefs = self.prefs
        if self._mode == "text":
            self.properties.update_proofread()

    def _open_settings(self):
        dlg = SettingsDialog(self.prefs, self)
        if dlg.exec() == QDialog.DialogCode.Accepted:
            self.prefs = dlg.build_preferences()
            self._apply_preferences()
            if dlg.save_to_config.isChecked():
                self._save_config()
            else:
                self.statusBar().showMessage("Settings updated.", 3000)

    def _save_config(self):
        try:
            save_preferences(self.prefs)
            self.statusBar().showMessage(f"Settings updated and saved to {config_path()}.", 3000)
        except Exception as e:
            QMessageBox.critical(self, "Error", f"Failed to save settings:\n{e}")

    def _build_segmentation_shortcuts(self):
        """Window-wide shortcuts for line navigation / moving, regardless of focus."""

        def build_shortcut(sequence, func):
            shortcut = QShortcut(QKeySequence(sequence), self)
            shortcut.setContext(Qt.ShortcutContext.WindowShortcut)
            shortcut.activated.connect(func)

        build_shortcut(Qt.Key.Key_Tab, lambda: self._on_tab_shortcut(True))
        build_shortcut("Shift+Tab", lambda: self._on_tab_shortcut(False))
        build_shortcut("Ctrl+Up", lambda: self._on_move_line_shortcut("up"))
        build_shortcut("Ctrl+Down", lambda: self._on_move_line_shortcut("down"))
        build_shortcut("Ctrl+Shift+Up", lambda: self._on_move_region_shortcut("up"))
        build_shortcut("Ctrl+Shift+Down", lambda: self._on_move_region_shortcut("down"))
        build_shortcut("Ctrl+K", self._on_delete_line_shortcut)
        build_shortcut("Ctrl+Shift+K", self._on_delete_region_shortcut)
        build_shortcut("Ctrl+M", self._on_merge_line_shortcut)
        build_shortcut("Ctrl+G", self._on_goto_line_shortcut)
        build_shortcut("Ctrl+Shift+G", self._on_changeregion_line_shortcut)

    def _on_tab_shortcut(self, forward):
        if not self.page_view._drawing_line:
            self.page_view._select_adjacent_line(forward)

    def _on_move_line_shortcut(self, direction):
        if isinstance(QApplication.focusWidget(), (QLineEdit, QTextEdit)):
            return
        self.page_view._move_selected_line(direction)

    def _on_move_region_shortcut(self, direction):
        if isinstance(QApplication.focusWidget(), (QLineEdit, QTextEdit)):
            return
        region = self.page_view._selected_obj
        if isinstance(region, PageRegion):
            self._on_move_region(region, direction)

    def _on_delete_line_shortcut(self):
        line = self.page_view._selected_obj
        if isinstance(line, PageTextLine):
            self._on_delete_line(line)

    def _on_delete_region_shortcut(self):
        region = self.page_view._selected_obj
        if isinstance(region, PageRegion):
            self._on_delete_region(region)

    def _on_merge_line_shortcut(self):
        line = self.page_view._selected_obj
        if isinstance(line, PageTextLine):
            self._on_merge_line(line)

    def _set_focus_on_field(self, field_attr):
        """
        Rebuild the selected line's form and focus one of its fields.

        *field_attr* is the attribute name on the panel (e.g. "move_to_edit"):
        the field is looked up after the form is rebuilt, because showing the
        form replaces the old widgets.
        """
        line = self.page_view._selected_obj
        if not isinstance(line, PageTextLine):
            self.statusBar().showMessage("Select a line first.", 3000)
            return
        self._show_properties(line)
        field = getattr(self.properties, field_attr, None)
        if field is not None:
            field.setFocus()
            field.selectAll()

    def _on_goto_line_shortcut(self):
        """Ctrl+G: focus the move-to-index field so the target can be typed."""
        self._set_focus_on_field("move_to_edit")

    def _on_changeregion_line_shortcut(self):
        """Ctrl+Shift+G: focus the change region field so the target can be typed."""
        self._set_focus_on_field("change_region_edit")

    @property
    def mode(self):
        return self._mode

    # ---- Menu bar ----------------------------------------------------------

    def _build_menu(self):
        menu = self.menuBar()
        file_menu = menu.addMenu("&File")

        open_action = QAction("&Open XML...", self)
        open_action.setShortcut("Ctrl+O")
        open_action.triggered.connect(self.open_file)
        file_menu.addAction(open_action)

        save_action = QAction("&Save", self)
        save_action.setShortcut("Ctrl+S")
        save_action.triggered.connect(self.save_file)
        file_menu.addAction(save_action)

        save_as_action = QAction("Save &As...", self)
        save_as_action.setShortcut("Ctrl+Shift+S")
        save_as_action.triggered.connect(self.save_as_file)
        file_menu.addAction(save_as_action)

        file_menu.addSeparator()

        export_action = QAction("Export as Plain &Text...", self)
        export_action.setShortcut("Ctrl+T")
        export_action.triggered.connect(self.export_plain_text)
        file_menu.addAction(export_action)

        copy_action = QAction("&Copy as Plain Text", self)
        copy_action.setShortcut("Ctrl+Shift+T")
        copy_action.triggered.connect(self.copy_plain_text)
        file_menu.addAction(copy_action)

        file_menu.addSeparator()

        exit_action = QAction("E&xit", self)
        exit_action.setShortcut("Ctrl+Q")
        exit_action.triggered.connect(self.close)
        file_menu.addAction(exit_action)

        edit_menu = menu.addMenu("&Preferences")
        settings_action = QAction("&Settings...", self)
        settings_action.setShortcut("Ctrl+,")
        settings_action.triggered.connect(self._open_settings)
        edit_menu.addAction(settings_action)

    # ---- UI layout ---------------------------------------------------------

    def _build_ui(self):
        """Three-panel layout: tree | image | properties."""
        splitter = QSplitter(Qt.Orientation.Horizontal)
        self.splitter = splitter

        # Left: tree view
        self.tree_view = QTreeView()
        self.tree_model = QStandardItemModel()
        self.tree_view.setModel(self.tree_model)
        self.tree_view.setHeaderHidden(True)
        self.tree_view.selectionModel().selectionChanged.connect(self._on_tree_selection)
        splitter.addWidget(self.tree_view)

        # Centre: page view
        self.page_view = PageView()
        self.page_view.selection_changed.connect(self._on_view_selection)
        self.page_view.handle_released.connect(self._on_property_changed)
        self.page_view.view_resized.connect(self._on_view_resized)

        fit_shortcut = QShortcut(QKeySequence("Ctrl+1"), self)
        fit_shortcut.setContext(Qt.ShortcutContext.WindowShortcut)
        fit_shortcut.activated.connect(self._on_fit_width_shortcut)

        fit_panel_shortcut = QShortcut(QKeySequence("Ctrl+2"), self)
        fit_panel_shortcut.setContext(Qt.ShortcutContext.WindowShortcut)
        fit_panel_shortcut.activated.connect(self._on_fit_panel_width_shortcut)
        splitter.addWidget(self.page_view)

        # Right: properties panel
        self.properties = PropertiesPanel()
        self.properties.changed.connect(self._on_property_changed)
        self.properties.proofread_focus_changed.connect(self._on_proofread_focus)
        self.properties.merge_line_requested.connect(self._on_merge_line)
        self.properties.move_line_requested.connect(lambda line, direction: self._on_move_line(line, direction))
        self.properties.move_region_requested.connect(lambda region, direction: self._on_move_region(region, direction))
        self.properties.move_to_index_requested.connect(lambda line, index: self._on_move_line_to(line, index))
        self.properties.change_region_index_requested.connect(lambda line, index: self._on_change_region(line, index))
        self.properties.delete_line_requested.connect(self._on_delete_line)
        self.properties.delete_region_requested.connect(self._on_delete_region)
        self.properties.new_line_requested.connect(self._on_new_line_requested)
        self.properties.new_region_requested.connect(self._on_new_region_requested)
        self.properties.clean_regions_requested.connect(self._on_clean_regions_requested)
        self.properties.split_line_requested.connect(self._on_split_line_requested)
        self.properties.split_region_requested.connect(self._on_split_region_requested)
        self.page_view.line_drawn.connect(self._on_line_drawn)
        self.page_view.region_drawn.connect(self._on_region_drawn)
        self.page_view.cut_drawn.connect(self._on_cut_drawn)
        self.page_view.drawing_cancelled.connect(self._on_drawing_cancelled)
        self.page_view.clean_requested.connect(self._on_clean_requested)
        self.page_view.new_line_requested.connect(self._on_new_line_requested_view)
        self.page_view.new_region_requested.connect(self._on_new_region_requested)
        self.page_view.move_line_requested.connect(lambda line, direction: self._on_move_line(line, direction))
        self.page_view.status_message.connect(self.statusBar().showMessage)
        splitter.addWidget(self.properties)

        splitter.setSizes([300, 700, 300])
        self.setCentralWidget(splitter)

        self.page_view.edit_mode = self._mode
        # In text mode the tree is hidden — the proofread view replaces it
        if self._mode == "text":
            self.tree_view.hide()

    # ---- Plain-text export / copy ------------------------------------------

    def _flush_proofread(self):
        if self._mode == "text":
            self.properties.save_proofread_texts(self.doc)

    def _get_plain_text(self):
        """Collect all line text (optionally normalised) separated by newlines."""
        self._flush_proofread()
        lines = []
        for l in self.doc.all_lines:
            t = l.text or ""
            if self.prefs.normalisation != "None":
                t = unicodedata.normalize(self.prefs.normalisation, t)
            lines.append(t)
        return "\n".join(lines)

    def copy_plain_text(self):
        if self.doc is None:
            return
        QGuiApplication.clipboard().setText(self._get_plain_text())
        self.statusBar().showMessage("Plain text succesfully copied to clipboard.", 5000)

    def export_plain_text(self):
        if self.doc is None:
            return
        # If a save-text folder is configured, derive the path automatically:
        #   <cwd>/<folder>/<input filename without .xml>.txt
        if self.prefs.save_text_folder and self.doc.filepath:
            folder = Path.cwd() / self.prefs.save_text_folder
            folder.mkdir(parents=True, exist_ok=True)
            path = str(folder / (Path(self.doc.filepath).stem + ".txt"))
        else:
            path, _ = QFileDialog.getSaveFileName(self, "Export Plain Text", "", "Text files (*.txt)")
            if not path:
                return
        with open(path, "w", encoding="utf-8") as f:
            f.write(self._get_plain_text())
        self.statusBar().showMessage(f"Plain text exported to {path}.", 5000)

    # ---- File I/O ----------------------------------------------------------

    def _update_title(self):
        """Refresh the window title, showing the opened file's name if any."""
        title = "Pagesont — " + ("Fix Segmentation" if self._mode == "segmentation" else "Check Text")
        if self.doc.filepath:
            title += f" — {Path(self.doc.filepath).name}"
        self.setWindowTitle(title)

    def open_file(self, filepath=None):
        if filepath is None:
            filepath, _ = QFileDialog.getOpenFileName(
                self, "Open PAGE XML", "", "PAGE XML (*.xml);;All Files (*)"
            )
            if not filepath:
                return

        try:
            self.doc.load(filepath, sequences=self.prefs.sequences, separator=self.prefs.separator)
        except Exception as e:
            QMessageBox.critical(self, "Error", f"Failed to load XML:\n{e}")
            return
        self._update_title()

        # Optionally simplify every line polygon as soon as the file is opened
        # (only in segmentation mode, where polygons are edited)
        if self.prefs.simplify_on_open and self._mode == "segmentation":
            changed = False
            for line in self.doc.all_lines:
                if len(line.coords) < 3:
                    continue
                try:
                    cleaned = clean_points(line.coords, tolerance=self.prefs.simplify_tolerance)
                except Exception:
                    continue
                if len(cleaned) != len(line.coords):
                    line.coords[:] = cleaned
                    changed = True
            if changed:
                self.statusBar().showMessage("Simplified line polygons.", 3000)

        # Load the corresponding image
        img_path = self.doc.resolve_image_path()
        if not Path(img_path).exists():
            QMessageBox.warning(self, "Warning", f"Image not found:\n{img_path}")
        else:
            try:
                self.page_view.load_image(img_path)
            except Exception as e:
                QMessageBox.critical(self, "Error", f"Failed to load image:\n{e}")
                return

        self._current_obj = None
        self.page_view.load_annotations(self.doc)
        self.page_view.reset_zoom()
        self._populate_tree()
        if self._mode == "text":
            self.tree_view.hide()
            self.properties.show_proofread(self.doc.all_lines)
            # Text mode: zoom so the image width fills the available width
            self.page_view._zoom_to_fit_width()
        else:
            self.tree_view.show()
            self.properties.show_nothing()

    def save_common(self, filepath):
        self._flush_proofread()
        try:
            self.doc.save(filepath, normalisation=self.prefs.normalisation, sequences=self.prefs.sequences, separator=self.prefs.separator)
            self._update_title()
            self.statusBar().showMessage(f"Saved at {filepath}.", 5000)
        except Exception as e:
            QMessageBox.critical(self, "Error", f"Failed to save:\n{e}")

    def save_file(self):
        if not self.doc.filepath:
            self.save_as_file()
        else:
            self.save_common(self.doc.filepath)

    def save_as_file(self):
        filepath, _ = QFileDialog.getSaveFileName(
            self, "Save PAGE XML", "", "PAGE XML (*.xml);;All Files (*)"
        )
        if not filepath:
            return
        self.save_common(filepath)

    # ---- Tree population ---------------------------------------------------

    def _populate_tree(self):
        """Rebuild the QStandardItemModel from the current document."""
        self.tree_model.clear()

        for region_idx, region in enumerate(self.doc.regions, 1):
            region_item = QStandardItem(self._region_label(region, region_idx))
            region_item.setData(region, DATA_ROLE)
            region_item.setEditable(False)
            self.tree_model.appendRow(region_item)

            for line_idx, line in enumerate(region.lines, 1):
                line_item = QStandardItem(self._line_label(line, line_idx))
                line_item.setData(line, DATA_ROLE)
                line_item.setEditable(False)
                region_item.appendRow(line_item)

        self.tree_view.expandAll()

    @staticmethod
    def _region_label(r, idx):
        return f"Region {idx} [{r.id[:8]}…]"

    @staticmethod
    def _line_label(l, idx):
        preview = l.text[:30] + "…" if len(l.text) > 30 else l.text
        return f"Line {idx} [{l.id[:8]}…] {preview}"

    # ---- Tree / view selection synchronisation ----------------------------

    def _on_tree_selection(self, selected, _deselected):
        """User clicked in the tree → select corresponding item in the view."""
        indexes = selected.indexes()
        if not indexes:
            self.page_view._clear_selection()
            self.properties.show_nothing()
            return
        data_obj = indexes[0].data(DATA_ROLE)
        if data_obj is None:
            self.properties.show_nothing()
            return
        self._current_obj = data_obj
        # Tree selection prefers the line outline (coords) over its baseline.
        self.page_view._selected_attr = (
            "region" if isinstance(data_obj, PageRegion) else "coords"
        )
        self._select_in_view(data_obj)
        self._show_handles_for(data_obj)
        self._show_properties(data_obj)

    def _on_view_selection(self, data_obj):
        """User clicked in the image view → update tree and properties."""
        if data_obj is None:
            if self._mode == "text":
                return
            self.properties.show_nothing()
            return
        self._current_obj = data_obj
        self._select_in_tree(data_obj)
        self._select_in_view(data_obj)
        self._show_properties(data_obj)
        if self._mode == "text" and isinstance(data_obj, PageTextLine):
            self.page_view.show_line_highlight(data_obj)

    def _refresh_for(self, data_obj):
        """Full refresh after a structural change: rebuild view, tree, selection, handles, and properties."""
        self.page_view.refresh_annotations(self.doc)
        self._populate_tree()
        self._select_in_tree(data_obj)
        self._select_in_view(data_obj)
        self._show_handles_for(data_obj)
        self._show_properties(data_obj)
        self.page_view.refresh_annotations(self.doc)
        self._populate_tree()
        self._select_in_tree(data_obj)
        self._select_in_view(data_obj)
        self._show_handles_for(data_obj)
        self._show_properties(data_obj)

    def _on_property_changed(self, data_obj):
        """A property was edited in the form → refresh view, tree, handles."""
        self.page_view.refresh_annotations(self.doc)
        self._refresh_tree_labels()
        self._select_in_view(data_obj)
        self._show_handles_for(data_obj)
        self._show_properties(data_obj)
        if self._mode != "segmentation":
            self.page_view._remove_handles()
            if isinstance(data_obj, PageTextLine):
                self.properties.scroll_to_line(data_obj.id)

    # ---- Line operations ---------------------------------------------------

    @staticmethod
    def _region_for_line(line, regions):
        """Return the PageRegion that contains *line*, or None."""
        for r in regions:
            if line in r.lines:
                return r
        return None

    def _on_merge_line(self, line):
        region = self._region_for_line(line, self.doc.regions)
        if region is not None and region.merge_with_next_line(line):
            self._refresh_for(line)
            self.statusBar().showMessage("Lines merged.", 3000)

    def _on_move_line(self, line, direction):
        region = self._region_for_line(line, self.doc.regions)
        if region is None:
            return
        moved = region.move_line(line, direction)
        if moved:
            self._refresh_for(line)
            self.statusBar().showMessage(f"Line moved {direction}.", 3000)

    def _on_move_region(self, region, direction):
        if self.doc.move_region(region, direction):
            self._refresh_for(region)
            self.statusBar().showMessage(f"Region moved {direction}.", 3000)

    def _on_move_line_to(self, line, index_text):
        region = self._region_for_line(line, self.doc.regions)
        if region is None:
            return
        try:
            index = int(index_text)
        except (TypeError, ValueError):
            self.statusBar().showMessage("Enter a valid line number.", 3000)
            return
        if index < 1 or index > len(region.lines):
            self.statusBar().showMessage(f"Index out of range (1–{len(region.lines)}).", 3000)
            return
        moved = region.move_line_to(line, index - 1)
        if moved:
            self._refresh_for(line)
            self.statusBar().showMessage(f"Line moved to index {index}.", 3000)
        else:
            self.statusBar().showMessage("Line already at that index.", 3000)

    def _on_change_region(self, line, index_text):
        region = self._region_for_line(line, self.doc.regions)
        if region is None:
            return
        try:
            index = int(index_text)
        except (TypeError, ValueError):
            self.statusBar().showMessage("Enter a valid line number.", 3000)
            return
        if index < 1 or index > len(self.doc.regions):
            self.statusBar().showMessage(f"Index out of range (1–{len(self.doc.regions)}).", 3000)
            return
        moved = region.change_region_of_line(line, self.doc.regions[index - 1])
        if moved:
            self._refresh_for(line)
            self.statusBar().showMessage(f"Line moved to region at index {index}.", 3000)
        else:
            self.statusBar().showMessage("Line already in that region.", 3000)

    def _on_delete_line(self, line):
        region = self._region_for_line(line, self.doc.regions)
        if region is None:
            return
        try:
            idx = region.lines.index(line)
        except ValueError:
            return
        if not region.delete_line(line):
            return
        self.page_view.refresh_annotations(self.doc)
        self._populate_tree()
        if region.lines:
            # Select the previous line (or the new first one if the deleted
            # line was first), falling back to the region when none remain.
            target = region.lines[idx - 1 if idx > 0 else 0]
        else:
            target = region
        self._current_obj = target
        self._select_in_view(target)
        self._show_properties(target)
        self.statusBar().showMessage("Line deleted.", 3000)

    def _on_delete_region(self, region):
        if region.lines:
            self.statusBar().showMessage("Region has lines; delete them first.", 3000)
            return
        if region not in self.doc.regions:
            return
        self.doc.regions.remove(region)
        self.page_view.refresh_annotations(self.doc)
        self._populate_tree()
        self.page_view._remove_handles()
        self.page_view._selected_obj = None
        self._current_obj = None
        self.properties.show_nothing()
        self.statusBar().showMessage("Region deleted.", 3000)

    def _on_new_line_requested(self, region):
        """Enter drawing mode; the view handles click-by-click creation."""
        self._current_obj = region
        self.page_view.start_drawing_line()

    def _on_new_region_requested(self):
        """Enter drawing mode for a new text region (polygon only)."""
        self._current_obj = None
        self.page_view.start_drawing_region()

    def _on_clean_regions_requested(self):
        """Deletes all regions which contain no lines."""
        cleaned = 0
        for region in self.doc.regions:
            if len(region.lines) == 0:
                cleaned += 1
                self._on_delete_region(region)
        self.statusBar().showMessage(f"Deleted {cleaned} region{"s" if cleaned != 1 else ""}.", 3000)

    def _on_split_line_requested(self, line):
        """Start drawing a cut line to split *line* into two lines."""
        self._split_target = line
        self.page_view.start_drawing_cut()

    def _on_split_region_requested(self, region):
        """Start drawing a cut line to split *region* into two regions."""
        self._split_target = region
        self.page_view.start_drawing_cut()

    def _on_cut_drawn(self, cut_points):
        """Apply the drawn cut to the pending split target."""
        target = self._split_target
        self._split_target = None
        if isinstance(target, PageTextLine):
            self._split_line_at(target, cut_points)
        elif isinstance(target, PageRegion):
            self._split_region_at(target, cut_points)

    def _on_drawing_cancelled(self):
        """Forget a pending split target when drawing is aborted."""
        self._split_target = None

    def _split_line_at(self, line, cut_points):
        region = self._region_for_line(line, self.doc.regions)
        if region is None:
            return
        halves = split_line_geometry(line, cut_points)
        if halves is None:
            self.statusBar().showMessage(
                "The cut line does not divide this line in two.", 4000
            )
            return
        idx = region.lines.index(line)
        new_lines = []
        for i, (coords, baseline) in enumerate(halves):
            new_line = PageTextLine()
            new_line.id = f"_{uuid.uuid4()}"
            new_line.coords = coords
            new_line.baseline = baseline
            # Keep the original text on the first half; there is no reliable
            # way to split OCR text geometrically.
            new_line.text = line.text if i == 0 else ""
            new_lines.append(new_line)
        region.lines[idx:idx + 1] = new_lines
        self._refresh_for(new_lines[0])
        self.statusBar().showMessage("Line split in two.", 3000)

    def _split_region_at(self, region, cut_points):
        if region not in self.doc.regions:
            return
        halves = split_polygon(region.coords, cut_points)
        if halves is None:
            self.statusBar().showMessage(
                "The cut line does not divide this region in two.", 4000
            )
            return
        coords_a, coords_b = halves
        lines_a, lines_b = [], []
        for line in region.lines:
            target = (lines_a if line_belongs_to_half(line, coords_a, coords_b) == 0
                      else lines_b)
            target.append(line)

        # Keep the existing region for the first half and create a companion
        # region for the second half, right after it.
        region.coords = coords_a
        region.lines = lines_a
        new_region = PageRegion()
        new_region.id = f"_{uuid.uuid4()}"
        new_region.type = region.type
        new_region.coords = coords_b
        new_region.lines = lines_b
        idx = self.doc.regions.index(region)
        self.doc.regions.insert(idx + 1, new_region)
        self._refresh_for(region)
        self.statusBar().showMessage("Region split in two.", 3000)

    def _on_region_drawn(self, coords):
        """Callback from PageView when the user finishes drawing a new region."""
        region = PageRegion()
        region.id = f"_{uuid.uuid4()}"
        region.coords = coords
        self.doc.regions.append(region)
        self._refresh_for(region)
        self.statusBar().showMessage("New region created.", 3000)

    def _on_new_line_requested_view(self):
        region = None
        if isinstance(self._current_obj, PageRegion):
            region = self._current_obj
        elif isinstance(self._current_obj, PageTextLine):
            region = self._region_for_line(self._current_obj, self.doc.regions)
        if region is None:
            # Fall back to the first region if nothing is selected
            region = self.doc.regions[0] if self.doc.regions else None
        if region is not None:
            self._on_new_line_requested(region)

    def _on_line_drawn(self, coords, baseline):
        """
        Callback from PageView when the user finishes drawing a new line.
        Creates a new PageTextLine, appends it to the current region, and
        rebuilds the tree.
        """
        target = self._current_obj
        region = target if isinstance(target, PageRegion) else \
                 self._region_for_line(target, self.doc.regions) if isinstance(target, PageTextLine) else None
        if region is None:
            return
        line = PageTextLine()
        line.id = f"_{uuid.uuid4()}"
        line.coords = coords
        line.baseline = baseline
        region.lines.append(line)
        self._refresh_for(line)
        self.statusBar().showMessage("New line created.", 3000)

    def _on_fit_width_shortcut(self):
        """Ctrl+1: fit the image to the viewport width. In text mode, also
        centre on the currently-focused line's polygon."""
        if self._mode != "text":
            return
        self.page_view._fit_to_width()
        line = self.properties.current_line
        if line is not None:
            self.page_view.show_line_highlight(line)
            self.page_view.center_on_line(line)

    def _on_fit_panel_width_shortcut(self):
        """Ctrl+2: fit the proofread panel to its content.

        Resizes the splitter so the widest OCR / corrected-text line is shown
        without wrapping, leaving room for a couple of extra characters in
        case the OCR text is missing them.
        """
        if self._mode != "text":
            return
        entries = self.properties._proofread_list
        if not entries:
            self.statusBar().showMessage("No lines to fit.", 3000)
            return

        required = self.properties.proofread_content_width(extra_chars=2)
        # The corrected-text field is always visible (the OCR box may be
        # hidden when it duplicates it), so its viewport is the reliable one.
        current = entries[0]["corr"].viewport().width()
        if not required or abs(required - current) <= 2:
            return

        sizes = self.splitter.sizes()
        tree_width = sizes[0]
        total = sum(sizes)
        panel_width = self.properties.width() + (required - current)
        panel_width = max(panel_width, 240)
        # Never squeeze the image view below a usable width.
        panel_width = min(panel_width, max(240, total - tree_width - 120))
        self.splitter.setSizes([tree_width,
                                max(120, total - tree_width - panel_width),
                                panel_width])
        # The text edits reflow after the splitter applies the new widths.
        QTimer.singleShot(0, self.properties.adjust_all_heights)
        self.statusBar().showMessage("Proofread panel fitted to content.", 3000)

    def _on_view_resized(self):
        """On resize, do exactly what Ctrl+1 does: fit to width and, in text
        mode, centre on the focused corrected-text field's line."""
        self._on_fit_width_shortcut()
        self.properties.adjust_all_heights()

    def _on_proofread_focus(self, line):
        """Proofread cursor moved → highlight the corresponding line on the image."""
        self.page_view.show_line_highlight(line)
        self.page_view.center_on_line(line)
        self.properties.scroll_to_line(line.id)

    def _on_clean_requested(self, data_obj):
        if hasattr(data_obj, 'coords'):
            self.properties._data_obj = data_obj
            self.properties._clean_coords(data_obj.coords)
            self.statusBar().showMessage("Nearby points merged.", 3000)

    # ---- Handle / selection helpers ----------------------------------------

    def _show_handles_for(self, data_obj):
        """Show vertex handles for the given item, respecting selected_attr."""
        if self._mode != "segmentation":
            return
        sel_baseline = self.page_view._selected_attr == "baseline"
        for item in self.page_view._annotation_items:
            obj = getattr(item, 'region', None) or getattr(item, 'data_obj', None)
            if obj is not data_obj:
                continue
            is_baseline = getattr(item, 'points_attr', None) == "baseline"
            if is_baseline == sel_baseline:
                self.page_view._show_handles(item)
                return
        # No matching item: never leave handles behind for a stale selection.
        self.page_view._remove_handles()

    def _refresh_tree_labels(self):
        """Update tree item texts without rebuilding the tree structure."""
        model = self.tree_model
        for row in range(model.rowCount()):
            ri = model.item(row)
            r = ri.data(DATA_ROLE)
            if isinstance(r, PageRegion):
                ri.setText(self._region_label(r, row + 1))
            for cr in range(ri.rowCount()):
                li = ri.child(cr)
                l = li.data(DATA_ROLE)
                if isinstance(l, PageTextLine):
                    li.setText(self._line_label(l, cr + 1))

    def _select_in_view(self, data_obj):
        """Set the selected state of annotation items matching *data_obj*."""
        self.page_view._selected_obj = data_obj
        sel_baseline = self.page_view._selected_attr == "baseline"
        for item in self.page_view._annotation_items:
            obj = getattr(item, 'region', None) or getattr(item, 'data_obj', None)
            is_target = obj is data_obj
            if getattr(item, 'points_attr', None) == "baseline":
                item.setSelected(is_target and sel_baseline)
            else:
                item.setSelected(is_target and not sel_baseline)
        # Keep handles in lockstep with the red outline on every path.
        self._show_handles_for(data_obj)

    def _select_in_tree(self, data_obj):
        """
        Set the tree's current index to the item matching *data_obj*.

        Signals are blocked so this programmatic sync from the view cannot
        re-enter _on_tree_selection (which resets _selected_attr and would
        change which item is actually selected).
        """
        model = self.tree_model
        target = None
        for row in range(model.rowCount()):
            region_item = model.item(row)
            if region_item.data(DATA_ROLE) is data_obj:
                target = region_item.index()
                break
            for child_row in range(region_item.rowCount()):
                line_item = region_item.child(child_row)
                if line_item.data(DATA_ROLE) is data_obj:
                    target = line_item.index()
                    break
            if target is not None:
                break
        if target is None:
            return
        blocker = QSignalBlocker(self.tree_view.selectionModel())
        self.tree_view.setCurrentIndex(target)
        del blocker

    def _show_properties(self, data_obj):
        """Show the appropriate property form for *data_obj*."""
        if isinstance(data_obj, PageRegion):
            self.properties.show_region(data_obj)
        elif isinstance(data_obj, PageTextLine):
            if self._mode == "segmentation":
                region = self._region_for_line(data_obj, self.doc.regions)
                self.properties.show_line(data_obj, region)
            elif self._mode == "text":
                self.properties.scroll_to_line(data_obj.id)
                self.properties.focus_line(data_obj.id)
        else:
            self.properties.show_nothing()
