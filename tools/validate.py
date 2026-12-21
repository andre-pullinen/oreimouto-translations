#!/usr/bin/env python3
"""
Validation Tool for OreImouto Translation Packs.
Verifies syntax, UTF-8 encoding (no BOM), canonical speaker IDs, scenario row alignment, and manifest schema.
"""

import argparse
import csv
import io
import json
import os
import re
import struct
import sys
from typing import Dict, List, Optional, Pattern, Set, Tuple

REQUIRED_MANIFEST_KEYS = {"id", "locale", "name", "short", "version", "description", "team", "translators"}
REQUIRED_ROOT_CSVS = {
    "speakers.csv": ["SPEAKER_ID", "NAME"],
    "scene_titles.csv": ["SCENE_ID", "TITLE"],
    "toasts.csv": ["TOAST_KEY", "TEXT"],
    "ores.csv": ["ORE_ID", "TITLE", "DESCRIPTION"],
    "osis.csv": ["KEY", "STYLE", "TEXT"],
    "danmaku.csv": ["GROUP", "INDEX", "TEXT"],
    "bgm.csv": ["TRACK_ID", "TITLE"],
    "ui.csv": ["KEY", "TEXT"],
}
SCENARIO_COLUMNS = ["ID", "SPEAKER", "TEXT"]


class ValidationError:
    def __init__(self, file_path: str, message: str, line_num: int = None):
        self.file_path = file_path
        self.message = message
        self.line_num = line_num

    def __str__(self):
        if self.line_num is not None:
            return f"  [ERROR] {self.file_path}:{self.line_num} -> {self.message}"
        return f"  [ERROR] {self.file_path} -> {self.message}"


def check_file_encoding(path: str) -> List[ValidationError]:
    errors = []
    try:
        with open(path, "rb") as f:
            raw = f.read(3)
            if raw == b"\xef\xbb\xbf":
                errors.append(ValidationError(path, "File has UTF-8 BOM, standard UTF-8 without BOM required."))
        with open(path, "r", encoding="utf-8") as f:
            f.read()
    except UnicodeDecodeError as e:
        errors.append(ValidationError(path, f"Invalid UTF-8 encoding: {e}"))
    except Exception as e:
        errors.append(ValidationError(path, f"Failed to read file: {e}"))
    return errors


def load_canonical_speakers(template_speakers_path: str) -> Set[str]:
    canonical = set()
    if not os.path.isfile(template_speakers_path):
        return canonical
    with open(template_speakers_path, "r", encoding="utf-8") as f:
        reader = csv.reader(f)
        header = next(reader, None)
        for row in reader:
            if row and row[0].strip():
                canonical.add(row[0].strip())
    return canonical


def validate_manifest_json(path: str, expected_locale: str) -> List[ValidationError]:
    errors = check_file_encoding(path)
    if errors:
        return errors

    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception as e:
        return [ValidationError(path, f"JSON parse error: {e}")]

    for k in REQUIRED_MANIFEST_KEYS:
        if k not in data or data[k] is None or data[k] == "":
            errors.append(ValidationError(path, f"Missing or empty required manifest field: '{k}'"))

    translators = data.get("translators")
    if translators is not None and not isinstance(translators, list):
        errors.append(ValidationError(path, f"Field 'translators' must be a list of strings"))

    tags = data.get("tags")
    if tags is not None and not isinstance(tags, (dict, list)):
        errors.append(ValidationError(path, f"Field 'tags' must be a dictionary or list"))

    fonts = data.get("fonts")
    if fonts is not None and not isinstance(fonts, dict):
        errors.append(ValidationError(path, f"Field 'fonts' must be a dictionary"))

    links = data.get("links")
    if links is not None and not isinstance(links, dict):
        errors.append(ValidationError(path, f"Field 'links' must be a dictionary"))

    loc = data.get("locale", "").strip().lower()
    if loc != expected_locale and not loc.startswith(expected_locale + "_") and not loc.startswith(expected_locale + "-"):
        errors.append(ValidationError(path, f"Locale in manifest ('{loc}') does not match directory ('{expected_locale}')"))

    ui_only = data.get("ui_only")
    if ui_only is not None and not isinstance(ui_only, bool):
        errors.append(ValidationError(path, "Field 'ui_only' must be a boolean"))

    return errors


