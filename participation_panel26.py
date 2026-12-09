"""
Participation panel for the Student Progress GUI.

Provides editable tables for lecture and section participation grades.
- Lectures: all enrolled students as rows, whole-class lecture dates as columns.
  Lecture dates are generated automatically from the course calendar in the
  Course Info tab; if none appear, make sure the Semester Calendar is set.
  Only lectures up to LECTURE_LAST_DISPLAY_DATE are shown.
- Sections: students in the selected section as rows, that section's meeting
  dates as columns. Separate section tables are selected via the section combo.
  The last SECTION_HIDDEN_TRAILING_MEETINGS meetings of each section are hidden.
- Both tables end with "Mod" (editable adjustment, e.g. for excused absences)
  and "Sum" (row sum of the shown dates plus Mod) columns.

Scores may be integers or decimals; blank cells store NULL in the database.
"""
from datetime import datetime

from PyQt6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QLabel, QPushButton,
    QComboBox, QTableWidget, QTableWidgetItem, QHeaderView, QMessageBox, QDoubleSpinBox,
)
from PyQt6.QtCore import Qt

from database26 import (
    get_all_students,
    get_all_sections,
    get_students_in_section,
    get_lecture_meetings,
    get_section_meetings,
    get_lecture_participation,
    get_section_participation,
    save_lecture_participation,
    save_section_participation,
    get_participation_mods,
    save_participation_mod,
)

LECTURE_LAST_DISPLAY_DATE = '2026-10-27'
SECTION_HIDDEN_TRAILING_MEETINGS = 2
LECTURE_MOD_SECTION_NUMBER = 0


def get_displayed_lecture_meetings(engine):
    """Lecture meetings shown in the participation table."""
    return [
        m for m in get_lecture_meetings(engine)
        if m['meeting_date'] <= LECTURE_LAST_DISPLAY_DATE
    ]


def get_displayed_section_meetings(engine, section_number):
    """Section meetings shown in the participation table."""
    meetings = get_section_meetings(engine, section_number)
    if SECTION_HIDDEN_TRAILING_MEETINGS > 0:
        meetings = meetings[:-SECTION_HIDDEN_TRAILING_MEETINGS]
    return meetings


def get_participation_sums(engine):
    """Return {student_id: {'lecture': sum, 'section': sum}} matching the tables' Sum columns."""
    sums = {}

    def add(student_id, key, value):
        if value is None:
            return
        entry = sums.setdefault(student_id, {'lecture': 0, 'section': 0})
        entry[key] += value

    for meeting in get_displayed_lecture_meetings(engine):
        for p in get_lecture_participation(engine, meeting['meeting_id']):
            add(p['student_id'], 'lecture', p['score'])
    for student_id, value in get_participation_mods(engine, LECTURE_MOD_SECTION_NUMBER).items():
        add(student_id, 'lecture', value)

    for sec in get_all_sections(engine):
        number = sec['section_number']
        members = {s.student_id for s in get_students_in_section(engine, number)}
        for meeting in get_displayed_section_meetings(engine, number):
            for p in get_section_participation(engine, meeting['meeting_id']):
                if p['student_id'] in members:
                    add(p['student_id'], 'section', p['score'])
        for student_id, value in get_participation_mods(engine, number).items():
            if student_id in members:
                add(student_id, 'section', value)
    return sums


