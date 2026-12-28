"""Local maintenance commands for the private receipt archive."""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sqlite3
import sys
import uuid
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, TextIO

import main as app_main
from main import (
    count_receipts,
    ensure_storage,
    exclusive_data_lock,
    db_session,
    db_connect,
    validate_image,
    reserve_archived_image,
    clean_original_filename,
    receipt_archive_filenames,
    receipt_public,
)


def _storage_entries() -> list[Path]:
    return [path for path in app_main.DATA_DIR.iterdir() if path.name != ".app.lock"]


def _remove_storage_entry(path: Path) -> None:
    if path.is_symlink() or not path.is_dir():
        path.unlink(missing_ok=True)
    else:
        shutil.rmtree(path)


def initialize_command(stdin: TextIO, stdout: TextIO, stderr: TextIO) -> int:
    if not stdin.isatty():
        print("Refusing to reset application storage without an interactive terminal.", file=stderr)
        return 2

    try:
        data_dir = app_main.DATA_DIR.resolve()
        project_root = app_main.ROOT.resolve()
        if data_dir == project_root or project_root.is_relative_to(data_dir):
            raise RuntimeError("DATA_DIR must be a dedicated directory, not the project directory or one of its parents.")
        with exclusive_data_lock():
            entries = _storage_entries()
            try:
                receipt_count: int | None = count_receipts() if app_main.DB_PATH.is_file() else None
            except sqlite3.Error:
                receipt_count = None
            print("This will completely reset application storage and recreate an empty database.", file=stdout)
            print("Every file and folder in DATA_DIR will be removed, including receipts, uploads, exports, and the current database.", file=stdout)
            count_summary = f"{receipt_count} saved record(s)" if receipt_count is not None else "An unknown number of saved records"
            print(f"{count_summary} and {len(entries)} top-level storage item(s) will be removed.", file=stdout)
            print("Type INITIALIZE to continue:", end=" ", file=stdout, flush=True)
            if stdin.readline().rstrip("\r\n") != "INITIALIZE":
                print("Application storage was not reset.", file=stdout)
                return 1

            for entry in entries:
                _remove_storage_entry(entry)
            ensure_storage(expire_staged=False)
    except Exception as exc:
        print(f"Application storage could not be reset: {exc}", file=stderr)
        return 1

    count_summary = f"{receipt_count} saved receipt record(s)" if receipt_count is not None else "saved receipt records"
    print(f"Application storage initialized. Removed {count_summary} and recreated the empty database.", file=stdout)
    return 0


# --- receipt CLI helpers ---

RECEIPT_ID_RE = re.compile(r"^[a-f0-9]{32}$")
RECEIPT_FIELDS = ("merchant", "receipt_date", "receipt_time", "subtotal", "tax", "total", "payment", "change", "currency")


class CLIError(Exception):
    def __init__(self, message: str, exit_code: int = 1):
        super().__init__(message)
        self.exit_code = exit_code


def _eprint(stderr: TextIO, message: str) -> None:
    print(message, file=stderr)


def _json_out(stdout: TextIO, payload: Any) -> None:
    stdout.write(json.dumps(payload, ensure_ascii=False, indent=2) + "\n")


def _normalize_merchant(value: str) -> str:
    return " ".join(value.split())


def _validate_receipt_date(value: str) -> str:
    value = value.strip()
    if value:
        try:
            date.fromisoformat(value)
        except ValueError as exc:
            raise CLIError("Date must use YYYY-MM-DD format") from exc
        if len(value) != 10:
            raise CLIError("Date must use YYYY-MM-DD format")
    return value


def _validate_receipt_time(value: str) -> str:
    value = value.strip()
    if value and not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d(?::[0-5]\d)?", value):
        raise CLIError("Time must use 24-hour HH:MM or HH:MM:SS format")
    return value


def _validate_decimal(value: str, name: str) -> str:
    value = value.strip()
    if not value:
        return ""
    try:
        amount = Decimal(value)
    except InvalidOperation as exc:
        raise CLIError(f"{name} must be a decimal number") from exc
    if not amount.is_finite() or amount < 0:
        raise CLIError(f"{name} must be a non-negative decimal number")
    return format(amount, "f")


