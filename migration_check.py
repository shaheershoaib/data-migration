#!/usr/bin/env python3
"""migration_check - the MECHANICAL half of the data-migration discipline, executable.

Most of a migration's discipline is judgment. These checks are not: each one is a query
whose answer is a number, and each maps to a real defect class that shipped to production
looking like success. Running them is cheap; the failures they catch are not.

Deliberately CSV/stdlib-only so it runs anywhere - on an extract, in CI, against a fixture -
without a database driver or a network. Point it at real tables by exporting them first.

  migration_check.py --spec spec.json [--json]

Spec (all sections optional - only what you declare is checked; but what you DECLARE is
validated: an unknown section, contract type, or rule key is an ERROR, because a typo'd
check is a check that silently never runs while the run looks green):
{
  "source": "old.csv", "destination": "new.csv",
  "allow_empty": false,
  "key": {"source": "id", "destination": "legacy_id",
          "identity": {"source": "name", "destination": "name", "min_match_rate": 1.0}},
  "columns": {"mapped": {"src_col": "dst_col"}, "dropped": ["deliberate"], "defaulted": ["x"]},
  "reconcile": {"columns": ["amount"], "exclude": [], "normalize": ["trim", "case", "number"]},
  "coverage": {"skipped": 0, "deferred": 0},
  "grain": {"source_parent": "customer_id", "destination_parent": "customer_id"},
  "contract": {"dst_col": {"type": "int|number|date|enum", "values": [...],
                           "required": true, "min": 0, "max": 100}},
  "counterexamples": [{"name": "...", "source_when": {"is_paid": "1"},
                       "contradicted_by": {"status": ["FAILED", "REVERSED"]}}],
  "exclusivity": [{"name": "...", "key": {"source": "id", "destination": "legacy_id"},
                   "destination_column": "status", "allow_missing": 0,
                   "states": [{"name": "...", "when": {...}, "destination_value": "..."}]}],
  "provenance": [{"artifact": "map.csv", "dated": "2026-01-01", "data_extracted": "2026-06-01"}]
}

Exit codes: 0 = every declared check passed; 1 = at least one check FAILED (a block -
the transform is not proven); 2 = the spec itself is invalid.
"""
import argparse, csv, json, os, re, sys
from collections import Counter
from decimal import Decimal, InvalidOperation
from datetime import date, datetime

KNOWN_SECTIONS = {"source", "destination", "allow_empty", "key", "columns", "grain",
                  "contract", "counterexamples", "exclusivity", "provenance",
                  "reconcile", "coverage", "evidence", "merge"}
# What a merge ledger may say happened to a source row when several sources feed one destination.
MERGE_ACTIONS = ("landed", "merged", "skipped", "deferred")
KNOWN_TYPES = {"int", "number", "date", "enum"}
# Where a semantic decision's evidence came from (the skill's intake ladder):
#   1 = the code that writes/reads the store was read, 2 = the running system was observed,
#   3 = schema only. A meaning cannot be derived at 3, so a rung-3 decision must be BLOCKED.
KNOWN_RUNGS = (1, 2, 3)
KNOWN_DECISION_KINDS = {"meaning", "precedence", "key", "fallback", "grain"}


def _array_text(value):
    """Canonical JSON with unquoted, exact numeric tokens even inside arrays."""
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, list):
        return "[" + ", ".join(map(_array_text, value)) + "]"
    if isinstance(value, dict):
        return "{" + ", ".join(json.dumps(k) + ": " + _array_text(value[k])
                                for k in sorted(value)) + "}"
    return json.dumps(value)


def flatten(doc, prefix=""):
    """A nested document, addressed by dotted path, so every check below works on it.

    A document store's records are not rows, and forcing them through CSV destroys exactly
    what has to be verified: nesting, absence, and the difference between a field holding
    null and a field that is not there. Flattening to dotted paths keeps all three -
    `address.city` is a name a contract can assert on, a reconcile can compare, and a grain
    can group by, with no change to any check.

    Arrays are kept BOTH ways: the JSON text (so a value comparison sees element order and
    content) and a `field[]` length (so a check can assert an embedded collection did not
    silently lose members - the document-store version of the flattened-grain defect).
    """
    out = {}
    for k, v in (doc or {}).items():
        key = "%s%s" % (prefix, k)
        if isinstance(v, dict):
            out.update(flatten(v, key + "."))
        elif isinstance(v, list):
            out[key] = _array_text(v)
            out[key + "[]"] = len(v)
        else:
            out[key] = v
    return out


def read(path):
    """CSV, JSONL or JSON. The format is the transport, not the database.

    Any store can produce one of these; what matters is that the extract preserves the
    shape. Use JSONL for anything with nested or optional fields, because CSV cannot
    represent a missing field distinctly from an empty one, and that distinction is a real
    defect class in a schemaless source.
    """
    ext = os.path.splitext(path)[1].lower()
    if ext in (".jsonl", ".ndjson"):
        with open(path, encoding="utf-8-sig") as f:
            return [flatten(json.loads(line, parse_float=Decimal)) for line in f if line.strip()]
    if ext == ".json":
        with open(path, encoding="utf-8-sig") as f:
            docs = json.load(f, parse_float=Decimal)
        if isinstance(docs, dict):
            # an API-shaped export - {"records": [...]}, {"data": [...]}, {"users": [...]} - is its
            # one list of documents, not one document; treating it as a single row hides everything
            lists = [v for v in docs.values() if isinstance(v, list) and v and all(isinstance(x, dict) for x in v)]
            docs = lists[0] if len(lists) == 1 else [docs]
        return [flatten(d) for d in docs]
    with open(path, newline="", encoding="utf-8-sig") as f:
        return list(csv.DictReader(f))


SENTINEL_STRINGS = {"nan", "null", "none", "nil", "n/a", "undefined"}


def _is_sentinel(v):
    """A value that is present as text and absent in meaning.

    `required` counted anything non-empty, so the literal strings "None" and "NULL" - what a
    naive export writes for a null - satisfied it. And float("nan") is numeric while
    nan < min and nan > max are BOTH false, so a NaN cleared type, min and max simultaneously.
    """
    return str(v).strip().lower() in SENTINEL_STRINGS


def _num(v):
    text = str(v)
    # Decimal discards every underscore, even one outside a pair of digits.
    if "_" in text and re.search(r"(?<!\d)_|_(?!\d)", text):
        return False
    try:
        return Decimal(text).is_finite()
    except InvalidOperation:
        return False


