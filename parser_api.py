"""
Receipt parser v2 — two-step pipeline:
  Step 1: Maternion/LightOnOCR-2:1b  — image → raw text (fast, accurate OCR)
  Step 2: gemma4:26b                  — raw text → structured JSON
"""
import hashlib
import io
import json
import os
import re
import base64
import httpx
import pillow_heif
from PIL import Image, ImageOps

pillow_heif.register_heif_opener()
from fastapi import FastAPI, File, Form, UploadFile, HTTPException
from fastapi.responses import JSONResponse

app = FastAPI(title="Receipt Parser API v2")

OLLAMA_URL = os.getenv("OLLAMA_URL", "http://192.168.1.160:11434/api/generate")
OCR_MODEL  = os.getenv("OCR_MODEL",  "Maternion/LightOnOCR-2:1b")
LLM_MODEL  = os.getenv("LLM_MODEL",  "gemma4:26b")

# Area limit: keeps VRAM usage predictable across image sizes
MAX_PIXELS = 2_000_000


# ── Prompt for gemma4:26b (text-only, no image) ──────────────────────────────

STRUCTURE_PROMPT = """You are a receipt data extractor. Below is raw OCR text from a receipt.
Extract the data and return ONLY valid JSON — no markdown, no backticks, no explanation.

IMPORTANT rules for "total":
- "total" = the final amount the customer owes, including all taxes
- Use "Total pagado", "Total a pagar", "A pagar", "TOTAL A COBRAR", "Importe total", "LINEA TOTAL" as "total"
- "Total bruto", "Subtotal", "Base imponible" are pre-tax amounts — ignore them, use the tax-inclusive total instead
- IGNORE "Entrega", "Efectivo", "En efectivo", "Tartante", "Tarjeta" → cash/card payment amounts
- IGNORE "Devolución", "Cambio", "Canvi" → change given back to customer

JSON structure to return:
{
  "shop_name": "string",
  "shop_category": "one of: {categories}",
  "date": "string",
  "time": "string or null (HH:MM:SS if present on receipt, else null)",
  "doc_number": "string or null (receipt/invoice/ticket number if present, else null)",
  "contact": {
    "website": "string or null (domain only, no http/https prefix, all lowercase, no spaces — e.g. example.com — if not clearly present on receipt set to null)",
    "identification": "string or null (tax ID such as NIF, NIE, CIF, VAT number, etc.)",
    "address": {
      "line1": "string or null (street and number)",
      "line2": "string or null (floor, suite, etc.)",
      "city": "string or null",
      "postcode": "string or null",
      "country": "string or null (ISO 3166-1 alpha-2, e.g. ES, FR, DE)"
    }
  },
  "total": number (final amount including all taxes),
  "currency": "string (e.g. EUR)"
}

Receipt OCR text:
---
{ocr_text}
---
"""


# ── Image helpers ─────────────────────────────────────────────────────────────

def resize_image(image_bytes: bytes) -> str:
    """Auto-rotate via EXIF, resize to MAX_PIXELS area, return base64 JPEG."""
    img = Image.open(io.BytesIO(image_bytes))
    img = ImageOps.exif_transpose(img)  # fix rotation from phone camera EXIF
    if img.mode not in ("RGB", "L"):
        img = img.convert("RGB")
    w, h = img.size
    if w * h > MAX_PIXELS:
        ratio = (MAX_PIXELS / (w * h)) ** 0.5
        img = img.resize((int(w * ratio), int(h * ratio)), Image.LANCZOS)
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=92)
    return base64.b64encode(buf.getvalue()).decode()


# ── Ollama calls ──────────────────────────────────────────────────────────────

async def ocr_image(b64: str, client: httpx.AsyncClient) -> str:
    """Step 1: extract raw text from image with LightOnOCR."""
    payload = {
        "model": OCR_MODEL,
        "prompt": "Read all text from this receipt image. Preserve all numbers exactly.",
        "images": [b64],
        "stream": False,
        "options": {"temperature": 0.0},
    }
    resp = await client.post(OLLAMA_URL, json=payload, timeout=60.0)
    resp.raise_for_status()
    text = resp.json().get("response", "").strip()
    if not text:
        raise ValueError("OCR model returned empty text")
    return text


def flatten_ocr(text: str) -> str:
    """Convert HTML table rows from LightOnOCR output into plain text lines.
    Keeps non-empty cell values joined by spaces, skipping blank cells."""
    # Replace <tr> blocks with their cell contents joined by spaces
    def row_to_line(m):
        cells = re.findall(r"<t[dh][^>]*>(.*?)</t[dh]>", m.group(0), re.DOTALL)
        parts = [re.sub(r"<[^>]+>", "", c).strip() for c in cells]
        parts = [p for p in parts if p]  # drop empty cells
        return " ".join(parts) if parts else ""

    text = re.sub(r"<tr[^>]*>.*?</tr>", row_to_line, text, flags=re.DOTALL)
    # Strip remaining HTML tags (thead, tbody, table, etc.)
    text = re.sub(r"<[^>]+>", "", text)
    # Collapse multiple blank lines
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


