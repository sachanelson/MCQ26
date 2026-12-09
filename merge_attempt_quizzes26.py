"""Merge all individual quiz question PDFs for one attempt across all sections
into a single PDF, ordered alphabetically by student second name.

Scans:
    module{N}/quizzes/section{S}/attempt{A}/questions/{quiz_id}Q.pdf

and writes:
    module{N}/quizzes/M{N}_attempt{A}_all.pdf

Usage:
    python merge_attempt_quizzes26.py --module 3 --attempt 3
    python merge_attempt_quizzes26.py --module 3 --attempt 3 --out /path/to/out.pdf
"""
import argparse
import os
import re
import sys

from pypdf import PdfReader, PdfWriter

from database26 import create_db_engine, get_student_by_code, student_name_sort_key

# {code}{module:02d}_{attempt:04d}Q.pdf -- e.g. AnS03_0003Q.pdf
# Packet names like S6a04_0003Q.pdf / Alla02_0004Q.pdf contain digits inside the
# prefix or live outside section folders, so they do not match this pattern
# against a real student code.
QUIZ_Q_RE = re.compile(r'^([A-Za-z]+)(\d{2})_(\d{4})Q\.pdf$')


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description='Merge all per-student quiz PDFs for one attempt across '
                    'all sections into a single alphabetized PDF.')
    parser.add_argument('--module', type=int, required=True, help='Module number')
    parser.add_argument('--attempt', type=int, required=True, help='Attempt number')
    parser.add_argument('--course-folder', default='',
                        help='Course folder (defaults to the configured course folder)')
    parser.add_argument('--out', default='',
                        help='Output PDF path (default: module{N}/quizzes/M{N}_attempt{A}_all.pdf)')
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    engine = create_db_engine()

    course_folder = args.course_folder
    if not course_folder:
        from database26 import get_course_info
        course_folder = get_course_info(engine).get('course_folder', '').strip()
    if not course_folder or not os.path.isdir(course_folder):
        sys.exit(f'Course folder not found: {course_folder!r}')

    quizzes_dir = os.path.join(course_folder, f'module{args.module}', 'quizzes')
    if not os.path.isdir(quizzes_dir):
        sys.exit(f'No quizzes directory: {quizzes_dir}')

    # Collect (student_code, path) pairs from every section's attempt folder.
    found = []
    for section_dir in sorted(os.listdir(quizzes_dir)):
        questions_dir = os.path.join(
            quizzes_dir, section_dir, f'attempt{args.attempt}', 'questions')
        if not os.path.isdir(questions_dir):
            continue
        for fname in os.listdir(questions_dir):
            m = QUIZ_Q_RE.match(fname)
            if not m:
                continue
            code, module_digits, _attempt_digits = m.groups()
            if int(module_digits) != args.module:
                continue
            found.append((code, os.path.join(questions_dir, fname)))

    if not found:
        sys.exit(f'No quiz PDFs found for module {args.module} attempt {args.attempt}.')

    # Sort by student second name; unknown codes sort by the code itself.
    skipped = []
    def sort_key(item):
        code, _path = item
        student = get_student_by_code(engine, code)
        if student is None:
            skipped.append(code)
            return ('\uffff', code.casefold())
        return student_name_sort_key(student.name) + (code,)

    found.sort(key=sort_key)
    ordered = [(code, path) for code, path in found if code not in skipped]

    out_path = args.out or os.path.join(
        quizzes_dir, f'M{args.module}_attempt{args.attempt}_all.pdf')

    writer = PdfWriter()
    total_pages = 0
    for code, path in ordered:
        reader = PdfReader(path)
        for page in reader.pages:
            writer.add_page(page)
            total_pages += 1

    os.makedirs(os.path.dirname(out_path) or '.', exist_ok=True)
    tmp_path = out_path + '.tmp'
    with open(tmp_path, 'wb') as f:
        writer.write(f)
    os.replace(tmp_path, out_path)

    print(f'Merged {len(ordered)} quiz PDFs ({total_pages} pages) -> {out_path}')
    for i, (code, _path) in enumerate(ordered, 1):
        student = get_student_by_code(engine, code)
        print(f'  {i:3d}. {student.name} ({code})')
    if skipped:
        print(f'Skipped {len(skipped)} file(s) with unrecognized student codes: '
              f'{", ".join(sorted(set(skipped)))}')


if __name__ == '__main__':
    main()
