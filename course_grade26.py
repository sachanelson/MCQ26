"""
Course Grade panel and calculations for the Student Progress GUI.

Course grade = weighted average of three categories:
- Modules (M): up to three module lines. Each line lists modules (e.g. "1-4",
  "5-19", "1,3,5,7-9"), a multiplier, a number of lowest scores to drop, and a
  "Must Pass" flag. M = sum(multiplier * kept highest scores) /
  sum(multiplier * (number of modules - drop)).
- Participation (P): Lecture, Section and Other values, each truncated to its
  max (blank = no cap) and multiplied by its multiplier, then summed.
- Other Components (O): per-student bonus points added to OvA and IA.
Overall (OvA) = (wM*M + wP*P + wO*O) / (wM + wP + wO), converted to a letter
grade (LG) with the editable letter grade table.
"""
import copy
from datetime import date
import re
from decimal import ROUND_HALF_UP, Decimal

from PyQt6.QtCore import Qt, pyqtSignal
from PyQt6.QtGui import QDoubleValidator
from PyQt6.QtWidgets import (
    QCheckBox, QComboBox, QDialog, QDialogButtonBox, QGridLayout, QGroupBox,
    QHBoxLayout, QLabel, QLineEdit, QMessageBox, QPushButton, QSpinBox,
    QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget, QHeaderView,
)

from database26 import (
    NUM_MODULES,
    get_all_students,
    get_all_student_progress,
    get_course_grade_settings,
    get_modules,
    get_passing_threshold,
    get_student_grade_inputs,
    queue_outgoing_email,
    save_course_grade_settings,
    save_student_grade_input,
)
from participation_panel26 import get_participation_sums

NUM_MODULE_LINES = 3
PARTICIPATION_KEYS = (('lecture', 'Lecture'), ('section', 'Section'), ('other', 'Other'))
CATEGORY_KEYS = (('modules', 'Modules'), ('participation', 'Participation'), ('other', 'Other Components'))

DEFAULT_LETTER_GRADES = [
    ['A', 92], ['A-', 88], ['B+', 84], ['B', 81], ['B-', 78], ['C+', 75],
    ['C', 72], ['C-', 69], ['D+', 66], ['D', 58], ['D-', 50], ['E', None],
]


# ---------------------------------------------------------------------------
# Pure calculation helpers
# ---------------------------------------------------------------------------

def get_module_limits(engine):
    """Return (first, last) module numbers from the Course Info module table."""
    numbers = [m['number'] for m in get_modules(engine)]
    if not numbers:
        return 1, NUM_MODULES
    return min(numbers), max(numbers)


def parse_module_list(text, limits):
    """Parse '1-4', '5-19', '1,3,5,7-9' into a sorted list of module numbers.

    Returns [] for blank text; raises ValueError with a readable message otherwise.
    """
    low, high = limits
    text = (text or '').strip().rstrip('.').strip()
    if not text:
        return []
    modules = []
    for part in text.split(','):
        part = part.strip()
        if not part:
            raise ValueError('Empty entry between commas.')
        match = re.fullmatch(r'(\d+)\s*(?:-\s*(\d+))?', part)
        if not match:
            raise ValueError(f"'{part}' is not an integer or a range like 5-19.")
        start = int(match.group(1))
        end = int(match.group(2)) if match.group(2) else start
        if start > end:
            raise ValueError(f"Range '{part}' runs backwards.")
        if start < low or end > high:
            raise ValueError(f"'{part}' is outside the module range {low}-{high}.")
        for number in range(start, end + 1):
            if number in modules:
                raise ValueError(f'Module {number} is listed more than once.')
            modules.append(number)
    return sorted(modules)


def format_multiplier(value, text=None):
    """Integer display unless a decimal part was entered; then one decimal place."""
    value = float(value)
    if text is not None and '.' not in text and value.is_integer():
        return str(int(value))
    if text is None and value.is_integer():
        return str(int(value))
    return f'{value:.1f}'


def parse_float(text, default=None):
    text = (text or '').strip()
    if not text:
        return default
    return float(text)


def format_number(value, decimals=1):
    if value is None:
        return ''
    value = round(float(value), 6)
    if value.is_integer():
        return str(int(value))
    return f'{value:.{decimals}f}'


def default_settings(limits):
    low, high = limits
    first_end = min(low + 3, high)
    return {
        'module_lines': [
            {'modules': f'{low}-{first_end}', 'multiplier': '2', 'drop': 0, 'must_pass': True},
            {'modules': f'{first_end + 1}-{high}' if first_end < high else '',
             'multiplier': '1', 'drop': 3, 'must_pass': True},
            {'modules': '', 'multiplier': '0', 'drop': 0, 'must_pass': False},
        ],
        'participation': {
            'lecture': {'max': '', 'multiplier': '1'},
            'section': {'max': '', 'multiplier': '1'},
            'other': {'max': '', 'multiplier': '0'},
        },
        'weights': {'modules': '3', 'participation': '1', 'other': '0'},
        'letter_grades': copy.deepcopy(DEFAULT_LETTER_GRADES),
    }


