"""
audit_integrated_banks.py — read-only consistency audit of *_INT.txt files
========================================================================
For each integrated qbank file under NBIO140_2026, checks:

  1. IDs run <prefix>_1 .. <prefix>_N and N == header numQ
  2. Every block has Question/choices/Answer/Feedback/Context
  3. Answer letter + text matches the corresponding A-E choice
  4. The last "(Section x.y)"/"(Box x-y)" ref in Context matches Feedback
  5. Duplicate question stems
  6. Source cross-check: locates old-course component files for the same
     topic+bank and reports entries whose question/answer text does not
     appear in the latest source version (sign of a stale-version mix)

Usage:
    python audit_integrated_banks.py            # all modules
    python audit_integrated_banks.py 7 8 9      # specific modules
"""

import json
import re
import sys
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import integrate_Qbanks as iq

NEW_ROOT = Path.home() / "textProcessing/NBIO140_2026"
OLD_ROOT = Path.home() / "textProcessing/NBIO 140B"

_ID_LINE = re.compile(r"^([A-Za-z]{2,4})(\d+)_(\d+)\.\s*$")
_FNAME = re.compile(r"^M(\d+)_([A-Z]+)(\d+)_INT\.txt$")


def parse_blocks(body: str):
    """Yield (qid, dict of fields) for each question block."""
    blocks = []
    cur_id, cur = None, []
    for line in body.splitlines():
        if _ID_LINE.match(line):
            if cur_id:
                blocks.append((cur_id, cur))
            cur_id, cur = line.rstrip(".").strip(), []
        elif cur_id is not None:
            cur.append(line)
    if cur_id:
        blocks.append((cur_id, cur))
    out = []
    for qid, lines in blocks:
        f = {"stem": "", "choices": {}, "answer": "", "feedback": "",
             "context": "", "raw": lines}
        q_done = False
        for ln in lines:
            s = ln.strip()
            if s.startswith("Question:"):
                f["stem"] = s[9:].strip()
                q_done = True
            elif s.startswith("Answer:"):
                f["answer"] = s[7:].strip()
            elif s.startswith("Feedback:"):
                f["feedback"] = s[9:].strip()
            elif s.startswith("Context:"):
                f["context"] = s[8:].strip()
            elif q_done:
                cm = re.match(r"^([A-E])\.\s+(.*)$", s)
                if cm and not f["answer"]:
                    f["choices"][cm.group(1)] = cm.group(2).strip()
        out.append((qid, f))
    return out


def norm(t: str) -> str:
    return " ".join(t.split()).rstrip(".").lower()


def find_source_components(topic: str, bank: str):
    """Search old course for QBanks dirs containing files for topic+bank.

    Returns dict letter -> Path (latest dated file), or None.
    """
    found = {}
    for qdir in OLD_ROOT.glob("module*/*/QBanks"):
        dirs = iq._component_dirs(qdir)
        if not dirs:
            continue
        q_dir, a_dir, f_dir, c_dir = dirs
        # Any Questions file matching *_{TOPIC}Q{bank}_*?
        for letter, d in (("Q", q_dir), ("A", a_dir), ("F", f_dir), ("C", c_dir)):
            if not d:
                continue
            cands = []
            for f in d.iterdir():
                m = iq._FILE_RE.match(f.name)
                if not m or f.name.startswith("Overlap_"):
                    continue
                if (m.group("letter") == letter and m.group("bank") == bank
                        and m.group("prefix").lower().endswith(topic.lower())):
                    cands.append(f)
            if cands:
                cands.sort(key=iq._file_sort_key, reverse=True)
                key = (letter, str(qdir))
                if letter not in found or key not in found.get("_dirs", set()):
                    pass
                found.setdefault("_all", []).append((letter, qdir, cands[0]))
    if "_all" not in found:
        return None
    # Group by qbanks dir; pick the dir with the most recent Q file
    by_dir = defaultdict(dict)
    for letter, qdir, path in found["_all"]:
        by_dir[str(qdir)][letter] = path
    def dir_score(item):
        qf = item[1].get("Q")
        return iq._file_sort_key(qf) if qf else (None, 0)
    best = max(by_dir.items(), key=dir_score)[1]
    return best