def _int(v):
    try:
        int(str(v).strip()); return True
    except (TypeError, ValueError):
        return False


def _date(v):
    for parse in (date.fromisoformat, datetime.fromisoformat):
        try:
            parse(str(v).strip()); return True
        except (TypeError, ValueError):
            pass
    return False


def _blank(v):
    """Keys require real values. Python would otherwise join True to 1."""
    return (v is None or isinstance(v, bool) or not str(v).strip() or _is_sentinel(v)
            or (isinstance(v, (float, Decimal)) and not _num(v)))


def _when_match(row, when):
    """A `when` value may be a scalar (equality) or a list (membership)."""
    for k, v in when.items():
        val = row.get(k, "")
        if isinstance(v, list):
            if val not in v:
                return False
        elif val != v:
            return False
    return True


def _unknown_keys(errors, name, obj, allowed):
    bad = sorted(set(obj) - set(allowed))
    if bad:
        errors.append("%s: unknown key(s): %s (known: %s)"
                      % (name, ", ".join(bad), ", ".join(sorted(allowed))))


def validate_spec(spec):
    """A typo'd section or type is a check that silently never runs - for a blocking
    gate, the worst possible outcome, because the run still looks green. Unknown spec
    keys are an ERROR, never a comment."""
    errors = []
    unknown = sorted(set(spec) - KNOWN_SECTIONS)
    if unknown:
        errors.append("unknown spec section(s): %s (known: %s)"
                      % (", ".join(unknown), ", ".join(sorted(KNOWN_SECTIONS))))
    cov = spec.get("coverage")
    if isinstance(cov, dict):
        for k in ("skipped", "deferred"):
            v = cov.get(k)
            if v is not None and (not isinstance(v, int) or isinstance(v, bool) or v < 0):
                # a negative allowance makes the summation endorse a fan-out
                errors.append("coverage.%s must be a non-negative integer, got %r" % (k, v))
    key = spec.get("key")
    if key is not None:
        _unknown_keys(errors, "key", key, {"source", "destination", "identity", "allow_unmatched", "allow_missing"})
        for req in ("source", "destination"):
            if not isinstance(key.get(req), str) or not key[req].strip():
                errors.append("key: missing %r" % req)
        if "identity" in key:
            ident = key["identity"]
            if not isinstance(ident, dict):
                errors.append("key.identity must be an object")
            else:
                _unknown_keys(errors, "key.identity", ident,
                              {"source", "destination", "min_match_rate"})
                for side in ("source", "destination"):
                    if not isinstance(ident.get(side), str) or not ident[side].strip():
                        errors.append("key.identity.%s must name a column" % side)
                    elif ident[side] == key.get(side):
                        errors.append("key.identity.%s must be independent of the join key" % side)
                rate = ident.get("min_match_rate", 1)
                if not _num(rate) or not 0 <= Decimal(str(rate)) <= 1:
                    errors.append("key.identity.min_match_rate must be between 0 and 1")
    if spec.get("columns") is not None:
        _unknown_keys(errors, "columns", spec["columns"], {"mapped", "dropped", "defaulted"})
    if spec.get("grain") is not None:
        _unknown_keys(errors, "grain", spec["grain"], {"source_parent", "destination_parent"})
    for col, rule in (spec.get("contract") or {}).items():
        t = rule.get("type")
        if t is not None and t not in KNOWN_TYPES:
            errors.append("contract.%s: unknown type %r (known: %s)"
                          % (col, t, ", ".join(sorted(KNOWN_TYPES))))
        _unknown_keys(errors, "contract.%s" % col, rule,
                      {"type", "values", "required", "min", "max", "sentinels"})
        if not isinstance(rule.get("sentinels", True), bool):
            errors.append("contract.%s.sentinels must be boolean" % col)
    rec = spec.get("reconcile")
    if rec is not None:
        _unknown_keys(errors, "reconcile", rec, {"columns", "exclude", "normalize"})
        bad_norm = sorted(set(rec.get("normalize") or []) - {"trim", "case", "number"})
        if bad_norm:
            errors.append("reconcile.normalize: unknown mode(s): %s" % ", ".join(bad_norm))
        if not (spec.get("key") and (spec.get("columns") or {}).get("mapped")):
            errors.append("reconcile requires 'key' and 'columns.mapped' to know which "
                          "rows and columns to compare")
    if spec.get("coverage") is not None:
        _unknown_keys(errors, "coverage", spec["coverage"], {"skipped", "deferred"})
    for i, c in enumerate(spec.get("exclusivity") or []):
        for req in ("key", "destination_column", "states"):
            if req not in c:
                errors.append("exclusivity[%d]: missing %r" % (i, req))
    ev = spec.get("evidence")
    if ev is not None:
        _unknown_keys(errors, "evidence", ev, {"source_rung", "destination_rung", "decisions"})
        for side in ("source_rung", "destination_rung"):
            r = ev.get(side)
            if r not in KNOWN_RUNGS or isinstance(r, bool):
                errors.append("evidence.%s must be one of %s (1 code / 2 running system / "
                              "3 schema only), got %r" % (side, KNOWN_RUNGS, r))
        decisions = ev.get("decisions")
        if not isinstance(decisions, list):
            errors.append("evidence.decisions must be a list (empty is allowed)")
        for i, d in enumerate(decisions or []):
            # a confidence label, a note, a hunch: none of those is a rung, and a key the
            # checker does not read would let a spec LOOK like it recorded evidence
            _unknown_keys(errors, "evidence.decisions[%d]" % i, d,
                          {"decision", "kind", "rung", "source", "blocked", "unblocked_by"})
            if not d.get("decision"):
                errors.append("evidence.decisions[%d]: missing 'decision'" % i)
            if d.get("rung") not in KNOWN_RUNGS or isinstance(d.get("rung"), bool):
                errors.append("evidence.decisions[%d]: rung must be one of %s, got %r"
                              % (i, KNOWN_RUNGS, d.get("rung")))
            if "kind" in d and d["kind"] not in KNOWN_DECISION_KINDS:
                errors.append("evidence.decisions[%d]: unknown kind %r (known: %s)"
                              % (i, d["kind"], ", ".join(sorted(KNOWN_DECISION_KINDS))))
    m = spec.get("merge")
    if m is not None:
        _unknown_keys(errors, "merge", m, {"ledger", "sources", "source_keys", "destination_key",
                                           "identity", "allow_same_source_merges",
                                           "max_conflicting_merges", "max_split_candidates",
                                           "allow_destination_only"})
        for req in ("ledger", "sources", "source_keys", "destination_key"):
            if req not in m:
                errors.append("merge: missing %r" % req)
        if not spec.get("destination"):
            errors.append("merge requires a top-level 'destination' (the consolidated store)")
        srcs, keys = m.get("sources"), m.get("source_keys")
        if not (isinstance(srcs, dict) and isinstance(keys, dict)):
            errors.append("merge.sources and merge.source_keys must be objects keyed by source name")
        elif set(srcs) != set(keys):
            errors.append("merge.source_keys must name exactly the sources in merge.sources")
        ident = m.get("identity")
        if ident is not None:
            _unknown_keys(errors, "merge.identity", ident, {"sources"})
            known = set(srcs) if isinstance(srcs, dict) else set()
            if not isinstance(ident.get("sources"), dict) or set(ident["sources"]) - known:
                errors.append("merge.identity.sources must map names from merge.sources to the "
                              "column holding the independent attribute")
        for k in ("max_conflicting_merges", "max_split_candidates", "allow_destination_only"):
            v = m.get(k)
            if v is not None and (not isinstance(v, int) or isinstance(v, bool) or v < 0):
                errors.append("merge.%s must be a non-negative integer, got %r" % (k, v))
    return errors


