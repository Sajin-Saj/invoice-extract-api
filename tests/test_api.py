"""API integration tests: auth, upload, ownership, review, validation, rate limits."""
from io import BytesIO

from PIL import Image, ImageDraw, ImageFont

from app.config import get_settings

INVOICE_LINES = [
    "ACME Supplies Pvt Ltd",
    "INVOICE NO: INV-1001",
    "Date: 2025-03-14",
    "Currency: INR",
    "2 Widget A 250.00 500.00",
    "1 Service Fee 200.00 200.00",
    "Subtotal 700.00",
    "GST 126.00",
    "TOTAL 826.00",
]


def make_invoice_png(width: int = 1000, height: int = 660) -> bytes:
    img = Image.new("RGB", (width, height), "white")
    draw = ImageDraw.Draw(img)
    try:
        font = ImageFont.truetype("C:/Windows/Fonts/arial.ttf", 40)
    except OSError:
        try:
            font = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", 40)
        except OSError:
            font = ImageFont.load_default(size=40)
    y = 30
    for line in INVOICE_LINES:
        draw.text((40, y), line, fill="black", font=font)
        y += 62
    buf = BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def register_and_login(client, email: str = "alice@example.com", password: str = "supersecret123") -> dict:
    r = client.post("/api/v1/auth/register", json={"email": email, "password": password})
    assert r.status_code == 201, r.text
    r = client.post("/api/v1/auth/token", data={"username": email, "password": password})
    assert r.status_code == 200, r.text
    token = r.json()["access_token"]
    return {"Authorization": f"Bearer {token}"}


def test_health_and_auth_flow(client):
    assert client.get("/healthz").json()["database"] is True
    headers = register_and_login(client)
    me = client.get("/api/v1/auth/me", headers=headers)
    assert me.status_code == 200
    assert me.json()["email"] == "alice@example.com"

    # duplicate registration
    r = client.post("/api/v1/auth/register", json={"email": "alice@example.com", "password": "supersecret123"})
    assert r.status_code == 409
    # wrong password
    r = client.post("/api/v1/auth/token", data={"username": "alice@example.com", "password": "wrong-password"})
    assert r.status_code == 401
    # protected route without token
    assert client.get("/api/v1/invoices").status_code == 401


def test_upload_extract_list_and_review(client):
    headers = register_and_login(client, "bob@example.com")
    png = make_invoice_png()
    r = client.post("/api/v1/invoices", headers=headers, files={"file": ("invoice.png", png, "image/png")})
    assert r.status_code == 202, r.text
    body = r.json()
    invoice_id = body["id"]
    # Celery runs eagerly in tests, so the job has already finished
    detail = client.get(f"/api/v1/invoices/{invoice_id}", headers=headers)
    assert detail.status_code == 200
    data = detail.json()
    assert data["status"] in ("completed", "needs_review"), data
    assert data["extraction"] is not None
    assert data["extraction"]["total"] == 826.0 or data["extraction"]["total"] == 826
    assert data["extraction"]["currency"] == "INR"
    assert data["ocr_confidence"] is not None and data["ocr_confidence"] > 30
    assert data["processing_ms"] is not None

    listed = client.get("/api/v1/invoices", headers=headers).json()
    assert listed["total"] == 1
    assert listed["items"][0]["id"] == invoice_id

    # download endpoint serves the original bytes through local storage
    file_resp = client.get(f"/api/v1/invoices/{invoice_id}/file", headers=headers)
    assert file_resp.status_code == 200
    assert file_resp.content == png

    # human review replaces extraction and marks the invoice reviewed
    corrected = dict(data["extraction"])
    corrected["vendor_name"] = "ACME Supplies Private Limited"
    r = client.post(f"/api/v1/invoices/{invoice_id}/review", headers=headers, json={"extraction": corrected, "note": "Fixed vendor name"})
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "reviewed"
    assert r.json()["reviewed_extraction"]["vendor_name"] == "ACME Supplies Private Limited"
    after = client.get(f"/api/v1/invoices/{invoice_id}", headers=headers).json()
    assert after["status"] == "reviewed"
    assert after["review_note"] == "Fixed vendor name"

    # customers cannot see each other's invoices (404, not 403, to prevent ID enumeration)
    carol = register_and_login(client, "carol@example.com")
    assert client.get(f"/api/v1/invoices/{invoice_id}", headers=carol).status_code == 404
    assert client.get(f"/api/v1/invoices/{invoice_id}/file", headers=carol).status_code == 404
    assert client.post(f"/api/v1/invoices/{invoice_id}/review", headers=carol, json={"extraction": corrected}).status_code == 404
    assert client.get("/api/v1/invoices", headers=carol).json()["total"] == 0


def test_upload_rejects_unsupported_too_large_and_mismatched_files(client):
    headers = register_and_login(client, "dave@example.com")
    r = client.post("/api/v1/invoices", headers=headers, files={"file": ("notes.txt", b"hello world", "text/plain")})
    assert r.status_code == 415
    # PNG bytes wearing a .pdf extension
    png = make_invoice_png()
    r = client.post("/api/v1/invoices", headers=headers, files={"file": ("fake.pdf", png, "application/pdf")})
    assert r.status_code == 415
    # larger than MAX_UPLOAD_MB=1 in tests
    big = png + b"\x00" * (1024 * 1024 + 10)
    r = client.post("/api/v1/invoices", headers=headers, files={"file": ("big.png", big, "image/png")})
    assert r.status_code == 413
    r = client.post("/api/v1/invoices", headers=headers, files={"file": ("empty.png", b"", "image/png")})
    assert r.status_code == 400


def test_corrupt_pdf_marks_job_failed(client):
    headers = register_and_login(client, "erin@example.com")
    r = client.post("/api/v1/invoices", headers=headers, files={"file": ("broken.pdf", b"%PDF-1.4 not really a pdf", "application/pdf")})
    assert r.status_code == 202
    detail = client.get(f"/api/v1/invoices/{r.json()['id']}", headers=headers).json()
    assert detail["status"] == "failed"
    assert detail["error_code"] in ("unreadable_document", "no_text_found")
    # cannot review a failed invoice
    assert client.post(f"/api/v1/invoices/{r.json()['id']}/review", headers=headers, json={"extraction": {"line_items": [], "total": 1}}).status_code == 409


def test_upload_rate_limit(client, monkeypatch):
    monkeypatch.setattr("app.main.settings.rate_limit_upload_per_minute", 3)
    headers = register_and_login(client, "frank@example.com")
    png = make_invoice_png()
    codes = []
    for _ in range(4):  # limit lowered to 3 uploads/min for this test
        r = client.post("/api/v1/invoices", headers=headers, files={"file": ("invoice.png", png, "image/png")})
        codes.append(r.status_code)
    assert codes[:3] == [202, 202, 202]
    assert codes[3] == 429
    assert "Retry-After" in r.headers
