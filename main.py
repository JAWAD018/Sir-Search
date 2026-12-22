"""Protected staging API for single-part, private EPIC verification.

No public deployment until authorized. Do not persist identifiers, PDFs, or
card details. Status-only API by default. Explicit direct-local testing
can show one matching card detail; remote/Render requests stay status-only.
"""
import hmac
import os
import shutil
import subprocess
import threading
import time
from collections import deque

from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, SecretStr

import ocr_engine as engine

app = FastAPI(title="Private SIR OCR verification", docs_url=None, redoc_url=None, openapi_url=None)

JOB = threading.BoundedSemaphore(1)
RATE_LOCK = threading.Lock()
RECENT = deque()


def enabled():
    return os.getenv("ENABLE_PRIVATE_OCR", "false").lower() == "true"


def setting(name, default, low, high):
    try:
        return max(low, min(high, int(os.getenv(name, str(default)))))
    except ValueError:
        return default


def tess_path():
    return os.getenv("TESSERACT_CMD") or shutil.which("tesseract")


def check_key(key):
    configured = os.getenv("OCR_SERVICE_KEY", "")
    if not enabled() or len(configured) < 32:
        raise HTTPException(503, "Private verification is not enabled.")
    if not key or not hmac.compare_digest(key, configured):
        raise HTTPException(401, "Unauthorized.")


def private_local_details(request: Request):
    # Details are a local developer test mode, not a hosted public lookup.
    return (
        os.getenv("ENABLE_PRIVATE_CARD_DETAILS", "false").lower() == "true"
        and not os.getenv("RENDER")
        and not os.getenv("RENDER_SERVICE_ID")
        and request.client is not None
        and request.client.host in ("127.0.0.1", "::1")
        and not any(request.headers.get(h) for h in (
            "forwarded", "x-forwarded-for", "x-forwarded-host",
            "x-forwarded-proto", "x-real-ip"
        ))
    )


def enforce_rate_limit():
    now = time.monotonic()
    limit = setting("REQUESTS_PER_MINUTE", 6, 1, 30)
    with RATE_LOCK:
        while RECENT and now - RECENT[0] >= 60:
            RECENT.popleft()
        if len(RECENT) >= limit:
            raise HTTPException(429, "Verification rate limit reached. Try again later.")
        RECENT.append(now)


@app.middleware("http")
async def no_store(request: Request, call_next):
    response = await call_next(request)
    response.headers["Cache-Control"] = "no-store"
    response.headers["X-Robots-Tag"] = "noindex, nofollow"
    return response


@app.exception_handler(RequestValidationError)
async def invalid_request(_request: Request, _exc: RequestValidationError):
    # Do not echo the invalid request body or EPIC.
    return JSONResponse(status_code=422, content={"detail": "Invalid verification parameters."})


class Verification(BaseModel):
    model_config = ConfigDict(extra="forbid")
    constituencyNumber: int = Field(strict=True, ge=57, le=71)
    partNumber: int = Field(strict=True, ge=1, le=9999)
    epic: SecretStr = Field(min_length=10, max_length=10)


@app.get("/health")
def health():
    # Render health probe: no voter data or credentials.
    return {"status": "ok", "ocrAvailable": bool(tess_path())}


@app.get("/constituencies")
def constituencies():
    # Non-personal reference metadata; not a list of verified part URLs.
    return {"district": "Hyderabad", "constituencies": [
        {"number": code, "name": name} for code, name in engine.CONSTITUENCIES.items()
    ]}


@app.post("/verify")
def verify(request: Request, payload: Verification, x_ocr_key: str | None = Header(default=None)):
    check_key(x_ocr_key)
    show_details = private_local_details(request)
    epic = payload.epic.get_secret_value().upper()
    if not engine.EPIC.fullmatch(epic):
        raise HTTPException(422, "Enter a valid EPIC for this layout.")
    tess = tess_path()
    if not tess:
        raise HTTPException(503, "OCR engine unavailable.")
    enforce_rate_limit()
    if not JOB.acquire(blocking=False):
        raise HTTPException(429, "OCR engine is busy. Try again shortly.")
    try:
        ac = payload.constituencyNumber
        part = payload.partNumber
        url = engine.build_roll_url(ac, part)
        # Only the generated official link is allowed. No arbitrary URL input.
        print(
            f"ECI PDF download started: constituency={ac}, part={part}",
            flush=True,
        )
        try:
            data = engine.download_pdf(url)
        except (ValueError, OSError) as exc:
            # This exception arises during the official PDF download, before
            # any voter OCR. Never include the EPIC, API key, body, or card data.
            reason = " ".join(str(exc).split())[:300]
            print(
                f"ECI PDF download failed: {type(exc).__name__}: {reason}",
                flush=True,
            )
            raise HTTPException(
                502, "Selected PDF unavailable. Check the official ECI listing."
            ) from None
        print(f"ECI PDF download succeeded: {len(data)} bytes", flush=True)
        with engine.fitz.open(stream=data, filetype="pdf") as doc:
            page_count = len(doc)
            if not 3 <= page_count <= 150:
                raise HTTPException(422, "Unsupported PDF layout.")
            identity = engine.read_summary(doc, tess, skip_cells=True)
            if (identity.get("constituency_number") != ac or
                    identity.get("part_number") != part):
                raise HTTPException(422, "Selected PDF identity could not be verified.")
            workers = setting("OCR_WORKERS", 1, 1, 4)
            # Local-only mode reads details for a matched card. Hosted mode stays status-only.
            result = engine.check_own_entry(doc, epic, tess, details=show_details, workers=workers)

        safe_matches = []
        for item in result["matches"]:
            match = {
                "sourcePage": item["source_page"],
                "cardPosition": item["card_position"],
                "status": item["status"],
                "possibleDeletionMarker": item["possible_deletion_marker"],
                "possibleDeletionReason": item["possible_deletion_reason"],
            }
            if show_details:
                details = item.get("voter_details", {})
                # Only the already-entered EPIC and the matching card.
                match["voterDetails"] = {
                    "name": details.get("name_ocr") or item.get("name_ocr"),
                    "relativeName": details.get("relative_name_ocr"),
                    "relativeType": details.get("relative_type_ocr"),
                    "serialNumber": details.get("serial_number_ocr"),
                    "area": details.get("area_ocr"),
                    "epic": epic,
                    "requiresReview": True,
                }
            safe_matches.append(match)

        return {
            "privateLocalDetails": show_details,
            "status": result["status"],
            "constituencyNumber": ac,
            "constituency": engine.CONSTITUENCIES[ac],
            "partNumber": part,
            "epicMasked": epic[:3] + "****" + epic[-3:],
            "sourceUrl": url,
            "pageCount": page_count,
            "pagesChecked": result["pages_checked"],
            "searchSeconds": result["search_seconds"],
            "matches": safe_matches,
            "warning": result["warning"],
        }
    except HTTPException:
        raise
    except (RuntimeError, subprocess.TimeoutExpired, ValueError, OSError):
        # No exception details in the response or logs: they could contain OCR text.
        raise HTTPException(502, "Could not complete OCR verification. Use the official PDF to verify.")
    finally:
        JOB.release()
