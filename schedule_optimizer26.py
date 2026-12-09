#!/usr/bin/env python3

import csv
import itertools
import re
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

INPUT_DIR = Path.home() / "Teaching/NBIO140_2026/admin/scheduling"
STUDENT_FILE = INPUT_DIR / "date_first.csv"
PROCTOR_FILE = INPUT_DIR / "proct.txt"
OUTPUT_FILE = INPUT_DIR / "top_20_quiz_times.txt"
DAY_CODES = {0: "M", 1: "T", 2: "W", 3: "Th", 4: "F", 5: "Sa", 6: "Su"}
DAY_ORDER = {day: number for number, day in DAY_CODES.items()}
FIRST_START = 9 * 60
LAST_START = 20 * 60
NUMBER_TO_REPORT = 20


@dataclass(frozen=True)
class Hour:
    day: str
    start: int
    available: frozenset[str]
    if_needed: frozenset[str]
    proctors: tuple[str, ...]

    @property
    def capable(self) -> frozenset[str]:
        return self.available | self.if_needed


def parse_clock(value: str) -> int:
    value = value.strip()
    for pattern in ("%H:%M", "%I:%M:%S %p", "%I:%M %p"):
        try:
            parsed = datetime.strptime(value, pattern)
            return parsed.hour * 60 + parsed.minute
        except ValueError:
            pass
    raise ValueError(f"Unsupported time: {value}")


def format_clock(minutes: int) -> str:
    return datetime.strptime(f"{minutes // 60:02d}:{minutes % 60:02d}", "%H:%M").strftime("%I:%M %p").lstrip("0")


def load_students() -> tuple[list[str], dict[tuple[str, int], dict[str, str]]]:
    schedule: dict[tuple[str, int], dict[str, str]] = {}
    with STUDENT_FILE.open(newline="", encoding="utf-8-sig") as source:
        reader = csv.reader(source)
        header = next(reader)
        students = [name.strip() for name in header[1:]]
        if not students or len(students) != len(set(students)):
            raise ValueError("Student names must be present and unique after trimming whitespace")
        for row_number, row in enumerate(reader, 2):
            if not row or not row[0].strip():
                continue
            try:
                stamp = datetime.strptime(row[0].strip(), "%m/%d/%Y, %I:%M:%S %p")
            except ValueError as error:
                raise ValueError(f"Invalid date/time on CSV row {row_number}: {row[0]}") from error
            values = row[1:] + [""] * max(0, len(students) - len(row[1:]))
            schedule[(DAY_CODES[stamp.weekday()], stamp.hour * 60 + stamp.minute)] = {
                student: value.strip().lower() for student, value in zip(students, values)
            }
    return students, schedule


def load_proctors() -> dict[str, list[tuple[str, int, int]]]:
    unavailable: dict[str, list[tuple[str, int, int]]] = {}
    entry_pattern = re.compile(r"^(M|T|W|Th|F):?\s+(\d{1,2}:\d{2})\s*-\s*(\d{1,2}:\d{2})$")
    with PROCTOR_FILE.open(encoding="utf-8-sig") as source:
        for line_number, line in enumerate(source, 1):
            if not line.strip():
                continue
            name_part, separator, ranges_part = line.partition(":")
            if not separator or not name_part.strip():
                raise ValueError(f"Invalid proctor line {line_number}: {line.rstrip()}")
            name = name_part.strip()
            unavailable[name] = []
            for entry in ranges_part.split(","):
                entry = entry.strip()
                if not entry:
                    continue
                match = entry_pattern.match(entry)
                if not match:
                    raise ValueError(f"Invalid unavailable range on proctor line {line_number}: {entry}")
                day, start, end = match.groups()
                unavailable[name].append((day, parse_clock(start), parse_clock(end)))
    return unavailable


def available_proctors(day: str, start: int, unavailable: dict[str, list[tuple[str, int, int]]]) -> tuple[str, ...]:
    end = start + 60
    return tuple(
        name for name, ranges in unavailable.items()
        if not any(block_day == day and start < block_end and block_start < end for block_day, block_start, block_end in ranges)
    )


