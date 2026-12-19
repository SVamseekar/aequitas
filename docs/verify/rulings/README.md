# Depth rulings

`uv run aequitas verify <country> --method depth` exits:
- 0 when every section is PASS, or REASONED-NULL with an accepted ruling here.
- 1 when any section FAILs.
- 1 when the rulings file is malformed or names a section ID the depth contract does not have.
- 3 when there is no FAIL but a REASONED-NULL section has no accepted ruling ("awaiting ruling"). Not 2: click exits 2 on a usage error, such as a bad option.

A country signs off only on exit 0 (rule 5 of `docs/plan/specs/depth-contract.md`).

## File

One file per country: `docs/verify/rulings/<country>-depth.yaml`. No file means no rulings.

```yaml
country: france
rulings:
  j2_bcr:                                    # a section ID from the depth contract
    search_trail: docs/research/fr-j2-scheme-cost.md
    reasoned_nulls: 84                       # the count the user ruled on
    null_fields: [bcr, scenario.cost]        # the null field paths the ruling covers
    ruling: "Accept: no published scheme cost for France."
    ruled_on: 2026-12-09
```

`null_fields` holds the paths from the section's `null_fields` in the latest report (`docs/verify/reports/<country>-depth-<date>.json`). A path is a contract stats field (`bcr`), a null parent block (`scenario`), or `chart_data` when the chart carries an `empty_reason`.

A ruling is accepted only when all of these hold:
- `search_trail` is a path relative to the repo root, and the file exists inside the repo (`..` that leaves the repo is refused). It holds the graded search trail (official sources first; grade A, B or C).
- `ruling` is the user's own words, not blank. Claude never writes this field.
- `reasoned_nulls` equals the section's count in the latest report.
- `null_fields` equals the section's set of null field paths in the latest report. A field that becomes null, or stops being null, needs a new ruling.
- `ruled_on` is a date.

An unknown key, a missing field, a wrong `country` or an unknown section ID is an error (exit 1, file and ID named). A blank or stale field leaves the section awaiting (exit 3), and the CLI prints why.