def _validate_currency(value: str) -> str:
    value = value.strip().upper()
    if value and not re.fullmatch(r"[A-Z]{3}", value):
        raise CLIError("Currency must be a three-letter ISO code")
    return value


def _validate_receipt_id(value: str) -> str:
    if not RECEIPT_ID_RE.fullmatch(value):
        raise CLIError("Receipt not found.")
    return value


def _normalize_item(description: str, category: str) -> dict[str, str] | None:
    item = {
        "description": " ".join(str(description).split()),
        "category": " ".join(str(category).split()),
    }
    if not item["description"] and not item["category"]:
        return None
    return item


def _parse_item_arg(value: str) -> dict[str, str]:
    # Split on last || so descriptions may contain || if needed (unlikely); category is optional.
    if "||" in value:
        description, category = value.rsplit("||", 1)
    else:
        description, category = value, ""
    item = _normalize_item(description, category)
    if item is None:
        raise CLIError("Item must include a description and/or category.")
    return item


def _load_items_json_text(text: str) -> list[dict[str, str]]:
    try:
        payload = json.loads(text)
    except json.JSONDecodeError as exc:
        raise CLIError(f"Items JSON is not valid JSON: {exc.msg}") from exc
    if not isinstance(payload, list):
        raise CLIError("Items JSON must be an array of objects with description/category.")
    items: list[dict[str, str]] = []
    for index, entry in enumerate(payload):
        if not isinstance(entry, dict):
            raise CLIError(f"Item {index} must be an object with description/category.")
        extra = set(entry.keys()) - {"description", "category"}
        if extra:
            raise CLIError(f"Item {index} has unsupported keys: {', '.join(sorted(extra))}")
        item = _normalize_item(entry.get("description", ""), entry.get("category", ""))
        if item is not None:
            items.append(item)
    if len(items) > 200:
        raise CLIError("A receipt can have at most 200 items.")
    return items


def _load_items_file(path_str: str) -> list[dict[str, str]]:
    path = Path(path_str)
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise CLIError(f"Could not read items file: {exc}") from exc
    return _load_items_json_text(text)


def _collect_items(args: argparse.Namespace, *, allow_none: bool) -> list[dict[str, str]] | None:
    has_item_args = bool(getattr(args, "item", None)) or getattr(args, "items_json", None) is not None or getattr(args, "items_file", None) is not None or bool(getattr(args, "clear_items", False))
    if not has_item_args:
        return None if allow_none else []
    if getattr(args, "clear_items", False) and (getattr(args, "item", None) or getattr(args, "items_json", None) is not None or getattr(args, "items_file", None) is not None):
        raise CLIError("--clear-items cannot be combined with --item/--items-json/--items-file.")
    if getattr(args, "items_json", None) is not None and getattr(args, "items_file", None) is not None:
        raise CLIError("Use only one of --items-json or --items-file.")
    if getattr(args, "clear_items", False):
        return []
    items: list[dict[str, str]] = []
    if getattr(args, "items_file", None) is not None:
        items = _load_items_file(args.items_file)
    elif getattr(args, "items_json", None) is not None:
        items = _load_items_json_text(args.items_json)
    for raw in getattr(args, "item", None) or []:
        items.append(_parse_item_arg(raw))
    # Remove fully-empty items (shouldn't occur after parsing) and enforce max.
    items = [item for item in items if item["description"] or item["category"]]
    if len(items) > 200:
        raise CLIError("A receipt can have at most 200 items.")
    return items


def _collect_field_updates(args: argparse.Namespace, *, partial: bool) -> dict[str, str]:
    updates: dict[str, str] = {}
    raw_map = {
        "merchant": getattr(args, "merchant", None),
        "receipt_date": getattr(args, "date", None),
        "receipt_time": getattr(args, "time", None),
        "subtotal": getattr(args, "subtotal", None),
        "tax": getattr(args, "tax", None),
        "total": getattr(args, "total", None),
        "payment": getattr(args, "payment", None),
        "change": getattr(args, "change", None),
        "currency": getattr(args, "currency", None),
    }
    for field, value in raw_map.items():
        if value is None:
            if not partial:
                # add: default to empty
                pass
            continue
        if field == "merchant":
            updates[field] = _normalize_merchant(value)
        elif field == "receipt_date":
            updates[field] = _validate_receipt_date(value)
        elif field == "receipt_time":
            updates[field] = _validate_receipt_time(value)
        elif field in {"subtotal", "tax", "total", "payment", "change"}:
            updates[field] = _validate_decimal(value, field.replace("_", " ").title())
        elif field == "currency":
            updates[field] = _validate_currency(value)
    if not partial:
        # fill defaults for add
        for field in RECEIPT_FIELDS:
            if field not in updates:
                updates[field] = ""
    return updates