def build_hours(students: list[str], schedule: dict[tuple[str, int], dict[str, str]],
                unavailable: dict[str, list[tuple[str, int, int]]]) -> list[Hour]:
    hours: list[Hour] = []
    for day in DAY_ORDER:
        for start in range(FIRST_START, LAST_START + 1, 15):
            proctors = available_proctors(day, start, unavailable)
            if not proctors:
                continue
            available: set[str] = set()
            if_needed: set[str] = set()
            rows = [schedule.get((day, start + offset), {}) for offset in (0, 15, 30, 45)]
            for student in students:
                statuses = [row.get(student, "") for row in rows]
                if all(status == "available" for status in statuses):
                    available.add(student)
                elif all(status in {"available", "if needed"} for status in statuses):
                    if_needed.add(student)
            hours.append(Hour(day, start, frozenset(available), frozenset(if_needed), proctors))
    return hours


def minimum_cover(hours: list[Hour], students: set[str]) -> list[Hour]:
    usable = [hour for hour in hours if hour.capable]
    coverable = set().union(*(hour.capable for hour in usable)) if usable else set()
    target = students & coverable
    if not target:
        return []

    for size in range(1, 4):
        best = None
        best_score = None
        for combination in itertools.combinations(usable, size):
            if target <= set().union(*(hour.capable for hour in combination)):
                score = (sum(len(hour.available) for hour in combination),
                         -sum(len(hour.if_needed) for hour in combination))
                if best_score is None or score > best_score:
                    best, best_score = combination, score
        if best is not None:
            return list(best)

    selected: list[Hour] = []
    uncovered = set(target)
    while uncovered:
        best = max(
            (hour for hour in usable if hour not in selected),
            key=lambda hour: (len(hour.capable & uncovered), len(hour.available & uncovered), len(hour.available)),
        )
        if not (best.capable & uncovered):
            break
        selected.append(best)
        uncovered -= best.capable
    return selected


def choose_top_hours(hours: list[Hour], students: set[str]) -> list[Hour]:
    selected = minimum_cover(hours, students)
    remaining = [hour for hour in hours if hour not in selected]
    remaining.sort(key=lambda hour: (-len(hour.capable), -len(hour.available), len(hour.if_needed),
                                     DAY_ORDER[hour.day], hour.start))
    return (selected + remaining)[:NUMBER_TO_REPORT]


def write_output(hours: list[Hour], students: list[str]) -> None:
    attendance_counts = {student: sum(student in hour.capable for hour in hours) for student in students}
    with OUTPUT_FILE.open("w", encoding="utf-8") as output:
        for hour in hours:
            end = hour.start + 60
            output.write(
                f"{hour.day} {format_clock(hour.start)}-{format_clock(end)}, "
                f"Available: {len(hour.available)}, If needed: {len(hour.if_needed)}, "
                f"Proctors: {', '.join(hour.proctors)}\n"
            )
        cannot_attend = [student for student in students if attendance_counts[student] == 0]
        only_one = [student for student in students if attendance_counts[student] == 1]
        output.write(f"\nStudents who cannot make any chosen time ({len(cannot_attend)}):\n")
        output.write(", ".join(cannot_attend) if cannot_attend else "None")
        output.write(f"\n\nStudents who can make only one chosen hour ({len(only_one)}):\n")
        output.write(", ".join(only_one) if only_one else "None")
        output.write("\n")


def main() -> None:
    students, schedule = load_students()
    unavailable = load_proctors()
    candidates = build_hours(students, schedule, unavailable)
    chosen = choose_top_hours(candidates, set(students))
    write_output(chosen, students)
    covered = set().union(*(hour.capable for hour in chosen)) if chosen else set()
    print(f"Wrote {len(chosen)} times for {len(students)} students to {OUTPUT_FILE}")
    print(f"Students covered by the chosen times: {len(covered)}/{len(students)}")


if __name__ == "__main__":
    main()