_DEFAULT_CATEGORIES = (
    "Entertainment, Fees, Food & Drink, Gifts & Donations, Glovo, Groceries, "
    "Healthcare, Home Improvement, Income, Insurance, Investment Contributions, "
    "Loan Payments, Mortgage / Rent, Personal Care, Savings & Investments, "
    "Services, Shopping, Sports & Fitness, Subscriptions, Taxes, "
    "Transportation, Travel, Utilities"
)


async def structure_text(ocr_text: str, client: httpx.AsyncClient, categories: str = "") -> dict:
    """Step 2: turn raw OCR text into structured JSON with gemma4:26b."""
    prompt = (
        STRUCTURE_PROMPT
        .replace("{ocr_text}", flatten_ocr(ocr_text))
        .replace("{categories}", categories or _DEFAULT_CATEGORIES)
    )
    payload = {
        "model": LLM_MODEL,
        "prompt": prompt,
        "stream": False,
        "think": False,           # disable chain-of-thought to prevent infinite loops
        "options": {
            "temperature": 0.0,
            "num_predict": 4096,
        },
    }
    resp = await client.post(OLLAMA_URL, json=payload, timeout=120.0)
    resp.raise_for_status()
    raw = resp.json().get("response", "").strip()
    if not raw:
        raise ValueError("LLM returned empty response")
    return extract_json(raw)


# ── JSON extraction ───────────────────────────────────────────────────────────

def extract_json(text: str) -> dict:
    cleaned = re.sub(r"```(?:json)?\s*", "", text).strip().rstrip("`").strip()
    match = re.search(r"\{.*\}", cleaned, re.DOTALL)
    if not match:
        raise ValueError(f"No JSON found in LLM response:\n{cleaned[:400]}")
    candidate = match.group()
    # Fix European decimal separator: digit,digit → digit.digit (no space around comma)
    candidate = re.sub(r"(\d),(\d)", r"\1.\2", candidate)
    try:
        return json.loads(candidate)
    except json.JSONDecodeError as e:
        raise ValueError(f"JSON parse error: {e}\nRaw LLM output:\n{text[:800]}")


# ── Post-processing ───────────────────────────────────────────────────────────

_CURRENCY_MAP = {
    "€": "EUR", "euro": "EUR", "euros": "EUR", "eur": "EUR",
    "$": "USD", "dollar": "USD", "dollars": "USD", "usd": "USD",
    "£": "GBP", "pound": "GBP", "pounds": "GBP", "gbp": "GBP",
    "chf": "CHF", "franc": "CHF", "francs": "CHF",
    "¥": "JPY", "yen": "JPY", "jpy": "JPY",
    "kr": "SEK", "sek": "SEK", "nok": "NOK", "dkk": "DKK",
    "pln": "PLN", "czk": "CZK", "huf": "HUF", "ron": "RON",
    "try": "TRY", "rub": "RUB", "cny": "CNY", "inr": "INR",
    "brl": "BRL", "mxn": "MXN", "aud": "AUD", "cad": "CAD",
}

# Month name → number (Spanish, Catalan, English)
_MONTH_NAMES = {
    "jan": 1, "january": 1, "ene": 1, "enero": 1, "gen": 1, "gener": 1,
    "feb": 2, "february": 2, "febrero": 2,
    "mar": 3, "march": 3, "marzo": 3,
    "apr": 4, "april": 4, "abr": 4, "abril": 4,
    "may": 5, "mayo": 5, "maig": 5,
    "jun": 6, "june": 6, "junio": 6, "juny": 6,
    "jul": 7, "july": 7, "julio": 7, "juliol": 7,
    "aug": 8, "august": 8, "ago": 8, "agosto": 8, "agost": 8,
    "sep": 9, "september": 9, "sept": 9, "septiembre": 9, "setembre": 9,
    "oct": 10, "october": 10, "octubre": 10,
    "nov": 11, "november": 11, "noviembre": 11,
    "dec": 12, "december": 12, "dic": 12, "diciembre": 12, "des": 12, "desembre": 12,
}

# Try to parse many date formats and return dd.mm.yyyy
_DATE_PATTERNS = [
    # yyyy-mm-dd or yyyy/mm/dd or yyyy.mm.dd
    (re.compile(r"^(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})$"), lambda m: f"{int(m[2]):02d}.{int(m[1]):02d}.{m[0]}"),
    # dd-mm-yyyy or dd/mm/yyyy or dd.mm.yyyy
    (re.compile(r"^(\d{1,2})[-/.](\d{1,2})[-/.](\d{4})$"), lambda m: f"{int(m[0]):02d}.{int(m[1]):02d}.{m[2]}"),
    # dd-mm-yy or dd/mm/yy or dd.mm.yy
    (re.compile(r"^(\d{1,2})[-/.](\d{1,2})[-/.](\d{2})$"), lambda m: f"{int(m[0]):02d}.{int(m[1]):02d}.20{m[2]}"),
]

