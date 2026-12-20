"""One error shape for the whole API: {"error": {"code", "message", "field"}}."""

from http import HTTPStatus

from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException


class ApiError(Exception):
    """Raise anywhere (ledger, auth, endpoints) to answer with this status and error."""

    def __init__(self, status: int, code: str, message: str, field: str | None = None):
        super().__init__(message)
        self.status, self.code, self.message, self.field = status, code, message, field


def error_response(status: int, code: str, message: str, field: str | None = None) -> JSONResponse:
    return JSONResponse(
        status_code=status,
        content={"error": {"code": code, "message": message, "field": field}},
    )


def install_error_handlers(app: FastAPI) -> None:
    @app.exception_handler(ApiError)
    async def api_error(request, exc: ApiError):
        return error_response(exc.status, exc.code, exc.message, exc.field)

    @app.exception_handler(HTTPException)
    async def http_error(request, exc: HTTPException):
        code = HTTPStatus(exc.status_code).phrase.lower().replace(" ", "_")  # 404 -> "not_found"
        return error_response(exc.status_code, code, str(exc.detail))

    @app.exception_handler(RequestValidationError)
    async def validation_error(request, exc: RequestValidationError):
        first = exc.errors()[0]
        field = ".".join(str(part) for part in first["loc"][1:]) or None  # drop "body" / "query"
        return error_response(422, "validation_error", first["msg"], field)

    @app.exception_handler(Exception)
    async def unhandled_error(request, exc: Exception):
        return error_response(500, "internal_error", "Internal server error")
