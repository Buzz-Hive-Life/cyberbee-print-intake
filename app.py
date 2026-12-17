import datetime as dt
import hashlib
import json
import os
import secrets
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Optional

from fastapi import Body, FastAPI, File, Form, Header, HTTPException, Query, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse

MAX_PDF_BYTES = 25 * 1024 * 1024
ORDERS_DIR = Path(os.environ.get("ORDERS_DIR", "/tmp/orders"))
ORDERS_DIR.mkdir(parents=True, exist_ok=True)
READ_TOKEN = os.environ.get("INTAKE_READ_TOKEN", "")
STRIPE_SECRET_KEY = os.environ.get("STRIPE_SECRET_KEY", "")
STRIPE_PUBLISHABLE_KEY = os.environ.get("STRIPE_PUBLISHABLE_KEY", "")
SITE_BASE = os.environ.get("SITE_BASE_URL", "https://buzz-hive-life.github.io/cyberbee-print-site")

TIERS = {
    "fill": (3900, "Cyber-Bee Print & Mail — Fill, Print & Mail"),
    "print": (600, "Cyber-Bee Print & Mail — Print & Mail"),
    "fax": (200, "Cyber-Bee Print & Mail — One-Off Fax"),
}

app = FastAPI(title="cyberbee-print-intake", version="0.2.0")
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


def _stripe_req(method: str, path: str, form: Optional[dict] = None) -> dict:
    if not STRIPE_SECRET_KEY:
        raise HTTPException(status_code=503, detail="STRIPE_SECRET_KEY not configured")
    data = urllib.parse.urlencode(form).encode() if form is not None else None
    req = urllib.request.Request(
        f"https://api.stripe.com/v1/{path.lstrip('/')}",
        data=data,
        method=method,
        headers={
            "Authorization": f"Bearer {STRIPE_SECRET_KEY}",
            "User-Agent": "cyberbee-print-intake/0.2.0",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", "replace")[:400]
        raise HTTPException(status_code=502, detail=f"Stripe HTTP {e.code}: {detail}")


@app.get("/health")
def health():
    return {
        "ok": True,
        "service": "cyberbee-print-intake",
        "stripe_configured": bool(STRIPE_SECRET_KEY),
    }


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


@app.post("/checkout")
def create_checkout(payload: dict = Body(...)):
    order_id = str(payload.get("order_id") or "").strip()
    tier = str(payload.get("service_tier") or "").strip().lower()
    embedded = bool(payload.get("embedded", False))
    if not order_id or "/" in order_id or ".." in order_id:
        raise HTTPException(status_code=400, detail="valid order_id required")
    if tier not in TIERS:
        raise HTTPException(status_code=400, detail=f"service_tier must be one of {sorted(TIERS)}")
    if embedded and not STRIPE_PUBLISHABLE_KEY:
        raise HTTPException(status_code=503, detail="STRIPE_PUBLISHABLE_KEY not configured")

    amount_cents, label = TIERS[tier]
    base = SITE_BASE.rstrip("/")

    form = {
        "mode": "payment",
        "client_reference_id": order_id,
        "metadata[order_id]": order_id,
        "metadata[service_tier]": tier,
        "line_items[0][quantity]": "1",
        "line_items[0][price_data][currency]": "cad",
        "line_items[0][price_data][unit_amount]": str(amount_cents),
        "line_items[0][price_data][product_data][name]": label,
    }
    if embedded:
        form["ui_mode"] = "embedded"
        form["redirect_on_completion"] = "if_required"
        form["return_url"] = f"{base}/?paid={urllib.parse.quote(order_id)}&session_id={{CHECKOUT_SESSION_ID}}"
    else:
        form["success_url"] = f"{base}/?paid={urllib.parse.quote(order_id)}&session_id={{CHECKOUT_SESSION_ID}}"
        form["cancel_url"] = f"{base}/?cancelled={urllib.parse.quote(order_id)}"

    meta_f = ORDERS_DIR / order_id / "order.json"
    meta = None
    if meta_f.is_file():
        meta = json.loads(meta_f.read_text())
        cust_email = (meta.get("order") or {}).get("email")
        if cust_email and "@" in str(cust_email):
            form["customer_email"] = str(cust_email).strip()

    sess = _stripe_req("POST", "/checkout/sessions", form)
    if meta is not None:
        meta["stripe_session_id"] = sess.get("id")
        meta["service_tier"] = tier
        meta["amount_cents"] = amount_cents
        meta_f.write_text(json.dumps(meta, indent=2))

    resp = {
        "ok": True,
        "session_id": sess.get("id"),
        "order_id": order_id,
        "service_tier": tier,
        "amount_cents": amount_cents,
        "currency": "cad",
    }
    if embedded:
        resp["client_secret"] = sess.get("client_secret")
        resp["publishable_key"] = STRIPE_PUBLISHABLE_KEY
    else:
        resp["checkout_url"] = sess.get("url")
    return resp


@app.get("/checkout/status")
def checkout_status(session_id: str = Query(..., min_length=10)):
    if "/" in session_id or ".." in session_id:
        raise HTTPException(status_code=400, detail="invalid session_id")
    sess = _stripe_req("GET", f"/checkout/sessions/{urllib.parse.quote(session_id)}")
    payment_status = sess.get("payment_status")
    order_id = sess.get("client_reference_id") or (sess.get("metadata") or {}).get("order_id") or ""
    paid = payment_status == "paid"

    if paid and order_id and "/" not in order_id and ".." not in order_id:
        meta_f = ORDERS_DIR / order_id / "order.json"
        if meta_f.is_file():
            meta = json.loads(meta_f.read_text())
            meta["status"] = "paid"
            meta["payment_status"] = payment_status
            meta["stripe_session_id"] = session_id
            meta["paid_at"] = dt.datetime.now(dt.timezone.utc).isoformat()
            meta_f.write_text(json.dumps(meta, indent=2))

    return {
        "ok": True,
        "session_id": session_id,
        "order_id": order_id,
        "payment_status": payment_status,
        "paid": paid,
        "amount_total": sess.get("amount_total"),
        "currency": sess.get("currency"),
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
