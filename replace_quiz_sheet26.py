"""
Replace a single printed sheet (both sides) of already-printed MCQ quizzes.

Use case: a question was printed with an error (e.g. a broken stem like the
literal text "RST0_11" instead of the real question text). After fixing the
question bank, run this script to reprint just the physical sheet containing
the bad question for every affected quiz in one module + attempt.

What it does:
  1. Prompts for module number, attempt number, and a search string
     (stem fragment, answer text, or question id).
  2. Finds candidate questions by matching the text against the *printed
     content* stored in the DB (question_text / answer_choices_json). This
     deliberately does NOT match on question_id, so e.g. searching "RST0_11"
     finds the question whose stem was wrongly stored as "RST0_11" (id
     RST0_20) without touching the healthy question that IS RST0_11.
     If there is no content match and the text looks like a question id,
     the text itself is used as the question id.
  3. If the text maps to more than one distinct question id, the user is
     asked to pick one.
  4. Loads the corrected question content from the module's question bank.
  5. For each affected quiz in the chosen attempt:
       * corrects the stored row in quiz_questions (stem + answers),
       * regenerates the MCQ pages with the ORIGINAL pagination pinned from
         the stored JSON metadata (page breaks are suppressed so the original
         page numbering is preserved even if content overflows),
       * extracts the physical sheet (the facing page pair) containing the
         question, stamps the original "page:total" labels, and writes a
         2-page PDF to <attempt_folder>/corrections/.

Run with the project virtualenv activated:
    source mcq/bin/activate
    python replace_quiz_sheet26.py
"""
import argparse
import json
import os
import re
import sys
import tempfile
from typing import Dict, List, Optional, Tuple

from sqlalchemy.orm import Session
from pypdf import PdfReader, PdfWriter

from database26 import (
    Quiz, QuizQuestion, Student,
    create_db_engine, get_course_info, get_section, get_student_by_code,
)
from document_ids26 import artifact_id, parse_document_id
from quiz_bank_parser26 import load_integrated_bank
from quiz_generator26 import QuizPDF, stamp_page_numbers_to_pdf


# ---------------------------------------------------------------------------
# Identification of the affected question
# ---------------------------------------------------------------------------

_ID_LIKE_RE = re.compile(r'^[A-Za-z0-9_]+$')


def _attempt_of(quiz_id: str) -> Optional[int]:
    try:
        return parse_document_id(quiz_id).sequence
    except ValueError:
        return None


def find_candidate_questions(engine, module_number: int, attempt: int,
                             text: str) -> Dict[str, dict]:
    """Return {question_id: info} for questions whose PRINTED content matches text.

    Searches quiz_questions for the module+attempt where the stored stem or
    stored answer choices contain the text. Matching is content-based only:
    a healthy question that merely has this text as its question_id is not a
    candidate, because that text never appeared on its printed page.
    """
    like = f'%{text}%'
    candidates: Dict[str, dict] = {}
    with Session(engine) as session:
        rows = (
            session.query(QuizQuestion)
            .filter(QuizQuestion.module_number == module_number)
            .filter(
                (QuizQuestion.question_text.like(like))
                | (QuizQuestion.answer_choices_json.like(like))
            )
            .all()
        )
        for row in rows:
            if _attempt_of(row.quiz_id) != attempt:
                continue
            info = candidates.setdefault(row.question_id, {
                'question_id': row.question_id,
                'stem_sample': row.question_text[:80],
                'quizzes': [],
            })
            info['quizzes'].append((row.quiz_id, row.question_number))
    return candidates


def find_by_question_id(engine, module_number: int, attempt: int,
                        text: str) -> Dict[str, dict]:
    """Fallback: treat the search text itself as a question id."""
    candidates: Dict[str, dict] = {}
    with Session(engine) as session:
        rows = (
            session.query(QuizQuestion)
            .filter_by(module_number=module_number, question_id=text)
            .all()
        )
        for row in rows:
            if _attempt_of(row.quiz_id) != attempt:
                continue
            info = candidates.setdefault(row.question_id, {
                'question_id': row.question_id,
                'stem_sample': row.question_text[:80],
                'quizzes': [],
            })
            info['quizzes'].append((row.quiz_id, row.question_number))
    return candidates


