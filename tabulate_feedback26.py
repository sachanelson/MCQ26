#!/usr/bin/env python3
"""Tabulate quiz feedback for each student's highest-scoring quiz per module.

For every enrolled student, this finds, for each module, the graded quiz
attempt(s) with the highest score (all tied attempts are included). For those
attempts it collects:

  * the book-section feedback attached to each incorrectly answered MCQ
    question (the same feedback students receive by email as "Please review
    ..."), and
  * the fraction of Quant/ODT points lost (modules 1-4 only, since only those
    modules have ODT components).

One text file is written per course section:

  Part 1 - one line per student, per module, listing the feedback sections
           with (n) when a section was mentioned by more than one question,
           followed by "Quant lost/total".
  Part 2 - the same information aggregated across all students in the
           section, organized by module: (n) is the number of students who
           received that feedback, and Quant is the total points lost over
           total quant points across all students.

Student answers come from the saved grading artifacts
(<course_folder>/grading/*/*/parsed_quizzes26/<quiz_id>_results.json),
overridden by the latest quiz_regrades row when one carries corrected
answers.

Usage:
  python tabulate_feedback26.py [--outdir DIR] [--db PATH]
"""

import argparse
import json
import re
import sys
from collections import Counter, defaultdict
from pathlib import Path

from sqlalchemy import text

from database26 import (
    DEFAULT_DB_PATH, create_db_engine, get_all_students_as_dicts,
    get_course_info, get_quiz_questions,
)


# ---------------------------------------------------------------------------
# Feedback text normalization
# ---------------------------------------------------------------------------

def feedback_tokens(feedback_text: str) -> list:
    """Split a quiz_question.feedback_text into individual book references.

    'Section 14.7 and 14.8'  -> ['14.7', '14.8']
    'Sections 6.5, 6.6'      -> ['6.5', '6.6']
    'Section 8.12, Box 8-2'  -> ['8.12', 'Box 8-2']
    'Section 9.0-9.2'        -> ['9.0-9.2']
    'Review module 0 and lectures 1-2' -> ['module 0', 'lectures 1-2']
    """
    tokens = []
    for part in re.split(r'\s*(?:,|;|/|\band\b)\s*', feedback_text.strip(),
                         flags=re.IGNORECASE):
        part = re.sub(r'(?i)^\s*(?:please\s+)?review:?\s*', '', part)
        part = re.sub(r'(?i)^\s*sections?\s+', '', part)
        part = re.sub(r'\s+', ' ', part).strip(' .:')
        if part:
            tokens.append(part)
    return tokens


def _token_sort_key(token: str):
    """Sort numeric sections first, then Box references, then free text."""
    m = re.match(r'(?i)^box\s+(\d+)(?:[.\-](\d+))?', token)
    if m:
        return (1, int(m.group(1)), int(m.group(2) or 0), token.lower())
    m = re.match(r'^(\d+)(?:[.\-](\d+))?(?:\s*-\s*(\d+)(?:\.(\d+))?)?\s*$',
                 token)
    if m:
        return (0, int(m.group(1)), int(m.group(2) or 0),
                int(m.group(3) or 0), int(m.group(4) or 0))
    return (2, token.lower())


def _format_counter(counter: Counter) -> str:
    return ', '.join(
        f'{tok}({n})' if n > 1 else tok
        for tok, n in sorted(counter.items(), key=lambda kv: _token_sort_key(kv[0]))
    )


def _fmt_num(x) -> str:
    return f'{x:g}'


# ---------------------------------------------------------------------------
# Grading artifacts / answers
# ---------------------------------------------------------------------------

def _artifact_timestamp(path: Path) -> tuple:
    try:
        ts = json.loads(path.read_text()).get('timestamp', '')
    except Exception:
        ts = ''
    return (ts, path.stat().st_mtime)


def build_artifact_index(grading_root: Path) -> dict:
    """Map grading-session dir -> {quiz_id: artifact Path} (latest wins)."""
    by_session = defaultdict(dict)
    for path in grading_root.glob('*/*/parsed_quizzes26/*_results.json'):
        quiz_id = path.name[:-len('_results.json')]
        key = _artifact_timestamp(path)
        session_dir = str(path.parent.parent)
        current = by_session[session_dir].get(quiz_id)
        if current is None or key > current[0]:
            by_session[session_dir][quiz_id] = (key, path)
    return by_session


