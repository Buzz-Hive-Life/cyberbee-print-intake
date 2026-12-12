import datetime as dt
import hashlib
import json
import os
import secrets
from pathlib import Path
from typing import Optional

from fastapi import FastAPI, File, Form, Header, HTTPException, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse

MAX_PDF_BYTES = 25 * 1024 * 1024
ORDERS_DIR = Path(os.environ.get("ORDERS_DIR", "/tmp/orders"))
ORDERS_DIR.mkdir(parents=True, exist_ok=True)
READ_TOKEN = os.environ.get("INTAKE_READ_TOKEN", "")

app = FastAPI(title="cyberbee-print-intake", version="0.1.0")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["*"],
)


def _check_read_auth(authorization: Optional[str]) -> None:
    if not READ_TOKEN:
        raise HTTPException(status_code=503, detail="INTAKE_READ_TOKEN not configured")
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="missing bearer token")
    tok = authorization.split(" ", 1)[1].strip()
    if not secrets.compare_digest(tok, READ_TOKEN):
        raise HTTPException(status_code=403, detail="invalid token")


@app.get("/health")
def health():
    return {"ok": True, "service": "cyberbee-print-intake"}


@app.post("/upload")
async def upload_order(
    file: UploadFile = File(...),
    order: Optional[str] = Form(None),
    service: Optional[str] = Form(None),
    what: Optional[str] = Form(None),
    to_name: Optional[str] = Form(None),
    to_street: Optional[str] = Form(None),
    to_city: Optional[str] = Form(None),
    to_prov: Optional[str] = Form(None),
    to_postal: Optional[str] = Form(None),
    email: Optional[str] = Form(None),
):
    raw = await file.read(MAX_PDF_BYTES + 1)
    if len(raw) > MAX_PDF_BYTES:
        raise HTTPException(status_code=413, detail="PDF exceeds 25 MB limit")
    if not raw.startswith(b"%PDF-"):
        raise HTTPException(status_code=400, detail="file must be a valid PDF (%PDF- header required)")

    order_data = {}
    if order:
        try:
            order_data = json.loads(order)
            if not isinstance(order_data, dict):
                raise ValueError("order JSON must be an object")
        except Exception as e:
            raise HTTPException(status_code=400, detail=f"invalid order JSON: {e}")

    for k, v in (
        ("service", service),
        ("what", what),
        ("to_name", to_name),
        ("to_street", to_street),
        ("to_city", to_city),
        ("to_prov", to_prov),
        ("to_postal", to_postal),
        ("email", email),
    ):
        if v is not None and k not in order_data:
            order_data[k] = v

    now = dt.datetime.now(dt.timezone.utc)
    order_id = f"{now.strftime('%Y%m%dT%H%M%SZ')}-{secrets.token_hex(3)}"
    digest = hashlib.sha256(raw).hexdigest()

    dest = ORDERS_DIR / order_id
    dest.mkdir(parents=True, exist_ok=True)
    (dest / "document.pdf").write_bytes(raw)
    meta = {
        "order_id": order_id,
        "received_at": now.isoformat(),
        "filename": file.filename or "document.pdf",
        "bytes": len(raw),
        "sha256": digest,
        "status": "received",
        "order": order_data,
    }
    (dest / "order.json").write_text(json.dumps(meta, indent=2))

    return {
        "ok": True,
        "order_id": order_id,
        "bytes": len(raw),
        "sha256": digest,
        "status": "received",
    }


@app.get("/orders")
def list_orders(authorization: Optional[str] = Header(None)):
    _check_read_auth(authorization)
    rows = []
    for p in sorted(ORDERS_DIR.iterdir(), reverse=True):
        meta_f = p / "order.json"
        if meta_f.is_file():
            rows.append(json.loads(meta_f.read_text()))
    return {"orders": rows[:50]}


@app.get("/orders/{order_id}")
def get_order(order_id: str, authorization: Optional[str] = Header(None)):
    _check_read_auth(authorization)
    if "/" in order_id or ".." in order_id:
        raise HTTPException(status_code=400, detail="invalid order_id")
    meta_f = ORDERS_DIR / order_id / "order.json"
    if not meta_f.is_file():
        raise HTTPException(status_code=404, detail="order not found")
    return json.loads(meta_f.read_text())


@app.get("/orders/{order_id}/pdf")
def get_order_pdf(order_id: str, authorization: Optional[str] = Header(None)):
    _check_read_auth(authorization)
    if "/" in order_id or ".." in order_id:
        raise HTTPException(status_code=400, detail="invalid order_id")
    pdf_f = ORDERS_DIR / order_id / "document.pdf"
    if not pdf_f.is_file():
        raise HTTPException(status_code=404, detail="pdf not found")
    return FileResponse(pdf_f, media_type="application/pdf", filename=f"{order_id}.pdf")
