#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
erp-master-data-cleaner
=======================

A zero-dependency Python CLI that cleans, deduplicates and validates
master-data CSV files (materials, suppliers, customers, ...) BEFORE they are
imported into an ERP / MDM system.

What it does
------------
1. Normalises text (Unicode NFKC: full-width -> half-width, collapses spaces).
2. Normalises codes (strip spaces, upper-case) and units (alias map, e.g. 公斤/kg -> KG).
3. Flags missing required fields.
4. Detects duplicate codes (keeps the most complete row).
5. Detects duplicate and near-duplicate names (ignores spaces, punctuation and case).
6. Writes three files:
   - import_ready.csv : rows that can be imported as-is (normalised)
   - issues.csv       : one row per issue, with row number and suggestion
   - report.md        : human-readable summary for the data owner

Standard library only. Tested on Python 3.9+ (developed on 3.12, Windows).

Quick start
-----------
    python mdm_clean.py examples/dirty_materials.csv --out-dir out

Run tests
---------
    python -m unittest discover -s tests -v
"""

from __future__ import annotations

import argparse
import csv
import json
import re
import sys
import unicodedata
from collections import Counter, defaultdict
from difflib import SequenceMatcher
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

# Canonical unit -> accepted aliases (compared after NFKC + lower-casing)
DEFAULT_UNIT_ALIASES: Dict[str, Sequence[str]] = {
    "KG": ("公斤", "千克", "kg", "kgs", "kilogram", "kilograms"),
    "G": ("克", "g", "gram", "grams"),
    "PCS": ("个", "只", "件", "支", "块", "pcs", "pc", "ea", "each"),
    "M": ("米", "m", "meter", "metre"),
    "L": ("升", "公升", "l", "liter", "litre"),
    "BOX": ("箱", "box"),
    "ROLL": ("卷", "roll"),
    "DRUM": ("桶", "drum"),
    "SET": ("套", "set"),
    "UNIT": ("台", "unit"),
    "BOTTLE": ("瓶", "bottle"),
}

SEVERITY_ORDER = {"ERROR": 0, "WARN": 1, "INFO": 2}

ISSUE_SUGGESTIONS = {
    "missing_field": "Fill in the required value in the source system or exclude the row.",
    "duplicate_code": "Merge the duplicate rows and keep the most complete record.",
    "duplicate_name": "Review both rows; if they are the same item, merge them and keep one code.",
    "similar_name": "Check for a typo or an alternate spelling before importing.",
    "unit_normalized": "No action needed; the unit was normalised to the canonical value.",
}


# --------------------------------------------------------------------------
# Normalisation helpers
# --------------------------------------------------------------------------
def normalize_text(value: object) -> str:
    """NFKC-normalise, strip zero-width characters and collapse whitespace."""
    if value is None:
        return ""
    text = unicodedata.normalize("NFKC", str(value))
    text = text.replace("\u200b", "").replace("\ufeff", "")
    text = re.sub(r"\s+", " ", text).strip()
    return text


def normalize_code(value: object) -> str:
    """Codes are compared without spaces and in upper case."""
    return re.sub(r"\s+", "", normalize_text(value)).upper()


_NAME_NOISE = re.compile(r"[\s\-_/\\.,;:*'\"()\[\]{}，。；：、（）【】]+")


def name_key(value: object) -> str:
    """Key used to compare names: ignore case, spaces and punctuation."""
    return _NAME_NOISE.sub("", normalize_text(value).lower())


def build_unit_aliases(extra: Optional[Dict[str, str]] = None) -> Dict[str, str]:
    """Return a lowercase alias -> canonical unit map."""
    mapping: Dict[str, str] = {}
    for canonical, aliases in DEFAULT_UNIT_ALIASES.items():
        mapping[canonical.lower()] = canonical
        for alias in aliases:
            mapping[normalize_text(alias).lower()] = canonical
    if extra:
        for alias, canonical in extra.items():
            mapping[normalize_text(alias).lower()] = normalize_text(canonical).upper()
    return mapping


def normalize_unit(value: object, aliases: Dict[str, str]) -> str:
    raw = normalize_text(value)
    if not raw:
        return ""
    return aliases.get(raw.lower(), raw.upper())


def _similarity(a: str, b: str) -> float:
    if not a or not b:
        return 0.0
    return SequenceMatcher(None, a, b).ratio()


# --------------------------------------------------------------------------
# Reading input
# --------------------------------------------------------------------------
def read_csv(path: Path) -> Tuple[List[str], List[Dict[str, str]]]:
    """Read a CSV file as UTF-8 (with or without BOM), falling back to GB18030."""
    last_error: Optional[Exception] = None
    for encoding in ("utf-8-sig", "gb18030"):
        try:
            with path.open("r", encoding=encoding, newline="") as handle:
                reader = csv.DictReader(handle)
                if not reader.fieldnames:
                    raise ValueError("CSV has no header row")
                columns = [normalize_text(c) for c in reader.fieldnames]
                rows: List[Dict[str, str]] = []
                for raw in reader:
                    row: Dict[str, str] = {}
                    for original, cleaned in zip(reader.fieldnames, columns):
                        row[cleaned] = raw.get(original, "") or ""
                    rows.append(row)
                return columns, rows
        except UnicodeDecodeError as exc:  # try the next encoding
            last_error = exc
            continue
    raise ValueError(f"Could not decode {path}: {last_error}")


def write_csv(path: Path, columns: Sequence[str], rows: Iterable[Dict[str, str]]) -> None:
    # utf-8-sig so that Excel opens Chinese text correctly on Windows.
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(columns), extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            writer.writerow(row)


# --------------------------------------------------------------------------
# Core cleaning logic
# --------------------------------------------------------------------------
def clean_rows(
    columns: Sequence[str],
    rows: Sequence[Dict[str, str]],
    *,
    code_col: str = "code",
    name_col: str = "name",
    unit_col: str = "unit",
    required: Sequence[str] = ("code", "name", "unit"),
    unit_aliases: Optional[Dict[str, str]] = None,
    similarity: float = 0.85,
) -> Tuple[List[Dict[str, str]], List[Dict[str, str]], Dict[str, object]]:
    """Clean rows and return (ready_rows, issues, summary)."""
    if unit_aliases is None:
        unit_aliases = build_unit_aliases()

    for column in (code_col, name_col, unit_col, *required):
        if column and column not in columns:
            raise ValueError(f"Column {column!r} is not in the CSV header: {columns}")

    records: List[Dict[str, object]] = []
    issues: List[Dict[str, str]] = []

    def add_issue(rec: Dict[str, object], field: str, issue: str, severity: str,
                  detail: str, suggestion: Optional[str] = None) -> None:
        rec["blocking"] = bool(rec["blocking"]) or severity in ("ERROR", "WARN")
        issues.append({
            "row": str(rec["_row"]),
            "code": str(rec["norm"].get(code_col, "")),
            "name": str(rec["norm"].get(name_col, "")),
            "field": field,
            "issue": issue,
            "severity": severity,
            "detail": detail,
            "suggestion": suggestion or ISSUE_SUGGESTIONS.get(issue, ""),
        })

    for index, raw in enumerate(rows, start=2):  # header is line 1
        norm = {c: normalize_text(raw.get(c, "")) for c in columns}
        norm[code_col] = normalize_code(raw.get(code_col, ""))
        if unit_col:
            raw_unit = normalize_text(raw.get(unit_col, ""))
            norm[unit_col] = normalize_unit(raw_unit, unit_aliases)
        rec: Dict[str, object] = {
            "_row": index,
            "norm": norm,
            "name_key": name_key(norm.get(name_col, "")),
            "score": sum(1 for c in columns if norm.get(c, "")),
            "blocking": False,
        }
        records.append(rec)

        # 1) Required fields
        for column in required:
            if not norm.get(column, ""):
                add_issue(rec, column, "missing_field", "ERROR",
                          f"Required field {column!r} is empty")
        # 2) Unit normalisation note (non-blocking)
        if unit_col:
            raw_unit = normalize_text(raw.get(unit_col, ""))
            if raw_unit and norm[unit_col] != raw_unit:
                add_issue(rec, unit_col, "unit_normalized", "INFO",
                          f"{raw_unit!r} -> {norm[unit_col]!r}")

    def keep_order(group: Sequence[Dict[str, object]]) -> List[Dict[str, object]]:
        # Prefer rows without blocking errors, then the most complete, then the earliest.
        return sorted(group, key=lambda r: (bool(r["blocking"]), -int(r["score"]), int(r["_row"])))

    # 3) Duplicate codes
    by_code: Dict[str, List[Dict[str, object]]] = defaultdict(list)
    for rec in records:
        code = str(rec["norm"].get(code_col, ""))
        if code:
            by_code[code].append(rec)
    duplicate_code_groups: List[Tuple[str, List[int]]] = []
    for code, group in sorted(by_code.items()):
        if len(group) < 2:
            continue
        ordered = keep_order(group)
        keeper = ordered[0]
        duplicate_code_groups.append((code, sorted(int(r["_row"]) for r in group)))
        for rec in ordered[1:]:
            add_issue(rec, code_col, "duplicate_code", "ERROR",
                      f"Code {code!r} also appears on row {keeper['_row']}; this row is not the keeper")

    # 4) Duplicate names (exact after normalisation)
    by_name: Dict[str, List[Dict[str, object]]] = defaultdict(list)
    for rec in records:
        if rec["name_key"]:
            by_name[str(rec["name_key"])].append(rec)
    duplicate_name_groups: List[Tuple[str, List[int]]] = []
    duplicate_name_rows: set = set()
    for key, group in sorted(by_name.items()):
        if len(group) < 2:
            continue
        ordered = keep_order(group)
        keeper = ordered[0]
        duplicate_name_groups.append((key, sorted(int(r["_row"]) for r in group)))
        for rec in ordered[1:]:
            add_issue(rec, name_col, "duplicate_name", "WARN",
                      f"Name matches row {keeper['_row']} after normalisation")
            duplicate_name_rows.add(int(rec["_row"]))

    # 5) Near-duplicate names (typos / spelling variants) among unique name keys
    representatives: Dict[str, Dict[str, object]] = {}
    for rec in records:
        key = str(rec["name_key"])
        if not key:
            continue
        current = representatives.get(key)
        if current is None or (-int(rec["score"]), int(rec["_row"])) < (-int(current["score"]), int(current["_row"])):
            representatives[key] = rec
    keys = sorted(representatives)
    near_duplicate_pairs: List[Tuple[int, int, float]] = []
    already_similar: set = set()
    for i, key_a in enumerate(keys):
        for key_b in keys[i + 1:]:
            if _similarity(key_a, key_b) < similarity:
                continue
            rec_a, rec_b = representatives[key_a], representatives[key_b]
            ordered = keep_order([rec_a, rec_b])
            keeper, flagged = ordered[0], ordered[1]
            if int(flagged["_row"]) in duplicate_name_rows or int(flagged["_row"]) in already_similar:
                continue
            ratio = _similarity(key_a, key_b)
            near_duplicate_pairs.append((int(keeper["_row"]), int(flagged["_row"]), round(ratio, 3)))
            already_similar.add(int(flagged["_row"]))
            add_issue(flagged, name_col, "similar_name", "WARN",
                      f"Similar to row {keeper['_row']} (similarity {ratio:.0%})")

    # 6) Rows ready to import = no ERROR/WARN
    ready = [rec for rec in records if not rec["blocking"]]
    ready_rows = [dict(rec["norm"]) for rec in ready]  # type: ignore[arg-type]
    ready_rows.sort(key=lambda r: r.get(code_col, ""))

    issues.sort(key=lambda i: (int(i["row"]), SEVERITY_ORDER.get(i["severity"], 9), i["issue"]))

    issue_counts = Counter(i["issue"] for i in issues)
    summary: Dict[str, object] = {
        "total_rows": len(records),
        "ready_rows": len(ready_rows),
        "blocked_rows": len(records) - len(ready_rows),
        "error_rows": len({int(i["row"]) for i in issues if i["severity"] == "ERROR"}),
        "warning_rows": len({int(i["row"]) for i in issues if i["severity"] == "WARN"}),
        "issue_counts": dict(sorted(issue_counts.items())),
        "duplicate_code_groups": duplicate_code_groups,
        "duplicate_name_groups": duplicate_name_groups,
        "near_duplicate_pairs": near_duplicate_pairs,
        "required": list(required),
        "columns": list(columns),
    }
    return ready_rows, issues, summary


# --------------------------------------------------------------------------
# Reports
# --------------------------------------------------------------------------
def render_report(input_path: Path, summary: Dict[str, object]) -> str:
    total = int(summary["total_rows"])
    ready = int(summary["ready_rows"])
    blocked = int(summary["blocked_rows"])
    counts: Dict[str, int] = summary["issue_counts"]  # type: ignore[assignment]

    def table_rows(mapping: Dict[str, object], header_a: str = "Metric", header_b: str = "Value") -> List[str]:
        return [f"| {header_a} | {header_b} |", "| --- | --- |"] + [
            f"| {k} | {v} |" for k, v in mapping.items()
        ]

    lines: List[str] = []
    lines.append("# ERP Master Data Cleanup Report")
    lines.append("")
    lines.append(f"- Source file: `{input_path.name}`")
    lines.append(f"- Rows scanned: **{total}**")
    lines.append(f"- Ready to import: **{ready}**")
    lines.append(f"- Blocked / needs review: **{blocked}**")
    lines.append("- **Verdict**: " + (
        "READY — no blocking issues found." if blocked == 0
        else f"NEEDS REVIEW — fix {blocked} row(s) before importing."
    ))
    lines.append("")
    lines.append("## Issues by type")
    lines.append("")
    lines.append("| Issue | Count |")
    lines.append("| --- | ---: |")
    for name in ("missing_field", "duplicate_code", "duplicate_name", "similar_name", "unit_normalized"):
        lines.append(f"| {name} | {counts.get(name, 0)} |")
    lines.append("")

    dup_codes = summary["duplicate_code_groups"]  # type: ignore[assignment]
    lines.append("## Duplicate codes")
    lines.append("")
    if dup_codes:
        for code, rows in dup_codes:  # type: ignore[misc]
            lines.append(f"- `{code}` — rows {', '.join(str(r) for r in rows)}")
    else:
        lines.append("- None")
    lines.append("")

    dup_names = summary["duplicate_name_groups"]  # type: ignore[assignment]
    lines.append("## Duplicate names (after normalisation)")
    lines.append("")
    if dup_names:
        for key, rows in dup_names:  # type: ignore[misc]
            lines.append(f"- `{key}` — rows {', '.join(str(r) for r in rows)}")
    else:
        lines.append("- None")
    lines.append("")

    near_pairs = summary["near_duplicate_pairs"]  # type: ignore[assignment]
    lines.append("## Near-duplicate names")
    lines.append("")
    if near_pairs:
        for keeper, flagged, ratio in near_pairs:  # type: ignore[misc]
            lines.append(f"- row {flagged} looks similar to row {keeper} (similarity {ratio:.0%})")
    else:
        lines.append("- None")
    lines.append("")

    lines.append("## Files")
    lines.append("")
    lines.append("- `import_ready.csv` — normalised rows with no ERROR/WARN issues")
    lines.append("- `issues.csv` — every issue with row number, severity and suggestion")
    lines.append("- `report.md` — this report")
    lines.append("")
    lines.append("> Rule of thumb: fix all ERROR rows first (missing fields / duplicate codes),")
    lines.append("> then review WARN rows (duplicate or similar names) with the business owner.")
    lines.append("")
    return "\n".join(lines)


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Clean and validate ERP master-data CSV files before import.",
    )
    parser.add_argument("input", type=Path, help="Input CSV file (UTF-8 or GB18030)")
    parser.add_argument("--out-dir", type=Path, default=Path("out"), help="Output directory (default: out)")
    parser.add_argument("--code-col", default="code", help="Code column name (default: code)")
    parser.add_argument("--name-col", default="name", help="Name column name (default: name)")
    parser.add_argument("--unit-col", default="unit", help="Unit column name (default: unit)")
    parser.add_argument("--required", default="code,name,unit", help="Comma-separated required columns")
    parser.add_argument("--unit-map", type=Path, help="Optional JSON file: {alias: CANONICAL_UNIT}")
    parser.add_argument("--similarity", type=float, default=0.85,
                        help="Minimum name similarity (0-1) to flag a near duplicate (default: 0.85)")
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    args = build_parser().parse_args(argv)
    if not args.input.exists():
        print(f"Input file not found: {args.input}", file=sys.stderr)
        return 2
    if not 0.0 <= args.similarity <= 1.0:
        print("--similarity must be between 0 and 1", file=sys.stderr)
        return 2

    extra_aliases: Optional[Dict[str, str]] = None
    if args.unit_map:
        extra_aliases = json.loads(args.unit_map.read_text(encoding="utf-8"))
    aliases = build_unit_aliases(extra_aliases)

    columns, rows = read_csv(args.input)
    required = [c.strip() for c in args.required.split(",") if c.strip()]
    ready_rows, issues, summary = clean_rows(
        columns,
        rows,
        code_col=args.code_col,
        name_col=args.name_col,
        unit_col=args.unit_col,
        required=required,
        unit_aliases=aliases,
        similarity=args.similarity,
    )

    args.out_dir.mkdir(parents=True, exist_ok=True)
    write_csv(args.out_dir / "import_ready.csv", columns, ready_rows)
    issue_columns = ["row", "code", "name", "field", "issue", "severity", "detail", "suggestion"]
    write_csv(args.out_dir / "issues.csv", issue_columns, issues)
    (args.out_dir / "report.md").write_text(render_report(args.input, summary), encoding="utf-8")

    print(f"Rows scanned : {summary['total_rows']}")
    print(f"Ready        : {summary['ready_rows']}")
    print(f"Needs review : {summary['blocked_rows']}")
    print(f"Issues       : {dict(summary['issue_counts'])}")  # type: ignore[arg-type]
    print(f"Outputs      : {args.out_dir / 'import_ready.csv'}, {args.out_dir / 'issues.csv'}, {args.out_dir / 'report.md'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
