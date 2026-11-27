# Segment, evidence, glossary, and result contracts

This reference is normative for files consumed by `scripts/translation_qa.py`. All files are UTF-8. Do not put credentials, hidden-case answers, or benchmark scores in these files.

## Segment JSONL

Write one JSON object per non-empty line, in reading order. Save after every translated batch. Do not maintain a second differently ordered copy.

Required fields:

| Field | Type | Rule |
|---|---|---|
| `segment_id` | string | Stable and unique; recommended `seg-0001`, `seg-0002`, … |
| `source_order` | integer | Unique positive reading-order index covering 1..N without gaps |
| `kind` | string | Recommended values: `title`, `abstract`, `body`, `figure_caption`, `table_caption`, `table_header`, `equation`, `reference`, `other` |
| `source` | string | Source text, never a summary or back-translation |
| `translation` | string | Target-language text; empty only when `status` is `untranslated` |
| `status` | string | `translated`, `partial`, or `untranslated` |
| `evidence` | object | `source_path` plus at least one specific locator |
| `uncertainty` | array | Strings; required to be non-empty for unresolved or untranslated content |

Optional fields are `translation_note`, `continues_from`, `source_raw`, `normalization_note`, and `sentence_map`. `continues_from` references the immediately preceding segment when one logical paragraph was split across pages, columns, or translation batches. `sentence_map` can preserve source/target sentence boundaries as an array of objects with `source_sentence`, `target_sentence`, and `locator`.

The `source` field may join visual line wraps without changing words. If typographic dehyphenation, ligature repair, or OCR correction is necessary, retain the original extraction in `source_raw` and describe every such intervention in `normalization_note`. Never silently repair a scientific symbol, number, unit, citation, or formula.

## Evidence object

`source_path` is the actual supplied filename or relative material path. Use PDF page numbers as one-based physical file pages, not printed page labels. Supported locators are:

- `pdf_pages`: non-empty array of positive integers; list every page spanned by the segment.
- `section`: actual section number or heading.
- `paragraph`: source paragraph or block identifier.
- `field`: structured-input field name.
- `figure`, `table`, `equation`: original identifier, without renumbering.
- `locator`: a precise fallback for non-PDF material.

Example evidence for a cross-page paragraph:

```json
{
  "source_path": "article.pdf",
  "pdf_pages": [3, 4],
  "section": "2.1 Methods",
  "paragraph": "left-column-block-03",
  "locator": "page 3 left column through page 4 left column"
}
```

Do not treat running headers, footers, or duplicated page furniture as scientific content. Record exclusions in `change_records` with page, text fingerprint, and reason. Do not silently drop a block that cannot be classified; retain it as `untranslated` or `partial` with uncertainty.

## Glossary JSON

Start from `assets/glossary.template.json`. The root has `schema_version` and an `entries` array. Each entry uses:

| Field | Rule |
|---|---|
| `term_id` | Stable unique identifier |
| `source` | Canonical source term |
| `source_aliases` | Optional spelling or abbreviation variants mapped to the same target |
| `target` | One approved target rendering |
| `status` | `locked` entries are enforced; `proposed` entries require review |
| `evidence_segment_ids` | Segments supporting the term choice |
| `note` | Definition, grammatical scope, or unresolved ambiguity |

Precedence is: an explicit user/case glossary, established usage in the supplied material, then a documented translation decision. Do not invent an expanded abbreviation or domain-specific meaning. Preserve an unclear source term and mark it `proposed` with uncertainty. A locked term uses one target throughout title, abstract, body, captions, tables, and conclusions unless the case explicitly defines scopes.

## Generated artifacts

The QA script writes:

- `segments.jsonl`: normalized machine-readable segments with a SHA-256 of each `source` string.
- `bilingual.md`: editable paragraph-level original/translation pairs with evidence and uncertainty.
- `qa_report.json`: errors, warnings, manual-review triggers, and the limits of mechanical checks.

These files do not replace `result.json`. Mechanical passage is not a semantic adequacy score.

## Actual case result.json

Read `/input/case.json` and `/input/task.md` before choosing result fields. Copy the actual `case_id`; do not infer it from a filename. Preserve every field in `output_contract` with its original name, expected type, nesting, and value meaning. The checker supports a list of field names, `required_fields`, `fields`, simple field-to-type mappings, and recursive JSON-Schema-like `type`/`properties`/`required`/`items`/`enum` checks with JSON paths. JSON Schema `properties` are validated when present, while names in `required` are mandatory. An unrecognized shape sets `contract_checked` to false and requires documented manual inspection; it does not authorize omitting fields.

Unless the actual contract says otherwise, include:

- `case_id`: exact input identifier.
- `status`: `success`, `partial`, `failed`, `unable_to_judge`, or `refused`.
- `sources`: actual files and precise locators used.
- `uncertainty`: unresolved or unreported items; use an empty array only when none remain.
- `change_records`: extraction normalizations, terminology changes, excluded page furniture, corrections after QA, and relevant tool/version records. After actually completing the source/target semantic review, add an entry with `type: semantic_review` and `status: completed`, plus the reviewer and scope; never add this record before the review.
- `artifacts`: actual paths for the bilingual result, segments, glossary, and QA report, using the contract's expected representation.

A result is `success` only when the requested scope is fully translated and reviewed. Use `partial` when usable output exists but requested material remains unresolved. Use `unable_to_judge` when evidence does not support the requested determination, `failed` for execution failure without a usable answer, and `refused` only for a genuine policy or permission barrier. Explain the reason and the manual takeover location.

## Semantic review

For every batch, compare source and target in both directions. Check omitted clauses and added claims; referents; negation and scope; causal, conditional, concessive, and comparative relations; hedges and claim strength; numerical values, signs, ranges, units, and significant figures; equation symbols and numbering; citation markers; and figure/table references. Distinguish author findings from cited work, measured observations from inference, and `not reported` from a zero or negative result. Never upgrade a preliminary result into an established fact for fluency.
