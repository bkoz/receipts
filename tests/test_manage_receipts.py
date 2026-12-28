import io
import json
import os
import uuid

os.environ.setdefault("APP_PASSWORD", "test-password-only")
os.environ.setdefault("LLM_BASE_URL", "http://127.0.0.1:9999/v1")
os.environ.setdefault("LLM_API_KEY", "")

import pytest
from PIL import Image

import main
import manage


@pytest.fixture
def private_store(tmp_path, monkeypatch):
    data_dir = tmp_path / "private-data"
    monkeypatch.setattr(main, "DATA_DIR", data_dir)
    monkeypatch.setattr(main, "ORIGINALS_DIR", data_dir / "originals")
    monkeypatch.setattr(main, "STAGING_DIR", data_dir / "staged")
    monkeypatch.setattr(main, "DB_PATH", data_dir / "receipts.sqlite3")
    main.ensure_storage(expire_staged=False)
    return data_dir


def png_bytes(color=(31, 100, 70)):
    buffer = io.BytesIO()
    Image.new("RGB", (40, 60), color).save(buffer, format="PNG")
    return buffer.getvalue()


def run(argv, stdin=""):
    stdout = io.StringIO()
    stderr = io.StringIO()
    code = manage.main(argv, stdin=io.StringIO(stdin), stdout=stdout, stderr=stderr)
    return code, stdout.getvalue(), stderr.getvalue()


