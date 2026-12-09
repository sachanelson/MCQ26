"""
Regenerate printed OneUnknown / Quant ODT pages for already-generated quizzes.

Use case: an error is discovered in an ODT template after quizzes have been
printed. After correcting the ODT template files, run this script to rebuild
just the ODT pages for those quizzes using the same per-student variable
values that were originally drawn. It can also regenerate the corresponding
answer-key PDFs.

The script produces:
  * A single replacement packet PDF containing all regenerated student ODT pages.
  * Individual replacement answer-key PDFs (by default saved to a new folder,
    leaving existing answer files untouched unless --overwrite-answers is used).

Example:
    source mcq/bin/activate
    python regenerate_odt_pages26.py --module 2 --template ODTquiz2b

Run with the virtualenv activated.
"""
import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from pypdf import PdfReader, PdfWriter

from database26 import (
    Quiz,
    create_db_engine,
    get_all_quizzes,
    get_course_info,
    get_student_by_code,
)
from bubble_scoring26 import load_quiz_metadata
from document_ids26 import artifact_id, parse_document_id
from OneUn import OneUnODTGenerator, load_problem_definition
from quiz_generator26 import stamp_page_numbers_to_pdf


def _convert_odt_to_pdf(odt_path: str, output_dir: str,
                        insert_blank_pages: bool = False) -> str:
    """Convert an ODT file to PDF using LibreOffice headless."""
    office_bin = None
    for name in ("soffice", "libreoffice"):
        office_bin = shutil.which(name)
        if office_bin:
            break
    if not office_bin:
        for path in (
            "/Applications/LibreOffice.app/Contents/MacOS/soffice",
            "/Applications/LibreOffice.app/Contents/MacOS/soffice.bin",
        ):
            if os.path.exists(path):
                office_bin = path
                break
    if not office_bin:
        raise FileNotFoundError(
            "No ODT-to-PDF converter found. Install LibreOffice and ensure "
            "soffice is on PATH."
        )

    base = os.path.splitext(os.path.basename(odt_path))[0]
    expected_pdf = os.path.join(output_dir, base + ".pdf")
    subprocess.run(
        [office_bin, "--headless", "--convert-to", "pdf",
         "--outdir", output_dir, odt_path],
        check=True,
        capture_output=True,
        text=True,
        timeout=120,
    )
    if not os.path.exists(expected_pdf):
        candidates = [
            f for f in os.listdir(output_dir)
            if f.lower().endswith(".pdf") and f.startswith(base)
        ]
        if not candidates:
            raise FileNotFoundError(f"PDF conversion did not produce {expected_pdf}")
        expected_pdf = os.path.join(output_dir, sorted(candidates)[-1])

    if insert_blank_pages:
        reader = PdfReader(expected_pdf)
        writer = PdfWriter()
        for page in reader.pages:
            writer.add_page(page)
            writer.add_blank_page(
                width=page.mediabox.width,
                height=page.mediabox.height,
            )
        tmp_path = expected_pdf + ".tmp"
        with open(tmp_path, "wb") as f:
            writer.write(f)
        shutil.move(tmp_path, expected_pdf)

    return expected_pdf


def _merge_pdfs(pdf_paths: List[str], output_pdf_path: str,
                cover_pdf: Optional[str] = None) -> None:
    """Merge multiple PDFs into one."""
    writer = PdfWriter()
    paths = [cover_pdf] + pdf_paths if cover_pdf else pdf_paths
    for path in paths:
        if path is None:
            continue
        reader = PdfReader(path)
        for page in reader.pages:
            writer.add_page(page)
    os.makedirs(os.path.dirname(output_pdf_path), exist_ok=True)
    with open(output_pdf_path, "wb") as f:
        writer.write(f)


def _answer_template_path(template_path: str) -> str:
    """Return the corresponding answer-key template path."""
    if template_path.endswith("_Template.odt"):
        return template_path[:-len("_Template.odt")] + "_AnswerTemplate.odt"
    return template_path.replace("_Template.", "_AnswerTemplate.")


def _definition_path(template_path: str) -> str:
    """Return the corresponding problem definition (.txt) path."""
    base = template_path[:-4] if template_path.lower().endswith(".odt") else template_path
    # Remove trailing _Template if present.
    if base.endswith("_Template"):
        base = base[:-len("_Template")]
    return base + ".txt"


def _mcq_page_count(course_folder: str, quiz_id: str) -> int:
    """Return the number of MCQ pages from the quiz's generation metadata.

    Returns 0 if the metadata file cannot be found or has no page entries.
    """
    metadata = load_quiz_metadata(course_folder, quiz_id)
    if not metadata:
        return 0
    page_numbers = [
        int(k) for k in metadata.keys()
        if isinstance(k, str) and k.isdigit()
    ]
    return max(page_numbers) if page_numbers else 0


