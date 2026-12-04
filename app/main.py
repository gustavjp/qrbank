from __future__ import annotations

from functools import lru_cache
from gzip import decompress
from pathlib import Path

from fastapi import FastAPI, HTTPException, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import Response
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.browser_errors import (
    browser_http_error, browser_unexpected_error, browser_validation_error,
)

from app.database import database_is_ready
from app.routes.actions import router as action_router
from app.routes.auth import router as auth_router
from app.routes.behavior import router as behavior_router
from app.routes.behavior_reasons import router as behavior_reasons_router
from app.routes.classrooms import router as classroom_router
from app.routes.jobs import router as job_router
from app.routes.rewards import router as reward_router
from app.routes.reward_purchases import router as reward_purchase_router
from app.routes.job_assignments import router as assignment_router
from app.routes.students import router as student_router
from app.routes.scanner import router as scanner_router
from app.routes.scanner_sounds import router as scanner_sounds_router
from app.routes.qr_codes import router as qr_codes_router
from app.routes.transactions import router as transaction_router


app = FastAPI(
    title="QRBank",
    version="0.1.0",
    docs_url=None,
    redoc_url=None,
    exception_handlers={
        StarletteHTTPException: browser_http_error,
        RequestValidationError: browser_validation_error,
        Exception: browser_unexpected_error,
    },
)

app.include_router(action_router)
app.include_router(auth_router)
app.include_router(behavior_router)
app.include_router(behavior_reasons_router)
app.include_router(classroom_router)
app.include_router(job_router)
app.include_router(reward_router)
app.include_router(reward_purchase_router)
app.include_router(assignment_router)
app.include_router(student_router)
app.include_router(scanner_router)
app.include_router(scanner_sounds_router)
app.include_router(qr_codes_router)
app.include_router(transaction_router)


@lru_cache(maxsize=1)
def _qr_decoder_bytes() -> bytes:
    bundle = Path(__file__).resolve().parent / "assets" / "zxing-browser-0.2.1.min.js.gz"
    return decompress(bundle.read_bytes())


@app.get("/assets/zxing-browser-0.2.1.min.js", include_in_schema=False)
def qr_decoder_asset() -> Response:
    return Response(
        _qr_decoder_bytes(),
        media_type="text/javascript",
        headers={
            "Cache-Control": "public, max-age=31536000, immutable",
            "X-Content-Type-Options": "nosniff",
            "Link": '</assets/zxing-browser-0.2.1-notices.txt>; rel="license"',
        },
    )


@app.get("/assets/zxing-browser-0.2.1-notices.txt", include_in_schema=False)
def qr_decoder_notices() -> Response:
    assets = Path(__file__).resolve().parent / "assets"
    names = ("LICENSE.zxing-browser.txt", "LICENSE.zxing-library.txt", "LICENSE.ts-custom-error.txt")
    notice_text = "\n\n".join(
        f"{name}\n\n{(assets / name).read_text(encoding='utf-8')}" for name in names
    )
    return Response(
        notice_text, media_type="text/plain",
        headers={"Cache-Control": "public, max-age=31536000, immutable",
                 "X-Content-Type-Options": "nosniff"},
    )


@app.get("/health", tags=["system"])
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/ready", tags=["system"])
def ready() -> dict[str, str]:
    if not database_is_ready():
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="database unavailable",
        )
    return {"status": "ready"}