def _validate_ui_csv_keys(path: str, rows: List[List[str]], template_ui_keys: Set[str]) -> List[ValidationError]:
    errors = []
    seen: Set[str] = set()
    for idx, r in enumerate(rows, start=2):
        key = r[0].strip() if r else ""
        if not key:
            errors.append(ValidationError(path, "Empty KEY in ui.csv", idx))
            continue
        if key in seen:
            errors.append(ValidationError(path, f"Duplicate KEY '{key}' in ui.csv", idx))
        seen.add(key)

    if template_ui_keys:
        missing = sorted(template_ui_keys - seen)
        if missing:
            errors.append(
                ValidationError(
                    path,
                    f"Missing {len(missing)} key(s) from template/ui.csv: {missing[:5]}{'...' if len(missing) > 5 else ''}",
                )
            )
    return errors


def _validate_osis_csv_rows(path: str, rows: List[List[str]]) -> List[ValidationError]:
    errors = []
    seen: Set[str] = set()
    allowed_styles = {"normal", "shout", ""}
    for idx, r in enumerate(rows, start=2):
        key = r[0].strip() if r else ""
        if not key:
            errors.append(ValidationError(path, "Empty KEY in osis.csv", idx))
            continue
        if key in seen:
            errors.append(ValidationError(path, f"Duplicate KEY '{key}' in osis.csv", idx))
        seen.add(key)
        style = r[1].strip().lower() if len(r) > 1 else ""
        if style not in allowed_styles:
            errors.append(ValidationError(path, f"Unexpected STYLE '{style}' for KEY '{key}'", idx))
    return errors


def _validate_danmaku_csv_rows(path: str, rows: List[List[str]]) -> List[ValidationError]:
    errors = []
    seen: Set[Tuple[int, int]] = set()
    for idx, r in enumerate(rows, start=2):
        g_raw = r[0].strip() if len(r) > 0 else ""
        i_raw = r[1].strip() if len(r) > 1 else ""
        if not g_raw.isdigit() or not i_raw.isdigit():
            errors.append(ValidationError(path, f"GROUP/INDEX must be non-negative integers (got '{g_raw}', '{i_raw}')", idx))
            continue
        key = (int(g_raw), int(i_raw))
        if key in seen:
            errors.append(ValidationError(path, f"Duplicate (GROUP, INDEX) = {key} in danmaku.csv", idx))
        seen.add(key)
    return errors


def validate_csv_table(path: str, expected_header: List[str]) -> Tuple[List[ValidationError], List[List[str]]]:
    errors = check_file_encoding(path)
    rows = []
    if errors:
        return errors, rows

    try:
        with open(path, "r", encoding="utf-8") as f:
            reader = csv.reader(f)
            header = next(reader, None)
            if header is None:
                errors.append(ValidationError(path, "File is completely empty"))
                return errors, rows

            clean_header = [h.strip() for h in header]
            if clean_header != expected_header:
                errors.append(
                    ValidationError(
                        path,
                        f"Invalid CSV header: expected {expected_header}, got {clean_header}",
                        1,
                    )
                )

            for line_idx, r in enumerate(reader, start=2):
                if len(r) != len(expected_header):
                    errors.append(
                        ValidationError(
                            path,
                            f"Column count mismatch: expected {len(expected_header)}, got {len(r)}",
                            line_idx,
                        )
                    )
                rows.append(r)
    except Exception as e:
        errors.append(ValidationError(path, f"CSV parsing failed: {e}"))

    return errors, rows


