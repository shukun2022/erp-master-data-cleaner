# ERP Master Data Cleaner

**A zero-dependency Python CLI that cleans, deduplicates and validates master-data CSV files before an ERP / MDM import.**

Dirty spreadsheets are the #1 reason ERP imports get rejected or create duplicate items. This tool turns a messy material-master export into an audit-ready package:

- `import_ready.csv` — normalised rows that are safe to import
- `issues.csv` — one row per problem, with the original CSV line number and a suggested fix
- `report.md` — a one-page report the business owner can read

No pandas, no pip install — **Python standard library only**.

---

## The problem

Typical master-data CSV before an ERP import:

| Problem | Example |
| --- | --- |
| Duplicate codes with different casing / spaces | `m-001 ` vs `M-001` |
| Duplicate names with different spacing | `轴承 6204` vs `轴承  6204` |
| Typos in names | `不锈钢球阀 DN25` vs `不锈钢球伐 DN25` |
| Mixed unit spellings | `公斤`, `kg`, `KG`, `个`, `件`, `PCS` |
| Missing required fields | empty `unit` or empty `code` |
| Full-width characters from Excel | `Ｍ－０２１`, `20＊2.5` |

Import that file as-is and you get rejected rows, duplicate material cards, and weeks of cleanup.

## What it does

1. **Normalises text** — Unicode NFKC (full-width → half-width), collapses whitespace, removes zero-width characters.
2. **Normalises codes** — removes spaces and upper-cases (configurable column name).
3. **Normalises units** — alias map, e.g. `公斤` / `千克` / `kg` → `KG`, `个` / `只` / `件` → `PCS`. Extendable with a JSON file.
4. **Checks required fields** — missing `code`, `name`, `unit` (configurable) become `ERROR`.
5. **Detects duplicate codes** — keeps the most complete row, flags the rest as `ERROR`.
6. **Detects duplicate names** — ignores case, spaces and punctuation; keeps the most complete row, flags the rest as `WARN`.
7. **Detects near-duplicate names** — typo / spelling variants using `difflib.SequenceMatcher` (default threshold `0.85`, adjustable with `--similarity`), flagged as `WARN`.
8. **Writes an import package** — `import_ready.csv`, `issues.csv`, `report.md`, and a console summary.

## Quick start

Requires Python 3.9+. No dependencies.

```bash
python mdm_clean.py examples/dirty_materials.csv --out-dir out
```

Output on the bundled sample (22 rows of synthetic dirty material data):

```text
Rows scanned : 22
Ready        : 11
Needs review : 11
Issues       : {'duplicate_code': 1, 'duplicate_name': 9, 'missing_field': 2, 'similar_name': 1, 'unit_normalized': 19}
Outputs      : out/import_ready.csv, out/issues.csv, out/report.md
```

`out/report.md` excerpt:

```markdown
# ERP Master Data Cleanup Report

- Source file: `dirty_materials.csv`
- Rows scanned: **22**
- Ready to import: **11**
- Blocked / needs review: **11**
- **Verdict**: NEEDS REVIEW — fix 11 row(s) before importing.

## Duplicate codes
- `M-001` — rows 2, 3

## Duplicate names (after normalisation)
- `六角螺栓m8` — rows 2, 3
- `轴承6204` — rows 4, 5
...
## Near-duplicate names
- row 10 looks similar to row 9 (similarity 89%)
```

`out/import_ready.csv` (UTF-8 with BOM so Excel opens Chinese text correctly):

| code | name | spec | unit | category | supplier_code | status |
| --- | --- | --- | --- | --- | --- | --- |
| M-001 | 六角螺栓 M8 | M8*30 | PCS | 紧固件 | SUP-01 | Active |
| M-002 | 轴承 6204 | 6204-2RS | SET | 轴承 | SUP-02 | Active |
| M-004 | 聚氨酯发泡剂 | 750ml | BOTTLE | 化工 | SUP-03 | Active |
| ... | | | | | | |