def regenerate_pages(module_number: int,
                       template_name: str,
                       course_folder: Optional[str] = None,
                       overwrite_answers: bool = False,
                       start_question: Optional[int] = None,
                       output_dir: Optional[str] = None,
                       limit: Optional[int] = None,
                       use_template_name: Optional[str] = None,
                       per_attempt: bool = False) -> Tuple[str, str]:
    """Regenerate ODT pages and answer keys for the matching quizzes.

    Quizzes are selected by the template recorded in their DB row
    (``template_name``); pages are generated with ``use_template_name``
    when given (template substitution), otherwise the same template.
    With ``per_attempt``, the replacement packet is split into one PDF
    per attempt.

    Returns:
        (replacement_packet_pdf_or_dir, answer_output_folder)
    """
    engine = create_db_engine()
    course_info = get_course_info(engine)
    if not course_folder:
        course_folder = (course_info.get("course_folder") or "").strip()
    if not course_folder or not os.path.isdir(course_folder):
        raise ValueError(f"Course folder not found: {course_folder!r}")

    template_basename = f"{template_name}_Template.odt"
    target_template_abs = os.path.abspath(
        os.path.join(course_folder, f"module{module_number}", "quiz_templates", template_basename)
    )

    gen_name = use_template_name or template_name
    gen_basename = f"{gen_name}_Template.odt"
    gen_template_abs = os.path.abspath(
        os.path.join(course_folder, f"module{module_number}", "quiz_templates", gen_basename)
    )
    if not os.path.exists(gen_template_abs):
        raise FileNotFoundError(f"Generation template not found: {gen_template_abs}")

    quizzes = [
        q for q in get_all_quizzes(engine)
        if q.module_number == module_number
        and q.has_odt
        and (
            os.path.abspath(q.odt_template_path or "") == target_template_abs
            or os.path.basename(q.odt_template_path or "") == template_basename
        )
    ]
    if not quizzes:
        raise ValueError(
            f"No quizzes found for module {module_number} using template {template_basename}"
        )
    if limit is not None:
        quizzes = quizzes[:limit]
    print(f"Found {len(quizzes)} quiz row(s) using {template_basename}")
    if gen_name != template_name:
        print(f"Generating replacement pages with {gen_basename}")

    answer_template_path = _answer_template_path(gen_template_abs)
    definition_path = _definition_path(gen_template_abs)

    if not os.path.exists(answer_template_path):
        raise FileNotFoundError(f"Answer-key template not found: {answer_template_path}")

    if os.path.exists(definition_path):
        definition = load_problem_definition(definition_path)
    else:
        print(f"Warning: definition file not found {definition_path}; variables will be empty.")
        from OneUn import ProblemDefinition
        definition = ProblemDefinition(equations=[], variables={}, constants={})

    if output_dir is None:
        output_dir = os.path.join(
            course_folder,
            f"module{module_number}",
            f"replacements_{gen_name}",
        )
    os.makedirs(output_dir, exist_ok=True)

    answers_dir = os.path.join(output_dir, "answers")
    os.makedirs(answers_dir, exist_ok=True)

    packet_dir = os.path.join(output_dir, "replacement_packet")
    os.makedirs(packet_dir, exist_ok=True)

    quiz_folder = os.path.join(course_folder, f"module{module_number}", "quizzes")

    instructors = course_info.get("instructors", "")
    if isinstance(instructors, list):
        instructors = ", ".join(instructors)

    odt_gen = OneUnODTGenerator()
    metadata = {
        "doc_type": "Quiz",
        "module_number": module_number,
        "course": course_info.get("course", ""),
        "instructors": instructors,
    }

    replacement_pdfs: List[Tuple[int, str]] = []

    for quiz in quizzes:
        doc = parse_document_id(quiz.quiz_id)
        student_code = doc.student_code
        attempt = doc.sequence

        student = get_student_by_code(engine, student_code)
        student_name = student.name if student else student_code
        section_code = str(student.section_number) if student and student.section_number is not None else ""

        values_json = quiz.odt_variable_values_json or "{}"
        try:
            fixed_values = json.loads(values_json)
        except json.JSONDecodeError:
            fixed_values = {}

        # Output IDs determine the generated file names.
        main_id = artifact_id(quiz.quiz_id, "Q")
        answer_id = artifact_id(quiz.quiz_id, "A")

        output_base = os.path.join(output_dir, "odt", f"{gen_name}_{student_code}_attempt{attempt}")
        os.makedirs(output_base, exist_ok=True)

        quiz_date = quiz.date_taken or ""
        quiz_metadata = dict(metadata)
        quiz_metadata["quiz_date"] = quiz_date

        # Generate the main ODT and its answer key using the stored variable values.
        _main_files, _answer_files, _ = odt_gen.generate_quiz(
            definition=definition,
            template_path=gen_template_abs,
            output_path=os.path.join(output_base, "main.odt"),
            student_codes=[student_code],
            quiz_metadata=quiz_metadata,
            answer_key_template_path=answer_template_path,
            output_ids={student_code: main_id},
            answer_key_output_ids={student_code: answer_id},
            student_names={student_code: student_name},
            student_section_codes={student_code: section_code},
            start_question=start_question,
            attempts=1,
            fixed_values=fixed_values,
            return_values=True,
        )

        main_odt = os.path.join(output_base, f"{main_id}.odt")
        answer_odt = os.path.join(output_base, f"{answer_id}.odt")

        if not os.path.exists(main_odt):
            raise FileNotFoundError(f"Expected main ODT not created: {main_odt}")

        # Convert the student page to PDF without blank-page padding; the
        # replacement packet is printed single-sided.
        replacement_pdf = _convert_odt_to_pdf(main_odt, output_base, insert_blank_pages=False)

        # Stamp original physical page numbers on the replacement pages.
        # The ODT pages originally followed the MCQ pages with blank pages
        # inserted for duplex printing, so they occupied odd-numbered slots.
        mcq_pages = _mcq_page_count(course_folder, quiz.quiz_id)
        n_replacement_pages = len(PdfReader(replacement_pdf).pages)
        if mcq_pages > 0:
            # Each ODT page was followed by a blank page in the original packet,
            # so the physical page number for ODT page i is mcq_pages + 1 + 2*i.
            total_pages = mcq_pages + 2 * n_replacement_pages
            labels = [
                f'{mcq_pages + 1 + 2 * i}:{total_pages}'
                for i in range(n_replacement_pages)
            ]
            stamp_page_numbers_to_pdf(replacement_pdf, labels=labels)
        else:
            print(f'  Warning: could not determine MCQ page count for {quiz.quiz_id}; page numbers not stamped.')

        replacement_pdfs.append((attempt, replacement_pdf))

        # Regenerate the answer key PDF.
        if os.path.exists(answer_odt):
            answer_pdf = _convert_odt_to_pdf(answer_odt, answers_dir, insert_blank_pages=False)
            if overwrite_answers:
                # Search for an existing answer file under the module quiz tree.
                answer_basename = f"{answer_id}.pdf"
                existing_answer_pdf = None
                for root, _dirs, files in os.walk(quiz_folder):
                    if answer_basename in files:
                        existing_answer_pdf = os.path.join(root, answer_basename)
                        break
                if existing_answer_pdf and os.path.exists(existing_answer_pdf):
                    backup = existing_answer_pdf + ".orig"
                    if not os.path.exists(backup):
                        shutil.copy2(existing_answer_pdf, backup)
                    shutil.copy2(answer_pdf, existing_answer_pdf)
                    print(f"  Overwrote answer file: {existing_answer_pdf}")

    # Build the replacement packet(s), ordered by quiz_id within each file.
    if per_attempt:
        by_attempt: Dict[int, List[str]] = {}
        for attempt, path in replacement_pdfs:
            by_attempt.setdefault(attempt, []).append(path)
        packet_out = packet_dir
        for attempt in sorted(by_attempt):
            paths = sorted(by_attempt[attempt], key=os.path.basename)
            packet_pdf = os.path.join(
                packet_dir, f"attempt{attempt}_replacement_pages.pdf")
            _merge_pdfs(paths, packet_pdf)
            print(f"Replacement packet (attempt {attempt}): {packet_pdf}")
    else:
        paths = sorted((p for _a, p in replacement_pdfs), key=os.path.basename)
        packet_out = os.path.join(packet_dir, f"{gen_name}_replacement_pages.pdf")
        _merge_pdfs(paths, packet_out)
        print(f"Replacement packet: {packet_out}")
    print(f"Answer PDFs:        {answers_dir}")

    return packet_out, answers_dir