def validate_speakers(path: str, canonical_speakers: Set[str]) -> List[ValidationError]:
    errors, rows = validate_csv_table(path, REQUIRED_ROOT_CSVS["speakers.csv"])
    if errors:
        return errors

    seen_ids = set()
    for idx, r in enumerate(rows, start=2):
        if not r or not r[0].strip():
            continue
        spk_id = r[0].strip()
        name = r[1].strip() if len(r) > 1 else ""

        if spk_id in seen_ids:
            errors.append(ValidationError(path, f"Duplicate SPEAKER_ID: '{spk_id}'", idx))
        seen_ids.add(spk_id)

        if not spk_id.startswith("SPK_"):
            errors.append(ValidationError(path, f"Speaker ID '{spk_id}' must start with 'SPK_'", idx))

        if canonical_speakers and spk_id not in canonical_speakers:
            errors.append(
                ValidationError(
                    path,
                    f"Unknown SPEAKER_ID '{spk_id}' not found in canonical template",
                    idx,
                )
            )

        if not name:
            errors.append(ValidationError(path, f"Empty name for speaker '{spk_id}'", idx))

    return errors


def load_localized_speaker_names(speakers_csv_path: str) -> List[str]:
    names: Set[str] = set()
    if os.path.isfile(speakers_csv_path):
        with open(speakers_csv_path, "r", encoding="utf-8") as f:
            reader = csv.reader(f)
            next(reader, None)
            for row in reader:
                if len(row) > 1:
                    name = row[1].strip()
                    # Exclude short interjections or pure-question-mark placeholder names
                    if len(name) >= 2 and set(name) != {"?"} and set(name) != {"？"}:
                        names.add(name)
    # Also include known legacy Russian fan-patch speaker spelling variants
    if "Кёскэ" in names:
        names.update(
            {
                "Кёсукэ",
                "Дайсуке",
                "Куронеко",
                "Кёсукэ&Кирино",
                "Кирино&Кёсукэ",
                "Кёсукэ и Куронэко",
            }
        )
    return sorted(names, key=len, reverse=True)


def build_glued_speaker_regex(speaker_names: List[str]) -> Optional[Pattern[str]]:
    if not speaker_names:
        return None
    escaped = "|".join(re.escape(n) for n in speaker_names)
    return re.compile(rf"^(?:(?:{escaped})\?|\?{{3,4}})(?=[^\s!?.,])")


def read_base_scenarios_from_pck(pck_path: str) -> Dict[str, List[List[str]]]:
    PACK_HEADER_MAGIC = 0x43504447
    PACK_REL_FILEBASE = 1 << 1
    scenarios: Dict[str, List[List[str]]] = {}

    with open(pck_path, "rb") as f:
        hdr = f.read(104)
        if len(hdr) < 20:
            raise ValueError(f"File too small to be a Godot PCK: {pck_path}")
        magic, fmt_ver = struct.unpack_from("<II", hdr, 0)
        if magic != PACK_HEADER_MAGIC:
            raise ValueError(f"Invalid PCK magic in {pck_path}: {hex(magic)}")

        if fmt_ver >= 3:
            if len(hdr) < 104:
                raise ValueError(f"Truncated PCK v{fmt_ver} header: {pck_path}")
            flags = struct.unpack_from("<I", hdr, 20)[0]
            file_base, dir_offset = struct.unpack_from("<QQ", hdr, 24)
        elif fmt_ver == 2:
            if len(hdr) < 96:
                raise ValueError(f"Truncated PCK v2 header: {pck_path}")
            flags = struct.unpack_from("<I", hdr, 20)[0]
            file_base = struct.unpack_from("<Q", hdr, 24)[0]
            dir_offset = 96
        else:
            flags = 0
            file_base = 0
            dir_offset = 84

        base_ofs = file_base if fmt_ver >= 2 else 0
        f.seek(dir_offset)
        file_count = struct.unpack("<I", f.read(4))[0]
        entry_meta_len = 36 if fmt_ver >= 2 else 32
        entries: List[Tuple[str, int, int]] = []

        for _ in range(file_count):
            path_len = struct.unpack("<I", f.read(4))[0]
            raw_path = f.read(path_len).split(b"\x00", 1)[0].decode("utf-8", errors="replace")
            meta = f.read(entry_meta_len)
            ofs, size = struct.unpack_from("<QQ", meta, 0)
            norm = raw_path.replace("\\", "/").lstrip("/")
            if norm.startswith("res://"):
                norm = norm[6:]
            if norm.startswith("assets/data/lang/base/scenarios/") and norm.endswith(".csv"):
                entries.append((os.path.basename(norm), base_ofs + ofs, size))

        for sc_file, abs_ofs, size in entries:
            f.seek(abs_ofs)
            text = f.read(size).decode("utf-8-sig")
            rows = list(csv.reader(io.StringIO(text)))
            scenarios[sc_file] = rows[1:] if rows else []

    return scenarios