def choose_question(candidates: Dict[str, dict]) -> str:
    """Resolve the target question id, asking the user when ambiguous."""
    if len(candidates) == 1:
        return next(iter(candidates))
    print('\nThe search text matches more than one question:')
    ids = sorted(candidates)
    for i, qid in enumerate(ids, 1):
        info = candidates[qid]
        print(f'  {i}. {qid}  (in {len(info["quizzes"])} quiz(zes))')
        print(f'       stored stem: {info["stem_sample"]!r}')
    while True:
        choice = input('Enter the number of the question to correct: ').strip()
        if choice.isdigit() and 1 <= int(choice) <= len(ids):
            return ids[int(choice) - 1]
        print('Invalid choice.')


# ---------------------------------------------------------------------------
# Corrected content from the question bank
# ---------------------------------------------------------------------------

def find_bank_question(course_folder: str, module_number: int,
                       question_id: str) -> Tuple[str, dict]:
    """Search the module folder for a bank file containing question_id.

    Returns (bank_path, question_dict). Prompts the user if several bank
    files contain the id.
    """
    module_dir = os.path.join(course_folder, f'module{module_number}')
    id_line = re.compile(rf'^\s*{re.escape(question_id)}\.\s*$', re.MULTILINE)
    hits: List[Tuple[str, dict]] = []
    for root, dirs, files in os.walk(module_dir):
        # Skip generated-output trees; only want bank source files.
        dirs[:] = [d for d in dirs if d not in ('quizzes', 'worksheets',
                                                'answer_keys', 'Individual',
                                                '__pycache__')]
        for fname in files:
            if not fname.lower().endswith('.txt'):
                continue
            path = os.path.join(root, fname)
            try:
                with open(path, 'r', encoding='utf-8') as f:
                    raw = f.read()
            except (OSError, UnicodeDecodeError):
                continue
            if not id_line.search(raw):
                continue
            for q in load_integrated_bank(path):
                if q['id'] == question_id:
                    hits.append((path, q))
                    break
    if not hits:
        raise FileNotFoundError(
            f'No question bank under {module_dir} contains question {question_id}'
        )
    if len(hits) == 1:
        return hits[0]
    print(f'\nQuestion {question_id} appears in multiple bank files:')
    for i, (path, q) in enumerate(hits, 1):
        print(f'  {i}. {path}')
        print(f'       stem: {q["stem"][:80]!r}')
    while True:
        choice = input('Enter the number of the bank to use: ').strip()
        if choice.isdigit() and 1 <= int(choice) <= len(hits):
            return hits[int(choice) - 1]
        print('Invalid choice.')


def reconcile_answers(stored_answers: List[str], stored_correct_idx,
                      bank_q: dict) -> Tuple[List[str], Optional[int], bool]:
    """Merge the bank's answer choices into the stored (shuffled) order.

    Preserves the original printed answer order whenever the choice texts
    still match the bank, so grading metadata stays valid. Returns
    (answers_with_prefixes, correct_idx, changed).
    """
    bank_choices = bank_q['choices']
    stored_texts = [re.sub(r'^[A-Z]\.\s*', '', a or '') for a in stored_answers]
    if set(stored_texts) == set(bank_choices) and len(stored_texts) == len(bank_choices):
        return stored_answers, stored_correct_idx, False

    remaining = list(bank_choices)
    rebuilt: List[Optional[str]] = []
    for t in stored_texts:
        if t in remaining:
            rebuilt.append(t)
            remaining.remove(t)
        else:
            rebuilt.append(None)
    leftover = iter(remaining)
    rebuilt = [t if t is not None else next(leftover, '') for t in rebuilt]
    while len(rebuilt) < len(bank_choices):
        rebuilt.append(next(leftover, ''))

    correct_text = bank_choices[bank_q['correct_idx']]
    new_idx = rebuilt.index(correct_text) if correct_text in rebuilt else stored_correct_idx
    new_answers = [f'{chr(65 + i)}. {t}' for i, t in enumerate(rebuilt)]
    return new_answers, new_idx, True


# ---------------------------------------------------------------------------
# Pinned-pagination quiz regeneration
# ---------------------------------------------------------------------------