def _load_receipt_row(receipt_id: str) -> sqlite3.Row:
    _validate_receipt_id(receipt_id)
    with db_session() as connection:
        row = connection.execute("SELECT * FROM receipts WHERE id = ?", (receipt_id,)).fetchone()
    if row is None:
        raise CLIError("Receipt not found.")
    return row


def _load_items_for_receipt(connection: sqlite3.Connection, receipt_id: str) -> list[dict[str, str]]:
    rows = connection.execute(
        "SELECT description, category FROM receipt_items WHERE receipt_id = ? ORDER BY position",
        (receipt_id,),
    ).fetchall()
    return [{"description": row["description"], "category": row["category"]} for row in rows]


def _load_all_items(connection: sqlite3.Connection) -> dict[str, list[dict[str, str]]]:
    rows = connection.execute(
        "SELECT receipt_id, description, category FROM receipt_items ORDER BY receipt_id, position"
    ).fetchall()
    items: dict[str, list[dict[str, str]]] = {}
    for row in rows:
        items.setdefault(row["receipt_id"], []).append({"description": row["description"], "category": row["category"]})
    return items


def _receipt_record(row: sqlite3.Row, items: list[dict[str, str]], archived_filename: str, *, include_stored: bool = False) -> dict[str, Any]:
    record = receipt_public(row, items, archived_filename)
    if include_stored:
        record["stored_filename"] = row["stored_filename"]
    return record


def _print_receipt_human(stdout: TextIO, record: dict[str, Any], *, include_stored: bool = False) -> None:
    for key in ("id", *RECEIPT_FIELDS, "original_filename", "archived_filename", "created_at"):
        print(f"{key}: {record.get(key, '')}", file=stdout)
    if include_stored:
        print(f"stored_filename: {record.get('stored_filename', '')}", file=stdout)
    items = record.get("items", [])
    print(f"items: {len(items)}", file=stdout)
    for idx, item in enumerate(items, start=1):
        desc = item.get("description", "")
        cat = item.get("category", "")
        print(f"  {idx}. {desc}\t[{cat}]", file=stdout)


def _confirm_receipt_exists(receipt_id: str) -> sqlite3.Row:
    return _load_receipt_row(receipt_id)


def _get_single_archive_name(row: sqlite3.Row) -> str:
    with db_session() as connection:
        rows = connection.execute("SELECT * FROM receipts ORDER BY created_at ASC, id ASC").fetchall()
    names = receipt_archive_filenames(rows)
    return names[row["id"]]


def receipt_list_command(args: argparse.Namespace, stdout: TextIO, stderr: TextIO) -> int:
    with exclusive_data_lock():
        ensure_storage(expire_staged=False)
        with db_session() as connection:
            rows = connection.execute("SELECT * FROM receipts ORDER BY created_at DESC, id DESC").fetchall()
            names = receipt_archive_filenames(rows)
            items_map = _load_all_items(connection)
    offset = args.offset or 0
    limit = args.limit
    if offset < 0 or (limit is not None and limit < 0):
        raise CLIError("--limit/--offset must be non-negative integers.")
    sliced = rows[offset: offset + limit] if limit is not None else rows[offset:]
    records = [_receipt_record(row, items_map.get(row["id"], []), names[row["id"]], include_stored=False) for row in sliced]
    if args.json:
        _json_out(stdout, {"receipts": records})
        return 0
    if not records:
        print("No receipts.", file=stdout)
        return 0
    for record in records:
        item_count = len(record.get("items", []))
        print(
            f"{record['id']}\t{record.get('receipt_date','')}\t{record.get('receipt_time','')}\t{record.get('merchant','')}\t"
            f"{record.get('total','')}\t{record.get('currency','')}\titems={item_count}\t{record.get('archived_filename','')}",
            file=stdout,
        )
    return 0