def validate_template_against_base(template_sc_dir: str, base_pck_path: str) -> List[ValidationError]:
    errors: List[ValidationError] = []
    if not os.path.isfile(base_pck_path):
        return [ValidationError(base_pck_path, "Base PCK file not found")]
    if not os.path.isdir(template_sc_dir):
        return [ValidationError(template_sc_dir, "Template scenarios directory does not exist")]

    base_map = read_base_scenarios_from_pck(base_pck_path)
    tmpl_files = {f for f in os.listdir(template_sc_dir) if f.endswith(".csv")}

    missing = sorted(set(base_map) - tmpl_files)
    extra = sorted(tmpl_files - set(base_map))
    if missing:
        errors.append(
            ValidationError(template_sc_dir, f"Missing {len(missing)} base scenario(s): {missing[:5]}")
        )
    if extra:
        errors.append(
            ValidationError(template_sc_dir, f"Extra {len(extra)} scenario(s) not in base PCK: {extra[:5]}")
        )

    for sc_file in sorted(tmpl_files & set(base_map)):
        tmpl_path = os.path.join(template_sc_dir, sc_file)
        t_errors, t_rows = validate_csv_table(tmpl_path, SCENARIO_COLUMNS)
        errors.extend(t_errors)
        if t_errors:
            continue
        b_rows = base_map[sc_file]
        if len(t_rows) != len(b_rows):
            errors.append(
                ValidationError(
                    tmpl_path,
                    f"Row count mismatch with base PCK: expected {len(b_rows)}, got {len(t_rows)}",
                )
            )
            continue
        spk_errs = 0
        for idx, (tr, br) in enumerate(zip(t_rows, b_rows), start=2):
            if tr[0].strip() != br[0].strip():
                errors.append(
                    ValidationError(tmpl_path, f"Row {idx} ID mismatch with base PCK: expected '{br[0]}', got '{tr[0]}'", idx)
                )
                break
            if tr[1].strip() != br[1].strip():
                spk_errs += 1
                if spk_errs <= 5:
                    errors.append(
                        ValidationError(
                            tmpl_path,
                            f"Row {idx} SPEAKER mismatch with base PCK: expected '{br[1]}', got '{tr[1]}'",
                            idx,
                        )
                    )
        if spk_errs > 5:
            errors.append(
                ValidationError(tmpl_path, f"... and {spk_errs - 5} more base PCK SPEAKER mismatch(es).")
            )

    return errors