def _block_breaks(pdf: QuizPDF):
    """Install a no-op over pdf.add_page so content can never start a new page.

    Returns the original bound add_page for explicit use between pages.
    This makes overflow run long on the page rather than shifting pagination.
    """
    original = pdf.add_page
    pdf.add_page = lambda *a, **k: None
    return original


def regenerate_mcq_pdf_pinned(quiz_questions: List[dict], page_map: List[List[int]],
                              output_file: str, course, instructors, student_name,
                              student_code, quiz_date, quiz_id, module_num,
                              section_code) -> None:
    """Rebuild the quiz PDF with each original page containing exactly the
    question numbers listed in page_map (1-based order)."""
    pdf = QuizPDF(course, instructors, student_name, quiz_date, quiz_id,
                  'Quiz', module_num, section_code)
    pdf.metadata.update({
        'course': course,
        'instructors': instructors,
        'quiz_date': quiz_date,
        'student': student_name,
        'student_code': student_code,
    })
    pdf.set_auto_page_break(False)
    real_add_page = _block_breaks(pdf)

    by_number = {i + 1: q for i, q in enumerate(quiz_questions)}

    pdf.ln(15)
    for page_idx, numbers in enumerate(page_map, 1):
        if page_idx > 1:
            pdf.add_page = real_add_page
            is_extra = not numbers and page_idx == len(page_map)
            if is_extra:
                pdf.quiz_type = 'Extra Page'
            real_add_page()
            if is_extra:
                pdf.quiz_type = 'Quiz'
            pdf.add_page = lambda *a, **k: None
        for number in numbers:
            q = by_number.get(number)
            if q is None:
                continue
            pdf.add_question(
                number,
                q['stem'],
                q['answers'],
                correct_answer=q.get('correct_idx'),
                is_answer_key=False,
                question_id=q.get('id'),
            )
    pdf.output(output_file)


def regenerate_mcq_pdf_unpinned(quiz_questions: List[dict], output_file: str,
                                **kwargs) -> dict:
    """Fallback when no JSON metadata exists: normal flow, returns metadata."""
    from quiz_generator26 import create_quiz_pdf
    create_quiz_pdf(quiz_questions, output_file, is_answer_key=False,
                    course=kwargs.get('course'),
                    instructors=kwargs.get('instructors'),
                    student=kwargs.get('student_name'),
                    quiz_date=kwargs.get('quiz_date'),
                    base_quiz_id=kwargs.get('quiz_id'),
                    module_num=kwargs.get('module_num'),
                    ensure_even_pages=True,
                    section_code=kwargs.get('section_code', ''))
    meta_dir = os.path.normpath(os.path.join(os.path.dirname(output_file), os.pardir, 'JSON'))
    meta_path = os.path.join(meta_dir, os.path.splitext(os.path.basename(output_file))[0] + 'M.json')
    with open(meta_path, 'r', encoding='utf-8') as f:
        return json.load(f)


# ---------------------------------------------------------------------------
# Main correction flow
# ---------------------------------------------------------------------------

def _find_original_pdf(attempt_folder: str, quiz_id: str) -> Optional[str]:
    target = f'{artifact_id(quiz_id, "Q")}.pdf'
    for root, _dirs, files in os.walk(attempt_folder):
        if 'corrections' in root:
            continue
        if target in files:
            return os.path.join(root, target)
    return None


def _load_page_map(metadata: dict) -> List[List[int]]:
    """Ordered per-page lists of question numbers from stored JSON metadata."""
    pages = sorted(int(k) for k in metadata if isinstance(k, str) and k.isdigit())
    result = []
    for p in pages:
        nums = [q['number'] for q in metadata[str(p)].get('questions', [])
                if q.get('number') is not None]
        result.append(nums)
    return result


def _target_page(metadata: dict, question_number: int) -> Optional[int]:
    for k in metadata:
        if isinstance(k, str) and k.isdigit():
            for q in metadata[k].get('questions', []):
                if q.get('number') == question_number:
                    return int(k)
    return None


