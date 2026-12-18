#!/usr/bin/env python3
"""One-time migration: convert quiz/worksheet artifact storage from the legacy
section-based layout to the grouping-based layout.

Legacy:  <course>/module<M>/<subdir>/section<S>/attempt<A>/<filetype>/<files>
New:     <course>/<subdir>/<GROUP>/module<M>/<filetype>/<files>

where <subdir> is 'quizzes' or 'worksheets', <GROUP> is section<N> or a student
Course Name folder, and the attempt level is dropped (filenames are unique per
attempt because the quiz id embeds it).

Usage:  ./mcq/bin/python migrate_artifact_layout26.py [--dry-run]
"""
import os
import re
import shutil
import sys

from sqlalchemy import create_engine

import artifact_layout26
from database26 import (
    get_course_info, get_all_students_as_dicts, student_course_name,
    course_name_to_folder, Student,
)
from sqlalchemy.orm import sessionmaker

DRY_RUN = '--dry-run' in sys.argv

MODULE_RE = re.compile(r'^module(\d+)$')
ATTEMPT_RE = re.compile(r'^attempt\d+$')


def group_for_student(student, grouping, ranges):
    if grouping == 'name':
        return course_name_to_folder(student_course_name(student)) or '_unnamed'
    if grouping == 'range':
        return artifact_layout26.group_folder_for_student(student, grouping, ranges)
    return None  # section grouping: computed from section number


def main():
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    engine = create_engine('sqlite:///db26/mcq_system26.db')
    info = get_course_info(engine) or {}
    course_folder = info.get('course_folder')
    grouping = info.get('artifact_grouping') or 'section'
    if grouping == 'section':
        # One-time conversion: default target is the name-based layout.
        grouping = 'name'
        print('artifact_grouping is section; converting to name-based layout.')
    if not course_folder or not os.path.isdir(course_folder):
        print('course folder missing:', course_folder)
        return 2

    students = get_all_students_as_dicts(engine)
    ranges = artifact_layout26.compute_ranges_for_engine(engine) if grouping == 'range' else None

    # Map quiz/worksheet filename prefix (student code) -> group folder.
    code_to_group = {}
    for st in students:
        code = st.get('student_code') or st.get('code')
        if not code:
            continue
        if grouping == 'section':
            grp = f"section{st.get('section_number') or st.get('section') or 0}"
        else:
            grp = group_for_student(st, grouping, ranges)
        code_to_group[code] = grp

    # Ownership-aware mapping: quiz_id -> group of the CURRENT owner from the
    # database, so transferred quizzes are filed under the transferee. Also
    # covers students no longer enrolled whose quizzes were never transferred.
    from sqlalchemy import text as _text
    quizid_to_group = {}
    with engine.connect() as conn:
        rows = conn.execute(_text(
            'SELECT q.quiz_id, s.student_code, s.name, s.course_name, s.section_number '
            'FROM quizzes q JOIN students s ON s.student_id = q.student_id'
        )).fetchall()
        # all students, including withdrawn, for fallback grouping
        all_students = {r[0]: {'code': r[1], 'name': r[2], 'course_name': r[3],
                               'section': r[4]}
                        for r in conn.execute(_text(
                            'SELECT student_id, student_code, name, course_name, section_number FROM students')).fetchall()}
    for quiz_id, code, name, cname, section in rows:
        st = {'code': code, 'name': name, 'course_name': cname, 'section': section}
        if grouping == 'section':
            grp = f'section{section or 0}'
        else:
            grp = group_for_student(st, grouping, ranges)
        quizid_to_group[quiz_id] = grp
    for sid, st in all_students.items():
        if st['code'] and st['code'] not in code_to_group:
            if grouping == 'section':
                grp = f"section{st['section'] or 0}"
            else:
                grp = group_for_student(st, grouping, ranges)
            code_to_group[st['code']] = grp

    moved = skipped = unmatched = 0
    problems = []
    base = course_folder

    for module_dir in sorted(os.listdir(base)):
        m = MODULE_RE.match(module_dir)
        if not m:
            continue
        module_number = int(m.group(1))
        for subdir in ('quizzes', 'worksheets'):
            sub_root = os.path.join(base, module_dir, subdir)
            if not os.path.isdir(sub_root):
                continue
            for section_dir in sorted(os.listdir(sub_root)):
                sec_path = os.path.join(sub_root, section_dir)
                if not (os.path.isdir(sec_path) and section_dir.startswith('section')):
                    continue
                # Walk attempt dirs (or files directly under section dir).
                for root, dirs, files in os.walk(sec_path):
                    for fname in files:
                        if fname.startswith('.'):
                            continue
                        # Determine owning student by filename prefix.
                        owner_code = fname[:5] if len(fname) >= 5 else ''
                        grp = quizid_to_group.get(fname[:10]) or code_to_group.get(owner_code)
                        if grp is None:
                            # Non-student file (packets, logs, templates): leave in place.
                            unmatched += 1
                            continue
                        # Relative path inside the attempt dir: strip module/subdir/section/attempt levels.
                        rel = os.path.relpath(os.path.join(root, fname), sec_path)
                        parts = rel.split(os.sep)
                        if parts and ATTEMPT_RE.match(parts[0]):
                            parts = parts[1:]
                        rel_new = os.path.join(*parts) if parts else fname
                        dest_dir = os.path.join(base, subdir, grp, f'module{module_number}')
                        dest = os.path.join(dest_dir, rel_new)
                        src = os.path.join(root, fname)
                        if os.path.exists(dest):
                            problems.append(f'COLLISION: {src} -> {dest}')
                            continue
                        if DRY_RUN:
                            print(f'[dry] {src} -> {dest}')
                        else:
                            os.makedirs(os.path.dirname(dest), exist_ok=True)
                            shutil.move(src, dest)
                        moved += 1

    print(f'moved={moved} unmatched(non-student, left in place)={unmatched} skipped={skipped}')
    if not DRY_RUN and not problems:
        from database26 import save_course_info
        info2 = dict(info)
        info2['artifact_grouping'] = grouping
        save_course_info(engine, info2)
        print('artifact_grouping set to', grouping)
    if problems:
        print('PROBLEMS:')
        for p in problems[:50]:
            print(' ', p)
        return 1
    artifact_layout26.invalidate_index()
    return 0


if __name__ == '__main__':
    sys.exit(main() or 0)
