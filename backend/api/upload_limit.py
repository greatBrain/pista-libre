"""Límite de tamaño de la subida aplicado MIENTRAS se recibe el cuerpo (mejoras 2.5).

Por qué un middleware ASGI y no una comprobación en el endpoint: FastAPI lee el formulario
multipart completo (await request.form(), a un temporal en disco) antes de resolver dependencias y de
llamar al endpoint. Cualquier comprobación ahí llega cuando el archivo ya está recibido.

Dos barreras:
1. Content-Length declarado mayor que el límite: 413 sin leer ni un byte del cuerpo.
2. Si no lo declara (o miente): se cuentan los bytes según llegan y, al pasarse, se lanza un
   ApiError 413 (una HTTPException) desde receive(). FastAPI deja pasar HTTPException al leer el cuerpo (el resto lo
   convierte en 400), y su manejador de excepciones responde el 413.
"""
import json
from typing import Callable

from fastapi import status
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from backend.api.errors import ApiError
from backend.storage_manager import FileSizeExceededError

# Margen para la envoltura multipart (boundary, cabeceras de la parte, nombre del archivo)
MULTIPART_OVERHEAD_BYTES = 64 * 1024
# El mismo código que el 413 que lanza el guardado (StorageManager.save_upload_file)
TOO_LARGE_CODE = FileSizeExceededError.code


class UploadSizeLimitMiddleware:
    def __init__(self, app: ASGIApp, path: str, max_file_bytes: Callable[[], int]) -> None:
        self.app = app
        self.path = path
        # Se lee en cada petición: la configuración (o un test) puede cambiar el límite en caliente
        self.max_file_bytes = max_file_bytes

    def _detail(self) -> str:
        return f"El archivo excede el tamaño máximo permitido de {self.max_file_bytes() // (1024 * 1024)}MB."

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["method"] != "POST" or scope["path"] != self.path:
            await self.app(scope, receive, send)
            return

        limit = self.max_file_bytes() + MULTIPART_OVERHEAD_BYTES
        declared = dict(scope["headers"]).get(b"content-length")
        if declared is not None and declared.isdigit() and int(declared) > limit:
            await self._reject(send)
            return

        received = 0

        async def limited_receive() -> Message:
            nonlocal received
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > limit:
                    raise ApiError(status.HTTP_413_CONTENT_TOO_LARGE, TOO_LARGE_CODE, self._detail())
            return message

        await self.app(scope, limited_receive, send)

    async def _reject(self, send: Send) -> None:
        body = json.dumps({"detail": self._detail(), "code": TOO_LARGE_CODE}).encode("utf-8")
        await send({
            "type": "http.response.start",
            "status": status.HTTP_413_CONTENT_TOO_LARGE,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(body)).encode()),
                # No se leyó el cuerpo: la conexión no puede reutilizarse para otra petición
                (b"connection", b"close"),
            ],
        })
        await send({"type": "http.response.body", "body": body})
