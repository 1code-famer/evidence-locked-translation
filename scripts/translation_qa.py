#!/usr/bin/env python3
"""Validate and render evidence-linked bilingual scientific translations.

Uses only the Python standard library. Mechanical checks are not a semantic score.
"""

import argparse
import hashlib
import json
import os
import re
import sys
import tempfile
import unicodedata
from collections import Counter
from pathlib import Path

SEGMENT_STATUSES = {"translated", "partial", "untranslated"}
RESULT_STATUSES = {"success", "partial", "failed", "unable_to_judge", "refused"}
GLOSSARY_SCHEMA = "evidence-locked-glossary/v1"
NUMBER_PATTERN = r"(?<![\w])[-+±−]?(?:\d+(?:[,.]\d+)*|\.\d+)(?:[eE][-+]?\d+)?"
NUMBER_RE = re.compile(NUMBER_PATTERN)
UNIT_PATTERN = (
    r"(?:wt%|vol%|ppm|ppb|meV|keV|MeV|GeV|eV|kPa|MPa|GPa|Pa|mbar|bar|atm|"
    r"mT|kHz|MHz|GHz|Hz|kW|MW|W|kJ|MJ|J|kcal|cal|kWh|Wh|mV|kV|V|mA|A|"
    r"mmol|mol|mM|μM|µM|M|mL|μL|µL|L|kg|mg|μg|µg|ng|g|cm|mm|μm|µm|nm|pm|Å|m|"
    r"ms|μs|µs|ns|min|day|week|h|s|K|°C|°F|%|‰)(?:\^?[-+]?\d+)?"
)
QUANTITY_RE = re.compile(NUMBER_PATTERN + r"\s*(?P<unit>" + UNIT_PATTERN + r")(?![\w])")
CITATION_RE = re.compile(r"\[(?:\d+)(?:\s*(?:,|，|;|[-–—])\s*\d+)*\]")
MATH_RE = re.compile(r"\$\$.*?\$\$|(?<!\$)\$[^$\n]+?\$(?!\$)|\\\[.*?\\\]|\\\(.*?\\\)", re.S)
DOI_RE = re.compile(r"\b10\.\d{4,9}/\S+", re.I)
URL_RE = re.compile(r"https?://\S+", re.I)
REFERENCE_RE = re.compile(
    r"\b(?:Fig(?:ure)?s?|Tables?|Eq(?:uation)?s?|Sections?|Appendix)\.?\s*"
    r"(?:\d+|[A-Z])(?:\.\d+)*",
    re.I,
)
AUTHOR_YEAR_RE = re.compile(r"\([A-Z][A-Za-z'’-]+(?:\s+et\s+al\.)?,\s*\d{4}[a-z]?\)")
REVIEW_RE = re.compile(
    r"\b(?:not|no|never|neither|nor|without|unless|only|although|though|"
    r"however|whereas|because|therefore|thus|may|might|could|suggests?|"
    r"approximately|significant(?:ly)?|respectively)\b",
    re.I,
)
ARTIFACT_SUFFIXES = {".md", ".json", ".jsonl", ".pdf", ".png", ".docx", ".pptx", ".tex", ".html"}


def normalize(value):
    return unicodedata.normalize("NFKC", value or "")


def issue(code, message, segment_id=None, **details):
    item = {"code": code, "message": message}
    if segment_id:
        item["segment_id"] = segment_id
    if details:
        item["details"] = details
    return item


