"""Delete all ungraded quizzes for a module/section/attempt set.

Removes the matching quiz rows, quiz_questions rows, generated PDFs/JSON,
and stale packet PDFs, then recomputes student-module progress.  Graded
quizzes (score is not NULL) block deletion to avoid data loss.

Usage:
    source mcq/bin/activate
    python delete_quiz_attempt_set26.py --module 4 --section 6 --attempts 3-6

Add --execute to actually delete (otherwise the script only previews).
"""
import argparse
import os
import re
import shutil
import sys
from typing import Iterable, List, Optional, Set, Tuple

from sqlalchemy import text
from sqlalchemy.orm import Session

from database26 import (
    Quiz, QuizQuestion, Student, create_db_engine, get_course_info,
    recompute_module_progress,
)


def _parse_attempts(value: str) -> List[int]:
    """Parse attempts like '3-6' or '3,4,5' into a sorted list of ints."""
    attempts: Set[int] = set()
    for part in value.split(','):
        part = part.strip()
        if '-' in part:
            a, b = part.split('-', 1)
            attempts.update(range(int(a.strip()), int(b.strip()) + 1))
        else:
            attempts.add(int(part))
    return sorted(attempts)


def _find_stale_packet_paths(quiz_folder: str, section_number: int,
                             module_number: int, attempt: int) -> List[str]:
    """Find packet PDFs for this attempt in the attempt's questions folder."""
    attempt_dir = os.path.join(quiz_folder, f'attempt{attempt}', 'questions')
    if not os.path.isdir(attempt_dir):
        return []
    pattern = re.compile(
        re.escape(f'S{section_number}') + r'[a-z]'
        + re.escape(f'{module_number:02d}_{attempt:04d}Q') + r'\.pdf$'
    )
    return [os.path.join(attempt_dir, f) for f in os.listdir(attempt_dir)
            if pattern.match(f)]


def delete_attempts(module_number: int, section_number: int,
                    attempts: Iterable[int], execute: bool = False) -> None:
    engine = create_db_engine()
    course_info = get_course_info(engine)
    course_folder = (course_info.get('course_folder') or '').strip()
    if not course_folder or not os.path.isdir(course_folder):
        raise ValueError(f'Course folder not found: {course_folder!r}')

    quiz_folder = os.path.join(
        course_folder, f'module{module_number}', 'quizzes',
        f'section{section_number}')

    affected_students: Set[Tuple[int, int]] = set()
    deletions: List[Tuple[int, str, int]] = []  # (attempt, quiz_id, student_id)
    file_deletions: List[str] = []

    for attempt in attempts:
        with Session(engine) as session:
            rows = (
                session.query(Quiz.id, Quiz.quiz_id, Quiz.student_id)
                .join(Student, Student.student_id == Quiz.student_id)
                .filter(
                    Quiz.module_number == module_number,
                    Student.section_number == section_number,
                    Quiz.quiz_id.like(f'%\\_{attempt:04d}', escape='\\'),
                )
                .all()
            )
        for quiz_id, qid, sid in rows:
            affected_students.add((sid, module_number))
            deletions.append((attempt, qid, sid))

            base = os.path.join(quiz_folder, f'attempt{attempt}')
            possible = [
                os.path.join(base, 'questions', f'{qid}Q.pdf'),
                os.path.join(base, 'questions', 'Individual', f'{qid}Q.pdf'),
                os.path.join(base, 'answers', 'MCQ', f'{qid}A.pdf'),
                os.path.join(base, 'answers', 'QUANT', f'{qid}_quant_answer.pdf'),
                os.path.join(base, 'answers', 'JSON', f'{qid}AM.json'),
                os.path.join(base, 'JSON', f'{qid}QM.json'),
            ]
            file_deletions.extend(p for p in possible if os.path.isfile(p))

        file_deletions.extend(
            _find_stale_packet_paths(quiz_folder, section_number,
                                     module_number, attempt))

    if not deletions:
        print(f'No ungraded quizzes found for module {module_number}, '
              f'section {section_number}, attempts {list(attempts)}.')
        return

    # Check whether any are graded before we touch files or DB.
    quiz_ids = [qid for _, qid, _ in deletions]
    with Session(engine) as session:
        graded = (session.query(Quiz.quiz_id, Quiz.score)
                  .filter(Quiz.quiz_id.in_(quiz_ids),
                          Quiz.score.isnot(None))
                  .all())
    if graded:
        print('ABORTED: the following quizzes are already graded and cannot '
              'be deleted:')
        for qid, score in graded:
            print(f'  {qid} (score: {score})')
        return

    # Preview
    print(f'Plan to delete {len(deletions)} quiz(zes):')
    for attempt, qid, _ in sorted(deletions, key=lambda x: (x[0], x[1])):
        print(f'  attempt {attempt}: {qid}')
    print(f'  -> {len(file_deletions)} file(s)')
    for path in file_deletions:
        print(f'      {os.path.relpath(path, quiz_folder)}')
    print(f'  -> {len(affected_students)} student progress record(s) recomputed')

    if not execute:
        print('\nDry run: no changes made. Add --execute to delete.')
        return

    if input('Delete these quizzes? [y/N] ').strip().lower() != 'y':
        print('Aborted.')
        return

    # Delete DB rows: first quiz_questions, then quiz rows.
    with Session(engine) as session:
        for _, qid, _ in deletions:
            session.query(QuizQuestion).filter_by(quiz_id=qid).delete()
        for _, qid, _ in deletions:
            session.query(Quiz).filter_by(quiz_id=qid).delete()
        session.commit()

    # Recompute module progress for affected students.
    for sid, mod in affected_students:
        recompute_module_progress(engine, sid, mod)

    # Delete files.
    removed_files = 0
    for path in file_deletions:
        try:
            os.remove(path)
            removed_files += 1
        except Exception as e:
            print(f'  Could not remove {path}: {e}')

    # Clean up empty attempt directories, but only at the quiz/attempt level.
    for attempt in attempts:
        attempt_dir = os.path.join(quiz_folder, f'attempt{attempt}')
        if os.path.isdir(attempt_dir):
            try:
                for root, dirs, files in os.walk(attempt_dir, topdown=False):
                    for d in list(dirs):
                        dpath = os.path.join(root, d)
                        if not os.listdir(dpath):
                            os.rmdir(dpath)
                if not os.listdir(attempt_dir):
                    os.rmdir(attempt_dir)
            except Exception:
                pass

    print(f'Deleted {len(deletions)} quiz(zes), removed {removed_files} file(s).')


def main() -> int:
    parser = argparse.ArgumentParser(
        description='Delete all ungraded quizzes for a module/section/attempt.')
    parser.add_argument('--module', type=int, required=True, help='Module number')
    parser.add_argument('--section', type=int, required=True, help='Section number')
    parser.add_argument('--attempts', type=str, required=True,
                        help='Attempts to delete, e.g. "3-6" or "3,4,5"')
    parser.add_argument('--execute', action='store_true',
                        help='Actually delete (default is dry run)')
    args = parser.parse_args()

    attempts = _parse_attempts(args.attempts)
    try:
        delete_attempts(args.module, args.section, attempts, execute=args.execute)
    except Exception as e:
        print(f'[ERROR] {e}', file=sys.stderr)
        import traceback
        traceback.print_exc()
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