def check_destination_provenance(src, dst, key_spec):
    """Every destination row must trace back to a source row.

    Every other check in this file walks the SOURCE and asks whether it arrived. None of
    them ever walks the destination, so the destination's population is unbounded: a row
    that exists in no source is invisible to all of them. That is what lets a deletion and
    an invention cancel out - drop one real row, gain one phantom, and the row counts
    reconcile, the per-parent histogram reconciles, and every value that IS compared
    matches, because the missing row is simply never compared.

    Rows legitimately created by the destination (defaults, generated parents) are declared
    via `allow_unmatched`; the point is that they be named, not that they be forbidden.
    """
    sk, dk = key_spec["source"], key_spec["destination"]
    allow = int(key_spec.get("allow_unmatched", 0) or 0)
    source_keys = {r.get(sk) for r in src if not _blank(r.get(sk))}
    orphans = [r.get(dk) for r in dst if not _blank(r.get(dk)) and r.get(dk) not in source_keys]
    return {"check": "destination-provenance", "destination_rows": len(dst),
            "unmatched_in_source": len(orphans), "allow_unmatched": allow,
            "examples": sorted(orphans, key=str)[:5],
            "ok": len(orphans) <= allow}


def check_key_uniqueness(rows, col, check_name="key-uniqueness"):
    """A natural key that maps N:1 resolves to whichever row it hits first - silently
    picking a wrong or blank one. Uniqueness is the precondition for trusting ANY join.
    A BLANK key is a sentinel, not a key: it cannot join, and as a map key it force-maps
    every keyless row onto one arbitrary value. Run on the DESTINATION too - a
    double-applied load mints duplicate keys there while every value stays right."""
    vals = [r.get(col) for r in rows]
    blank = sum(1 for v in vals if _blank(v))
    dupes = [k for k, n in Counter(v for v in vals if not _blank(v)).items() if n > 1]
    return {"check": check_name, "column": col, "duplicate_values": len(dupes),
            "blank_key_rows": blank, "examples": sorted(dupes, key=str)[:5],
            "ok": not dupes and not blank}


def _dest_map(dst, dk, value=None):
    """Destination rows keyed by dk - EXCLUDING blank and duplicated keys, which cannot
    prove anything: resolving them last-seen-wins is the exact trap the key step warns
    about. Returns (map, set_of_ambiguous_keys)."""
    counts = Counter(r.get(dk) for r in dst if not _blank(r.get(dk)))
    ambiguous = {k for k, n in counts.items() if n > 1}
    dmap = {}
    for r in dst:
        k = r.get(dk)
        if not _blank(k) and k not in ambiguous:
            dmap[k] = r.get(value, "") if value else r
    return dmap, ambiguous


def check_key_identity(src, dst, key_spec):
    allow_missing = int(key_spec.get("allow_missing", 0) or 0)
    """An id present in both systems is not evidence it MEANS the same thing. Compare an
    INDEPENDENT human-readable attribute; a low match rate is a re-keyed migration.
    The threshold is explicit and defaults to 1.0 - a silent tolerance is how 1% of rows
    stay attached to the wrong entity."""
    sk, dk = key_spec["source"], key_spec["destination"]
    ident = key_spec.get("identity")
    if not ident:
        return None
    si, di = ident["source"], ident["destination"]
    threshold = float(ident.get("min_match_rate", 1.0))
    dmap, ambiguous = _dest_map(dst, dk, value=di)
    compared = matched = missing = excluded = blank_src = blank_identity = 0
    mismatches = []
    for r in src:
        k = r.get(sk)
        if _blank(k):
            blank_src += 1
            continue
        if k in ambiguous:
            excluded += 1  # a duplicated destination key proves nothing either way
            continue
        if k not in dmap:
            missing += 1
            continue
        compared += 1
        pair = (r.get(si), dmap[k])
        if any(_blank(v) for v in pair):
            blank_identity += 1
        elif str(pair[0]).strip().casefold() == str(pair[1]).strip().casefold():
            matched += 1
        elif len(mismatches) < 5:
            mismatches.append({"key": k, "source": r.get(si), "destination": dmap[k]})
    rate = (matched / compared) if compared else 0.0
    return {"check": "key-identity", "compared": compared, "match_rate": round(rate, 4),
            "min_match_rate": threshold, "missing_in_destination": missing,
            "ambiguous_destination_keys": len(ambiguous), "excluded_ambiguous": excluded,
            "blank_source_keys": blank_src, "mismatch_examples": mismatches,
            # A source row the destination never received cannot have "matched". This
            # number was already computed and discarded, so 999 of 1000 rows missing
            # reported ok on a 100% match rate over the 1 that landed.
            "allow_missing": allow_missing,
            "blank_identity_rows": blank_identity,
            "ok": si != sk and di != dk and compared > 0 and not blank_src and not blank_identity
                  and rate >= threshold and missing <= allow_missing}


