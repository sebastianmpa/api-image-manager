"""
Protección por API key para TODOS los endpoints de la API.

Cada petición debe traer el header `x-api-key` con el valor de WAREHOUSE_API_KEY
(la misma key para todos los clientes: frontend, Warehouse, bot de aprobación, etc.).

/docs y /openapi.json quedan abiertos para poder ver la documentación (no exponen la key);
desde Swagger se usa el botón "Authorize" para probar con la key.
"""

import hashlib
import logging
import secrets
from typing import Optional

from fastapi import HTTPException, Request, Security
from fastapi.security import APIKeyHeader

from app.config import WAREHOUSE_API_KEY, BIGCOMMERCE_API_KEY

DEFAULT_BIGCOMMERCE_API_KEY = "test-api-key-12345"  # valor por defecto de config.py: nunca se acepta

logger = logging.getLogger(__name__)

api_key_header = APIKeyHeader(name="x-api-key", auto_error=False, description="API key de la API de imágenes (WAREHOUSE_API_KEY)")


def key_fingerprint(value: str) -> str:
    """Huella corta de una key (sha256, 8 caracteres): sirve para comparar keys en los logs sin mostrarlas."""
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:8]


def require_api_key(request: Request, x_api_key: Optional[str] = Security(api_key_header)) -> str:
    client = request.client.host if request.client else "?"
    if not WAREHOUSE_API_KEY:
        raise HTTPException(status_code=503, detail="WAREHOUSE_API_KEY no está configurada en el servidor")
    if not x_api_key:
        logger.warning(f"401 {request.method} {request.url.path} desde {client}: no trae el header x-api-key")
        raise HTTPException(status_code=401, detail="x-api-key header requerido")
    received = x_api_key.strip()
    if secrets.compare_digest(received, WAREHOUSE_API_KEY):
        return x_api_key
    # Compatibilidad: /bigcommerce/* validaba antes su propia key (BIGCOMMERCE_API_KEY) y hay clientes
    # que la siguen mandando; se acepta solo en esas rutas y solo si está configurada de verdad.
    if (request.url.path.startswith("/bigcommerce/") and BIGCOMMERCE_API_KEY
            and BIGCOMMERCE_API_KEY != DEFAULT_BIGCOMMERCE_API_KEY
            and secrets.compare_digest(received, BIGCOMMERCE_API_KEY)):
        return x_api_key
    logger.warning(
        f"403 {request.method} {request.url.path} desde {client}: x-api-key no coincide "
        f"(recibida huella={key_fingerprint(x_api_key)} largo={len(x_api_key)}; "
        f"esperada huella={key_fingerprint(WAREHOUSE_API_KEY)} largo={len(WAREHOUSE_API_KEY)})"
    )
    raise HTTPException(status_code=403, detail="x-api-key inválida o no autorizada")
