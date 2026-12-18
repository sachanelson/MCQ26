"""Central artifact-layout logic for quiz/worksheet files.

Storage layout (post-migration):

    <course>/quizzes/<GROUP>/module<M>/<filetype>/<files>
    <course>/worksheets/<GROUP>/module<M>/<filetype>/<files>

where <GROUP> depends on the course-wide ``artifact_grouping`` setting
(Course Info panel):

- ``'section'``  -> ``section<N>`` (the student's section, 0 if none)
- ``'name'``     -> the student's Course Name with underscores, e.g. ``Lucia_Galindo``
- ``'range'``    -> one of up to 10 letter ranges computed from the enrolled
                    students' surnames (the second name token), split at letter
                    boundaries with roughly equal counts, e.g. ``G-K``

The legacy layout was ``module<M>/quizzes/section<S>/attempt<A>/<filetype>``.
Readers in this module are layout-agnostic: they locate files by walking both
the new ``<course>/quizzes`` tree and the legacy per-module trees, since file
names are unique per quiz ID.
"""
from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from database26 import (
    course_name_to_folder, get_all_students, get_course_info,
    student_course_name, student_name_sort_key,
)
from document_ids26 import parse_document_id

GROUPING_CHOICES = ('section', 'name', 'range')
NUM_LETTER_RANGES = 10


def get_grouping(engine) -> str:
    """The course's artifact grouping ('section', 'name' or 'range')."""
    grouping = (get_course_info(engine) or {}).get('artifact_grouping') or 'section'
    return grouping if grouping in GROUPING_CHOICES else 'section'


# ---------------------------------------------------------------------------
# Letter ranges
# ---------------------------------------------------------------------------

def _surname_letter(name: str) -> str:
    """First letter of the alphabetizing surname (the second name token)."""
    key = student_name_sort_key(name or '')
    second = key[0] if key else ''
    return second[0].upper() if second else '?'


def compute_letter_ranges(names: List[str], count: int = NUM_LETTER_RANGES) -> List[Tuple[str, str, str]]:
    """Divide the alphabet into contiguous ranges covering *names*.

    Returns up to *count* ``(label, first_letter, last_letter)`` tuples.  Split
    points fall at letter boundaries (no letter is divided between two ranges)
    while roughly equalizing the number of names per range.  Letters with no
    names are absorbed into the preceding range's span.
    """
    counts: Dict[str, int] = {}
    for name in names:
        letter = _surname_letter(name)
        counts[letter] = counts.get(letter, 0) + 1
    if not counts:
        return []
    letters = sorted(counts)
    total = sum(counts.values())
    n_ranges = min(count, len(letters))
    target = total / n_ranges

    ranges = []
    idx = 0
    while idx < len(letters):
        remaining_letters = len(letters) - idx
        remaining_slots = n_ranges - len(ranges)
        if remaining_letters <= remaining_slots:
            # each remaining letter its own range, then merge trailing small ones
            for letter in letters[idx:]:
                ranges.append([letter, letter])
            idx = len(letters)
            break
        # greedily add letters while staying close to target
        acc = 0
        start = idx
        while idx < len(letters):
            letter = letters[idx]
            remaining_slots = n_ranges - len(ranges)
            letters_left_after = len(letters) - idx - 1
            if acc > 0 and acc + counts[letter] > target * 1.5 and letters_left_after >= remaining_slots - 1:
                break
            acc += counts[letter]
            idx += 1
            letters_left_after = len(letters) - idx
            if acc >= target and letters_left_after >= (n_ranges - len(ranges) - 1):
                break
        ranges.append([letters[start], letters[idx - 1]])
    # merge any excess trailing single-letter ranges
    while len(ranges) > n_ranges:
        last = ranges.pop()
        ranges[-1][1] = last[1]
    out = []
    for first, last in ranges:
        label = first if first == last else f'{first}-{last}'
        out.append((label, first, last))
    return out


def letter_range_label(ranges: List[Tuple[str, str, str]], letter: str) -> str:
    """The label of the range containing *letter* (nearest if absent)."""
    if not ranges:
        return 'other'
    letter = (letter or '?').upper()
    for label, first, last in ranges:
        if first <= letter <= last:
            return label
    if letter < ranges[0][1]:
        return ranges[0][0]
    return ranges[-1][0]


# ---------------------------------------------------------------------------
# Group folder names
# ---------------------------------------------------------------------------

def group_folder_for_student(student, grouping: str, ranges=None) -> str:
    """The <GROUP> folder name for *student* under *grouping*.

    *student* needs ``name``, ``section_number`` and (for 'name') the
    ``course_name`` attribute handled by student_course_name.
    """
    if grouping == 'name':
        folder = course_name_to_folder(student_course_name(student))
        return folder or '_unnamed'
    if grouping == 'range':
        if ranges is None:
            raise ValueError('letter ranges required for range grouping')
        return letter_range_label(ranges, _surname_letter(getattr(student, 'name', '') or ''))
    section = getattr(student, 'section_number', None)
    return f'section{section if section is not None else 0}'


def compute_ranges_for_engine(engine) -> List[Tuple[str, str, str]]:
    """Letter ranges over all enrolled students' names."""
    names = [s.name or '' for s in get_all_students(engine, enrolled_only=False)]
    return compute_letter_ranges(names)


# ---------------------------------------------------------------------------
# Writers: where artifacts go
# ---------------------------------------------------------------------------

def quiz_module_dir(course_folder: str, group: str, module_number: int) -> Path:
    """<course>/quizzes/<group>/module<N> — root for one student's module artifacts."""
    return Path(course_folder) / 'quizzes' / group / f'module{module_number}'