def check_reconciliation(src, dst, rec, key_spec, mapped):
    allow_missing = int(key_spec.get("allow_missing", 0) or 0)
    """Reconcile BY VALUE over the full population - step 5, executable. Row counts,
    keys, coverage and contract all pass while one mapped column's VALUES silently
    diverged; only comparing the landed value against the source, row by row, sees it.
    Destination keys that are blank or duplicated are EXCLUDED and never vouched for -
    and a comparison that covered zero rows is not a pass."""
    sk, dk = key_spec["source"], key_spec["destination"]
    include = set(rec.get("columns") or [])
    exclude = set(rec.get("exclude") or [])
    normalize = set(rec.get("normalize") or [])
    pairs = {s: d for s, d in mapped.items()
             if s != sk and s not in exclude and (not include or s in include)}
    dmap, ambiguous = _dest_map(dst, dk)

    absent = object()

    def norm(v):
        if not isinstance(v, str):
            return v
        if "trim" in normalize:
            v = v.strip()
        if "case" in normalize:
            v = v.lower()
        return v

    def same(a, b):
        na, nb = norm(a), norm(b)
        if type(na) is type(nb) and na == nb:
            return True
        return ("number" in normalize and _num(na) and _num(nb)
                and Decimal(str(na)) == Decimal(str(nb)))

    rows_compared = missing = 0
    by_column = Counter()
    examples = []
    for r in src:
        k = r.get(sk)
        if _blank(k) or k in ambiguous:
            continue
        drow = dmap.get(k)
        if drow is None:
            missing += 1
            continue
        rows_compared += 1
        for s_col, d_col in sorted(pairs.items()):
            if not same(r.get(s_col, absent), drow.get(d_col, absent)):
                by_column[s_col] += 1
                if len(examples) < 5:
                    examples.append({"key": k, "column": s_col, "source": r.get(s_col, "<absent>"),
                                     "destination": drow.get(d_col, "<absent>")})
    total = sum(by_column.values())
    return {"check": "value-reconciliation", "rows_compared": rows_compared,
            "columns_compared": sorted(pairs), "mismatched_values": total,
            "mismatches_by_column": dict(by_column), "missing_in_destination": missing,
            "ambiguous_destination_keys": len(ambiguous), "examples": examples,
            # Three ways to compare nothing and call it success: no rows, no columns
            # (a typo in reconcile.columns silently empties the pair list), and rows
            # the destination never received.
            "allow_missing": allow_missing,
            "ok": rows_compared > 0 and bool(pairs) and total == 0
                  and missing <= allow_missing}


def check_column_coverage(src, dst, spec):
    """A row census cannot see a column that was never carried: every row moves, one field
    is silently absent, the count is perfect. Every source column must be ACCOUNTED for."""
    src_cols = {col for row in src for col in row}
    mapped = set((spec.get("mapped") or {}).keys())
    dropped = set(spec.get("dropped") or [])
    defaulted = set(spec.get("defaulted") or [])
    unaccounted = sorted(src_cols - mapped - dropped - defaulted)
    dst_cols = {col for row in dst for col in row}
    missing_targets = sorted(v for v in (spec.get("mapped") or {}).values() if v not in dst_cols)
    return {"check": "column-coverage", "source_columns": len(src_cols),
            "unaccounted": unaccounted, "mapped_target_missing": missing_targets,
            "ok": not unaccounted and not missing_targets}


def check_coverage(src, dst, cov):
    """'Transformed + skipped + deferred must sum to the input' is a countable claim -
    declare the skips and the census stops being decorative. A shortfall nobody declared
    is the 'it ran clean over a subset' failure, exactly."""
    skipped = int(cov.get("skipped", 0) or 0)
    deferred = int(cov.get("deferred", 0) or 0)
    expected = len(src) - skipped - deferred
    return {"check": "coverage-summation", "source_rows": len(src),
            "skipped_declared": skipped, "deferred_declared": deferred,
            "expected_destination_rows": expected, "destination_rows": len(dst),
            "ok": expected == len(dst)}


def check_grain(src, dst, spec):
    """A one-to-many collapsed to one-to-one destroys information; a load applied twice
    FANS OUT instead. Both leave plausible-looking totals - compare children-per-parent
    in BOTH directions."""
    sp, dp = spec["source_parent"], spec["destination_parent"]
    s = Counter(r.get(sp, "") for r in src)
    d = Counter(r.get(dp, "") for r in dst)
    lost = [{"parent": k, "source_rows": v, "destination_rows": d.get(k, 0)}
            for k, v in s.items() if d.get(k, 0) < v]
    gained = [{"parent": k, "source_rows": s.get(k, 0), "destination_rows": v}
              for k, v in d.items() if v > s.get(k, 0)]
    return {"check": "grain", "source_max_per_parent": max(s.values()) if s else 0,
            "destination_max_per_parent": max(d.values()) if d else 0,
            "parents_losing_rows": len(lost), "parents_gaining_rows": len(gained),
            "examples": (lost + gained)[:5], "ok": not lost and not gained}


def check_contract(dst, contract):
    """Derive the contract from the DESTINATION. A store with weak enforcement - free-text
    enums, permissive parsing - accepts every one of these without an error."""
    out = []
    for col, rule in contract.items():
        vals = [r.get(col, "") for r in dst]
        # A sentinel string is present as text and absent in meaning: "None", "NULL", "nan".
        # Counting it as present let every required column pass while holding no value.
        # A value the spec DECLARED valid is not a sentinel, whatever it looks like: an enum
        # listing "NA" means Namibia, and the tool does not get to overrule the declaration.
        declared = {str(x) for x in (rule.get("values") or [])}
        sentinel_on = rule.get("sentinels", True)

        def _sent(v):
            return sentinel_on and str(v) not in declared and _is_sentinel(v)

        present = [v for v in vals if v not in (None, "") and not _sent(v)]
        sentinels = [v for v in vals if v not in (None, "") and _sent(v)]
        viol = []
        if sentinels:
            viol.append({"rule": "sentinel", "rows": len(sentinels),
                         "examples": sorted(set(map(str, sentinels)))[:5]})
        if rule.get("required") and len(present) != len(vals):
            viol.append({"rule": "required", "empty_rows": len(vals) - len(present)})
        if len(vals) and not present:
            viol.append({"rule": "all-null", "rows": len(vals)})
        t = rule.get("type")
        if t == "int":
            bad = [v for v in present if not _int(v)]
            if bad:
                viol.append({"rule": "int", "non_integer": len(bad), "examples": bad[:5]})
        if t == "number":
            bad = [v for v in present if not _num(v)]
            if bad:
                viol.append({"rule": "number", "non_numeric": len(bad), "examples": bad[:5]})
        if t == "date":
            bad = [v for v in present if not _date(v)]
            if bad:
                viol.append({"rule": "date", "non_date": len(bad), "examples": bad[:5]})
        if t == "enum":
            allowed = set(rule.get("values") or [])
            bad = sorted({v for v in present if v not in allowed})
            if bad:
                viol.append({"rule": "enum", "unexpected_values": bad[:5]})
        if "min" in rule:
            bad = [v for v in present if _num(v) and Decimal(str(v)) < Decimal(str(rule["min"]))]
            if bad:
                viol.append({"rule": "min", "below": len(bad), "examples": bad[:5]})
        if "max" in rule:
            bad = [v for v in present if _num(v) and Decimal(str(v)) > Decimal(str(rule["max"]))]
            if bad:
                viol.append({"rule": "max", "above": len(bad), "examples": bad[:5]})
        if viol:
            out.append({"column": col, "violations": viol})
    return {"check": "destination-contract", "columns_checked": len(contract),
            "failing_columns": out, "ok": not out}