# Text month pattern: "27 abr 2025", "7 April 2026", "March 15, 2025"
_DATE_TEXT_MONTH = re.compile(
    r"^(\d{1,2})\s+([a-záéíóúñü]+)\.?\s+(\d{4})$"
    r"|^([a-záéíóúñü]+)\.?\s+(\d{1,2}),?\s+(\d{4})$",
    re.IGNORECASE,
)


def normalize_date(raw: str) -> str:
    if not raw:
        return raw
    raw = raw.strip()
    for pattern, formatter in _DATE_PATTERNS:
        m = pattern.match(raw)
        if m:
            return formatter(m.groups())
    # Text month: "27 abr 2025" or "April 7, 2026"
    m = _DATE_TEXT_MONTH.match(raw)
    if m:
        if m.group(1):  # dd month yyyy
            day, mon_str, year = m.group(1), m.group(2), m.group(3)
        else:           # month dd yyyy
            mon_str, day, year = m.group(4), m.group(5), m.group(6)
        mon = _MONTH_NAMES.get(mon_str.lower().rstrip("."))
        if mon:
            return f"{int(day):02d}.{mon:02d}.{year}"
    return raw  # return as-is if unrecognized


def normalize_currency(raw: str) -> str:
    if not raw:
        return raw
    return _CURRENCY_MAP.get(raw.strip().lower(), raw.strip().upper())


_TIME_PATTERN = re.compile(r"^(\d{1,2}):(\d{2})(?::(\d{2}))?$")


def normalize_time(raw: str) -> str | None:
    if not raw:
        return None
    m = _TIME_PATTERN.match(raw.strip())
    if m:
        h, mn, s = m.group(1), m.group(2), m.group(3) or "00"
        return f"{int(h):02d}:{mn}:{s}"
    return raw.strip()



def compute_fingerprint(parsed: dict) -> str:
    parts = "|".join([
        parsed.get("date") or "",
        parsed.get("time") or "",
        str(parsed.get("total") or ""),
        (parsed.get("currency") or "").upper(),
    ])
    return hashlib.sha256(parts.encode()).hexdigest()


def normalize_fields(parsed: dict) -> dict:
    if "date" in parsed and parsed["date"]:
        parsed["date"] = normalize_date(parsed["date"])
    if "currency" in parsed and parsed["currency"]:
        parsed["currency"] = normalize_currency(parsed["currency"])
    raw_time = parsed.get("time")
    parsed["time"] = normalize_time(raw_time) if raw_time else None
    contact = parsed.get("contact") or {}
    website = (contact.get("website") or "").strip().lower()
    website = re.sub(r"^https?://", "", website).strip("/")
    contact["website"] = website or None
    parsed["contact"] = contact
    parsed["fingerprint"] = compute_fingerprint(parsed)
    return parsed



# ── API endpoints ─────────────────────────────────────────────────────────────

@app.post("/parse-receipt")
async def parse_receipt(file: UploadFile = File(...), categories: str = Form(default="")):
    """Upload a receipt image, get structured JSON back."""
    image_bytes = await file.read()
    if not image_bytes:
        raise HTTPException(status_code=400, detail="Empty file")

    try:
        b64 = resize_image(image_bytes)
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Cannot read image: {e}")

    reachable, err = await _check_ollama()
    if not reachable:
        raise HTTPException(status_code=503, detail=f"Ollama unreachable: {err}")

    async with httpx.AsyncClient() as client:
        try:
            ocr_text = await ocr_image(b64, client)
        except (httpx.RequestError, httpx.HTTPStatusError) as e:
            raise HTTPException(status_code=502, detail=f"OCR model error: {e}")
        except ValueError as e:
            raise HTTPException(status_code=422, detail=str(e))

        try:
            parsed = await structure_text(ocr_text, client, categories)
        except (httpx.RequestError, httpx.HTTPStatusError) as e:
            raise HTTPException(status_code=502, detail=f"LLM error: {e}")
        except (ValueError, json.JSONDecodeError) as e:
            raise HTTPException(status_code=422, detail=f"Could not parse LLM output: {e}")

    parsed = normalize_fields(parsed)
    parsed["_ocr_text"] = ocr_text  # include raw OCR for debugging

    return JSONResponse(content=parsed)


async def _check_ollama() -> tuple[bool, str]:
    """Return (reachable, error_message)."""
    base = OLLAMA_URL.rsplit("/api/", 1)[0]
    try:
        async with httpx.AsyncClient() as client:
            resp = await client.get(f"{base}/api/tags", timeout=5.0)
            resp.raise_for_status()
        return True, ""
    except Exception as e:
        return False, str(e)


@app.get("/health")
async def health():
    reachable, err = await _check_ollama()
    if not reachable:
        raise HTTPException(status_code=503, detail=f"Ollama unreachable: {err}")
    return {"status": "ok", "ocr_model": OCR_MODEL, "llm_model": LLM_MODEL}
