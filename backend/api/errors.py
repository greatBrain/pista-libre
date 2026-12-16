"""Respuestas de error de la API con un código estable (paso 09).

Forma: {"detail": "<mensaje para el usuario>", "code": "<código estable>"}. `detail` sigue siendo un
texto, como en cualquier HTTPException de FastAPI, así que los clientes que solo lo leen no cambian;
`code` permite elegir la acción (Reintentar, Elegir otro archivo) sin interpretar el mensaje.
"""
from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse


class ApiError(HTTPException):
    def __init__(self, status_code: int, code: str, message: str) -> None:
        super().__init__(status_code=status_code, detail=message)
        self.code = code


async def api_error_handler(request: Request, exc: ApiError) -> JSONResponse:
    return JSONResponse(
        status_code=exc.status_code,
        content={"detail": exc.detail, "code": exc.code},
        headers=getattr(exc, "headers", None),
    )