def check_counterexamples(src, cases):
    """An inferred meaning is a HYPOTHESIS. The counterexample query is its test: rows where
    the NAME predicts one thing and the authoritative field says another. Zero supports it;
    any refute it, and the count is the blast radius."""
    out = []
    for c in cases:
        when, contra = c.get("source_when", {}), c.get("contradicted_by", {})
        hits = selected = 0
        for r in src:
            if not _when_match(r, when):
                continue
            selected += 1
            if any((r.get(k, "") in vs) for k, vs in contra.items()):
                hits += 1
        # selected == 0 means source_when matched no rows: the hypothesis was never
        # actually tested, which is not the same as surviving the test
        # selected == 0 means source_when matched nothing. Usually a VALUE mismatch the
        # column-name check cannot see - "1" against a column holding "true" - and a
        # hypothesis never tested is not one that survived. Where the condition genuinely
        # does not arise in this dataset, say so with allow_no_match.
        allow_none = bool(c.get("allow_no_match"))
        out.append({"name": c.get("name", "?"), "source_rows_selected": selected,
                    "allow_no_match": allow_none, "contradicting_rows": hits,
                    "ok": hits == 0 and (selected > 0 or allow_none)})
    return {"check": "counterexamples", "cases": out, "ok": all(c["ok"] for c in out)}


def check_exclusivity(src, dst, cases):
    """Mutually exclusive states BOTH asserted on one row - and whether the transform
    resolved them the right way round.

    Legacy systems routinely leave contradictory flags set: a success flag written when an
    operation is SUBMITTED and never cleared when it later fails, alongside the status field
    that records the real outcome. The row then asserts two things that cannot both be true.

    Detecting the contradiction is not enough, and this is the expensive half: what matters
    is which one WINS. A transform that reads the flag rather than the authoritative status
    migrates failures as successes - a complete-looking result where the money is wrong.
    So declare the precedence (states are listed HIGHEST first) and verify the destination
    actually landed on the winner for every row.

    Source contradictions are REPORTED but do not fail - the mess is a property of the
    legacy data, not of your transform. Resolving it wrongly is what fails. An affected
    source row the destination never received is COUNTED and fails too (declare
    `allow_missing` if the skips were deliberate): the rows this check exists for are
    exactly the ones a wrong transform drops. Blank or duplicated destination keys cannot
    be verified - they are excluded and counted, never resolved last-seen-wins.
    """
    out = []
    for c in cases:
        states = c["states"]
        col = c["destination_column"]
        sk, dk = c["key"]["source"], c["key"]["destination"]
        allow_missing = int(c.get("allow_missing", 0) or 0)
        dmap, ambiguous = _dest_map(dst, dk)
        conflicts = violations = checked = missing = 0
        examples = []
        for r in src:
            matched = [s for s in states if _when_match(r, s["when"])]
            if not matched:
                continue
            if len(matched) > 1:
                conflicts += 1
            winner = matched[0]                      # list order IS the precedence
            k = r.get(sk)
            if not _blank(k) and k in ambiguous:
                continue  # unverifiable either way; counted (and failed) via ambiguous
            drow = None if _blank(k) else dmap.get(k)
            if drow is None:
                missing += 1
                continue
            checked += 1
            got = drow.get(col, "")
            if got != winner["destination_value"]:
                violations += 1
                if len(examples) < 5:
                    examples.append({"key": k, "matched": [m["name"] for m in matched],
                                     "expected": winner["destination_value"], "got": got})
        out.append({"name": c.get("name", "?"), "rows_checked": checked,
                    "source_contradictions": conflicts,
                    "precedence_violations": violations,
                    "missing_in_destination": missing, "allow_missing": allow_missing,
                    "ambiguous_destination_keys": len(ambiguous), "examples": examples,
                    # checked == 0 means the when-clauses matched nothing - usually a
                    # misspelled column, never evidence of correctness
                    "ok": checked > 0 and violations == 0
                          and missing <= allow_missing and not ambiguous})
    return {"check": "exclusivity-precedence", "cases": out,
            "ok": all(c["ok"] for c in out)}


def check_evidence(spec):
    """Every semantic decision carries the rung of evidence it rests on.

    A meaning read off a column name and a meaning derived from the code that writes the
    column print identically in a mapping. The skill's intake step ranks the evidence
    (1 code read, 2 running system observed, 3 schema only) and rules that at rung 3 a
    meaning is not declared but BLOCKED, naming the code or the person that unblocks it.
    This is the enforceable slice of that rule: not whether the rung is true - the tool
    cannot know that - but that each decision HAS one, that a derived one names its source,
    that a rung-3 one is blocked rather than declared, and that a precedence the transform
    actually applied (`exclusivity`) rests on rung 1 or 2.
    """
    ev = spec.get("evidence")
    if ev is None:
        # only reached when exclusivity forced the check: a precedence was APPLIED to the
        # data, and nothing on the record says what that ruling rests on
        return {"check": "evidence-rung", "ok": False,
                "finding": "exclusivity declares a precedence the transform applied, but no "
                           "evidence section records the rung it rests on - a precedence with "
                           "no recorded evidence is a guess indistinguishable from a derivation",
                "fix": "declare evidence.decisions with kind 'precedence', rung 1 or 2, and "
                       "the code or observation it came from"}
    cases = []
    derived = observed = blocked = 0
    for d in ev.get("decisions") or []:
        rung = d["rung"]
        is_blocked = bool(d.get("blocked"))
        problems = []
        if rung == 3 and not is_blocked:
            problems.append("declared at rung 3 (schema only) - a name is not evidence; "
                            "mark it blocked and name what unblocks it, or raise the rung by "
                            "reading the code")
        if is_blocked and not d.get("unblocked_by"):
            problems.append("blocked with nobody named to unblock it - a parked guess")
        if rung in (1, 2) and not is_blocked and not d.get("source"):
            problems.append("rung %d with no source named - say which code or observation "
                            "it came from" % rung)
        if rung == 1 and not is_blocked and not problems:
            derived += 1
        elif rung == 2 and not is_blocked and not problems:
            observed += 1
        elif is_blocked and not problems:
            blocked += 1
        cases.append({"name": d["decision"], "kind": d.get("kind"), "rung": rung,
                      "blocked": is_blocked, "problems": problems, "ok": not problems})
    if spec.get("exclusivity") is not None:
        covered = [c for c in cases if c["kind"] == "precedence" and c["ok"]
                   and not c["blocked"] and c["rung"] in (1, 2)]
        if not covered:
            cases.append({"name": "exclusivity precedence", "kind": "precedence",
                          "problems": ["a precedence was applied to the data but no decision "
                                       "of kind 'precedence' at rung 1 or 2 records what it "
                                       "rests on"], "ok": False})
    return {"check": "evidence-rung", "source_rung": ev["source_rung"],
            "destination_rung": ev["destination_rung"], "decisions": len(cases),
            "derived": derived, "observed": observed, "blocked": blocked,
            "cases": cases, "ok": all(c["ok"] for c in cases)}