def load_settings(engine):
    """Saved settings merged over the defaults."""
    settings = default_settings(get_module_limits(engine))
    saved = get_course_grade_settings(engine)
    lines = saved.get('module_lines')
    if isinstance(lines, list):
        for i, line in enumerate(lines[:NUM_MODULE_LINES]):
            settings['module_lines'][i].update(line)
    for key, _ in PARTICIPATION_KEYS:
        settings['participation'][key].update(saved.get('participation', {}).get(key, {}))
    settings['weights'].update(saved.get('weights', {}))
    if saved.get('letter_grades'):
        settings['letter_grades'] = saved['letter_grades']
    return settings


def validate_settings(settings, limits):
    """Return a list of problems with the module lines (empty if valid)."""
    problems = []
    owner = {}
    for i, line in enumerate(settings['module_lines'], start=1):
        try:
            modules = parse_module_list(line.get('modules', ''), limits)
        except ValueError as error:
            problems.append(f'Line {i}: {error}')
            continue
        drop = int(line.get('drop') or 0)
        if modules and drop >= len(modules):
            problems.append(f'Line {i}: Drop ({drop}) must be less than the number of modules ({len(modules)}).')
        for number in modules:
            if number in owner:
                problems.append(f'Module {number} is in lines {owner[number]} and {i}.')
            owner.setdefault(number, i)
    return problems


def compute_module_average(scores, settings, limits, passing):
    """Return (average or None, list of must-pass notes) for one student.

    scores: {module_number: highest score}; missing modules count as 0.
    With Must Pass, the lowest `drop` passing scores (>= passing) are dropped; failing and
    untaken scores are never dropped.
    """
    total = 0.0
    denominator = 0.0
    problems = []
    for line in settings['module_lines']:
        modules = parse_module_list(line.get('modules', ''), limits)
        multiplier = parse_float(line.get('multiplier'), 0.0)
        if not modules or multiplier == 0:
            continue
        drop = int(line.get('drop') or 0)
        line_scores = sorted(scores.get(m) or 0.0 for m in modules)
        if line.get('must_pass'):
            dropped = [x for x in line_scores if x >= passing][:drop]
            if len(dropped) < drop:
                problems.append(
                    f"Modules {line.get('modules')}: {len(dropped)} of {drop} drops used "
                    f"(only {len(dropped)} passing)"
                )
        else:
            dropped = line_scores[:drop]
        kept_total = sum(line_scores) - sum(dropped)
        kept_count = len(line_scores) - len(dropped)
        total += multiplier * kept_total
        denominator += multiplier * kept_count
    if denominator == 0:
        return None, problems
    return total / denominator, problems


def compute_interim_module_average(scores, settings, limits, passing):
    """Weighted average over passed modules only (>= passing), with no drops."""
    total = 0.0
    denominator = 0.0
    for line in settings['module_lines']:
        modules = parse_module_list(line.get('modules', ''), limits)
        multiplier = parse_float(line.get('multiplier'), 0.0)
        if not modules or multiplier == 0:
            continue
        passed = [scores.get(m) or 0.0 for m in modules if (scores.get(m) or 0.0) >= passing]
        total += multiplier * sum(passed)
        denominator += multiplier * len(passed)
    if denominator == 0:
        return None
    return total / denominator


def compute_participation(values, settings):
    """Percent: sum(min(value, max) * mult) / sum(max * mult) * 100.

    Lines without a positive max or with a zero multiplier are ignored;
    a missing value on a used line counts as 0.
    """
    total = 0.0
    possible = 0.0
    for key, _ in PARTICIPATION_KEYS:
        cfg = settings['participation'][key]
        cap = parse_float(cfg.get('max'))
        multiplier = parse_float(cfg.get('multiplier'), 0.0)
        if cap is None or cap <= 0 or multiplier == 0:
            continue
        value = values.get(key) or 0.0
        total += min(value, cap) * multiplier
        possible += cap * multiplier
    if possible == 0:
        return None
    return 100.0 * total / possible


def compute_overall(m, p, o, settings):
    """Weighted average of M and P, plus Other Components (O) as bonus points."""
    weights = {key: parse_float(settings['weights'].get(key), 0.0) for key in ('modules', 'participation')}
    denominator = sum(weights.values())
    if denominator == 0:
        return None
    values = {'modules': m or 0.0, 'participation': p or 0.0}
    return sum(weights[k] * values[k] for k in weights) / denominator + (o or 0.0)