def correct_quizzes(module_number: int, attempt: int, text: str,
                    assume_yes: bool = False) -> None:
    engine = create_db_engine()
    course_info = get_course_info(engine)
    course_folder = (course_info.get('course_folder') or '').strip()
    if not course_folder or not os.path.isdir(course_folder):
        raise ValueError(f'Course folder not found: {course_folder!r}')
    course = course_info.get('course', '')
    instructors = course_info.get('instructors', '')
    if isinstance(instructors, list):
        instructors = ', '.join(instructors)

    # --- identify the affected question ------------------------------------
    candidates = find_candidate_questions(engine, module_number, attempt, text)
    if not candidates:
        if _ID_LIKE_RE.match(text):
            print(f'No stored stem/answer contains {text!r}; '
                  f'treating it as a question id.')
            candidates = find_by_question_id(engine, module_number, attempt, text)
        if not candidates:
            print(f'No module {module_number} attempt {attempt} quiz contains '
                  f'content matching {text!r}. Nothing to do.')
            return

    question_id = choose_question(candidates)
    affected = candidates[question_id]['quizzes']
    print(f'\nTarget question: {question_id}')
    print(f'Affected quizzes in attempt {attempt}: {len(affected)}')
    for qid, qnum in sorted(affected):
        print(f'  {qid}  question #{qnum}')

    bank_path, bank_q = find_bank_question(course_folder, module_number, question_id)
    print(f'\nCorrected content from: {bank_path}')
    print(f'  new stem: {bank_q["stem"][:100]!r}')

    if not assume_yes:
        if input('\nProceed with corrections? [y/N] ').strip().lower() != 'y':
            print('Aborted.')
            return

    produced = []
    for quiz_id, question_number in sorted(affected):
        try:
            out = _correct_one_quiz(
                engine, course_folder, course, instructors,
                module_number, quiz_id, question_number, bank_q)
            if out:
                produced.append(out)
        except Exception as e:
            print(f'[ERROR] {quiz_id}: {e}')
            import traceback
            traceback.print_exc()

    print(f'\n{len(produced)} correction file(s) written:')
    for p in produced:
        print(f'  {p}')


