"""Question-bank errata: questions voided after quizzes were printed.

The errata file lives in the course folder (qbank_errata.json). Each entry in
"voided" names a question by its stored question_id AND the start of its
question text, so a later reuse of the same ID for a different question is
never matched. A voided question counts as correct for every student and is
left out of the "incorrect questions" feedback.

{
  "voided": [
    {"date": "2026-11-13", "module": 1, "question_id": "RST0_40",
     "stem_prefix": "In a neuron with equal conductances",
     "reason": "No correct answer among the choices"}
  ],
  "changes": [
    {"date": "...", "bank": "module1/RST/M1_RST0_INT.txt", "action": "...", "note": "..."}
  ]
}
"""
import json
import logging
import re
from pathlib import Path
from typing import Dict, List, Optional

ERRATA_FILENAME = 'qbank_errata.json'

logger = logging.getLogger(__name__)
_cache: Dict[str, tuple] = {}


def _norm(text: str) -> str:
    return re.sub(r'\s+', ' ', text or '').strip().lower()


def errata_path(course_folder: Optional[str] = None) -> Optional[Path]:
    if course_folder is None:
        from database26 import create_db_engine, get_course_info
        course_folder = get_course_info(create_db_engine()).get('course_folder', '')
    return Path(course_folder) / ERRATA_FILENAME if course_folder else None


def load_voided(course_folder: Optional[str] = None) -> List[Dict]:
    path = errata_path(course_folder)
    if path is None or not path.is_file():
        return []
    mtime = path.stat().st_mtime
    cached = _cache.get(str(path))
    if cached and cached[0] == mtime:
        return cached[1]
    try:
        entries = json.loads(path.read_text(encoding='utf-8')).get('voided', [])
    except Exception as e:
        logger.warning(f'Could not read {path}: {e}')
        entries = []
    _cache[str(path)] = (mtime, entries)
    return entries


def is_voided(question: Dict, voided: Optional[List[Dict]] = None) -> bool:
    if voided is None:
        voided = load_voided()
    qid = question.get('question_id')
    text = _norm(question.get('question_text'))
    return any(
        entry.get('question_id') == qid and text.startswith(_norm(entry.get('stem_prefix')))
        for entry in voided
    )


def voided_question_numbers(questions: List[Dict]) -> set:
    voided = load_voided()
    if not voided:
        return set()
    return {int(q['question_number']) for q in questions if is_voided(q, voided)}