def audit_file(path: Path):
    issues = []
    fm = _FNAME.match(path.name)
    if not fm:
        return [("file", "filename does not match M{mod}_{TOP}{bank}_INT.txt")]
    new_mod, topic, bank = fm.group(1), fm.group(2), fm.group(3)

    header, body = iq._parse_header(path.read_text(encoding="utf-8"))
    blocks = parse_blocks(body)
    n = len(blocks)

    # --- ID sequence / count -------------------------------------------
    nums = []
    prefix_seen = set()
    for qid, _ in blocks:
        m = re.match(r"^([A-Za-z]+)(\d+)_(\d+)$", qid)
        if m:
            prefix_seen.add(m.group(1) + m.group(2))
            nums.append(int(m.group(3)))
    if nums != list(range(1, n + 1)):
        issues.append(("ids", f"question IDs not sequential 1..{n}: "
                              f"{[q for q,_ in blocks][:8]}…"))
    if header:
        numq = header.get("numQ")
        if numq is not None and int(numq) != n:
            issues.append(("header", f"numQ={numq} but {n} blocks present"))
        qtop = header.get("qTop")
        diff = str(header.get("difficulty", ""))
        if prefix_seen and qtop and f"{qtop}{diff}" not in prefix_seen:
            issues.append(("header",
                           f"header qTop/difficulty → {qtop}{diff} but IDs use {prefix_seen}"))
    else:
        issues.append(("header", "no parseable JSON header"))

    # --- Per-block checks ----------------------------------------------
    stems = {}
    for qid, f in blocks:
        if not f["stem"]:
            issues.append((qid, "missing Question stem"))
        else:
            key = norm(f["stem"])
            if key in stems:
                issues.append((qid, f"duplicate stem of {stems[key]}"))
            stems[key] = qid
        if len(f["choices"]) < 2:
            issues.append((qid, f"only {len(f['choices'])} choices found"))

        a = f["answer"]
        am = re.match(r"^([A-E])\.\s*(.*)$", a)
        if not a:
            issues.append((qid, "missing Answer"))
        elif am and am.group(1) in f["choices"]:
            if norm(am.group(2)) != norm(f["choices"][am.group(1)]):
                issues.append((qid,
                    f"answer '{a[:60]}' != choice {am.group(1)} "
                    f"'{f['choices'][am.group(1)][:60]}'"))
        elif am:
            issues.append((qid, f"answer letter {am.group(1)} not among choices "
                                f"({''.join(sorted(f['choices']))})"))
        else:
            issues.append((qid, f"unverifiable answer format: {a[:60]!r}"))

        refs = re.findall(r"\((Section|Box)\s+([\d.\-]+)\)", f["context"])
        if refs and f["feedback"]:
            ref = f"{refs[-1][0]} {refs[-1][1]}"
            if norm(ref) != norm(f["feedback"]):
                issues.append((qid,
                    f"Feedback '{f['feedback']}' != context ref '{ref}'"))
        if not f["feedback"]:
            issues.append((qid, "missing Feedback"))
        if not f["context"]:
            issues.append((qid, "missing Context"))

    # --- Cross-check against old-course sources ------------------------
    src = find_source_components(topic, bank)
    if src is None:
        issues.append(("source", f"no old-course components found for "
                                 f"topic={topic} bank={bank}"))
    else:
        q_entries = iq._load_component(src.get("Q"))[1] if src.get("Q") else {}
        a_entries = iq._load_component(src.get("A"))[1] if src.get("A") else {}
        c_entries = iq._load_component(src.get("C"))[1] if src.get("C") else {}
        src_q_stems = {norm(v.splitlines()[0]) for v in q_entries.values() if v}
        src_a_texts = {norm(re.sub(r"^Correct Answer:\s*[A-E]\.\s*", "", v))
                       for v in a_entries.values()}
        src_c_texts = {norm(v) for v in c_entries.values()}
        q_miss = a_miss = c_miss = 0
        for qid, f in blocks:
            if src_q_stems and norm(f["stem"]) not in src_q_stems:
                q_miss += 1
            if src_a_texts:
                am = re.match(r"^[A-E]\.\s*(.*)$", f["answer"])
                if am and norm(am.group(1)) not in src_a_texts:
                    a_miss += 1
            if src_c_texts and norm(f["context"]) not in src_c_texts:
                c_miss += 1
        src_name = src.get("Q").parent.parent.parent.parent.name if src.get("Q") else "?"
        if q_miss or a_miss or c_miss:
            issues.append(("source",
                f"vs {src_name}: {q_miss} stems, {a_miss} answers, "
                f"{c_miss} contexts not found in latest source "
                f"({len(q_entries)}Q/{len(a_entries)}A/{len(c_entries)}C)"))
    return issues


def main():
    mods = [f"module{m}" for m in sys.argv[1:]] if len(sys.argv) > 1 else None
    files = sorted(NEW_ROOT.glob("module*/**/*_INT.txt"))
    if mods:
        files = [f for f in files if f.parent.parent.name in mods
                 or f.parent.parent.parent.name in mods]

    total_issues = 0
    for path in files:
        issues = audit_file(path)
        rel = path.relative_to(NEW_ROOT)
        if not issues:
            print(f"OK    {rel}")
        else:
            total_issues += len(issues)
            print(f"FLAG  {rel}")
            for tag, msg in issues:
                print(f"      [{tag}] {msg}")
    print(f"\n{len(files)} files checked, {total_issues} issue(s)")


if __name__ == "__main__":
    main()