def validate_scenarios(
    locale_sc_dir: str,
    template_sc_dir: str,
    canonical_speakers: Set[str],
    glued_prefix_re: Optional[Pattern[str]] = None,
) -> List[ValidationError]:
    errors = []
    if not os.path.isdir(locale_sc_dir):
        return [ValidationError(locale_sc_dir, "Scenarios directory does not exist")]

    locale_files = {f for f in os.listdir(locale_sc_dir) if f.endswith(".csv")}
    template_files = {f for f in os.listdir(template_sc_dir) if f.endswith(".csv")}

    missing_files = template_files - locale_files
    if missing_files:
        errors.append(
            ValidationError(
                locale_sc_dir,
                f"Missing {len(missing_files)} scenario file(s) from template: {sorted(missing_files)[:5]}...",
            )
        )

    for sc_file in sorted(locale_files):
        sc_path = os.path.join(locale_sc_dir, sc_file)
        tmpl_path = os.path.join(template_sc_dir, sc_file)

        sc_errors, sc_rows = validate_csv_table(sc_path, SCENARIO_COLUMNS)
        errors.extend(sc_errors)
        if sc_errors:
            continue

        if os.path.isfile(tmpl_path):
            _, tmpl_rows = validate_csv_table(tmpl_path, SCENARIO_COLUMNS)
            if len(sc_rows) != len(tmpl_rows):
                errors.append(
                    ValidationError(
                        sc_path,
                        f"Row count mismatch with template: expected {len(tmpl_rows)}, got {len(sc_rows)}",
                    )
                )
            else:
                spk_errs = 0
                for idx, (sr, tr) in enumerate(zip(sc_rows, tmpl_rows), start=2):
                    if sr[0].strip() != tr[0].strip():
                        errors.append(
                            ValidationError(
                                sc_path,
                                f"Row {idx} KEY mismatch: expected '{tr[0]}', got '{sr[0]}'",
                                idx,
                            )
                        )
                        break
                    if sr[1].strip() != tr[1].strip():
                        spk_errs += 1
                        if spk_errs <= 5:
                            errors.append(
                                ValidationError(
                                    sc_path,
                                    f"Row {idx} SPEAKER mismatch: expected '{tr[1]}', got '{sr[1]}'",
                                    idx,
                                )
                            )
                    if tr[2].strip() and not sr[2].strip():
                        errors.append(
                            ValidationError(
                                sc_path,
                                f"Row {idx} has empty TEXT while template is non-empty",
                                idx,
                            )
                        )
                if spk_errs > 5:
                    errors.append(
                        ValidationError(sc_path, f"... and {spk_errs - 5} more SPEAKER mismatch(es) in file.")
                    )

        for idx, r in enumerate(sc_rows, start=2):
            spk = r[1].strip() if len(r) > 1 else ""
            if spk and canonical_speakers and spk not in canonical_speakers:
                errors.append(
                    ValidationError(
                        sc_path,
                        f"Invalid SPEAKER_ID '{spk}' in dialogue",
                        idx,
                    )
                )
            if glued_prefix_re is not None and len(r) > 2:
                m = glued_prefix_re.match(r[2])
                if m:
                    errors.append(
                        ValidationError(
                            sc_path,
                            f"Glued speaker-prefix artifact '{m.group(0)}' in dialogue TEXT",
                            idx,
                        )
                    )

    return errors


def validate_locale(locale_dir: str, template_dir: str) -> List[ValidationError]:
    errors = []
    loc = os.path.basename(os.path.normpath(locale_dir)).lower()

    # 1. manifest.json
    manifest_path = os.path.join(locale_dir, "manifest.json")
    is_ui_only = False
    if not os.path.isfile(manifest_path):
        errors.append(ValidationError(manifest_path, "manifest.json is missing"))
    else:
        errors.extend(validate_manifest_json(manifest_path, loc))
        try:
            with open(manifest_path, "r", encoding="utf-8") as mf:
                is_ui_only = bool(json.load(mf).get("ui_only", False))
        except Exception:
            pass

    # 2. Canonical speakers and template UI keys from template/
    canonical_speakers = load_canonical_speakers(os.path.join(template_dir, "speakers.csv"))
    template_ui_keys: Set[str] = set()
    tmpl_ui_path = os.path.join(template_dir, "ui.csv")
    if os.path.isfile(tmpl_ui_path):
        _, tmpl_ui_rows = validate_csv_table(tmpl_ui_path, REQUIRED_ROOT_CSVS["ui.csv"])
        template_ui_keys = {r[0].strip() for r in tmpl_ui_rows if r and r[0].strip()}

    # 3. Root CSVs
    for fn, header in REQUIRED_ROOT_CSVS.items():
        csv_path = os.path.join(locale_dir, fn)
        if not os.path.isfile(csv_path):
            if is_ui_only and fn != "ui.csv":
                continue
            errors.append(ValidationError(csv_path, f"Required root file '{fn}' is missing"))
            continue

        if fn == "speakers.csv":
            errors.extend(validate_speakers(csv_path, canonical_speakers))
        else:
            table_errors, table_rows = validate_csv_table(csv_path, header)
            errors.extend(table_errors)
            if not table_errors:
                if fn == "ui.csv":
                    errors.extend(_validate_ui_csv_keys(csv_path, table_rows, template_ui_keys))
                elif fn == "osis.csv":
                    errors.extend(_validate_osis_csv_rows(csv_path, table_rows))
                elif fn == "danmaku.csv":
                    errors.extend(_validate_danmaku_csv_rows(csv_path, table_rows))

    # 4. Scenarios
    sc_dir = os.path.join(locale_dir, "scenarios")
    tmpl_sc_dir = os.path.join(template_dir, "scenarios")
    glued_prefix_re = build_glued_speaker_regex(
        load_localized_speaker_names(os.path.join(locale_dir, "speakers.csv"))
    )
    if os.path.isdir(sc_dir) or not is_ui_only:
        errors.extend(validate_scenarios(sc_dir, tmpl_sc_dir, canonical_speakers, glued_prefix_re))

    return errors