## Output files

| File | Content |
| --- | --- |
| `import_ready.csv` | Normalised rows with **no** `ERROR` or `WARN` issues. Same columns as input, sorted by code. UTF-8 BOM for Excel. |
| `issues.csv` | `row, code, name, field, issue, severity, detail, suggestion`. `row` = original CSV line number (header is line 1). |
| `report.md` | Summary, issue counts, duplicate-code groups, duplicate-name groups, near-duplicate pairs. |

### Issue types

| Issue | Severity | Meaning |
| --- | --- | --- |
| `missing_field` | `ERROR` | A required column is empty. Row is blocked. |
| `duplicate_code` | `ERROR` | Same normalised code appears more than once. Only the keeper row is kept. |
| `duplicate_name` | `WARN` | Same normalised name appears more than once. Non-keeper rows are blocked for review. |
| `similar_name` | `WARN` | Two distinct names are ≥ similarity threshold (typo / spelling variant). Lower-priority row is blocked for review. |
| `unit_normalized` | `INFO` | Unit was rewritten to a canonical value (e.g. `公斤` → `KG`). Non-blocking. |

## CLI options

```text
python mdm_clean.py INPUT [options]

  --out-dir DIR        Output directory (default: out)
  --code-col NAME      Code column (default: code)
  --name-col NAME      Name column (default: name)
  --unit-col NAME      Unit column (default: unit)
  --required COLS      Comma-separated required columns (default: code,name,unit)
  --unit-map FILE      Extra unit aliases as JSON: {"alias": "CANONICAL"}
  --similarity FLOAT   Near-duplicate threshold 0-1 (default: 0.85)
```

Example with custom columns and extra aliases:

```bash
python mdm_clean.py my_export.csv \
  --code-col 物料编码 --name-col 物料名称 --unit-col 单位 \
  --required 物料编码,物料名称,单位 \
  --unit-map examples/unit_aliases.json \
  --out-dir out
```

`examples/unit_aliases.json`:

```json
{
  "公斤": "KG",
  "千克": "KG",
  "斤": "KG_HALF",
  "盒": "BOX",
  "卷装": "ROLL",
  "罐": "DRUM"
}
```

## Design notes

- **Deterministic, offline, zero dependencies.** No network calls, no telemetry, no third-party packages — safe to run on a client's laptop or inside a restricted enterprise network.
- **Non-destructive.** The input file is never modified; outputs go to `--out-dir`.
- **Keeper rule.** For duplicates the row that is not blocked, has the most filled fields and appears earliest is the keeper (reported as "row X" in issue details).
- **Row numbers are CSV line numbers** (header = 1), so issues map directly to the original file opened in Excel.
- **Scope.** Designed for master-data CSVs (materials, suppliers, customers, BOM headers, chart of accounts). It is not an ETL engine and does not talk to SAP/Odoo/ERPNext APIs directly.
- **Input encoding.** UTF-8 (with/without BOM) is tried first, then GB18030 for legacy Excel exports.
- **Limitations.** Near-duplicate detection uses character similarity on normalised names, not embeddings; it is a review prompt, not an automatic merge. Threshold is configurable; inspect `similar_name` rows before merging.

## Tests

```bash
python -m unittest discover -s tests -v
```

11 unit + CLI tests cover normalisation, required fields, duplicate-code keeper logic, duplicate / near-duplicate names, unit alias mapping, custom column names, the JSON unit map and the bundled sample end-to-end.

## Typical use cases

- Pre-import cleanup before Odoo / ERPNext / SAP / Zoho / 金蝶 / 用友 master-data imports.
- One-off data migration audits (Excel/CSV → new ERP).
- A quick demo for a client: run their anonymised export through the tool and send back `report.md` + `issues.csv`.
- Template for a paid "master-data cleanup" engagement: extend with client-specific rules via `--unit-map` and required columns.

## License

MIT — see [LICENSE](LICENSE).