def check_merge(spec, dst, path):
    """Several sources folded into one destination: does every source row appear in the merge
    ledger exactly once, does every merged row have exactly one golden row, and do the two
    SILENT consolidation errors show up as counts?

    A FALSE MERGE (two real entities became one row) and a FALSE SPLIT (one entity stayed two
    rows) both reconcile clean per source-destination pair: every value matches its own source.
    The ledger - (source, source_key, destination_key, action) with action in landed / merged /
    skipped / deferred - is the coverage arithmetic ACROSS sources: sum of source rows =
    landed + merged + skipped + deferred, which is only checkable row by row. Given an
    independent attribute per source (one the match rule did NOT use), merged groups whose
    members disagree on it are false-merge candidates and FAIL past a declared allowance;
    distinct landed rows that share it are false-split candidates, REPORTED, blocking only on a
    declared threshold, because a shared attribute is a row to look at rather than proof.
    A same-source merge (two rows of one system folded together) is an intra-source duplicate
    decision and must be declared, not slipped into the cross-source match.
    """
    m = spec["merge"]
    ledger = read(path(m["ledger"]))
    dkey = m["destination_key"]
    ident_cols = (m.get("identity") or {}).get("sources") or {}

    def norm(v):
        return (v or "").strip().casefold()

    required = {"source", "source_key", "destination_key", "action"}
    missing_cols = sorted(required - set(ledger[0].keys())) if ledger else sorted(required)
    unknown_actions = sum(1 for r in ledger if r.get("action") not in MERGE_ACTIONS)
    counts = {a: sum(1 for r in ledger if r.get("action") == a) for a in MERGE_ACTIONS}

    sources_out, src_rows_by, source_rows_total = {}, {}, 0
    for name, p in m["sources"].items():
        rows = read(path(p))
        kcol = m["source_keys"][name]
        by_key = {r.get(kcol): r for r in rows if not _blank(r.get(kcol))}
        src_rows_by[name] = by_key
        headers = set(rows[0].keys()) if rows else set()
        # a named column that is not in the file selects nothing and prints a reassuring
        # zero; that is a spec-references finding, not a clean result
        for label, col in ((name + "." + kcol, kcol), (name + "." + str(ident_cols.get(name)), ident_cols.get(name))):
            if col and headers and col not in headers:
                missing_cols.append(label)
        source_rows_total += len(rows)
        seen = {}
        for r in ledger:
            if r.get("source") == name:
                seen[r.get("source_key")] = seen.get(r.get("source_key"), 0) + 1
        missing = [k for k in by_key if k not in seen]
        sources_out[name] = {"rows": len(rows), "ledger_rows": sum(seen.values()),
                             "blank_keys": len(rows) - len(by_key),
                             "missing_from_ledger": len(missing),
                             "duplicated_in_ledger": sum(1 for n in seen.values() if n > 1),
                             "not_in_source": sum(1 for k in seen if k not in by_key),
                             "examples_missing": missing[:5]}

    landed_by_dest, groups = {}, {}
    for r in ledger:
        a = r.get("action")
        if a == "landed":
            landed_by_dest.setdefault(r.get("destination_key"), []).append(r)
        if a in ("landed", "merged"):
            groups.setdefault(r.get("destination_key"), []).append(r)
    merged_into_none = sum(1 for r in ledger if r.get("action") == "merged"
                           and not landed_by_dest.get(r.get("destination_key")))
    multiple_golden = sum(1 for v in landed_by_dest.values() if len(v) > 1)
    dest_keys = {r.get(dkey) for r in dst if not _blank(r.get(dkey))}
    landed_not_in_dest = sum(1 for k in landed_by_dest if k not in dest_keys)
    destination_only = len(dest_keys - set(landed_by_dest))
    same_source = 0
    for members in groups.values():
        per = {}
        for r in members:
            per[r.get("source")] = per.get(r.get("source"), 0) + 1
        if any(n > 1 for n in per.values()):
            same_source += 1

    conflicting, conflict_examples, split_candidates = 0, [], 0
    if ident_cols:
        def attr(r):
            row = src_rows_by.get(r.get("source"), {}).get(r.get("source_key"))
            col = ident_cols.get(r.get("source"))
            return norm(row.get(col)) if (row is not None and col) else ""
        for k, members in groups.items():
            if len(members) < 2:
                continue
            vals = {attr(r) for r in members} - {""}
            if len(vals) > 1:
                conflicting += 1
                if len(conflict_examples) < 5:
                    conflict_examples.append({"destination_key": k, "values": sorted(vals)})
        by_attr = {}
        for k, members in landed_by_dest.items():
            for r in members:
                a = attr(r)
                if a:
                    by_attr.setdefault(a, set()).add(k)
        split_candidates = sum(1 for ks in by_attr.values() if len(ks) > 1)

    allow_dest_only = int(m.get("allow_destination_only", 0) or 0)
    max_conf = int(m.get("max_conflicting_merges", 0) or 0)
    max_split = m.get("max_split_candidates")
    per_source_ok = all(v["missing_from_ledger"] == 0 and v["duplicated_in_ledger"] == 0
                        and v["not_in_source"] == 0 and v["blank_keys"] == 0
                        for v in sources_out.values())
    return {"check": "merge-ledger", "sources": sources_out, "source_rows": source_rows_total,
            "landed": counts["landed"], "merged": counts["merged"], "skipped": counts["skipped"],
            "deferred": counts["deferred"],
            "arithmetic_holds": source_rows_total == sum(counts.values()),
            "destination_rows": len(dest_keys), "destination_only": destination_only,
            "allow_destination_only": allow_dest_only,
            "merged_into_no_golden_row": merged_into_none, "multiple_golden_rows": multiple_golden,
            "landed_not_in_destination": landed_not_in_dest,
            "same_source_merges": same_source,
            "allow_same_source_merges": bool(m.get("allow_same_source_merges")),
            "conflicting_merges": conflicting, "max_conflicting_merges": max_conf,
            "conflicting_merge_examples": conflict_examples,
            "split_candidates": split_candidates, "max_split_candidates": max_split,
            "unknown_actions": unknown_actions, "missing_columns": missing_cols,
            "ok": (not missing_cols and unknown_actions == 0 and per_source_ok
                   and merged_into_none == 0 and multiple_golden == 0 and landed_not_in_dest == 0
                   and destination_only <= allow_dest_only
                   and (same_source == 0 or bool(m.get("allow_same_source_merges")))
                   and conflicting <= max_conf
                   and (max_split is None or split_candidates <= max_split))}