def main():
    parser = argparse.ArgumentParser(
        description="Regenerate printed OneUnknown/Quant ODT pages after a template correction."
    )
    parser.add_argument("--module", type=int, required=True,
                        help="Module number for the affected quizzes.")
    parser.add_argument("--template", type=str, required=True,
                        help="Base name of the template set used to SELECT quizzes "
                             "(i.e. the template recorded on the printed quiz, e.g. ODTquiz2b).")
    parser.add_argument("--use-template", type=str, default=None,
                        help="Base name of a different template set to GENERATE the "
                             "replacement pages with (template substitution).")
    parser.add_argument("--per-attempt", action="store_true",
                        help="Write one merged replacement PDF per attempt instead "
                             "of a single combined packet.")
    parser.add_argument("--course-folder", type=str, default=None,
                        help="Course folder (defaults to course_info.course_folder).")
    parser.add_argument("--start-question", type=int, default=None,
                        help="Question number to display as the first ODT question.")
    parser.add_argument("--overwrite-answers", action="store_true",
                        help="Replace existing answer-key PDFs in place (backs up originals).")
    parser.add_argument("--output-dir", type=str, default=None,
                        help="Directory for replacement outputs.")
    parser.add_argument("--limit", type=int, default=None,
                        help="Process only the first N matching quizzes (for testing).")
    args = parser.parse_args()

    packet, answers = regenerate_pages(
        module_number=args.module,
        template_name=args.template,
        course_folder=args.course_folder,
        overwrite_answers=args.overwrite_answers,
        start_question=args.start_question,
        output_dir=args.output_dir,
        limit=args.limit,
        use_template_name=args.use_template,
        per_attempt=args.per_attempt,
    )
    print("Done.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