def main():
    parser = argparse.ArgumentParser(description="OreImouto Translation Validator")
    parser.add_argument("--locale", help="Validate a specific locale (e.g. 'ru' or 'locales/ru')")
    parser.add_argument("--all", action="store_true", help="Validate all locales in locales/")
    parser.add_argument("--repo-root", default=".", help="Root directory of oreimouto-translations")
    parser.add_argument("--base-pck", help="Optional path to lang_base.pck to cross-validate template/scenarios/")
    args = parser.parse_args()

    repo_root = os.path.abspath(args.repo_root)
    template_dir = os.path.join(repo_root, "template")
    locales_dir = os.path.join(repo_root, "locales")

    if not os.path.isdir(template_dir):
        print(f"[ERROR] Template directory not found: {template_dir}", file=sys.stderr)
        sys.exit(2)

    locales_to_check = []
    if args.locale:
        p = os.path.abspath(args.locale) if os.path.isdir(args.locale) else os.path.join(locales_dir, args.locale)
        locales_to_check.append(p)
    elif args.all or not args.locale:
        if os.path.isdir(locales_dir):
            for d in sorted(os.listdir(locales_dir)):
                full_d = os.path.join(locales_dir, d)
                if os.path.isdir(full_d) and not d.startswith("."):
                    locales_to_check.append(full_d)

    if not locales_to_check:
        print("[ERROR] No locales found to validate", file=sys.stderr)
        sys.exit(2)

    all_passed = True
    if args.base_pck:
        print(f"[*] Cross-validating template/scenarios against base PCK ({args.base_pck})...")
        tmpl_errors = validate_template_against_base(os.path.join(template_dir, "scenarios"), args.base_pck)
        if tmpl_errors:
            all_passed = False
            print(f"[FAIL] template/scenarios has {len(tmpl_errors)} error(s):")
            for e in tmpl_errors[:20]:
                print(str(e))
            if len(tmpl_errors) > 20:
                print(f"  ... and {len(tmpl_errors) - 20} more errors.")
        else:
            print("[PASS] template/scenarios matches lang_base.pck 1-to-1.")

    for loc_dir in locales_to_check:
        loc_name = os.path.basename(loc_dir)
        print(f"[*] Validating locale: {loc_name} ({loc_dir})...")
        errors = validate_locale(loc_dir, template_dir)
        if errors:
            all_passed = False
            print(f"[FAIL] {loc_name} has {len(errors)} error(s):")
            for e in errors[:20]:
                print(str(e))
            if len(errors) > 20:
                print(f"  ... and {len(errors) - 20} more errors.")
        else:
            print(f"[PASS] {loc_name} passed all validation checks cleanly.")

    sys.exit(0 if all_passed else 1)


if __name__ == "__main__":
    main()