def check_provenance(entries):
    """An artifact older than the data it maps is stale by construction - it cannot know
    about anything created since. Staleness is invisible in the output. An entry missing
    either date, or carrying a non-ISO date (lexicographic comparison lies about
    '06/01/2026'), proves nothing - that is a failure, not a pass."""
    stale, invalid = [], []
    for e in entries:
        d, x = e.get("dated"), e.get("data_extracted")
        if not d or not x:
            invalid.append({"artifact": e.get("artifact", "?"),
                            "problem": "missing dated/data_extracted"})
            continue
        try:
            dd, xx = date.fromisoformat(str(d)), date.fromisoformat(str(x))
        except ValueError:
            invalid.append({"artifact": e.get("artifact", "?"),
                            "problem": "dates must be ISO YYYY-MM-DD"})
            continue
        if dd < xx:
            stale.append(e)
    return {"check": "provenance", "artifacts": len(entries), "stale": stale,
            "invalid": invalid, "ok": not stale and not invalid}


def check_spec_references(spec, src, dst):
    """Every column a spec NAMES must exist in the file it names it against.

    Spec VALUES were already strict - an unknown section or rule key exits 2. Spec
    REFERENCES were not: a column name inside reconcile.columns, grain.*_parent, a contract
    key, or a `when` predicate was compared against headers that need not contain it, and a
    miss simply selected nothing. That inverts the tool's purpose, because the check still
    prints `ok`: a typo does not weaken verification, it silently removes it while leaving
    the reassuring line in place. `state` for `status` is the whole exploit.
    """
    sh = {col for row in src for col in row}
    dh = {col for row in dst for col in row}
    bad = []

    def want(col, headers, side, where):
        if col and headers and col not in headers:
            bad.append("%s: '%s' is not a column in the %s" % (where, col, side))

    key = spec.get("key") or {}
    for side, headers in (("source", sh), ("destination", dh)):
        want(key.get(side), headers, side, "key." + side)
        want((key.get("identity") or {}).get(side), headers, side, "key.identity." + side)
    rec = spec.get("reconcile")
    if isinstance(rec, dict):
        mapped = (spec.get("columns") or {}).get("mapped") or {}
        for c in (rec.get("columns") or []):
            if c not in mapped:
                bad.append("reconcile.columns: '%s' is not in columns.mapped" % c)
        for c in (rec.get("exclude") or []):
            if c not in mapped:
                bad.append("reconcile.exclude: '%s' is not in columns.mapped" % c)
    g = spec.get("grain")
    if isinstance(g, dict) and g:
        want(g.get("source_parent"), sh, "source", "grain.source_parent")
        want(g.get("destination_parent"), dh, "destination", "grain.destination_parent")
    for col in (spec.get("contract") or {}):
        want(col, dh, "destination", "contract")
    for c in (spec.get("counterexamples") or []):
        for col in (c.get("source_when") or {}):
            want(col, sh, "source", "counterexamples.source_when")
        for col in (c.get("contradicted_by") or {}):
            want(col, sh, "source", "counterexamples.contradicted_by")
    for c in (spec.get("exclusivity") or []):
        want(c.get("destination_column"), dh, "destination", "exclusivity.destination_column")
        for st in (c.get("states") or []):
            for col in (st.get("when") or {}):
                want(col, sh, "source", "exclusivity.states.when")
    return {"check": "spec-references", "checked_names": True,
            "unknown": sorted(bad), "ok": not bad}


def run(spec, base="."):
    def path(p):
        return p if os.path.isabs(p) else os.path.join(base, p)
    src = read(path(spec["source"])) if spec.get("source") else []
    dst = read(path(spec["destination"])) if spec.get("destination") else []
    # an empty declared input is the classic wrong-WHERE extract: it passes every
    # downstream check by having nothing to fail on. Empty is a BLOCK unless declared.
    empty = [side for side, rows, declared in (("source", src, spec.get("source")),
                                               ("destination", dst, spec.get("destination")))
             if declared and not rows]
    results_pre = [check_spec_references(spec, src, dst)]
    census = {"check": "row-census", "source_rows": len(src), "destination_rows": len(dst),
              "ok": not empty or bool(spec.get("allow_empty"))}
    if empty:
        census["empty_inputs"] = empty
    results = results_pre + [census]
    if spec.get("key"):
        results.append(check_key_uniqueness(src, spec["key"]["source"]))
        if spec.get("destination"):
            results.append(check_key_uniqueness(dst, spec["key"]["destination"],
                                                "key-uniqueness-destination"))
            results.append(check_destination_provenance(src, dst, spec["key"]))
        ident = check_key_identity(src, dst, spec["key"])
        if ident:
            results.append(ident)
    if spec.get("reconcile") is not None:
        results.append(check_reconciliation(src, dst, spec["reconcile"], spec["key"],
                                            spec["columns"]["mapped"]))
    if spec.get("columns") is not None:
        results.append(check_column_coverage(src, dst, spec["columns"]))
    if spec.get("coverage") is not None:
        results.append(check_coverage(src, dst, spec["coverage"]))
    if spec.get("grain") is not None:
        results.append(check_grain(src, dst, spec["grain"]))
    if spec.get("contract") is not None:
        results.append(check_contract(dst, spec["contract"]))
    if spec.get("counterexamples") is not None:
        results.append(check_counterexamples(src, spec["counterexamples"]))
    if spec.get("exclusivity") is not None:
        results.append(check_exclusivity(src, dst, spec["exclusivity"]))
    if spec.get("provenance") is not None:
        results.append(check_provenance(spec["provenance"]))
    if spec.get("merge") is not None:
        # not in OPTIONAL_CHECKS on purpose: a single-source spec has nothing to merge, and
        # announcing it NOT RUN on every run is the false alarm that gets the table ignored
        results.append(check_merge(spec, dst, path))
    if spec.get("evidence") is not None or spec.get("exclusivity") is not None:
        # exclusivity means a precedence was APPLIED, which forces the question of what
        # it rests on even when no evidence section was declared
        results.append(check_evidence(spec))
    return results