def receipt_show_command(args: argparse.Namespace, stdout: TextIO, stderr: TextIO) -> int:
    receipt_id = _validate_receipt_id(args.receipt_id)
    with exclusive_data_lock():
        ensure_storage(expire_staged=False)
        with db_session() as connection:
            row = connection.execute("SELECT * FROM receipts WHERE id = ?", (receipt_id,)).fetchone()
            if row is None:
                raise CLIError("Receipt not found.")
            rows = connection.execute("SELECT * FROM receipts ORDER BY created_at ASC, id ASC").fetchall()
            names = receipt_archive_filenames(rows)
            items = _load_items_for_receipt(connection, receipt_id)
    record = _receipt_record(row, items, names[row["id"]], include_stored=True)
    image_path = app_main.ORIGINALS_DIR / row["stored_filename"]
    file_exists = image_path.is_file()
    record["file_exists"] = file_exists
    if args.check_file and not file_exists:
        # still show record but report problem
        pass
    if args.json:
        _json_out(stdout, record)
    else:
        _print_receipt_human(stdout, record, include_stored=True)
        print(f"file_exists: {'yes' if file_exists else 'no'}", file=stdout)
    if args.check_file and not file_exists:
        raise CLIError(f"Original image is missing from storage: {image_path}")
    return 0