def worksheet_module_dir(course_folder: str, group: str, module_number: int) -> Path:
    return Path(course_folder) / 'worksheets' / group / f'module{module_number}'


def artifact_dir(course_folder: str, kind: str, group: str, module_number: int, *subdirs: str) -> Path:
    """<course>/<kind>/<group>/module<N>[/subdirs...], created on demand by callers."""
    return Path(course_folder) / kind / group / f'module{module_number}' / Path(*subdirs) if subdirs else \
        Path(course_folder) / kind / group / f'module{module_number}'


# ---------------------------------------------------------------------------
# Readers: layout-agnostic lookup by file name
# ---------------------------------------------------------------------------

def find_artifact_file(course_folder: str, filename: str, module_number: Optional[int] = None) -> Optional[Path]:
    """Find *filename* anywhere in the new or legacy artifact trees.

    Searches ``<course>/quizzes`` first (new layout), then the legacy
    ``module<M>/quizzes`` tree (and ``module<M>/worksheets``-style roots are
    covered by the final whole-module walk when a module number is known).
    """
    course = Path(course_folder).expanduser()
    target_roots = []
    new_root = course / 'quizzes'
    if new_root.is_dir():
        if module_number is not None:
            # limit the walk to matching module dirs
            for group_dir in sorted(new_root.iterdir()):
                mod_dir = group_dir / f'module{module_number}'
                if mod_dir.is_dir():
                    target_roots.append(mod_dir)
        else:
            target_roots.append(new_root)
    if module_number is not None:
        legacy = course / f'module{module_number}'
        if legacy.is_dir():
            target_roots.append(legacy)
    else:
        target_roots.append(course)
    seen = set()
    for root in target_roots:
        if root in seen or not root.is_dir():
            continue
        seen.add(root)
        for dirpath, _dirs, files in os.walk(root):
            if filename in files:
                return Path(dirpath) / filename
    return None


def artifact_filename_candidates(quiz_id: str) -> Dict[str, str]:
    """Common artifact file names for a quiz ID."""
    return {
        'questions': f'{quiz_id}Q.pdf',
        'metadata': f'{quiz_id}QM.json',
        'answers_json': f'{quiz_id}AM.json',
        'mcq_answers': f'{quiz_id}A.pdf',
        'quant_answer': f'{quiz_id}_quant_answer.pdf',
    }


def module_number_for_document(document_id: str) -> Optional[int]:
    """Module number parsed from a quiz/worksheet ID, or None."""
    try:
        return parse_document_id(document_id).module_number
    except Exception:
        match = re.match(r'[A-Za-z]+(\d+)_', document_id or '')
        return int(match.group(1)) if match else None


# ---------------------------------------------------------------------------
# Indexed finder (caches the tree walk per course folder)
# ---------------------------------------------------------------------------

_index_cache: Dict[str, Tuple[float, Dict[str, Path]]] = {}


def _tree_index(course_folder: str) -> Dict[str, Path]:
    """Map file name -> path for every file under the artifact trees.

    Covers the new ``<course>/quizzes`` and ``<course>/worksheets`` roots and
    every legacy ``module<N>`` directory.  Cached per course folder; rebuilds
    when the newest directory modification time changes (cheap enough because
    only a handful of roots are stat-ed, and invalidated explicitly after
    writes via :func:`invalidate_index`).
    """
    course = Path(course_folder).expanduser()
    roots = [course / 'quizzes', course / 'worksheets']
    roots += sorted(course.glob('module*')) if course.is_dir() else []
    roots = [r for r in roots if r.is_dir()]
    stamp = 0.0
    for root in roots:
        try:
            stamp = max(stamp, root.stat().st_mtime)
        except OSError:
            pass
    key = str(course)
    cached = _index_cache.get(key)
    # mtime of roots alone is unreliable for deep changes, so entries also get
    # invalidated explicitly; the stamp is just a cheap extra safety net.
    if cached and cached[0] == stamp:
        return cached[1]
    index: Dict[str, Path] = {}
    for root in roots:
        for dirpath, _dirs, files in os.walk(root):
            for filename in files:
                index.setdefault(filename, Path(dirpath) / filename)
    _index_cache[key] = (stamp, index)
    return index


def invalidate_index(course_folder: str = None) -> None:
    """Drop cached indexes (after writing or moving artifacts)."""
    if course_folder is None:
        _index_cache.clear()
    else:
        _index_cache.pop(str(Path(course_folder).expanduser()), None)


def find_artifact(course_folder: str, filename: str) -> Optional[Path]:
    """Locate an artifact file by name in either the new or legacy layout."""
    return _tree_index(course_folder).get(filename)


def quiz_write_dir(course_folder: str, engine, student, module_number: int) -> str:
    """Directory for one student's module quiz artifacts when writing.

    ``<course>/quizzes/<group>/module<N>`` where <group> follows the course's
    artifact_grouping setting.  Created if missing.
    """
    grouping = get_grouping(engine)
    ranges = compute_ranges_for_engine(engine) if grouping == 'range' else None
    group = group_folder_for_student(student, grouping, ranges)
    folder = quiz_module_dir(course_folder, group, module_number)
    folder.mkdir(parents=True, exist_ok=True)
    return str(folder)


def packets_dir(course_folder: str, module_number: int) -> str:
    """Where merged print packets live: <course>/quizzes/_packets/module<N>."""
    return str(Path(course_folder) / 'quizzes' / '_packets' / f'module{module_number}')