def rounded_score(score):
    """Round to the displayed one decimal, then to a whole number (halves round up)."""
    tenths = Decimal(format_number(score)).quantize(Decimal('0.1'), rounding=ROUND_HALF_UP)
    return float(tenths.quantize(Decimal('1'), rounding=ROUND_HALF_UP))


def letter_grade(score, letter_grades):
    """Letter for *score* after rounding to a whole number (91.6 -> 92)."""
    if score is None:
        return ''
    score = rounded_score(score)
    for letter, minimum in letter_grades:
        if minimum is None or score >= float(minimum):
            return letter
    return letter_grades[-1][0] if letter_grades else ''


def compute_course_grades(engine, settings=None, students=None):
    """Return {student_id: {'M','P','O','OvA','LG','IM','IA','ILG','must_pass_problems','participation'}}."""
    limits = get_module_limits(engine)
    if settings is None:
        settings = load_settings(engine)
    if students is None:
        students = get_all_students(engine)
    passing = get_passing_threshold(engine)
    scores = {}
    for row in get_all_student_progress(engine):
        scores.setdefault(row.student_id, {})[row.module_number] = row.highest_score or 0.0
    part_sums = get_participation_sums(engine)
    inputs = get_student_grade_inputs(engine)

    results = {}
    for student in students:
        sid = student.student_id
        m, problems = compute_module_average(scores.get(sid, {}), settings, limits, passing)
        interim_m = compute_interim_module_average(scores.get(sid, {}), settings, limits, passing)
        student_inputs = inputs.get(sid, {})
        part_values = {
            'lecture': part_sums.get(sid, {}).get('lecture', 0),
            'section': part_sums.get(sid, {}).get('section', 0),
            'other': student_inputs.get('participation_other'),
        }
        p = compute_participation(part_values, settings)
        o = student_inputs.get('other_components') or 0.0
        overall = compute_overall(m, p, o, settings)
        interim = compute_overall(interim_m, p, o, settings)
        results[sid] = {
            'M': m, 'P': p, 'O': o, 'OvA': overall,
            'LG': letter_grade(overall, settings['letter_grades']),
            'IM': interim_m, 'IA': interim,
            'ILG': letter_grade(interim, settings['letter_grades']),
            'must_pass_problems': problems,
            'participation': part_values,
        }
    return results


# ---------------------------------------------------------------------------
# Course grade feedback email
# ---------------------------------------------------------------------------

EMAIL_COURSE_NAME = 'Nbio 140'
EMAIL_SIGNATURE = 'Sacha Nelson'
COURSE_GRADE_EMAIL_TYPE = 'course_grade'


def _drop_requirement_text(settings, limits):
    """e.g. 'all modules 1-4 and all but 3 of modules 5-19'."""
    parts = []
    for line in settings['module_lines']:
        modules = parse_module_list(line.get('modules', ''), limits)
        if not modules or parse_float(line.get('multiplier'), 0.0) == 0:
            continue
        drop = int(line.get('drop') or 0)
        spec = line.get('modules', '').strip().rstrip('.')
        if drop:
            parts.append(f'all but {drop} of modules {spec}')
        else:
            parts.append(f'all modules {spec}')
    return ' and '.join(parts)


def _is_d_or_lower(letter, letter_grades):
    """True if *letter* ranks at or below 'D' in the letter grade table (or is missing)."""
    letters = [row[0] for row in letter_grades]
    if letter not in letters or 'D' not in letters:
        return not letter
    return letters.index(letter) >= letters.index('D')


def _graded_modules(settings, limits):
    modules = []
    for line in settings['module_lines']:
        if parse_float(line.get('multiplier'), 0.0) != 0:
            modules.extend(parse_module_list(line.get('modules', ''), limits))
    return sorted(set(modules))


