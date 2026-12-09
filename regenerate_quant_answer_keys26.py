"""Regenerate separate Quant answer-key PDFs from stored quiz values."""
import argparse
import json
import os
import tempfile
from pathlib import Path

from sqlalchemy.orm import Session

from database26 import (
    Quiz, create_db_engine, get_course_info, get_quiz_questions, get_student_by_id,
    update_quiz_odt_info,
)
from OneUn import (
    OneUnODTGenerator, ProblemDefinition, answer_template_total_points,
    load_problem_definition,
)
from regenerate_odt_pages26 import _answer_template_path, _convert_odt_to_pdf, _definition_path


def quant_answer_path(
    course_folder: str, module_number: int, quiz_id: str, section_number: int,
) -> Path:
    return (
        Path(course_folder) / f'module{module_number}' / 'quizzes'
        / f'section{section_number}' / f'attempt{int(quiz_id.split("_")[-1])}'
        / 'answers' / 'QUANT' / f'{quiz_id}_quant_answer.pdf'
    )


def regenerate_quant_answer_keys(
    engine, course_folder: str, module_number: int = None,
    quiz_ids=None, execute: bool = False, limit: int = None, force: bool = False,
):
    quiz_ids = set(quiz_ids or [])
    with Session(engine) as session:
        query = session.query(Quiz).filter(Quiz.has_odt.is_(True))
        if module_number is not None:
            query = query.filter_by(module_number=module_number)
        if quiz_ids:
            query = query.filter(Quiz.quiz_id.in_(quiz_ids))
        quizzes = query.order_by(Quiz.module_number, Quiz.quiz_id).all()
        if limit is not None:
            quizzes = quizzes[:limit]
        quiz_data = [{
            'id': quiz.id,
            'quiz_id': quiz.quiz_id,
            'module_number': quiz.module_number,
            'date_taken': quiz.date_taken or '',
            'template_path': quiz.odt_template_path or '',
            'values': quiz.odt_variable_values_json or '{}',
            'student_id': quiz.student_id,
        } for quiz in quizzes]

    report = {'planned': [], 'generated': [], 'existing': [], 'skipped': []}
    generator = OneUnODTGenerator()
    course_info = get_course_info(engine)
    for data in quiz_data:
        try:
            student = get_student_by_id(engine, data['student_id'])
            if student is None:
                raise ValueError('student record not found')
            if student.section_number is None:
                raise ValueError('student has no section')
            template_path = data['template_path']
            answer_template = _answer_template_path(template_path)
            definition_path = _definition_path(template_path)
            if not os.path.isfile(template_path):
                raise FileNotFoundError(f'Quant template not found: {template_path}')
            if not os.path.isfile(answer_template):
                raise FileNotFoundError(f'Quant answer template not found: {answer_template}')
            quant_total_points = answer_template_total_points(answer_template)
            destination = quant_answer_path(
                course_folder, data['module_number'], data['quiz_id'], student.section_number,
            )
            report['planned'].append(str(destination))
            if not execute:
                continue
            if destination.is_file() and not force:
                update_quiz_odt_info(
                    engine, data['quiz_id'], quant_total_points=quant_total_points,
                )
                report['existing'].append(str(destination))
                continue
            definition = (
                load_problem_definition(definition_path) if os.path.isfile(definition_path)
                else ProblemDefinition(equations=[], variables={}, constants={})
            )
            try:
                fixed_values = json.loads(data['values'])
            except json.JSONDecodeError as error:
                raise ValueError(f'invalid stored Quant values: {error}') from error
            if not isinstance(fixed_values, dict) or not fixed_values:
                raise ValueError('stored Quant values are missing')
            destination.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory() as temp_dir:
                output_id = f"{data['quiz_id']}_quant_answer"
                _, answer_files, _ = generator.generate_quiz(
                    definition=definition,
                    template_path=template_path,
                    output_path=os.path.join(temp_dir, 'quant.odt'),
                    student_codes=[student.student_code],
                    quiz_metadata={
                        'doc_type': 'Quiz',
                        'module_number': data['module_number'],
                        'course': course_info.get('course', ''),
                        'instructors': course_info.get('instructors', ''),
                        'quiz_date': data['date_taken'],
                    },
                    answer_key_template_path=answer_template,
                    output_ids={student.student_code: f"{data['quiz_id']}_quant"},
                    answer_key_output_ids={student.student_code: output_id},
                    student_names={student.student_code: student.name or student.student_code},
                    student_section_codes={student.student_code: str(student.section_number)},
                    start_question=len(get_quiz_questions(engine, data['quiz_id'])) + 1,
                    attempts=1,
                    fixed_values=fixed_values,
                    return_values=True,
                )
                if not answer_files:
                    raise ValueError('Quant answer key was not generated')
                generated_pdf = _convert_odt_to_pdf(answer_files[0], temp_dir, insert_blank_pages=False)
                os.replace(generated_pdf, destination)
            update_quiz_odt_info(
                engine, data['quiz_id'], quant_total_points=quant_total_points,
            )
            report['generated'].append(str(destination))
        except Exception as error:
            message = f"{data['quiz_id']}: {error}"
            report['skipped'].append(message)
            print(f'[SKIP] {message}')
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--module', type=int)
    parser.add_argument('--quiz-id', action='append', default=[])
    parser.add_argument('--course-folder')
    parser.add_argument('--limit', type=int)
    parser.add_argument('--execute', action='store_true')
    parser.add_argument('--force', action='store_true')
    args = parser.parse_args()
    engine = create_db_engine()
    course_folder = args.course_folder or get_course_info(engine).get('course_folder', '')
    report = regenerate_quant_answer_keys(
        engine, course_folder, module_number=args.module,
        quiz_ids=args.quiz_id, execute=args.execute, limit=args.limit, force=args.force,
    )
    if not args.execute:
        print(f"Would generate {len(report['planned'])} Quant answer key(s).")
        print('No files were changed. Run again with --execute after correcting the templates.')
    else:
        print(f"Generated: {len(report['generated'])}")
        print(f"Already existed: {len(report['existing'])}")
        print(f"Skipped: {len(report['skipped'])}")
        if report['skipped']:
            print('Skipped quizzes:')
            for message in report['skipped']:
                print(f'  {message}')


if __name__ == '__main__':
    main()