def _correct_one_quiz(engine, course_folder: str, course: str, instructors: str,
                      module_number: int, quiz_id: str, question_number: int,
                      bank_q: dict) -> Optional[str]:
    doc = parse_document_id(quiz_id)
    student = get_student_by_code(engine, doc.student_code)
    if student is None:
        print(f'[WARNING] Student {doc.student_code} not found; skipping {quiz_id}')
        return None
    section_number = student.section_number if student.section_number is not None else 0
    section_code = ''
    sec = get_section(engine, section_number)
    if sec:
        section_code = sec.get('code', '')

    attempt_folder = os.path.join(
        course_folder, f'module{module_number}', 'quizzes',
        f'section{section_number}', f'attempt{doc.sequence}')
    orig_pdf = _find_original_pdf(attempt_folder, quiz_id)
    if orig_pdf is None:
        print(f'[WARNING] Original PDF not found for {quiz_id} under {attempt_folder}; skipping')
        return None

    # --- rebuild the question list from the DB, with the target corrected ---
    with Session(engine) as session:
        rows = (session.query(QuizQuestion)
                .filter_by(quiz_id=quiz_id)
                .order_by(QuizQuestion.question_number)
                .all())
        if not rows:
            print(f'[WARNING] No stored questions for {quiz_id}; skipping')
            return None
        quiz_questions = []
        for row in rows:
            q = {
                'id': row.question_id,
                'stem': row.question_text,
                'answers': json.loads(row.answer_choices_json),
                'correct_idx': row.correct_answer_index,
                'feedback': row.feedback_text or '',
                'context': row.context_text or '',
            }
            if row.question_number == question_number and row.question_id == bank_q['id']:
                new_answers, new_idx, changed = reconcile_answers(
                    q['answers'], q['correct_idx'], bank_q)
                q['stem'] = bank_q['stem']
                q['answers'] = new_answers
                q['correct_idx'] = new_idx
                q['feedback'] = bank_q.get('feedback', q['feedback'])
                q['context'] = bank_q.get('context', q['context'])
                # Correct the stored DB row as part of the replacement.
                row.question_text = bank_q['stem']
                row.answer_choices_json = json.dumps(new_answers)
                row.correct_answer_index = new_idx
                if changed:
                    print(f'  {quiz_id}: answer choices updated to match bank')
            quiz_questions.append(q)
        session.commit()

    # --- locate original page / sheet --------------------------------------
    json_path = os.path.join(attempt_folder, 'JSON',
                             f'{artifact_id(quiz_id, "Q")}M.json')
    metadata = None
    if os.path.exists(json_path):
        with open(json_path, 'r', encoding='utf-8') as f:
            metadata = json.load(f)
    total_pages = len(PdfReader(orig_pdf).pages)

    corrections_dir = os.path.join(attempt_folder, 'corrections')
    os.makedirs(corrections_dir, exist_ok=True)

    with tempfile.TemporaryDirectory() as tmpdir:
        regen_pdf = os.path.join(tmpdir, 'questions',
                                 f'{artifact_id(quiz_id, "Q")}.pdf')
        os.makedirs(os.path.dirname(regen_pdf), exist_ok=True)

        if metadata is not None:
            page_map = _load_page_map(metadata)
            page = _target_page(metadata, question_number)
            if page is None:
                print(f'[WARNING] Question {question_number} not found in stored '
                      f'metadata for {quiz_id}; skipping')
                return None
            regenerate_mcq_pdf_pinned(
                quiz_questions, page_map, regen_pdf,
                course=course, instructors=instructors,
                student_name=student.name, student_code=student.student_code,
                quiz_date=_quiz_date(engine, quiz_id), quiz_id=quiz_id,
                module_num=module_number, section_code=section_code)
        else:
            print(f'  {quiz_id}: no JSON metadata; regenerating without pinned '
                  f'pagination (layout may differ)')
            new_meta = regenerate_mcq_pdf_unpinned(
                quiz_questions, regen_pdf,
                course=course, instructors=instructors,
                student_name=student.name, quiz_date=_quiz_date(engine, quiz_id),
                quiz_id=quiz_id, module_num=module_number,
                section_code=section_code)
            page = _target_page(new_meta, question_number)
            if page is None:
                print(f'[WARNING] Question {question_number} not found in '
                      f'regenerated {quiz_id}; skipping')
                return None

        # Sheet = the facing pair (odd,even) containing the page.
        first = page if page % 2 == 1 else page - 1
        pair = [first, first + 1]

        reader = PdfReader(regen_pdf)
        writer = PdfWriter()
        for p in pair:
            if p <= len(reader.pages):
                writer.add_page(reader.pages[p - 1])
        out_name = f'{artifact_id(quiz_id, "Q")}_correction_p{pair[0]}-{pair[1]}.pdf'
        out_path = os.path.join(corrections_dir, out_name)
        with open(out_path, 'wb') as f:
            writer.write(f)

    stamp_page_numbers_to_pdf(
        out_path, labels=[f'{p}:{total_pages}' for p in pair])
    print(f'  {quiz_id}: sheet pages {pair[0]}-{pair[1]} of {total_pages} '
          f'-> {out_path}')
    return out_path


def _quiz_date(engine, quiz_id: str) -> str:
    with Session(engine) as session:
        quiz = session.query(Quiz).filter_by(quiz_id=quiz_id).first()
        return quiz.date_taken if quiz else ''


def main():
    parser = argparse.ArgumentParser(
        description='Reprint one sheet (both sides) of MCQ quizzes containing '
                    'a corrected question.')
    parser.add_argument('--module', type=int, default=None, help='Module number')
    parser.add_argument('--attempt', type=int, default=None, help='Attempt number')
    parser.add_argument('--text', type=str, default=None,
                        help='Search text (stem fragment, answer text, or question id)')
    parser.add_argument('--yes', action='store_true',
                        help='Skip the confirmation prompt')
    args = parser.parse_args()

    module_number = args.module
    if module_number is None:
        module_number = int(input('Module number: ').strip())
    attempt = args.attempt
    if attempt is None:
        attempt = int(input('Attempt number: ').strip())
    text = args.text
    if text is None:
        text = input('Search text (stem/answer fragment or question id): ').strip()
    if not text:
        print('Empty search text; aborting.')
        return 1

    correct_quizzes(module_number, attempt, text, assume_yes=args.yes)
    return 0


if __name__ == '__main__':
    sys.exit(main())