# What each optional section buys you, and therefore what its ABSENCE costs. The wording is
# the cost, not the feature: a reader scanning output needs to see what went unverified, not
# what they could have configured.
OPTIONAL_CHECKS = [
    ("reconcile",       "value-reconciliation",
     "landed values were never compared to the source"),
    ("key",             "key-identity",
     "nothing verified that rows attached to the right entity"),
    ("exclusivity",     "exclusivity-precedence",
     "no precedence declared - a row asserting two contradictory states resolves however the "
     "transform happened to write it"),
    ("counterexamples", "counterexamples",
     "no inferred field meaning was ever tested against the authoritative column"),
    ("contract",        "destination-contract",
     "types, enums, ranges and required-ness were never asserted on the destination"),
    ("grain",           "grain",
     "a one-to-many flattened to one-to-one would not have been noticed"),
    ("columns",         "column-coverage",
     "a source column that was never carried would leave every row count perfect"),
    ("coverage",        "coverage-summation",
     "row totals were never summed - a partially applied load would not have been noticed"),
    ("provenance",      "provenance",
     "a hand-supplied mapping older than the data it maps was never checked for staleness"),
    ("evidence",        "evidence-rung",
     "no evidence rung recorded for any semantic decision - a meaning read off a column "
     "name prints exactly like one derived from the code"),
]


def not_run(spec):
    """Every discipline step this run did NOT perform, so silence cannot read as a pass.

    The tool's own rule is that zero rows compared is not a pass. This applies it one level
    up: a spec that omits a section prints an unbroken column of `ok` while that entire class
    of defect goes unexamined, and the output looks identical to a run that checked
    everything. Naming the absences turns "nobody thought about it" into a line you can read.

    Reported, NEVER fatal. Declining a check is a legitimate decision - many sections do not
    apply to a given migration. What is not legitimate is that decision being invisible.

    Judgment is the boundary here. The tool cannot know whether your precedence rule is
    right, whether the census was thorough, or whether the fallback you chose is sane. It can
    only know whether you declared one. That is the whole enforceable slice: presence of a
    decision, never its correctness.

    PRESENCE, not truthiness - an empty `reconcile: {}` is a real declaration meaning "every
    mapped column", and reading it as absent would announce a check that actually ran.
    """
    return [(check, why) for section, check, why in OPTIONAL_CHECKS
            if section not in spec
            # exclusivity forces evidence-rung to RUN (and fail) rather than sit out
            and not (section == "evidence" and "exclusivity" in spec)]


def main():
    ap = argparse.ArgumentParser(description="mechanical migration checks")
    ap.add_argument("--spec", required=True)
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args()
    with open(a.spec, encoding="utf-8") as f:
        spec = json.load(f, parse_float=Decimal)
    errors = validate_spec(spec)
    if errors:
        # a misdeclared spec is not a passing run - and not a check failure either
        for e in errors:
            print("SPEC ERROR: %s" % e, file=sys.stderr)
        sys.exit(2)
    results = run(spec, os.path.dirname(os.path.abspath(a.spec)))
    failed = [r for r in results if not r.get("ok", True)]
    if a.json:
        print(json.dumps({"results": results, "failed": len(failed),
                          "not_run": [{"check": n, "why": w} for n, w in not_run(spec)]}, indent=2, default=str))
    else:
        for name, why in not_run(spec):
            print("--    %s (NOT RUN: %s)" % (name, why))
        # How much a passing check actually examined belongs in the DEFAULT output. Printing
        # fields only on failure meant `match_rate: 0.0`, `columns_compared: []` and a
        # neutralising `allow_missing: 99999` all lived in --json, which nobody runs, while
        # the human read one reassuring word. An escape hatch that hides when it works is
        # not an escape hatch, it is a blind spot.
        EVIDENCE = ("rows_compared", "columns_compared", "compared", "match_rate",
                    "min_match_rate", "rows_checked", "source_rows_selected",
                    "missing_in_destination", "allow_missing", "allow_unmatched",
                    "unmatched_in_source", "columns_checked", "source_rows",
                    "source_rung", "destination_rung", "decisions", "derived", "observed",
                    "blocked", "landed", "merged", "skipped", "deferred", "destination_only",
                    "same_source_merges", "conflicting_merges", "split_candidates")
        for r in results:
            print(("FAIL  " if not r.get("ok", True) else "ok    ") + r["check"])
            if r.get("ok", True):
                shown = ["%s=%s" % (k, json.dumps(r[k], default=str)) for k in EVIDENCE
                         if k in r and r[k] is not None and r[k] is not True]
                if shown:
                    print("        " + "  ".join(shown)[:150])
            if not r.get("ok", True):
                # cases-shaped checks print each FAILING case's fields, not one blob
                multi = "cases" in r
                for d in (r["cases"] if multi else [r]):
                    if multi:
                        if d.get("ok", True):
                            continue
                        print("      case: %s" % d.get("name", "?"))
                    for k, v in d.items():
                        # 0 and 0.0 are EVIDENCE (a 0.0 match rate is the whole
                        # finding); only genuinely empty values are elided
                        if k in ("check", "ok", "name") or v is None or v == "" \
                                or v == [] or v == {}:
                            continue
                        print("        %s: %s" % (k, json.dumps(v, default=str)[:160]))
        # The count of failures is not the whole verdict: "0/1 checks failed" reads as
        # success on a spec that declared almost nothing. Coverage belongs in the summary.
        skipped = not_run(spec)
        summary = "\n%d/%d checks failed" % (len(failed), len(results))
        if skipped:
            summary += "  |  %d NOT RUN - this proves less than it looks like" % len(skipped)
        print(summary)
    # a failing check is a BLOCK: the transform is not proven
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
