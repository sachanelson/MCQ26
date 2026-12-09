#!/usr/bin/env python3
"""Audit all saved grading results for MCQ answer-reading gaps.

For every parsed_quizzes26/*_results.json under the course's grading
folder, reports:

  * questions with NO detected answer - these are silently scored as
    incorrect (e.g. a check mark in the bubble instead of a filled one)
  * questions with MULTIPLE detected answers - these normally triggered
    the MultipleMarkDialog at grading time, but are listed for review
  * graded quizzes (DB score set) that have no saved results JSON

Read-only: prints warnings, changes nothing.

Usage:
    python review_graded_quizzes26.py [--grading-dir PATH]
"""
import argparse
import glob
import json
import os
import sys

from database26 import create_db_engine, get_course_info
from sqlalchemy import text


def _result_files(course_folder: str, grading_dir: str = None):
    if grading_dir:
        roots = [os.path.join(grading_dir, 'parsed_quizzes26')]
    else:
        roots = glob.glob(
            os.path.join(course_folder, 'grading', '*', '*', 'parsed_quizzes26'))
    files = []
    for root in roots:
        files.extend(glob.glob(os.path.join(root, '*_results.json')))
    return sorted(files)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--grading-dir', default=None,
                        help='Limit review to one grading session directory '
                             '(e.g. .../grading/2026-09-15/2026-09-15a)')
    args = parser.parse_args()

    engine = create_db_engine()
    course_info = get_course_info(engine)
    course_folder = os.path.expanduser(course_info.get('course_folder', ''))

    # DB state for graded quizzes: {quiz_id: (student_name, score)}
    with engine.connect() as c:
        rows = c.execute(text(
            "SELECT q.quiz_id, s.name, q.score FROM quizzes q "
            "JOIN students s ON s.student_id = q.student_id "
            "WHERE q.score IS NOT NULL"
        )).fetchall()
    graded = {r[0]: (r[1], r[2]) for r in rows}

    files = _result_files(course_folder, args.grading_dir)
    if not files:
        print('No grading results found.')
        return

    seen = set()
    flagged = 0
    for path in files:
        try:
            data = json.load(open(path))
        except Exception as e:
            print(f'{path}: could not parse ({e})')
            continue
        quiz_id = data.get('quiz_id', os.path.basename(path))
        seen.add(quiz_id)
        answers = {int(k): v for k, v in (data.get('student_answers') or {}).items()}
        expected = sorted(int(k) for k in (data.get('correct_answers') or {}))

        blank = sorted(q for q in expected if not answers.get(q))
        multiple = {q: v for q, v in sorted(answers.items()) if len(v) > 1}
        if not blank and not multiple:
            continue

        flagged += 1
        name, score = graded.get(quiz_id, ('(not graded in DB)', None))
        session = os.path.basename(os.path.dirname(os.path.dirname(path)))
        print(f'{quiz_id} ({name}, module {data.get("module_number")}, '
              f'score {score}, session {session}):')
        if blank:
            print(f'    no answer detected for {len(blank)} question(s): '
                  + ', '.join(map(str, blank)))
        for q, letters in multiple.items():
            print(f'    multiple answers marked for question {q}: {"/".join(letters)}')

    for quiz_id, (name, score) in sorted(graded.items()):
        if quiz_id not in seen:
            print(f'{quiz_id} ({name}, score {score}): '
                  'graded but no saved results JSON - cannot audit answers')
            flagged += 1

    print(f'\n{len(files)} result file(s) reviewed; '
          f'{flagged} quiz(zes) flagged.')
    sys.exit(1 if flagged else 0)


if __name__ == '__main__':
    main()