def load_json(path, label, errors):
    try:
        with path.open("r", encoding="utf-8-sig") as handle:
            return json.load(handle)
    except FileNotFoundError:
        errors.append(issue("missing_file", f"{label} not found: {path}"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        errors.append(issue("invalid_json", f"Cannot read {label}: {exc}"))
    return None


def load_segments(path, errors):
    segments = []
    try:
        with path.open("r", encoding="utf-8-sig") as handle:
            for line_number, line in enumerate(handle, 1):
                if not line.strip():
                    continue
                try:
                    value = json.loads(line)
                except json.JSONDecodeError as exc:
                    errors.append(issue("invalid_jsonl", f"Invalid JSON at line {line_number}: {exc.msg}", line=line_number))
                    continue
                if not isinstance(value, dict):
                    errors.append(issue("invalid_segment", f"Line {line_number} must contain a JSON object", line=line_number))
                    continue
                value["_line"] = line_number
                segments.append(value)
    except FileNotFoundError:
        errors.append(issue("missing_file", f"Segments file not found: {path}"))
    except (OSError, UnicodeError) as exc:
        errors.append(issue("read_failure", f"Cannot read UTF-8 segments file: {exc}"))
    return segments


def term_pattern(term):
    term = normalize(term).strip().casefold()
    if not term:
        return None
    pattern = re.escape(term)
    if term[0].isascii() and term[0].isalnum():
        pattern = r"(?<![\w])" + pattern
    if term[-1].isascii() and term[-1].isalnum():
        pattern += r"(?![\w])"
    return re.compile(pattern)


def count_term(text, term):
    pattern = term_pattern(term)
    if pattern is None:
        return 0
    return len(pattern.findall(normalize(text).casefold()))


def clean_token(token):
    token = normalize(token).strip().rstrip(".,;，。；")
    while token.endswith(")") and token.count(")") > token.count("("):
        token = token[:-1]
    while token.endswith(("]", "}")) and token[-1] not in token[:-1]:
        token = token[:-1]
    return token


def token_counts(text, pattern, group=None):
    counts = Counter()
    for match in pattern.finditer(normalize(text)):
        token = match.group(group) if group else match.group(0)
        token = clean_token(token)
        if token:
            counts[token] += 1
    return counts


def validate_glossary(value, segments, errors):
    if value is None:
        return []
    if not isinstance(value, dict):
        errors.append(issue("invalid_glossary", "Glossary root must be an object"))
        return []
    if value.get("schema_version") != GLOSSARY_SCHEMA:
        errors.append(issue("invalid_glossary_schema", f"schema_version must be {GLOSSARY_SCHEMA}"))
    entries = value.get("entries")
    if not isinstance(entries, list):
        errors.append(issue("invalid_glossary", "Glossary requires an entries array"))
        return []

    known_segments = {segment.get("segment_id") for segment in segments if isinstance(segment.get("segment_id"), str)}
    seen_ids = set()
    alias_targets = {}
    valid_entries = []
    for index, entry in enumerate(entries, 1):
        if not isinstance(entry, dict):
            errors.append(issue("invalid_glossary_entry", f"Glossary entry {index} must be an object"))
            continue
        term_id = entry.get("term_id")
        if not isinstance(term_id, str) or not term_id.strip():
            errors.append(issue("invalid_term_id", f"Glossary entry {index} needs a non-empty term_id"))
        elif term_id in seen_ids:
            errors.append(issue("duplicate_term_id", f"Duplicate term_id: {term_id}"))
        else:
            seen_ids.add(term_id)
        source = entry.get("source")
        target = entry.get("target")
        status = entry.get("status")
        if not isinstance(source, str) or not source.strip():
            errors.append(issue("invalid_glossary_source", f"Glossary entry {index} needs source"))
        if not isinstance(target, str) or not target.strip():
            errors.append(issue("invalid_glossary_target", f"Glossary entry {index} needs target", source if isinstance(source, str) else None))
        if not isinstance(status, str) or status not in {"locked", "proposed"}:
            errors.append(issue("invalid_glossary_status", "Glossary status must be locked or proposed", term_id if isinstance(term_id, str) else None))
            status = None
        aliases = entry.get("source_aliases", [])
        if not isinstance(aliases, list) or any(not isinstance(item, str) or not item.strip() for item in aliases):
            errors.append(issue("invalid_source_aliases", "source_aliases must be an array of non-empty strings", term_id if isinstance(term_id, str) else None))
            aliases = []
        evidence_ids = entry.get("evidence_segment_ids", [])
        if not isinstance(evidence_ids, list) or any(not isinstance(item, str) for item in evidence_ids):
            errors.append(issue("invalid_term_evidence", "evidence_segment_ids must be an array of strings", term_id if isinstance(term_id, str) else None))
        else:
            for segment_id in evidence_ids:
                if segment_id not in known_segments:
                    errors.append(issue("unknown_term_evidence", f"Glossary evidence references unknown segment: {segment_id}", term_id if isinstance(term_id, str) else None))
        if isinstance(source, str) and isinstance(target, str) and status == "locked":
            for variant in [source] + aliases:
                key = normalize(variant).casefold()
                previous_target = alias_targets.get(key)
                if previous_target is not None and previous_target != target:
                    errors.append(issue("conflicting_glossary_alias", f"Source variant maps to conflicting targets: {variant}", term_id if isinstance(term_id, str) else None))
                alias_targets[key] = target
        if isinstance(source, str) and source.strip() and isinstance(target, str) and target.strip() and status in {"locked", "proposed"}:
            valid_entries.append((entry, aliases))
    return valid_entries


def validate_segments(segments, glossary_entries):
    errors = []
    warnings = []
    manual = []
    seen_ids = {}
    seen_orders = {}
    seen_sources = {}
    previous_order = 0
    previous_segment_id = None

    if not segments:
        errors.append(issue("empty_segments", "At least one source segment is required"))

    for position, segment in enumerate(segments, 1):
        raw_id = segment.get("segment_id")
        segment_id = raw_id if isinstance(raw_id, str) and raw_id.strip() else f"line-{segment.get('_line', position)}"
        if segment_id == f"line-{segment.get('_line', position)}" and raw_id != segment_id:
            errors.append(issue("missing_segment_id", "Segment requires a non-empty segment_id", segment_id))
        elif segment_id in seen_ids:
            errors.append(issue("duplicate_segment_id", f"Duplicate segment_id; first seen at line {seen_ids[segment_id]}", segment_id))
        else:
            seen_ids[segment_id] = segment.get("_line", position)

        order = segment.get("source_order")
        if not isinstance(order, int) or isinstance(order, bool) or order < 1:
            errors.append(issue("invalid_source_order", "source_order must be a positive integer", segment_id))
        else:
            if order in seen_orders:
                errors.append(issue("duplicate_source_order", "source_order values must be unique", segment_id))
            seen_orders[order] = segment_id
            if order <= previous_order:
                errors.append(issue("nonmonotonic_source_order", "Segments must be stored in strictly increasing source_order", segment_id))
            previous_order = order

        status = segment.get("status")
        if not isinstance(status, str) or status not in SEGMENT_STATUSES:
            errors.append(issue("invalid_status", f"status must be one of {sorted(SEGMENT_STATUSES)}", segment_id))
            status = None
        if not isinstance(segment.get("kind"), str) or not segment.get("kind", "").strip():
            errors.append(issue("missing_kind", "kind must be a non-empty string", segment_id))
        uncertainty = segment.get("uncertainty")
        if not isinstance(uncertainty, list) or any(not isinstance(item, str) for item in uncertainty):
            errors.append(issue("invalid_uncertainty", "uncertainty must be an array of strings", segment_id))
            uncertainty = []

        source = segment.get("source")
        translation = segment.get("translation")
        if not isinstance(source, str) or not source.strip():
            errors.append(issue("missing_source", "source must contain source text, not a summary", segment_id))
            source = ""
        if not isinstance(translation, str):
            errors.append(issue("invalid_translation", "translation must be a string", segment_id))
            translation = ""
        if status == "translated" and not translation.strip():
            errors.append(issue("empty_translation", "Translated segment has empty translation", segment_id))
        if status == "partial":
            if not translation.strip():
                errors.append(issue("empty_partial", "Partial segment must contain the completed translation portion", segment_id))
            if not uncertainty:
                errors.append(issue("missing_uncertainty", "Partial segment must explain the unresolved portion", segment_id))
        if status == "untranslated":
            if translation.strip():
                errors.append(issue("unexpected_translation", "Untranslated segment must have an empty translation", segment_id))
            if not uncertainty:
                errors.append(issue("missing_uncertainty", "Untranslated segment must explain why in uncertainty", segment_id))

        raw_present = isinstance(segment.get("source_raw"), str) and bool(segment.get("source_raw", "").strip())
        note_present = isinstance(segment.get("normalization_note"), str) and bool(segment.get("normalization_note", "").strip())
        if raw_present != note_present:
            errors.append(issue("incomplete_normalization_record", "source_raw and normalization_note must be non-empty together", segment_id))

        evidence = segment.get("evidence")
        if not isinstance(evidence, dict):
            errors.append(issue("missing_evidence", "evidence must be an object", segment_id))
            evidence = {}
        if not isinstance(evidence.get("source_path"), str) or not evidence.get("source_path", "").strip():
            errors.append(issue("missing_source_path", "evidence.source_path is required", segment_id))
        locator_keys = ("pdf_pages", "section", "paragraph", "field", "figure", "table", "equation", "locator")
        if not any(key in evidence and evidence[key] not in (None, "", []) for key in locator_keys):
            errors.append(issue("missing_locator", "Evidence needs a specific page, section, paragraph, field, figure, table, equation, or locator", segment_id))
        pages = evidence.get("pdf_pages")
        if pages is not None and (
            not isinstance(pages, list)
            or not pages
            or any(not isinstance(page, int) or isinstance(page, bool) or page < 1 for page in pages)
        ):
            errors.append(issue("invalid_pdf_pages", "pdf_pages must be a non-empty array of positive integers", segment_id))

        previous = segment.get("continues_from")
        if previous is not None and previous != previous_segment_id:
            errors.append(issue("invalid_continuation", "continues_from must reference the immediately preceding valid segment_id", segment_id, expected=previous_segment_id))

        normalized_source = re.sub(r"\s+", " ", normalize(source)).strip()
        if normalized_source:
            if normalized_source in seen_sources:
                warnings.append(issue("possible_duplicate_source", f"Source text also occurs in {seen_sources[normalized_source]}; verify intentional repetition", segment_id))
            else:
                seen_sources[normalized_source] = segment_id

        if status in {"translated", "partial"} and source and translation:
            checks = (
                ("number", NUMBER_RE, None, "Numeric token"),
                ("unit", QUANTITY_RE, "unit", "Quantity unit"),
                ("citation", CITATION_RE, None, "Bracketed citation"),
                ("formula", MATH_RE, None, "LaTeX math fragment"),
                ("doi", DOI_RE, None, "DOI"),
                ("url", URL_RE, None, "URL"),
            )
            target_list = errors if status == "translated" else warnings
            for code, pattern, group, label in checks:
                source_counts = token_counts(source, pattern, group)
                target_counts = token_counts(translation, pattern, group)
                for token, count in sorted((source_counts - target_counts).items()):
                    target_list.append(issue(f"{code}_missing", f"{label} missing or altered", segment_id, token=token, missing_occurrences=count))
                for token, count in sorted((target_counts - source_counts).items()):
                    target_list.append(issue(f"{code}_unexpected", f"{label} appears only in the translation", segment_id, token=token, unexpected_occurrences=count))

        if REVIEW_RE.search(source):
            manual.append({"segment_id": segment_id, "reason": "Check negation, scope, modality, causal/concessive relations, and numerical qualifiers against the source."})
        references = REFERENCE_RE.findall(source)
        if references:
            manual.append({"segment_id": segment_id, "reason": "Verify figure/table/equation/section labels and targets after translation.", "source_references": references})
        if AUTHOR_YEAR_RE.search(source):
            manual.append({"segment_id": segment_id, "reason": "Verify author-year citation content; only its year is covered by numeric checks."})
        if status and status != "translated":
            manual.append({"segment_id": segment_id, "reason": f"Resolve {status} status and record the remaining uncertainty."})
        previous_segment_id = segment_id if raw_id == segment_id else None

    missing_orders = sorted(set(range(1, len(segments) + 1)) - set(seen_orders))
    if missing_orders:
        errors.append(issue("source_order_gap", "source_order must cover 1..N without gaps", missing_orders=missing_orders))

    for entry, aliases in glossary_entries:
        if entry.get("status") != "locked":
            continue
        source_term = entry["source"]
        target_term = entry["target"]
        variants = [source_term] + aliases
        for segment in segments:
            if segment.get("status") not in {"translated", "partial"}:
                continue
            segment_id = segment.get("segment_id", f"line-{segment.get('_line', '?')}")
            source = segment.get("source") if isinstance(segment.get("source"), str) else ""
            translation = segment.get("translation") if isinstance(segment.get("translation"), str) else ""
            source_occurrences = max(count_term(source, variant) for variant in variants)
            if source_occurrences and count_term(translation, target_term) < source_occurrences:
                item = issue("glossary_missing", f"Locked target term absent or too infrequent: {source_term} -> {target_term}", segment_id, expected_occurrences=source_occurrences, actual_occurrences=count_term(translation, target_term))
                (errors if segment.get("status") == "translated" else warnings).append(item)

    return errors, warnings, manual


def schema_type_matches(value, expected):
    mapping = {"object": dict, "array": list, "string": str, "boolean": bool, "null": type(None)}
    if expected == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if expected == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if expected in mapping:
        return isinstance(value, mapping[expected]) and not (expected == "object" and value is None)
    return True


def validate_schema(schema, value, path, errors):
    if isinstance(schema, str):
        schema = {"type": schema}
    if not isinstance(schema, dict):
        return
    expected = schema.get("type")
    expected_types = expected if isinstance(expected, list) else [expected] if isinstance(expected, str) else []
    if expected_types and not any(schema_type_matches(value, item) for item in expected_types):
        errors.append(issue("contract_type_mismatch", f"{path} does not match type {expected_types}", path=path))
        return
    if "enum" in schema and isinstance(schema["enum"], list) and value not in schema["enum"]:
        errors.append(issue("contract_enum_mismatch", f"{path} is not in the declared enum", path=path))
    if isinstance(value, dict):
        properties = schema.get("properties", {})
        required = schema.get("required", [])
        if isinstance(required, list):
            for key in required:
                if isinstance(key, str) and key not in value:
                    errors.append(issue("missing_contract_field", f"{path}.{key} is required", path=f"{path}.{key}"))
        if isinstance(properties, dict):
            for key, child_schema in properties.items():
                if key in value:
                    validate_schema(child_schema, value[key], f"{path}.{key}", errors)
    if isinstance(value, list) and "items" in schema:
        for index, item in enumerate(value):
            validate_schema(schema["items"], item, f"{path}[{index}]", errors)


def find_values(value, key):
    found = []
    if isinstance(value, dict):
        for current_key, current_value in value.items():
            if current_key == key:
                found.append(current_value)
            found.extend(find_values(current_value, key))
    elif isinstance(value, list):
        for item in value:
            found.extend(find_values(item, key))
    return found


def validate_output_contract(contract, result):
    errors = []
    warnings = []
    checked = True
    if contract is None:
        for field in ("status", "sources", "uncertainty", "change_records", "artifacts"):
            if field not in result:
                errors.append(issue("missing_result_field", f"result.json lacks required field: {field}"))
        return errors, warnings, checked
    if isinstance(contract, list):
        for item in contract:
            if isinstance(item, str):
                if item not in result:
                    errors.append(issue("missing_contract_field", f"result.json lacks output_contract field: {item}"))
            elif isinstance(item, dict) and isinstance(item.get("name", item.get("key")), str):
                name = item.get("name", item.get("key"))
                if name not in result:
                    errors.append(issue("missing_contract_field", f"result.json lacks output_contract field: {name}"))
                else:
                    validate_schema(item, result[name], f"$.{name}", errors)
            else:
                checked = False
    elif isinstance(contract, dict) and "fields" in contract:
        fields = contract["fields"]
        if isinstance(fields, dict):
            for name, spec in fields.items():
                if name not in result:
                    errors.append(issue("missing_contract_field", f"result.json lacks output_contract field: {name}"))
                else:
                    validate_schema(spec, result[name], f"$.{name}", errors)
        elif isinstance(fields, list):
            return validate_output_contract(fields, result)
        else:
            checked = False
    elif isinstance(contract, dict) and "required_fields" in contract and isinstance(contract["required_fields"], list):
        for name in contract["required_fields"]:
            if isinstance(name, str) and name not in result:
                errors.append(issue("missing_contract_field", f"result.json lacks output_contract field: {name}"))
        if isinstance(contract.get("properties"), dict):
            validate_schema({"type": "object", "properties": contract["properties"]}, result, "$", errors)
    elif isinstance(contract, dict) and any(key in contract for key in ("type", "properties", "required", "items")):
        validate_schema(contract, result, "$", errors)
    elif isinstance(contract, dict) and contract and all(isinstance(value, (str, dict)) for value in contract.values()):
        for name, spec in contract.items():
            if name not in result:
                errors.append(issue("missing_contract_field", f"result.json lacks output_contract field: {name}"))
            else:
                validate_schema(spec, result[name], f"$.{name}", errors)
    else:
        checked = False
    if not checked:
        warnings.append(issue("unrecognized_output_contract", "The contract shape was not mechanically recognized; complete and record manual validation"))
    return errors, warnings, checked


def artifact_paths(value):
    paths = []
    if isinstance(value, dict):
        for child in value.values():
            paths.extend(artifact_paths(child))
    elif isinstance(value, list):
        for child in value:
            paths.extend(artifact_paths(child))
    elif isinstance(value, str) and Path(value).suffix.lower() in ARTIFACT_SUFFIXES:
        paths.append(value)
    return paths


def validate_result(case, result, result_path, segments, earlier_error_count):
    errors = []
    warnings = []
    if not isinstance(case, dict) or not isinstance(result, dict):
        return [issue("invalid_result", "case.json and result.json must contain objects")], warnings, False, []
    expected_case_id = case.get("case_id", case.get("id"))
    if expected_case_id is None:
        errors.append(issue("unknown_case_id", "case.json has no case_id or id"))
    elif result.get("case_id") != expected_case_id:
        errors.append(issue("case_id_mismatch", "result.case_id must exactly match the input case identifier"))

    contract_errors, contract_warnings, contract_checked = validate_output_contract(case.get("output_contract"), result)
    errors.extend(contract_errors)
    warnings.extend(contract_warnings)
    for field in ("status", "sources", "uncertainty", "change_records"):
        if not find_values(result, field):
            errors.append(issue("missing_result_component", f"result.json lacks required component anywhere in the contract: {field}"))

    if "status" in result:
        status_values = [result["status"]]
    else:
        status_values = []
        for key, value in result.items():
            if key != "change_records":
                status_values.extend(find_values(value, "status"))
    status = None
    if status_values:
        status = status_values[0]
        if isinstance(status, dict):
            status = status.get("state", status.get("value"))
        if not isinstance(status, str) or status not in RESULT_STATUSES:
            errors.append(issue("invalid_result_status", f"status must be one of {sorted(RESULT_STATUSES)}"))

    if status == "success":
        if not segments:
            errors.append(issue("empty_success", "A successful result must contain translated segments"))
        if any(segment.get("status") != "translated" for segment in segments):
            errors.append(issue("success_with_unfinished_segments", "success is inconsistent with partial or untranslated segments"))
        if any(segment.get("uncertainty") for segment in segments):
            errors.append(issue("success_with_uncertainty", "Resolve segment uncertainty or use an honest non-success status"))
        if earlier_error_count or contract_errors:
            errors.append(issue("success_with_validation_errors", "A result cannot remain success while validation errors exist"))
        sources = find_values(result, "sources")
        if not sources or not sources[0]:
            errors.append(issue("empty_sources", "A successful result must identify actual sources"))
        review_completed = False
        for records in find_values(result, "change_records"):
            if not isinstance(records, list):
                continue
            for record in records:
                if isinstance(record, dict) and record.get("type") == "semantic_review" and record.get("status") == "completed":
                    review_completed = True
        if not review_completed:
            warnings.append(issue("semantic_review_not_recorded", "After actual review, record type=semantic_review and status=completed in change_records"))

    artifact_report = []
    artifacts = find_values(result, "artifacts")
    paths = artifact_paths(artifacts)
    if not paths and status == "success":
        warnings.append(issue("artifacts_not_found", "No artifact paths were found in result.json"))
    for raw_path in paths:
        path = Path(raw_path)
        resolved = path if path.is_absolute() else result_path.parent / path
        item = {"path": raw_path, "exists": resolved.is_file()}
        if resolved == result_path.parent / "qa_report.json":
            item["generated_current_run"] = True
            item["exists"] = True
            artifact_report.append(item)
            continue
        if not resolved.is_file():
            errors.append(issue("missing_artifact", f"Declared artifact is not an existing file: {raw_path}", path=raw_path))
        else:
            item["bytes"] = resolved.stat().st_size
            item["sha256"] = hashlib.sha256(resolved.read_bytes()).hexdigest()
        artifact_report.append(item)
    return errors, warnings, contract_checked, artifact_report


def evidence_text(evidence):
    if not isinstance(evidence, dict):
        return "invalid evidence"
    parts = [str(evidence.get("source_path", "unknown source"))]
    pages = evidence.get("pdf_pages")
    if isinstance(pages, list) and pages:
        parts.append("PDF p. " + ", ".join(str(page) for page in pages))
    for key in ("section", "paragraph", "field", "figure", "table", "equation", "locator"):
        if evidence.get(key) not in (None, "", []):
            value = evidence[key]
            if isinstance(value, list):
                value = ", ".join(str(item) for item in value)
            parts.append(f"{key}: {value}")
    return "; ".join(parts)


def render_markdown(segments):
    lines = ["# Evidence-linked bilingual translation", "", "Mechanical validation does not replace semantic review. Consult qa_report.json for unresolved items.", ""]
    ordered = sorted(segments, key=lambda item: (item.get("source_order") if isinstance(item.get("source_order"), int) else 10**12, item.get("_line", 0)))
    for segment in ordered:
        raw_id = segment.get("segment_id")
        segment_id = raw_id if isinstance(raw_id, str) and raw_id else f"line-{segment.get('_line', '?')}"
        source = segment.get("source") if isinstance(segment.get("source"), str) else ""
        translation = segment.get("translation") if isinstance(segment.get("translation"), str) else ""
        lines.extend([f"## {segment_id}", "", f"- Status: {segment.get('status', 'unknown')}", f"- Source order: {segment.get('source_order', 'unknown')}", f"- Evidence: {evidence_text(segment.get('evidence'))}"])
        if segment.get("continues_from"):
            lines.append(f"- Continues from: {segment['continues_from']}")
        lines.extend(["", "### Original", "", source, "", "### Translation", "", translation or "[UNTRANSLATED — see uncertainty]", ""])
        if segment.get("source_raw"):
            lines.extend(["### Raw extraction", "", str(segment["source_raw"]), ""])
        if segment.get("normalization_note"):
            lines.extend([f"**Normalization note:** {segment['normalization_note']}", ""])
        if segment.get("translation_note"):
            lines.extend([f"**Translation note:** {segment['translation_note']}", ""])
        uncertainty = segment.get("uncertainty") if isinstance(segment.get("uncertainty"), list) else []
        if uncertainty:
            lines.append("**Uncertainty:**")
            lines.extend(f"- {item}" for item in uncertainty)
            lines.append("")
        sentence_map = segment.get("sentence_map")
        if isinstance(sentence_map, list) and sentence_map:
            lines.extend(["### Sentence map", "", "```json", json.dumps(sentence_map, ensure_ascii=False, indent=2), "```", ""])
    return "\n".join(lines).rstrip() + "\n"


def atomic_write_text(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=path.parent)
    temporary_path = Path(temporary)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
        temporary_path.replace(path)
    finally:
        if temporary_path.exists():
            temporary_path.unlink()


def report_document(segments, entries, errors, warnings, manual, contract_checked=None, artifacts=None):
    status_counts = Counter(segment.get("status") if isinstance(segment.get("status"), str) else "unknown" for segment in segments)
    return {
        "schema_version": "translation-qa/v1",
        "mechanical_checks_passed": not errors,
        "contract_checked": contract_checked,
        "summary": {
            "segment_count": len(segments),
            "status_counts": dict(sorted(status_counts.items())),
            "glossary_entry_count": len(entries),
            "error_count": len(errors),
            "warning_count": len(warnings),
            "manual_review_item_count": len(manual),
        },
        "errors": errors,
        "warnings": warnings,
        "manual_review": manual,
        "artifacts": artifacts or [],
        "semantic_review_checklist": [
            "Read every source and target pair; mechanical checks do not establish translation adequacy.",
            "Verify referents, negation, scope, causal/concessive relations, hedges, and claim strength.",
            "Verify figure/table captions, table headers, equations, citation markers, symbols, and units in context.",
            "Reconcile every extracted source block exactly once; repeated headers/footers require separate exclusion records.",
            "Confirm that result.json follows the actual case output_contract and honestly reports unresolved material.",
        ],
        "limitation": "These are deterministic completeness and invariant checks, not a semantic translation score.",
    }


def run(args):
    errors = []
    warnings = []
    segments = load_segments(args.segments, errors)
    glossary = load_json(args.glossary, "glossary", errors) if args.glossary else None
    entries = validate_glossary(glossary, segments, errors) if glossary is not None else []
    segment_errors, segment_warnings, manual = validate_segments(segments, entries)
    errors.extend(segment_errors)
    warnings.extend(segment_warnings)

    try:
        args.output_dir.mkdir(parents=True, exist_ok=True)
        atomic_write_text(args.output_dir / "bilingual.md", render_markdown(segments))
        lines = []
        for segment in segments:
            clean = {key: value for key, value in segment.items() if not key.startswith("_")}
            source = clean.get("source") if isinstance(clean.get("source"), str) else ""
            clean["source_sha256"] = hashlib.sha256(source.encode("utf-8")).hexdigest()
            lines.append(json.dumps(clean, ensure_ascii=False))
        atomic_write_text(args.output_dir / "segments.jsonl", "\n".join(lines) + ("\n" if lines else ""))
    except (OSError, UnicodeError, TypeError) as exc:
        errors.append(issue("output_write_failure", f"Cannot write generated artifacts: {exc}"))

    contract_checked = None
    artifacts = []
    if args.result:
        case = load_json(args.case, "case", errors)
        result = load_json(args.result, "result", errors)
        if case is not None and result is not None:
            result_errors, result_warnings, contract_checked, artifacts = validate_result(case, result, args.result, segments, len(errors))
            errors.extend(result_errors)
            warnings.extend(result_warnings)

    report = report_document(segments, entries, errors, warnings, manual, contract_checked, artifacts)
    try:
        atomic_write_text(args.output_dir / "qa_report.json", json.dumps(report, ensure_ascii=False, indent=2) + "\n")
    except (OSError, UnicodeError) as exc:
        print(f"Cannot write qa_report.json: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(report["summary"], ensure_ascii=False))
    if errors:
        print(f"Mechanical validation failed with {len(errors)} error(s); see qa_report.json", file=sys.stderr)
        return 1
    if warnings and args.strict:
        print(f"Strict validation found {len(warnings)} warning(s); see qa_report.json", file=sys.stderr)
        return 2
    return 0


def make_parser():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--segments", required=True, type=Path, help="UTF-8 JSONL segment file")
    parser.add_argument("--glossary", type=Path, help="Glossary JSON with an entries array")
    parser.add_argument("--output-dir", required=True, type=Path, help="Directory for bilingual.md, segments.jsonl, and qa_report.json")
    parser.add_argument("--case", type=Path, help="Actual case.json for result-contract checks")
    parser.add_argument("--result", type=Path, help="Actual result.json; requires --case")
    parser.add_argument("--strict", action="store_true", help="Return exit code 2 when warnings remain")
    return parser


def main(argv=None):
    parser = make_parser()
    args = parser.parse_args(argv)
    if args.result and not args.case:
        parser.error("--result requires --case")
    try:
        return run(args)
    except Exception as exc:
        report = report_document([], [], [issue("internal_validation_error", f"{type(exc).__name__}: {exc}")], [], [])
        try:
            atomic_write_text(args.output_dir / "qa_report.json", json.dumps(report, ensure_ascii=False, indent=2) + "\n")
        except Exception as write_exc:
            print(f"Cannot write failure report: {write_exc}", file=sys.stderr)
        print(f"Validation stopped safely: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