def _quiz_algorithm_text(settings, limits, passing):
    """Describe the modular quiz scoring rules configured in *settings*."""
    weights = {key: parse_float(settings['weights'].get(key), 0.0) for key, _ in CATEGORY_KEYS}
    total_weight = weights['modules'] + weights['participation']
    m_share = 100.0 * weights['modules'] / total_weight if total_weight else 0.0

    weight_parts = []
    drop_parts = []
    for line in settings['module_lines']:
        modules = parse_module_list(line.get('modules', ''), limits)
        mult = parse_float(line.get('multiplier'), 0.0)
        if not modules or mult == 0:
            continue
        spec = line.get('modules', '').strip().rstrip('.')
        if mult == 1.0:
            mult_text = 'once'
        elif mult == 2.0:
            mult_text = 'twice'
        else:
            mult_text = f'{format_number(mult)} times'
        weight_parts.append(f'modules {spec} {mult_text}')
        drop = int(line.get('drop') or 0)
        if drop:
            if line.get('must_pass'):
                drop_parts.append(
                    f'the lowest {drop} high score{"" if drop == 1 else "s"} for passed modules '
                    f'({format_number(passing)} or higher) in modules {spec} '
                    f'{"is" if drop == 1 else "are"} dropped '
                    '(unpassed and untaken modules cannot be dropped)'
                )
            else:
                drop_parts.append(
                    f'the lowest {drop} high score{"" if drop == 1 else "s"} in modules {spec} '
                    f'{"is" if drop == 1 else "are"} dropped'
                )

    text = (
        f'The modular quiz score (which accounts for {format_number(m_share)}% of the final grade) '
        f'is calculated by counting {" and ".join(weight_parts)}.'
    )
    if drop_parts:
        text += f' Untaken modules count as 0, and {"; ".join(drop_parts)}.'
    else:
        text += ' Untaken modules count as 0.'
    return text


def build_course_grade_email(student, result, progress, settings, limits, passing, as_of_date=None):
    """Return (subject, body) for one student's course grade summary.

    progress: {module_number: (highest_score, attempts_count)} for this student.
    """
    weights = {key: parse_float(settings['weights'].get(key), 0.0) for key, _ in CATEGORY_KEYS}
    total_weight = weights['modules'] + weights['participation']
    p_share = 100.0 * weights['participation'] / total_weight if total_weight else 0.0

    module_lines = []
    for number in range(limits[0], limits[1] + 1):
        score, attempts = progress.get(number, (None, 0))
        if not attempts:
            text = 'Not attempted'
        else:
            text = format_number(score or 0.0)
        module_lines.append(f'    Module {number}: {text}')

    def grade_text(value):
        return format_number(value) if value is not None else 'not available'

    as_of = as_of_date or date.today()
    date_str = f'{as_of.strftime("%B")} {as_of.day}'

    name = student.name
    body = '\n'.join([
        f'Dear {name},',
        '',
        f'Your current performance in {EMAIL_COURSE_NAME} as of {date_str} is summarized below:',
        '',
        f'Your Participation is {grade_text(result.get("P"))} (out of 100%; accounts for '
        f'{format_number(p_share)}% of the final grade).',
        '',
        'Your high scores on each module are:',
        *module_lines,
        '',
        f'If you take no additional modular quizzes your overall score is {grade_text(result.get("OvA"))} '
        f'corresponding to a letter grade of {result.get("LG") or "not available"}.',
        '',
        _quiz_algorithm_text(settings, limits, passing),
        '',
        'Sincerely,',
        EMAIL_SIGNATURE,
    ])
    subject = f'Updated {EMAIL_COURSE_NAME} course grade summary'
    return subject, body


def queue_course_grade_emails(engine, student_ids=None, settings=None):
    """Queue course grade emails (never sent automatically).

    Returns {'queued': [(student, email_id)], 'skipped': [(student, reason)]}.
    """
    limits = get_module_limits(engine)
    if settings is None:
        settings = load_settings(engine)
    passing = get_passing_threshold(engine)
    students = get_all_students(engine)
    if student_ids is not None:
        wanted = set(student_ids)
        students = [st for st in students if st.student_id in wanted]
    results = compute_course_grades(engine, settings=settings, students=students)
    progress = {}
    for row in get_all_student_progress(engine):
        progress.setdefault(row.student_id, {})[row.module_number] = (
            row.highest_score, row.attempts_count or 0)

    outcome = {'queued': [], 'skipped': []}
    for student in students:
        if not student.email:
            outcome['skipped'].append((student, 'no email address'))
            continue
        subject, body = build_course_grade_email(
            student, results[student.student_id], progress.get(student.student_id, {}),
            settings, limits, passing)
        email_id = queue_outgoing_email(engine, student.email, subject, body, COURSE_GRADE_EMAIL_TYPE)
        outcome['queued'].append((student, email_id))
    return outcome


# ---------------------------------------------------------------------------
# Widgets
# ---------------------------------------------------------------------------

class MultiplierEdit(QLineEdit):
    """Float entry shown as an integer, or with one decimal if a decimal was entered."""

    def __init__(self, text='', parent=None):
        super().__init__(parent)
        validator = QDoubleValidator(0.0, 10000.0, 1, self)
        validator.setNotation(QDoubleValidator.Notation.StandardNotation)
        self.setValidator(validator)
        self.setMaximumWidth(70)
        self.setAlignment(Qt.AlignmentFlag.AlignRight)
        self.setText(text)
        self.editingFinished.connect(self._reformat)

    def _reformat(self):
        text = self.text().strip()
        if not text:
            return
        try:
            self.setText(format_multiplier(float(text), text))
        except ValueError:
            pass