def find_artifact(by_session: dict, session_scan_path: str, quiz_id: str):
    """Locate the results JSON for a quiz, preferring its own session."""
    if session_scan_path:
        hit = by_session.get(str(Path(session_scan_path)), {}).get(quiz_id)
        if hit:
            return hit[1]
    best = None
    for session_quizzes in by_session.values():
        hit = session_quizzes.get(quiz_id)
        if hit and (best is None or hit[0] > best[0]):
            best = hit
    return best[1] if best else None


def _normalize_answers(raw) -> dict:
    out = {}
    for number, answers in (raw or {}).items():
        try:
            number = int(number)
        except (TypeError, ValueError):
            continue
        out[number] = [answers] if isinstance(answers, str) else list(answers)
    return out


def load_student_answers(engine, quiz_row: dict, artifact_path):
    """Answers for a quiz: latest non-empty quiz_regrades entry, else artifact."""
    with engine.connect() as conn:
        row = conn.execute(text(
            "SELECT student_answers_json FROM quiz_regrades "
            "WHERE quiz_id=:qid AND student_answers_json NOT IN ('{}', '') "
            "ORDER BY regrade_id DESC LIMIT 1"
        ), {'qid': quiz_row['id']}).fetchone()
    if row:
        try:
            answers = _normalize_answers(json.loads(row[0]))
            if answers:
                return answers
        except Exception:
            pass
    if artifact_path is None:
        return None
    try:
        data = json.loads(Path(artifact_path).read_text())
    except Exception:
        return None
    return _normalize_answers(data.get('student_answers'))


# ---------------------------------------------------------------------------
# Main tabulation
# ---------------------------------------------------------------------------

