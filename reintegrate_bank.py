"""
reintegrate_bank.py — regenerate an integrated *_INT.txt from latest source components
====================================================================================
Regenerates an integrated qbank file in the new course from the latest-dated
component files (Questions/Answers/Feedback/Context) in an old-course QBanks
directory. Preserves the existing file's header (module number etc.), updating
only numQ/qIDstrt/qIDend/timestamp. Backs up the old file to <name>.bak first.

Usage:
    python reintegrate_bank.py \
        --src-topic-dir "~/textProcessing/NBIO 140B/module11/GEN" \
        --src-prefix M11_GEN --bank 0 \
        --dst "~/textProcessing/NBIO140_2026/module9/GEN/M9_GEN0_INT.txt"

    --dry-run   verify only, don't write
"""

import argparse
import json
import re
import shutil
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import integrate_Qbanks as iq


def verify(text: str):
    problems = []
    _, body = iq._parse_header(text)
    blocks, cur, lines = [], None, []
    for line in body.splitlines():
        m = iq._ID_PREFIX_RE.match(line)
        if m:
            if cur:
                blocks.append((cur, lines))
            cur, lines = line[: m.end()].rstrip(". ").strip(), []
        elif cur:
            lines.append(line)
    if cur:
        blocks.append((cur, lines))

    for qid, blines in blocks:
        choices, answer, feedback, context = {}, "", "", ""
        for line in blines:
            cm = re.match(r"^([A-E])\.\s+(.*)$", line)
            if cm:
                choices[cm.group(1)] = cm.group(2).strip()
            elif line.startswith("Answer:"):
                answer = line[7:].strip()
            elif line.startswith("Feedback:"):
                feedback = line[9:].strip()
            elif line.startswith("Context:"):
                context = line[8:].strip()
        am = re.match(r"^([A-E])\.\s*(.*)$", answer)
        if not answer:
            problems.append(f"{qid}: missing Answer")
        elif not am:
            problems.append(f"{qid}: answer has no letter prefix: {answer[:60]!r}")
        elif am.group(1) not in choices:
            problems.append(f"{qid}: answer letter {am.group(1)} not among choices")
        else:
            a_txt = " ".join(am.group(2).split()).rstrip(".")
            c_txt = " ".join(choices[am.group(1)].split()).rstrip(".")
            if a_txt.lower() != c_txt.lower():
                problems.append(
                    f"{qid}: answer {a_txt[:70]!r} != choice {am.group(1)} {c_txt[:70]!r}"
                )
        refs = re.findall(r"\((Section|Box)\s+([\d.\-]+)\)", context)
        if refs and feedback:
            ref = f"{refs[-1][0]} {refs[-1][1]}"
            if feedback.lower() != ref.lower():
                problems.append(f"{qid}: Feedback {feedback!r} != context ref {ref!r}")
    return problems, len(blocks)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--src-topic-dir", required=True, type=Path)
    ap.add_argument("--src-prefix", required=True)
    ap.add_argument("--bank", required=True)
    ap.add_argument("--dst", required=True, type=Path)
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    qbanks = iq._find_qbanks_dir(args.src_topic_dir)
    if qbanks is None:
        sys.exit(f"No QBanks dir under {args.src_topic_dir}")
    dirs = iq._component_dirs(qbanks)
    if dirs is None:
        sys.exit(f"No component dirs in {qbanks}")
    q_dir, a_dir, f_dir, c_dir = dirs

    for letter, d in (("Q", q_dir), ("A", a_dir), ("F", f_dir), ("C", c_dir)):
        f = iq._find_file(d, args.src_prefix, letter, args.bank) if d else None
        print(f"  {letter}: {f.name if f else 'MISSING'}")

    integrated = iq.integrate_bank(q_dir, a_dir, f_dir, c_dir, args.src_prefix, args.bank)
    if integrated is None:
        sys.exit("integrate_bank failed")
    src_header, body = iq._parse_header(integrated)

    old_header, _ = iq._parse_header(args.dst.read_text(encoding="utf-8"))
    header = dict(old_header) if old_header else dict(src_header or {})
    n_q = len(iq._parse_entries(body))
    # Derive topic+bank for the new file's IDs from dst filename (M{N}_{TOP}{bank})
    m = re.match(r"^M\d+_([A-Z]+)(\d+)_INT", args.dst.name)
    new_qtop = m.group(1) if m else header.get("qTop", "Q")
    new_bank = m.group(2) if m else args.bank
    header["numQ"] = n_q
    header["qIDstrt"] = f"{new_qtop}{new_bank}_1"
    header["qIDend"] = f"{new_qtop}{new_bank}_{n_q}"
    header["integrated"] = True
    header["timestamp"] = datetime.now().isoformat()

    out_lines = ["# " + json.dumps(header, indent=3).replace("\n", "\n# "), "", body]
    out_text = "\n".join(out_lines) + "\n"

    if not args.dry_run:
        backup = args.dst.with_name(args.dst.name + ".bak")
        shutil.copy2(args.dst, backup)
        args.dst.write_text(out_text, encoding="utf-8")
        print(f"\nBacked up old file to {backup.name}")
        print(f"Wrote {args.dst}")

    problems, n = verify(out_text)
    print(f"\nVerification: {n} questions, {len(problems)} problem(s)")
    for p in problems:
        print(f"  - {p}")


if __name__ == "__main__":
    main()