class LetterGradeDialog(QDialog):
    """Editable table of minimum numerical scores for each letter grade."""

    def __init__(self, letter_grades, parent=None):
        super().__init__(parent)
        self.setWindowTitle('Letter Grade Table')
        self._letter_grades = copy.deepcopy(letter_grades)
        layout = QVBoxLayout(self)
        layout.addWidget(QLabel('Minimum score for each letter grade (edit the Min column).\nOvA is rounded to the nearest whole number first (91.5 -> 92).'))
        self.table = QTableWidget(len(self._letter_grades), 3)
        self.table.setHorizontalHeaderLabels(['Grade', 'Min', 'Score range'])
        self.table.verticalHeader().setVisible(False)
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        for row, (letter, minimum) in enumerate(self._letter_grades):
            grade_item = QTableWidgetItem(letter)
            grade_item.setFlags(grade_item.flags() & ~Qt.ItemFlag.ItemIsEditable)
            self.table.setItem(row, 0, grade_item)
            min_item = QTableWidgetItem('' if minimum is None else format_number(minimum))
            if minimum is None:
                min_item.setFlags(min_item.flags() & ~Qt.ItemFlag.ItemIsEditable)
            self.table.setItem(row, 1, min_item)
            range_item = QTableWidgetItem('')
            range_item.setFlags(range_item.flags() & ~Qt.ItemFlag.ItemIsEditable)
            self.table.setItem(row, 2, range_item)
        self._update_ranges()
        self.table.cellChanged.connect(lambda *_: self._update_ranges())
        self.table.setMinimumHeight(380)
        layout.addWidget(self.table)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(self._accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def _read_minimums(self):
        minimums = []
        for row in range(self.table.rowCount()):
            if self._letter_grades[row][1] is None:
                minimums.append(None)
                continue
            text = self.table.item(row, 1).text().strip()
            minimums.append(float(text))
        return minimums

    def _update_ranges(self):
        try:
            minimums = self._read_minimums()
        except ValueError:
            return
        self.table.blockSignals(True)
        previous = None
        for row, minimum in enumerate(minimums):
            if minimum is None:
                text = f'<{format_number(previous)}' if previous is not None else 'all'
            elif previous is None:
                text = f'>={format_number(minimum)}'
            else:
                text = f'{format_number(minimum)} to <{format_number(previous)}'
            self.table.item(row, 2).setText(text)
            if minimum is not None:
                previous = minimum
        self.table.blockSignals(False)

    def _accept(self):
        try:
            minimums = self._read_minimums()
        except ValueError:
            QMessageBox.warning(self, 'Invalid Value', 'Each Min value must be a number.')
            return
        numeric = [m for m in minimums if m is not None]
        if any(a <= b for a, b in zip(numeric, numeric[1:])):
            QMessageBox.warning(self, 'Invalid Table', 'Min values must decrease from A down to D-.')
            return
        self._letter_grades = [[g[0], m] for g, m in zip(self._letter_grades, minimums)]
        self.accept()

    def letter_grades(self):
        return self._letter_grades


class CourseGradePanel(QWidget):
    """Settings and per-student preview for the course grade calculation."""

    recompute_requested = pyqtSignal()

    def __init__(self, engine, parent=None):
        super().__init__(parent)
        self.engine = engine
        self._loading = False
        self._validating = False
        self._limits = get_module_limits(engine)
        self.settings = load_settings(engine)
        self._init_ui()
        self.reload()

    # ----- UI -----
    def _init_ui(self):
        layout = QVBoxLayout(self)

        top = QHBoxLayout()
        top.addWidget(QLabel('Student:'))
        self.student_combo = QComboBox()
        self.student_combo.setMinimumWidth(240)
        self.student_combo.currentIndexChanged.connect(self._on_student_changed)
        top.addWidget(self.student_combo)
        top.addSpacing(20)
        self.email_scope_combo = QComboBox()
        self.email_scope_combo.addItem('Selected student', 'selected')
        self.email_scope_combo.addItem('All students', 'all')
        top.addWidget(self.email_scope_combo)
        self.queue_email_btn = QPushButton('Queue Course Grade Email')
        self.queue_email_btn.setToolTip('Queue emails for review in the Email Management tab')
        self.queue_email_btn.clicked.connect(self._queue_emails)
        top.addWidget(self.queue_email_btn)
        top.addStretch()
        layout.addLayout(top)

        # Modular quizzes
        mod_group = QGroupBox('Modular Quizzes')
        mod_layout = QVBoxLayout(mod_group)
        grid = QGridLayout()
        for col, title in enumerate(['', 'Modules', 'Multiplier', 'Drop', '']):
            grid.addWidget(QLabel(f'<b>{title}</b>'), 0, col)
        self.module_edits, self.multiplier_edits, self.drop_spins, self.must_pass_checks = [], [], [], []
        for i in range(NUM_MODULE_LINES):
            row = i + 1
            grid.addWidget(QLabel(f'{row}.'), row, 0)
            modules_edit = QLineEdit()
            modules_edit.setPlaceholderText('e.g. 1-4 or 1,3,5,7-9')
            modules_edit.setMinimumWidth(180)
            modules_edit.editingFinished.connect(lambda i=i: self._on_modules_edited(i))
            grid.addWidget(modules_edit, row, 1)
            multiplier_edit = MultiplierEdit()
            multiplier_edit.editingFinished.connect(self._on_setting_changed)
            grid.addWidget(multiplier_edit, row, 2)
            drop_spin = QSpinBox()
            drop_spin.setRange(0, 0)
            drop_spin.valueChanged.connect(self._on_setting_changed)
            grid.addWidget(drop_spin, row, 3)
            must_pass = QCheckBox('Must Pass')
            must_pass.toggled.connect(self._on_setting_changed)
            grid.addWidget(must_pass, row, 4)
            self.module_edits.append(modules_edit)
            self.multiplier_edits.append(multiplier_edit)
            self.drop_spins.append(drop_spin)
            self.must_pass_checks.append(must_pass)
        grid.setColumnStretch(5, 1)
        mod_layout.addLayout(grid)

        mod_bottom = QHBoxLayout()
        self.passing_label = QLabel('Passing score: ')
        self.passing_label.setToolTip('Edit the passing score on the Course Info tab.')
        mod_bottom.addWidget(self.passing_label)
        self.module_limits_label = QLabel('')
        mod_bottom.addSpacing(20)
        mod_bottom.addWidget(self.module_limits_label)
        mod_bottom.addStretch()
        self.recompute_btn = QPushButton('Recompute')
        self.recompute_btn.setToolTip('Recompute M, P, O, OvA and LG in the Student Progress table and show it.')
        self.recompute_btn.clicked.connect(self._recompute)
        mod_bottom.addWidget(self.recompute_btn)
        mod_layout.addLayout(mod_bottom)
        layout.addWidget(mod_group)

        # Participation
        part_group = QGroupBox('Participation')
        part_grid = QGridLayout(part_group)
        for col, title in enumerate(['', 'Value', 'Max', 'Multiplier']):
            part_grid.addWidget(QLabel(f'<b>{title}</b>'), 0, col)
        self.part_value_widgets, self.part_max_edits, self.part_multiplier_edits = {}, {}, {}
        for row, (key, label) in enumerate(PARTICIPATION_KEYS, start=1):
            part_grid.addWidget(QLabel(label), row, 0)
            if key == 'other':
                value_widget = QLineEdit()
                value_widget.setValidator(QDoubleValidator(-10000.0, 10000.0, 2, value_widget))
                value_widget.setMaximumWidth(90)
                value_widget.setToolTip('Per-student value for the selected student')
                value_widget.editingFinished.connect(self._on_student_input_changed)
            else:
                value_widget = QLabel('')
                value_widget.setToolTip(f'{label} row Sum from the Participation tab')
            part_grid.addWidget(value_widget, row, 1)
            max_edit = QLineEdit()
            max_edit.setValidator(QDoubleValidator(0.0, 10000.0, 2, max_edit))
            max_edit.setMaximumWidth(90)
            max_edit.setPlaceholderText('unused')
            max_edit.editingFinished.connect(self._on_setting_changed)
            part_grid.addWidget(max_edit, row, 2)
            multiplier_edit = MultiplierEdit()
            multiplier_edit.editingFinished.connect(self._on_setting_changed)
            part_grid.addWidget(multiplier_edit, row, 3)
            self.part_value_widgets[key] = value_widget
            self.part_max_edits[key] = max_edit
            self.part_multiplier_edits[key] = multiplier_edit
        part_grid.setColumnStretch(4, 1)
        layout.addWidget(part_group)

        # Final grade
        final_group = QGroupBox('Course Grade')
        final_grid = QGridLayout(final_group)
        for col, title in enumerate(['', 'Value', 'Multiplier']):
            final_grid.addWidget(QLabel(f'<b>{title}</b>'), 0, col)
        self.category_value_widgets, self.category_multiplier_edits = {}, {}
        for row, (key, label) in enumerate(CATEGORY_KEYS, start=1):
            final_grid.addWidget(QLabel(label), row, 0)
            if key == 'other':
                value_widget = QLineEdit('0')
                value_widget.setValidator(QDoubleValidator(-10000.0, 10000.0, 2, value_widget))
                value_widget.setMaximumWidth(90)
                value_widget.setToolTip('Per-student value for the selected student')
                value_widget.editingFinished.connect(self._on_student_input_changed)
            else:
                value_widget = QLabel('')
            final_grid.addWidget(value_widget, row, 1)
            multiplier_edit = MultiplierEdit()
            multiplier_edit.editingFinished.connect(self._on_setting_changed)
            if key == 'other':
                multiplier_edit.setEnabled(False)
                multiplier_edit.setToolTip('Other Components are bonus points added to the overall grade')
                value_widget.setToolTip('Bonus points added to the overall grade for the selected student')
            final_grid.addWidget(multiplier_edit, row, 2)
            self.category_value_widgets[key] = value_widget
            self.category_multiplier_edits[key] = multiplier_edit
        row = len(CATEGORY_KEYS) + 1
        final_grid.addWidget(QLabel('<b>Overall</b>'), row, 0)
        self.overall_label = QLabel('')
        final_grid.addWidget(self.overall_label, row, 1)
        final_grid.addWidget(QLabel('<b>Letter Grade</b>'), row + 1, 0)
        self.letter_label = QLabel('')
        final_grid.addWidget(self.letter_label, row + 1, 1)
        self.letter_table_btn = QPushButton('Letter Grade Table…')
        self.letter_table_btn.clicked.connect(self._edit_letter_grades)
        final_grid.addWidget(self.letter_table_btn, row + 1, 2)
        self.must_pass_label = QLabel('')
        self.must_pass_label.setStyleSheet('color: #8a5a00;')
        self.must_pass_label.setWordWrap(True)
        final_grid.addWidget(self.must_pass_label, row + 2, 0, 1, 4)
        final_grid.setColumnStretch(3, 1)
        layout.addWidget(final_group)
        layout.addStretch()

    # ----- loading -----
    def reload(self):
        """Reload course info, settings, students and per-student values."""
        self._limits = get_module_limits(self.engine)
        self.settings = load_settings(self.engine)
        self._passing = get_passing_threshold(self.engine)
        self.passing_label.setText(f'Passing score: {format_number(self._passing)}')
        self.module_limits_label.setText(f'Modules: {self._limits[0]}-{self._limits[1]}')
        self._load_settings_into_widgets()
        self._load_students()
        self._update_preview()

    def _load_settings_into_widgets(self):
        self._loading = True
        try:
            for i, line in enumerate(self.settings['module_lines']):
                self.module_edits[i].setText(line.get('modules', ''))
                self.module_edits[i].setStyleSheet('')
                self.multiplier_edits[i].setText(str(line.get('multiplier', '0')))
                self._update_drop_range(i)
                self.drop_spins[i].setValue(int(line.get('drop') or 0))
                self.must_pass_checks[i].setChecked(bool(line.get('must_pass')))
            for key, _ in PARTICIPATION_KEYS:
                cfg = self.settings['participation'][key]
                self.part_max_edits[key].setText(str(cfg.get('max') or ''))
                self.part_multiplier_edits[key].setText(str(cfg.get('multiplier', '0')))
            for key, _ in CATEGORY_KEYS:
                self.category_multiplier_edits[key].setText(str(self.settings['weights'].get(key, '0')))
        finally:
            self._loading = False

    def _load_students(self):
        current = self.student_combo.currentData()
        self.student_combo.blockSignals(True)
        self.student_combo.clear()
        self._students = get_all_students(self.engine)
        for student in self._students:
            self.student_combo.addItem(f'{student.name} ({student.student_code})', student.student_id)
        if current is not None:
            index = self.student_combo.findData(current)
            if index >= 0:
                self.student_combo.setCurrentIndex(index)
        self.student_combo.blockSignals(False)

    def _update_drop_range(self, i):
        try:
            count = len(parse_module_list(self.module_edits[i].text(), self._limits))
        except ValueError:
            return
        self.drop_spins[i].setMaximum(max(0, count - 1))

    # ----- settings edits -----
    def _settings_from_widgets(self):
        settings = copy.deepcopy(self.settings)
        for i in range(NUM_MODULE_LINES):
            settings['module_lines'][i] = {
                'modules': self.module_edits[i].text().strip(),
                'multiplier': self.multiplier_edits[i].text().strip() or '0',
                'drop': self.drop_spins[i].value(),
                'must_pass': self.must_pass_checks[i].isChecked(),
            }
        for key, _ in PARTICIPATION_KEYS:
            settings['participation'][key] = {
                'max': self.part_max_edits[key].text().strip(),
                'multiplier': self.part_multiplier_edits[key].text().strip() or '0',
            }
        for key, _ in CATEGORY_KEYS:
            settings['weights'][key] = self.category_multiplier_edits[key].text().strip() or '0'
        return settings

    def _on_modules_edited(self, i):
        if self._loading or self._validating:
            return
        edit = self.module_edits[i]
        try:
            parse_module_list(edit.text(), self._limits)
        except ValueError as error:
            edit.setStyleSheet('border: 2px solid #b00020;')
            self._validating = True
            try:
                QMessageBox.warning(
                    self, 'Invalid Module List',
                    f'Line {i + 1}: {error}\n\nUse integers and ranges between '
                    f'{self._limits[0]} and {self._limits[1]}, e.g. 1-4 or 1,3,5,7-9.',
                )
            finally:
                self._validating = False
            edit.setFocus()
            edit.selectAll()
            return
        edit.setStyleSheet('')
        self._update_drop_range(i)
        self._on_setting_changed()

    def _on_setting_changed(self, *_):
        if self._loading:
            return
        settings = self._settings_from_widgets()
        if validate_settings(settings, self._limits):
            return
        self.settings = settings
        save_course_grade_settings(self.engine, settings)
        self._update_preview()

    def _edit_letter_grades(self):
        dialog = LetterGradeDialog(self.settings['letter_grades'], self)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            self.settings['letter_grades'] = dialog.letter_grades()
            save_course_grade_settings(self.engine, self.settings)
            self._update_preview()

    # ----- per-student values -----
    def _current_student_id(self):
        return self.student_combo.currentData()

    def _on_student_changed(self, _index):
        self._update_preview()

    def _on_student_input_changed(self):
        if self._loading:
            return
        student_id = self._current_student_id()
        if student_id is None:
            return
        try:
            other_part = parse_float(self.part_value_widgets['other'].text())
            other_comp = parse_float(self.category_value_widgets['other'].text(), 0.0)
        except ValueError:
            return
        save_student_grade_input(
            self.engine, student_id,
            participation_other=other_part, other_components=other_comp,
        )
        self._update_preview()

    def _update_preview(self):
        student_id = self._current_student_id()
        student = next((s for s in getattr(self, '_students', []) if s.student_id == student_id), None)
        self._loading = True
        try:
            if student is None:
                for widget in list(self.part_value_widgets.values()) + list(self.category_value_widgets.values()):
                    widget.setText('')
                self.overall_label.setText('')
                self.letter_label.setText('')
                self.must_pass_label.setText('')
                return
            result = compute_course_grades(self.engine, self.settings, [student])[student_id]
            part = result['participation']
            self.part_value_widgets['lecture'].setText(format_number(part['lecture'], 2))
            self.part_value_widgets['section'].setText(format_number(part['section'], 2))
            self.part_value_widgets['other'].setText(format_number(part['other'], 2))
            self.category_value_widgets['modules'].setText(format_number(result['M'], 2))
            self.category_value_widgets['participation'].setText(format_number(result['P'], 2))
            self.category_value_widgets['other'].setText(format_number(result['O'], 2))
            self.overall_label.setText(format_number(result['OvA'], 2))
            self.letter_label.setText(result['LG'])
            problems = result['must_pass_problems']
            self.must_pass_label.setText('Drops limited by Must Pass: ' + '; '.join(problems) if problems else '')
        finally:
            self._loading = False

    # ----- email -----
    def _queue_emails(self):
        settings = self._settings_from_widgets()
        problems = validate_settings(settings, self._limits)
        if problems:
            QMessageBox.warning(self, 'Fix Module Lines', '\n'.join(problems))
            return
        if self.email_scope_combo.currentData() == 'all':
            student_ids = None
            count = len(self._students)
            answer = QMessageBox.question(
                self, 'Queue Course Grade Emails',
                f'Queue course grade emails for all {count} students?')
            if answer != QMessageBox.StandardButton.Yes:
                return
        else:
            sid = self._current_student_id()
            if sid is None:
                QMessageBox.information(self, 'Queue Course Grade Email', 'No student selected.')
                return
            student_ids = [sid]
        self.settings = settings
        save_course_grade_settings(self.engine, settings)
        outcome = queue_course_grade_emails(self.engine, student_ids, settings)
        lines = [f'Queued {len(outcome["queued"])} email(s) for review in the Email Management tab.']
        for student, reason in outcome['skipped']:
            lines.append(f'Skipped {student.name}: {reason}')
        QMessageBox.information(self, 'Queue Course Grade Email', '\n'.join(lines))

    # ----- recompute -----
    def _recompute(self):
        settings = self._settings_from_widgets()
        problems = validate_settings(settings, self._limits)
        if problems:
            QMessageBox.warning(self, 'Fix Module Lines', '\n'.join(problems))
            return
        self.settings = settings
        save_course_grade_settings(self.engine, settings)
        self._update_preview()
        self.recompute_requested.emit()