def gather_module_feedback(engine, quiz_row: dict, answers,
                           questions_cache: dict, warnings: list) -> Counter:
    """Counter of feedback tokens over the quiz's incorrectly answered MCQs."""
    counter = Counter()
    quiz_id = quiz_row['quiz_id']
    if quiz_id not in questions_cache:
        questions_cache[quiz_id] = get_quiz_questions(engine, quiz_id)
    questions = questions_cache[quiz_id]
    if not questions:
        warnings.append(f'{quiz_id}: no stored questions; feedback unavailable')
        return counter
    if answers is None:
        warnings.append(f'{quiz_id}: no grading artifact/answers; '
                        'feedback unavailable')
        return counter
    for question in questions:
        idx = question['correct_answer_index']
        if idx is None:
            continue
        letter = chr(65 + idx)
        if letter not in answers.get(question['question_number'], []):
            for token in feedback_tokens(question['feedback_text']):
                counter[token] += 1
    return counter


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--outdir', default='feedback_summary',
                        help='Directory for the per-section text files '
                             '(default: feedback_summary)')
    parser.add_argument('--db', default=DEFAULT_DB_PATH,
                        help='Path to mcq_system26.db')
    args = parser.parse_args(argv)

    engine = create_db_engine(args.db)
    course_folder = get_course_info(engine).get('course_folder', '')
    grading_root = Path(course_folder).expanduser() / 'grading'
    by_session = build_artifact_index(grading_root) if grading_root.is_dir() else {}

    with engine.connect() as conn:
        session_paths = {
            r.grading_session_id: r.scan_path for r in conn.execute(
                text("SELECT grading_session_id, scan_path FROM grading_sessions"))
        }
        quiz_rows = [dict(zip(r._fields, r)) for r in conn.execute(text(
            "SELECT id, student_id, module_number, quiz_id, score, has_odt, "
            "quant_points_earned, quant_total_points, grading_session_id "
            "FROM quizzes WHERE score IS NOT NULL"
        ))]

    quizzes_by_student = defaultdict(lambda: defaultdict(list))
    for row in quiz_rows:
        quizzes_by_student[row['student_id']][row['module_number']].append(row)

    students = get_all_students_as_dicts(engine, enrolled_only=True)
    sections = defaultdict(list)
    unassigned = []
    for student in students:
        if student['section_number'] is None:
            unassigned.append(student)
        else:
            sections[student['section_number']].append(student)

    outdir = Path(args.outdir)
    outdir.mkdir(parents=True, exist_ok=True)

    questions_cache = {}
    warnings = []

    def student_module_entry(student_quizzes: dict, module: int):
        """Return (module string, token set) for the student's best attempt(s)."""
        rows = student_quizzes.get(module)
        if not rows:
            return None, set()
        best = max(r['score'] for r in rows)
        kept = [r for r in rows if r['score'] == best]
        counter = Counter()
        quant_lost = quant_total = ungraded_total = 0.0
        quant_ungraded = 0
        unavailable = 0
        for row in kept:
            artifact = find_artifact(
                by_session, session_paths.get(row['grading_session_id'], ''),
                row['quiz_id'])
            answers = load_student_answers(engine, row, artifact)
            if answers is None:
                unavailable += 1
            counter.update(gather_module_feedback(
                engine, row, answers, questions_cache, warnings))
            if row['has_odt']:
                total = float(row['quant_total_points'] or 0)
                if row['quant_points_earned'] is None:
                    quant_ungraded += 1
                    ungraded_total += total
                else:
                    quant_total += total
                    quant_lost += total - float(row['quant_points_earned'])
        tokens = _format_counter(counter)
        parts = []
        if tokens:
            parts.append(tokens)
        if unavailable:
            parts.append(f'feedback unavailable ({unavailable} quiz'
                         f'{"zes" if unavailable > 1 else ""})')
        if quant_total:
            quant_txt = (f'Quant {_fmt_num(quant_lost)}/'
                         f'{_fmt_num(quant_total)}')
            if quant_ungraded:
                quant_txt += f' (+{quant_ungraded} ungraded)'
            parts.append(quant_txt)
        elif ungraded_total:
            parts.append(f'Quant ?/{_fmt_num(ungraded_total)} (ungraded)')
        return f'M{module}: ' + (', '.join(parts) if parts else 'none'), \
            set(counter)

    # Per-section aggregation for part 2:
    #   module -> Counter of students receiving each token
    #   module -> [quant_lost_sum, quant_total_sum, ungraded_count]
    for section_number in sorted(sections):
        module_students = defaultdict(Counter)
        module_quant = defaultdict(lambda: [0.0, 0.0, 0])
        module_has_students = set()
        part1_lines = []

        roster = sorted(
            sections[section_number],
            key=lambda s: (s['name'].split()[-1].lower(), s['name'].lower()))
        for student in roster:
            student_quizzes = quizzes_by_student.get(student['student_id'], {})
            entries = []
            for module in sorted(student_quizzes):
                entry, tokens = student_module_entry(student_quizzes, module)
                if entry is None:
                    continue
                entries.append(entry)
                module_has_students.add(module)
                for token in tokens:
                    module_students[module][token] += 1
                # Quant sums come from the same best-attempt selection.
                # module_quant[module] = [graded_lost, graded_total, ungraded]
                best = max(r['score'] for r in student_quizzes[module])
                for row in student_quizzes[module]:
                    if row['score'] == best and row['has_odt']:
                        total = float(row['quant_total_points'] or 0)
                        if row['quant_points_earned'] is None:
                            module_quant[module][2] += 1
                        else:
                            module_quant[module][1] += total
                            module_quant[module][0] += (
                                total - float(row['quant_points_earned']))
            line = student['name']
            if entries:
                line += '   ' + '   '.join(entries)
            else:
                line += '   (no graded quizzes)'
            part1_lines.append(line)

        part2_lines = []
        for module in sorted(module_has_students):
            parts = []
            formatted = _format_counter(module_students[module])
            if formatted:
                parts.append(formatted)
            lost, total, ungraded = module_quant[module]
            if total or ungraded:
                quant_txt = f'Quant {_fmt_num(lost)}/{_fmt_num(total)}'
                if ungraded:
                    quant_txt += f' ({ungraded} ungraded)'
                parts.append(quant_txt)
            part2_lines.append(
                f'M{module}: ' + (', '.join(parts) if parts else 'none'))

        out_path = outdir / f'Section{section_number}_feedback.txt'
        with open(out_path, 'w', encoding='utf-8') as fh:
            fh.write(f'Section {section_number} - quiz feedback on '
                     'highest-scoring attempts\n')
            fh.write('=' * 70 + '\n\n')
            fh.write('Part 1: by student\n')
            fh.write('-' * 70 + '\n')
            fh.write('\n'.join(part1_lines) + '\n\n')
            fh.write('Part 2: by module (all students in section; '
                     '(n) = number of students)\n')
            fh.write('-' * 70 + '\n')
            fh.write('\n'.join(part2_lines) + '\n')
        print(f'Wrote {out_path}')

    if unassigned:
        names = ', '.join(s['name'] for s in unassigned)
        print(f'Skipped {len(unassigned)} student(s) with no section: {names}')
    for warning in warnings:
        print(f'WARNING: {warning}', file=sys.stderr)
    return 0


if __name__ == '__main__':
    sys.exit(main())