class ParticipationPanel(QWidget):
    """Panel for editing lecture and section participation grades."""

    def __init__(self, engine, parent=None):
        super().__init__(parent)
        self.engine = engine
        self._mode = 'lecture'  # 'lecture' or 'section'
        self._current_section_number = None
        self._table_mode = None
        self._table_meetings = []
        self._table_students = []
        self._updating_table = False

        self._init_ui()
        self._set_mode('lecture')

    def _init_ui(self):
        layout = QVBoxLayout(self)

        # Top controls: mode buttons, section selector, generate, save
        controls = QHBoxLayout()
        self.lectures_btn = QPushButton('Lectures')
        self.sections_btn = QPushButton('Sections')
        self.lectures_btn.setCheckable(True)
        self.sections_btn.setCheckable(True)
        self.lectures_btn.clicked.connect(lambda: self._set_mode('lecture'))
        self.sections_btn.clicked.connect(lambda: self._set_mode('section'))
        controls.addWidget(self.lectures_btn)
        controls.addWidget(self.sections_btn)

        controls.addSpacing(20)
        controls.addWidget(QLabel('Section:'))
        self.section_combo = QComboBox()
        self.section_combo.setMinimumWidth(140)
        self.section_combo.currentIndexChanged.connect(self._on_section_changed)
        controls.addWidget(self.section_combo)

        controls.addStretch()

        self.add_to_range_btn = QPushButton('add to range')
        self.add_to_range_btn.setToolTip(
            'Add the selected amount to each participation cell in the selected range.'
        )
        self.add_to_range_btn.clicked.connect(self._add_to_range)
        controls.addWidget(self.add_to_range_btn)

        self.range_increment_spinbox = QDoubleSpinBox()
        self.range_increment_spinbox.setDecimals(2)
        self.range_increment_spinbox.setRange(0.01, 10)
        self.range_increment_spinbox.setSingleStep(0.5)
        self.range_increment_spinbox.setValue(1)
        controls.addWidget(self.range_increment_spinbox)

        self.save_btn = QPushButton('Save')
        self.save_btn.clicked.connect(self._save)
        controls.addWidget(self.save_btn)

        layout.addLayout(controls)

        self.info_label = QLabel('Select Lectures or Sections.')
        layout.addWidget(self.info_label)

        self.table = QTableWidget()
        self.table.setSelectionMode(QTableWidget.SelectionMode.ContiguousSelection)
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        self.table.verticalHeader().setVisible(True)
        self.table.cellChanged.connect(self._on_cell_changed)
        layout.addWidget(self.table)

    def _set_mode(self, mode: str):
        """Switch between lecture and section editing modes."""
        self._mode = mode
        self.lectures_btn.setChecked(mode == 'lecture')
        self.sections_btn.setChecked(mode == 'section')
        self.section_combo.setEnabled(mode == 'section')

        if mode == 'section':
            self.info_label.setText('Select a section to edit its participation grades.')
            self._load_sections()
        else:
            self.info_label.setText('Edit lecture participation grades.')

        self._refresh_table()

    def reload(self):
        """Reload the current participation table (e.g. after roster changes)."""
        if self._mode == 'section':
            self._load_sections()
        self._refresh_table()

    def _load_sections(self):
        """Populate the section selector from the database, keeping the current selection."""
        previous = self._current_section_number
        self.section_combo.blockSignals(True)
        self.section_combo.clear()
        for sec in get_all_sections(self.engine):
            self.section_combo.addItem(
                f"Section {sec['section_number']}",
                sec['section_number'],
            )
        if previous is not None:
            index = self.section_combo.findData(previous)
            if index >= 0:
                self.section_combo.setCurrentIndex(index)
        self.section_combo.blockSignals(False)
        if self.section_combo.count() > 0:
            self._current_section_number = self.section_combo.currentData()
        else:
            self._current_section_number = None

    def _on_section_changed(self, index: int):
        """Refresh the table when a different section is selected."""
        if index < 0:
            self._current_section_number = None
            return
        self._current_section_number = self.section_combo.currentData()
        self._refresh_table()

    def _refresh_table(self):
        """Rebuild the participation table for the current mode."""
        self.table.clear()
        self.table.setRowCount(0)
        self.table.setColumnCount(0)
        self._table_mode = None
        self._table_meetings = []
        self._table_students = []

        if self._mode == 'lecture':
            self._load_lectures_table()
        else:
            self._load_section_table()

    def _load_lectures_table(self):
        """Build the lecture participation table."""
        students = [s for s in get_all_students(self.engine) if s.email and s.email.strip()]
        meetings = get_displayed_lecture_meetings(self.engine)
        if not meetings:
            self.info_label.setText(
                'No lecture meetings. Set the Semester Calendar and class days in Course Info.'
            )
            return
        self.info_label.setText(
            f'{len(meetings)} lecture date(s) | {len(students)} student(s)'
        )
        self._build_table(students, meetings, 'lecture')

    def _load_section_table(self):
        """Build the section participation table for the selected section."""
        section_number = self._current_section_number
        if section_number is None:
            self.info_label.setText('No section selected.')
            return
        students = [s for s in get_students_in_section(self.engine, section_number) if s.email and s.email.strip()]
        meetings = get_displayed_section_meetings(self.engine, section_number)
        if not meetings:
            self.info_label.setText(
                f'Section {section_number} has no meeting dates. '
                'Define them in Course Info first.'
            )
            return
        self.info_label.setText(
            f'Section {section_number}: {len(meetings)} meeting date(s) | {len(students)} student(s)'
        )
        self._build_table(students, meetings, 'section')

    @staticmethod
    def _format_lecture_date_header(date_str: str) -> str:
        """Return a compact date header like 'S5' or 'O12' from a YYYY-MM-DD string."""
        try:
            dt = datetime.strptime(date_str, '%Y-%m-%d')
            return f"{dt.strftime('%b')[0]}{dt.day}"
        except (ValueError, TypeError):
            return date_str

    @staticmethod
    def _format_number(value) -> str:
        """Format a score for display: blank for None, no trailing '.0' for whole numbers."""
        if value is None:
            return ''
        value = round(float(value), 6)
        return str(int(value)) if value.is_integer() else f'{value:f}'.rstrip('0')

    @property
    def _mod_col(self) -> int:
        return len(self._table_meetings) + 1

    @property
    def _sum_col(self) -> int:
        return len(self._table_meetings) + 2

    def _mod_section_number(self) -> int:
        if self._table_mode == 'section':
            return self._current_section_number
        return LECTURE_MOD_SECTION_NUMBER

    @staticmethod
    def _read_only_item(text: str = '') -> QTableWidgetItem:
        item = QTableWidgetItem(text)
        item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
        item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
        return item

    def _build_table(self, students, meetings, mode: str):
        """Construct the editable participation table."""
        self._table_mode = mode
        self._table_meetings = meetings
        self._table_students = students

        has_total_row = mode == 'lecture'
        self.table.setRowCount(len(students) + (1 if has_total_row else 0))
        self.table.setColumnCount(len(meetings) + 3)

        if mode == 'lecture':
            headers = ['Student'] + [self._format_lecture_date_header(m['meeting_date']) for m in meetings]
        else:
            headers = ['Student'] + [m['meeting_date'] for m in meetings]
        headers += ['Mod', 'Sum']
        self.table.setHorizontalHeaderLabels(headers)

        # Load existing scores into a lookup keyed by (meeting_id, student_id).
        scores = {}
        if mode == 'lecture':
            for meeting in meetings:
                for p in get_lecture_participation(self.engine, meeting['meeting_id']):
                    scores[(meeting['meeting_id'], p['student_id'])] = p['score']
        else:
            for meeting in meetings:
                for p in get_section_participation(self.engine, meeting['meeting_id']):
                    scores[(meeting['meeting_id'], p['student_id'])] = p['score']
        mods = get_participation_mods(self.engine, self._mod_section_number())

        self._updating_table = True
        try:
            for row, student in enumerate(students):
                self.table.setVerticalHeaderItem(row, QTableWidgetItem(student.student_code or ''))

                name_item = QTableWidgetItem(student.name or '')
                name_item.setFlags(name_item.flags() & ~Qt.ItemFlag.ItemIsEditable)
                self.table.setItem(row, 0, name_item)

                for col, meeting in enumerate(meetings, start=1):
                    score = scores.get((meeting['meeting_id'], student.student_id))
                    text = self._format_number(score)
                    item = QTableWidgetItem(text)
                    item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                    item.setData(
                        Qt.ItemDataRole.UserRole,
                        (student.student_id, meeting['meeting_id']),
                    )
                    self.table.setItem(row, col, item)

                mod = mods.get(student.student_id)
                mod_item = QTableWidgetItem(self._format_number(mod))
                mod_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                mod_item.setToolTip('Modification (e.g. excused absences); added to Sum')
                self.table.setItem(row, self._mod_col, mod_item)

                sum_item = self._read_only_item()
                sum_item.setToolTip('Sum of the shown dates plus Mod')
                font = sum_item.font()
                font.setBold(True)
                sum_item.setFont(font)
                self.table.setItem(row, self._sum_col, sum_item)

            self._update_row_sums()

            if has_total_row:
                total_row = len(students)
                self.table.setVerticalHeaderItem(total_row, QTableWidgetItem('Total'))
                total_label = QTableWidgetItem('Total')
                total_label.setFlags(total_label.flags() & ~Qt.ItemFlag.ItemIsEditable)
                total_label.setToolTip('Sum of participation scores for each meeting')
                self.table.setItem(total_row, 0, total_label)
                for col in range(1, self.table.columnCount()):
                    item = self._read_only_item()
                    item.setToolTip('Sum of column values')
                    self.table.setItem(total_row, col, item)
                self._update_total_row()
        finally:
            self._updating_table = False

        header = self.table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        for col in range(1, self.table.columnCount()):
            header.setSectionResizeMode(col, QHeaderView.ResizeMode.Stretch)

    def _save(self):
        """Persist the currently-displayed participation table."""
        if self._table_mode == 'lecture':
            self._save_lectures()
        elif self._table_mode == 'section':
            self._save_sections()

    @staticmethod
    def _parse_score(text: str):
        """Return numeric score from text, or None for blank; raise ValueError otherwise.

        Whole numbers are returned as int, others as float."""
        text = text.strip()
        if not text:
            return None
        try:
            value = float(text)
        except ValueError as error:
            raise ValueError(f"'{text}' is not a number.") from error
        if value != value or value in (float('inf'), float('-inf')):
            raise ValueError(f"'{text}' is not a number.")
        return int(value) if value.is_integer() else value

    def _save_lectures(self):
        """Save lecture participation scores from the table.

        Invalid cells are skipped with a warning; all valid cells are saved."""
        meetings = self._table_meetings
        students = self._table_students
        updates = []
        invalid = []
        for row, student in enumerate(students):
            for col, meeting in enumerate(meetings, start=1):
                item = self.table.item(row, col)
                if item is None:
                    continue
                try:
                    score = self._parse_score(item.text())
                except ValueError as error:
                    invalid.append(f"Row {row + 1}, column {col}: {error}")
                    continue
                updates.append({
                    'lecture_meeting_id': meeting['meeting_id'],
                    'student_id': student.student_id,
                    'score': score,
                })

        mod_updates = self._collect_mod_updates(invalid)

        if invalid:
            QMessageBox.warning(
                self,
                'Invalid Scores Skipped',
                'The following cells were invalid and were not saved; '
                'all other cells were saved.\n\n' + '\n'.join(invalid),
            )

        try:
            for data in updates:
                save_lecture_participation(self.engine, data)
            self._save_mods(mod_updates)
        except Exception as error:
            QMessageBox.warning(self, 'Could Not Save', str(error))
            return

        if not invalid:
            QMessageBox.information(self, 'Saved', 'Lecture participation saved.')
        self._refresh_table()

    def _save_sections(self):
        """Save section participation scores from the table.

        Invalid cells are skipped with a warning; all valid cells are saved."""
        meetings = self._table_meetings
        students = self._table_students
        updates = []
        invalid = []
        for row, student in enumerate(students):
            for col, meeting in enumerate(meetings, start=1):
                item = self.table.item(row, col)
                if item is None:
                    continue
                try:
                    score = self._parse_score(item.text())
                except ValueError as error:
                    invalid.append(f"Row {row + 1}, column {col}: {error}")
                    continue
                updates.append({
                    'section_meeting_id': meeting['meeting_id'],
                    'student_id': student.student_id,
                    'score': score,
                })

        mod_updates = self._collect_mod_updates(invalid)

        if invalid:
            QMessageBox.warning(
                self,
                'Invalid Scores Skipped',
                'The following cells were invalid and were not saved; '
                'all other cells were saved.\n\n' + '\n'.join(invalid),
            )

        try:
            for data in updates:
                save_section_participation(self.engine, data)
            self._save_mods(mod_updates)
        except Exception as error:
            QMessageBox.warning(self, 'Could Not Save', str(error))
            return

        if not invalid:
            QMessageBox.information(self, 'Saved', 'Section participation saved.')
        self._refresh_table()

    def _collect_mod_updates(self, invalid: list) -> list:
        """Return [(student_id, value)] from the Mod column; append errors to invalid."""
        mod_updates = []
        for row, student in enumerate(self._table_students):
            item = self.table.item(row, self._mod_col)
            if item is None:
                continue
            try:
                value = self._parse_score(item.text())
            except ValueError as error:
                invalid.append(f"Row {row + 1}, Mod: {error}")
                continue
            mod_updates.append((student.student_id, value))
        return mod_updates

    def _save_mods(self, mod_updates: list):
        section_number = self._mod_section_number()
        for student_id, value in mod_updates:
            save_participation_mod(self.engine, student_id, section_number, value)

    def _add_to_range(self):
        """Add the spinbox value to each participation cell in the selected range."""
        if self._table_mode not in ('lecture', 'section') or self.table.columnCount() <= 1:
            QMessageBox.information(
                self, 'No Table', 'Load a lecture or section participation table first.'
            )
            return

        selected_ranges = self.table.selectedRanges()
        if not selected_ranges:
            QMessageBox.information(
                self, 'No Selection', 'Select a range of participation cells first.'
            )
            return

        increment = self.range_increment_spinbox.value()
        updated_count = 0
        invalid_cells = []
        self._updating_table = True
        try:
            for selected_range in selected_ranges:
                first_row = max(0, selected_range.topRow())
                last_row = min(len(self._table_students) - 1, selected_range.bottomRow())
                first_col = max(1, selected_range.leftColumn())
                last_col = min(len(self._table_meetings), selected_range.rightColumn())
                for row in range(first_row, last_row + 1):
                    for col in range(first_col, last_col + 1):
                        item = self.table.item(row, col)
                        text = item.text().strip() if item is not None else ''
                        try:
                            current_value = self._parse_score(text) or 0
                        except ValueError:
                            invalid_cells.append(f'Row {row + 1}, column {col}')
                            continue
                        if item is None:
                            item = QTableWidgetItem()
                            item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                            item.setData(
                                Qt.ItemDataRole.UserRole,
                                self._item_data_for_cell(row, col),
                            )
                            self.table.setItem(row, col, item)
                        item.setText(self._format_number(current_value + increment))
                        updated_count += 1
            self._update_row_sums()
            if self._table_mode == 'lecture':
                self._update_total_row()
        finally:
            self._updating_table = False

        if invalid_cells:
            QMessageBox.warning(
                self,
                'Invalid Scores Skipped',
                'The following selected cells do not contain numbers and were skipped:\n\n'
                + '\n'.join(invalid_cells),
            )
        self.info_label.setText(
            f'Added {increment} to {updated_count} selected participation cell(s). '
            'Click Save to persist.'
        )

    def _item_data_for_cell(self, row: int, col: int):
        """Return the (student_id, meeting_id) UserRole data for a table cell."""
        if col <= 0 or col > len(self._table_meetings):
            return None
        if row < 0 or row >= len(self._table_students):
            return None
        return (self._table_students[row].student_id, self._table_meetings[col - 1]['meeting_id'])

    def _on_cell_changed(self, row: int, column: int):
        """Recalculate the row sum (and lecture total row) when a cell changes."""
        if self._updating_table:
            return
        if self._table_mode not in ('lecture', 'section'):
            return
        if column <= 0 or column >= self._sum_col:
            return
        if row >= len(self._table_students):
            return
        self._update_row_sums(row)
        if self._table_mode == 'lecture':
            self._update_total_row()

    @classmethod
    def _cell_value(cls, item) -> float:
        if item is None:
            return 0
        try:
            return cls._parse_score(item.text()) or 0
        except ValueError:
            return 0

    def _update_row_sums(self, only_row: int = None):
        """Set each student's Sum cell to the sum of the shown dates plus Mod."""
        if self._table_mode not in ('lecture', 'section'):
            return
        rows = range(len(self._table_students)) if only_row is None else [only_row]
        was_updating = self._updating_table
        self._updating_table = True
        try:
            for row in rows:
                total = sum(
                    self._cell_value(self.table.item(row, col))
                    for col in range(1, self._sum_col)
                )
                sum_item = self.table.item(row, self._sum_col)
                if sum_item is None:
                    sum_item = self._read_only_item()
                    self.table.setItem(row, self._sum_col, sum_item)
                sum_item.setText(self._format_number(total))
        finally:
            self._updating_table = was_updating

    def _update_total_row(self):
        """Compute and display the column sums in the lecture table total row."""
        if self._table_mode != 'lecture' or not self._table_students:
            return
        total_row = len(self._table_students)
        if total_row >= self.table.rowCount():
            return
        was_updating = self._updating_table
        self._updating_table = True
        try:
            for col in range(1, self.table.columnCount()):
                total = 0
                for row in range(total_row):
                    item = self.table.item(row, col)
                    if item is None:
                        continue
                    total += self._cell_value(item)
                total_item = self.table.item(total_row, col)
                if total_item is None:
                    total_item = QTableWidgetItem('')
                    total_item.setFlags(total_item.flags() & ~Qt.ItemFlag.ItemIsEditable)
                    total_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                    self.table.setItem(total_row, col, total_item)
                total_item.setText(self._format_number(total))
        finally:
            self._updating_table = was_updating