def add_saved_receipt(filename="saved.png", **overrides):
    receipt_id = uuid.uuid4().hex
    stored_filename = f"{uuid.uuid4().hex}.png"
    original = png_bytes()
    image_path = main.ORIGINALS_DIR / stored_filename
    image_path.write_bytes(original)
    values = {
        "merchant": "Test shop",
        "receipt_date": "2026-01-02",
        "receipt_time": "10:30:00",
        "subtotal": "1.00",
        "tax": "",
        "total": "1.00",
        "payment": "",
        "change": "",
        "currency": "USD",
        "original_filename": filename,
        "stored_filename": stored_filename,
        "created_at": "2026-01-02T00:00:00+00:00",
    }
    values.update(overrides)
    with main.db_session() as connection:
        connection.execute(
            """INSERT INTO receipts
            (id, merchant, receipt_date, receipt_time, subtotal, tax, total, payment, change, currency, original_filename, stored_filename, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (receipt_id, *(values[k] for k in ("merchant", "receipt_date", "receipt_time", "subtotal", "tax", "total", "payment", "change", "currency", "original_filename", "stored_filename", "created_at"))),
        )
        connection.execute(
            "INSERT INTO receipt_items (id, receipt_id, position, description, category) VALUES (?, ?, ?, ?, ?)",
            (uuid.uuid4().hex, receipt_id, 0, "Test item", "Test category"),
        )
    return receipt_id, image_path, original


def test_receipt_list_empty(private_store):
    code, out, err = run(["receipt", "list"])
    assert code == 0
    assert "No receipts." in out
    assert err == ""


def test_receipt_add_list_show_json(private_store, tmp_path):
    source = tmp_path / "lunch.png"
    source.write_bytes(png_bytes((10, 20, 30)))

    code, out, err = run([
        "receipt", "add",
        "--image", str(source),
        "--merchant", "Cafe  One",
        "--date", "2026-11-08",
        "--time", "22:03:04",
        "--subtotal", "10.00",
        "--tax", "0.80",
        "--total", "10.80",
        "--payment", "20.00",
        "--change", "9.20",
        "--currency", "usd",
        "--item", "Coffee||Drinks",
        "--item", "Muffin||Bakery",
        "--json",
    ])
    assert code == 0, err
    created = json.loads(out)
    receipt_id = created["id"]
    assert created["merchant"] == "Cafe One"
    assert created["receipt_date"] == "2026-11-08"
    assert created["receipt_time"] == "22:03:04"
    assert created["currency"] == "USD"
    assert created["archived_filename"] == "2026-11-08T22-03-04_lunch.png"
    assert created["items"] == [
        {"description": "Coffee", "category": "Drinks"},
        {"description": "Muffin", "category": "Bakery"},
    ]
    # Source image was copied, not moved.
    assert source.read_bytes() == png_bytes((10, 20, 30))
    stored = main.ORIGINALS_DIR / created["stored_filename"]
    assert stored.read_bytes() == source.read_bytes()

    code, out, err = run(["receipt", "list", "--json"])
    assert code == 0
    listed = json.loads(out)["receipts"]
    assert len(listed) == 1
    assert listed[0]["id"] == receipt_id

    code, out, err = run(["receipt", "show", receipt_id, "--json"])
    assert code == 0
    shown = json.loads(out)
    assert shown["id"] == receipt_id
    assert shown["file_exists"] is True
    assert shown["stored_filename"] == created["stored_filename"]


def test_receipt_add_rejects_bad_input(private_store, tmp_path):
    source = tmp_path / "bad.png"
    source.write_bytes(b"not an image")
    code, out, err = run(["receipt", "add", "--image", str(source)])
    assert code == 1
    assert "not a readable" in err

    good = tmp_path / "ok.png"
    good.write_bytes(png_bytes())
    code, out, err = run(["receipt", "add", "--image", str(good), "--date", "2026-2-1"])
    assert code == 1
    assert "YYYY-MM-DD" in err

    code, out, err = run(["receipt", "add", "--image", str(good), "--time", "25:00"])
    assert code == 1
    assert "24-hour" in err

    code, out, err = run(["receipt", "add", "--image", str(good), "--total", "-1"])
    assert code == 1
    assert "non-negative" in err

    code, out, err = run(["receipt", "add", "--image", str(good), "--currency", "US"])
    assert code == 1
    assert "three-letter" in err


def test_receipt_update_changes_fields_and_replaces_items(private_store):
    receipt_id, image_path, original = add_saved_receipt()
    code, out, err = run([
        "receipt", "update", receipt_id,
        "--merchant", "Updated Shop",
        "--date", "2026-02-03",
        "--time", "",
        "--total", "2.50",
        "--currency", "eur",
        "--items-json", '[{"description":"Bread","category":"Food"},{"description":"","category":""}]',
        "--json",
    ])
    assert code == 0, err
    updated = json.loads(out)
    assert updated["merchant"] == "Updated Shop"
    assert updated["receipt_date"] == "2026-02-03"
    assert updated["receipt_time"] == ""  # cleared
    assert updated["total"] == "2.50"
    assert updated["currency"] == "EUR"
    # empty item removed by normalization
    assert updated["items"] == [{"description": "Bread", "category": "Food"}]
    # stored image file unchanged
    assert image_path.read_bytes() == original
    assert updated["stored_filename"] == image_path.name

    # update without item options leaves items untouched
    code, out, err = run(["receipt", "update", receipt_id, "--merchant", "Name Only", "--json"])
    assert code == 0
    assert json.loads(out)["items"] == [{"description": "Bread", "category": "Food"}]


def test_receipt_update_clear_items_and_noop_validation(private_store):
    receipt_id, _, _ = add_saved_receipt()
    code, out, err = run(["receipt", "update", receipt_id])
    assert code == 1
    assert "No updates provided" in err

    code, out, err = run(["receipt", "update", receipt_id, "--clear-items", "--json"])
    assert code == 0
    assert json.loads(out)["items"] == []

    code, out, err = run(["receipt", "update", receipt_id, "--clear-items", "--item", "x||y"])
    assert code == 1
    assert "cannot be combined" in err


def test_receipt_delete_requires_yes_and_removes_only_target(private_store):
    id1, path1, original1 = add_saved_receipt("one.png")
    id2, path2, original2 = add_saved_receipt("two.png")

    code, out, err = run(["receipt", "delete", id1])
    assert code == 2
    assert "without --yes" in err
    assert path1.exists()
    assert main.count_receipts() == 2

    code, out, err = run(["receipt", "delete", id1, "--yes"])
    assert code == 0
    assert "Deleted receipt" in out
    assert not path1.exists()
    assert path2.read_bytes() == original2
    assert main.count_receipts() == 1

    # missing file still allows DB cleanup with warning
    os.remove(path2)
    code, out, err = run(["receipt", "delete", id2, "--yes"])
    assert code == 0
    assert "Warning" in out
    assert main.count_receipts() == 0


def test_receipt_commands_validate_ids_and_missing_records(private_store):
    code, out, err = run(["receipt", "show", "not-a-hex-id"])
    assert code == 1
    assert "not found" in err.lower()

    missing = "0" * 32
    code, out, err = run(["receipt", "show", missing])
    assert code == 1
    code, out, err = run(["receipt", "update", missing, "--merchant", "x"])
    assert code == 1
    code, out, err = run(["receipt", "delete", missing, "--yes"])
    assert code == 1


def test_receipt_commands_refuse_while_locked(private_store):
    # Simulate active app lock by holding it.
    # We can't use exclusive_data_lock() nested in same process on all platforms the same way,
    # but we can invoke a command while lock is held via the context manager in-process by
    # calling the handler directly; easier to test through manage.main in a subprocess-like way.
    # Instead, hold the lock and ensure manage.main returns error.
    with main.exclusive_data_lock():
        code, out, err = run(["receipt", "list"])
    assert code == 1
    assert "running" in err.lower()
