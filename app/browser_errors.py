"""Keep browser form errors readable without changing machine-facing responses."""
from __future__ import annotations

from uuid import UUID

from fastapi import Request
from fastapi.exception_handlers import http_exception_handler, request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import PlainTextResponse
from starlette.exceptions import HTTPException

from app.web import templates

# Safe, application-owned GET destinations, never a submitted URL or Referer.
_CLASSROOM_PAGES = {
    "actions", "jobs", "job-assignments", "rewards", "reward-purchases",
    "students", "transactions", "scan", "scanner-sounds", "qr",
}
_VALIDATION_MESSAGE = (
    "Some required information is missing or invalid. Return to the form and check your entries."
)


def wants_browser_error(request: Request) -> bool:
    if request.method not in {"POST", "PUT", "PATCH", "DELETE"}:
        return False
    media = {}
    for item in request.headers.get("accept", "").lower().split(","):
        name, *parameters = item.split(";")
        quality = 1.0
        for parameter in parameters:
            key, _, value = parameter.strip().partition("=")
            if key == "q":
                try:
                    quality = float(value)
                except ValueError:
                    quality = 0.0
        media[name.strip()] = quality
    if media.get("application/json", 0) > media.get("text/html", 0):
        return False
    return media.get("text/html", 0) > 0


def _return_path(request: Request, status_code: int) -> tuple[str, str]:
    if status_code == 401:
        return "/auth/login", "Sign in"
    if status_code in {403, 404}:
        return "/dashboard", "Back to dashboard"
    route = getattr(request.scope.get("route"), "path", "")
    parts = route.strip("/").split("/")
    if parts[0] == "auth":
        page = parts[1] if len(parts) > 1 else ""
        if page in {"register", "forgot-password", "verify-email"}:
            return f"/auth/{page}", "Return to form"
        return "/auth/login", "Back to sign in"
    if parts[0] == "classrooms":
        try:
            classroom_id = UUID(request.path_params.get("classroom_id", ""))
        except (ValueError, TypeError, AttributeError):
            return "/dashboard", "Back to dashboard"
        home = f"/classrooms/{classroom_id}"
        section = parts[2] if len(parts) > 2 else ""
        if section == "students" and request.path_params.get("enrollment_id"):
            try:
                student = UUID(request.path_params["enrollment_id"])
            except (ValueError, TypeError, AttributeError):
                pass
            else:
                return f"{home}/students/{student}", "Back to student"
        if section in _CLASSROOM_PAGES or section in {"settings", "behavior"}:
            return f"{home}/{section}", "Return to page"
        return home, "Back to classroom"
    return "/dashboard", "Back to dashboard"


def error_page(request: Request, *, status_code: int, message: str, headers=None):
    path, label = _return_path(request, status_code)
    response = templates.TemplateResponse(
        request=request, name="browser_error.html", status_code=status_code,
        context={"message": message, "return_path": path, "return_label": label},
        headers=headers,
    )
    response.headers["Cache-Control"] = "no-store"
    response.headers.add_vary_header("Accept")
    return response


async def browser_http_error(request: Request, exc: HTTPException):
    if not wants_browser_error(request) or not 400 <= exc.status_code < 600:
        response = await http_exception_handler(request, exc)
        if request.method in {"POST", "PUT", "PATCH", "DELETE"}:
            response.headers.add_vary_header("Accept")
        return response
    message = exc.detail
    if exc.status_code >= 500:
        message = "QRBank couldn't complete this request. Check the page before trying again."
    elif message == "invalid CSRF token":
        message = "This form is no longer valid. Open the page again before resubmitting."
    elif not isinstance(message, str):
        message = _VALIDATION_MESSAGE
    return error_page(request, status_code=exc.status_code, message=message, headers=exc.headers)


async def browser_validation_error(request: Request, exc: RequestValidationError):
    if not wants_browser_error(request):
        response = await request_validation_exception_handler(request, exc)
        if request.method in {"POST", "PUT", "PATCH", "DELETE"}:
            response.headers.add_vary_header("Accept")
        return response
    return error_page(request, status_code=422, message=_VALIDATION_MESSAGE)


async def browser_unexpected_error(request: Request, _exc: Exception):
    # Starlette still re-raises this exception for the server to log.
    if not wants_browser_error(request):
        return PlainTextResponse("Internal Server Error", status_code=500)
    return error_page(
        request, status_code=500,
        message="Something went wrong. Check whether your change was saved before trying again.",
    )