def receipt_add_command(args: argparse.Namespace, stdout: TextIO, stderr: TextIO) -> int:
    image_path = Path(args.image)
    if not image_path.is_file():
        raise CLIError(f"Image file not found: {image_path}")
    try:
        data = image_path.read_bytes()
    except OSError as exc:
        raise CLIError(f"Could not read image file: {exc}") from exc

    # Validate image using app rules (may raise HTTPException)
    try:
        _, extension = validate_image(data)
    except Exception as exc:
        detail = getattr(exc, "detail", str(exc))
        raise CLIError(str(detail)) from exc

    fields = _collect_field_updates(args, partial=False)
    items = _collect_items(args, allow_none=False) or []
    original_filename = clean_original_filename(args.original_filename or image_path.name)

    with exclusive_data_lock():
        ensure_storage(expire_staged=False)
        receipt_id = uuid.uuid4().hex
        created_at = datetime.now(timezone.utc).isoformat(timespec="microseconds")
        stored_filename, destination = reserve_archived_image(
            original_filename, extension, fields["receipt_date"], fields["receipt_time"]
        )
        try:
            destination.write_bytes(data)
            with db_session() as connection:
                connection.execute(
                    """INSERT INTO receipts
                    (id, merchant, receipt_date, receipt_time, subtotal, tax, total, payment, change, currency, original_filename, stored_filename, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        receipt_id,
                        *(fields[field] for field in RECEIPT_FIELDS),
                        original_filename,
                        stored_filename,
                        created_at,
                    ),
                )
                connection.executemany(
                    """INSERT INTO receipt_items (id, receipt_id, position, description, category)
                    VALUES (?, ?, ?, ?, ?)""",
                    [
                        (uuid.uuid4().hex, receipt_id, position, item["description"], item["category"])
                        for position, item in enumerate(items)
                    ],
                )
        except Exception:
            # Remove only the newly created reserved copy; never touch source.
            try:
                if destination.exists() or destination.is_symlink():
                    destination.unlink()
            except OSError:
                pass
            raise

        # Read back for output
        with db_session() as connection:
            row = connection.execute("SELECT * FROM receipts WHERE id = ?", (receipt_id,)).fetchone()
            rows = connection.execute("SELECT * FROM receipts ORDER BY created_at ASC, id ASC").fetchall()
            names = receipt_archive_filenames(rows)
            saved_items = _load_items_for_receipt(connection, receipt_id)

    record = _receipt_record(row, saved_items, names[receipt_id], include_stored=True)
    if args.json:
        _json_out(stdout, record)
    else:
        print(f"Created receipt {receipt_id}", file=stdout)
        print(f"archived_filename: {record['archived_filename']}", file=stdout)
        print(f"stored_filename: {record['stored_filename']}", file=stdout)
    return 0


def receipt_update_command(args: argparse.Namespace, stdout: TextIO, stderr: TextIO) -> int:
    receipt_id = _validate_receipt_id(args.receipt_id)
    field_updates = _collect_field_updates(args, partial=True)
    items_update = _collect_items(args, allow_none=True)
    if not field_updates and items_update is None:
        raise CLIError("No updates provided. Pass at least one field or item option.")

    with exclusive_data_lock():
        ensure_storage(expire_staged=False)
        with db_session() as connection:
            row = connection.execute("SELECT * FROM receipts WHERE id = ?", (receipt_id,)).fetchone()
            if row is None:
                raise CLIError("Receipt not found.")
            if field_updates:
                sets = ", ".join(f"{field} = ?" for field in field_updates.keys())
                values = list(field_updates.values()) + [receipt_id]
                connection.execute(f"UPDATE receipts SET {sets} WHERE id = ?", values)
            if items_update is not None:
                connection.execute("DELETE FROM receipt_items WHERE receipt_id = ?", (receipt_id,))
                connection.executemany(
                    """INSERT INTO receipt_items (id, receipt_id, position, description, category)
                    VALUES (?, ?, ?, ?, ?)""",
                    [
                        (uuid.uuid4().hex, receipt_id, position, item["description"], item["category"])
                        for position, item in enumerate(items_update)
                    ],
                )
            row = connection.execute("SELECT * FROM receipts WHERE id = ?", (receipt_id,)).fetchone()
            rows = connection.execute("SELECT * FROM receipts ORDER BY created_at ASC, id ASC").fetchall()
            names = receipt_archive_filenames(rows)
            items = _load_items_for_receipt(connection, receipt_id)

    record = _receipt_record(row, items, names[receipt_id], include_stored=True)
    if args.json:
        _json_out(stdout, record)
    else:
        changed = list(field_updates.keys())
        if items_update is not None:
            changed.append("items")
        print(f"Updated receipt {receipt_id}", file=stdout)
        print(f"changed: {', '.join(changed)}", file=stdout)
        print(f"archived_filename: {record['archived_filename']}", file=stdout)
    return 0


def receipt_delete_command(args: argparse.Namespace, stdout: TextIO, stderr: TextIO) -> int:
    receipt_id = _validate_receipt_id(args.receipt_id)
    with exclusive_data_lock():
        ensure_storage(expire_staged=False)
        with db_session() as connection:
            row = connection.execute("SELECT * FROM receipts WHERE id = ?", (receipt_id,)).fetchone()
            if row is None:
                raise CLIError("Receipt not found.")
            rows = connection.execute("SELECT * FROM receipts ORDER BY created_at ASC, id ASC").fetchall()
            names = receipt_archive_filenames(rows)
            archived_name = names.get(receipt_id, row["stored_filename"])
            item_count = connection.execute(
                "SELECT COUNT(*) AS count FROM receipt_items WHERE receipt_id = ?", (receipt_id,)
            ).fetchone()["count"]

        if not args.yes:
            print(
                f"Refusing to delete receipt {receipt_id} ({row['merchant'] or 'no merchant'}, {row['receipt_date'] or 'undated'}, "
                f"{item_count} item(s), file={archived_name}) without --yes.",
                file=stderr,
            )
            return 2

        source = app_main.ORIGINALS_DIR / row["stored_filename"]
        quarantine = app_main.DATA_DIR / f".delete-receipt-{receipt_id}-{uuid.uuid4().hex}.tmp"
        file_was_present = source.exists() or source.is_symlink()
        moved_file = False
        try:
            if file_was_present:
                os.replace(source, quarantine)
                moved_file = True
            with db_session() as connection:
                # Delete items explicitly for clarity; FK cascade also applies.
                connection.execute("DELETE FROM receipt_items WHERE receipt_id = ?", (receipt_id,))
                connection.execute("DELETE FROM receipts WHERE id = ?", (receipt_id,))
        except Exception:
            # Restore file if DB delete failed.
            if moved_file and (quarantine.exists() or quarantine.is_symlink()) and not source.exists():
                try:
                    os.replace(quarantine, source)
                except OSError:
                    pass
            raise
        else:
            if moved_file and (quarantine.exists() or quarantine.is_symlink()):
                try:
                    quarantine.unlink()
                except OSError:
                    # Best effort; orphaned temp file is inside private DATA_DIR.
                    pass

    if file_was_present:
        print(f"Deleted receipt {receipt_id} and removed original image.", file=stdout)
    else:
        print(f"Deleted receipt {receipt_id}. Warning: original image was already missing from storage.", file=stdout)
    return 0


def _add_receipt_field_args(parser: argparse.ArgumentParser, *, for_update: bool) -> None:
    parser.add_argument("--merchant")
    parser.add_argument("--date", help="Receipt date in YYYY-MM-DD format")
    parser.add_argument("--time", help="Receipt time in 24-hour HH:MM or HH:MM:SS format")
    parser.add_argument("--subtotal")
    parser.add_argument("--tax")
    parser.add_argument("--total")
    parser.add_argument("--payment")
    parser.add_argument("--change")
    parser.add_argument("--currency", help="Three-letter ISO currency code")
    parser.add_argument(
        "--item",
        action="append",
        help='Item as "DESCRIPTION||CATEGORY" (category optional). May be repeated.',
    )
    parser.add_argument("--items-json", help="JSON array of {description, category} objects")
    parser.add_argument("--items-file", help="Path to JSON file containing item array")
    if for_update:
        parser.add_argument("--clear-items", action="store_true", help="Remove all items from the receipt")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Local maintenance commands for the private receipt archive.")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("initialize", help="reset all application storage and recreate the empty database")

    receipt = sub.add_parser("receipt", help="manage individual receipt records")
    receipt_sub = receipt.add_subparsers(dest="receipt_command", required=True)

    p_list = receipt_sub.add_parser("list", help="list saved receipts")
    p_list.add_argument("--json", action="store_true", help="emit JSON")
    p_list.add_argument("--limit", type=int)
    p_list.add_argument("--offset", type=int, default=0)

    p_show = receipt_sub.add_parser("show", help="show one receipt")
    p_show.add_argument("receipt_id")
    p_show.add_argument("--json", action="store_true", help="emit JSON")
    p_show.add_argument("--check-file", action="store_true", help="fail if the original image file is missing")

    p_add = receipt_sub.add_parser("add", help="add a receipt from a local image file")
    p_add.add_argument("--image", required=True, help="Path to receipt image (JPEG/PNG/WebP/MPO)")
    p_add.add_argument("--original-filename", help="Original filename to record (defaults to image basename)")
    _add_receipt_field_args(p_add, for_update=False)
    p_add.add_argument("--json", action="store_true", help="emit JSON")

    p_update = receipt_sub.add_parser("update", help="update fields/items on an existing receipt")
    p_update.add_argument("receipt_id")
    _add_receipt_field_args(p_update, for_update=True)
    p_update.add_argument("--json", action="store_true", help="emit JSON")

    p_delete = receipt_sub.add_parser("delete", help="delete a single receipt")
    p_delete.add_argument("receipt_id")
    p_delete.add_argument("--yes", action="store_true", help="confirm deletion (required)")

    return parser


def main(argv: list[str] | None = None, *, stdin: TextIO | None = None, stdout: TextIO | None = None, stderr: TextIO | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    out = stdout if stdout is not None else sys.stdout
    err = stderr if stderr is not None else sys.stderr
    inp = stdin if stdin is not None else sys.stdin

    try:
        if args.command == "initialize":
            return initialize_command(inp, out, err)
        if args.command == "receipt":
            if args.receipt_command == "list":
                return receipt_list_command(args, out, err)
            if args.receipt_command == "show":
                return receipt_show_command(args, out, err)
            if args.receipt_command == "add":
                return receipt_add_command(args, out, err)
            if args.receipt_command == "update":
                return receipt_update_command(args, out, err)
            if args.receipt_command == "delete":
                return receipt_delete_command(args, out, err)
        parser.error("Unknown command")
        return 2
    except CLIError as exc:
        _eprint(err, str(exc))
        return exc.exit_code
    except KeyboardInterrupt:
        _eprint(err, "Interrupted.")
        return 1
    except Exception as exc:
        _eprint(err, str(exc))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
