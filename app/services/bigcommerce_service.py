"""
Servicio de integración con BigCommerce.
Flujo: Buscar producto en MongoDB → obtener credenciales MySQL → gestionar imágenes BigCommerce.
"""

import logging
import os
import atexit
from concurrent.futures import ThreadPoolExecutor
from typing import List, Dict, Optional, Tuple

import requests
import mysql.connector
from mysql.connector import Error as MySQLError
from pymongo import MongoClient
from dotenv import load_dotenv

load_dotenv()

logger = logging.getLogger(__name__)

# Sesión HTTP compartida para la API de BigCommerce: abrir una conexión nueva cuesta ~6 s desde
# el servidor (medido: 6 s por llamada sin sesión vs 0.09 s reusando la conexión).
_http = requests.Session()
_http.mount("https://", requests.adapters.HTTPAdapter(pool_connections=10, pool_maxsize=20))

# ==================== MONGO CLIENT (REUTILIZABLE) ====================

_mongo_client: Optional[MongoClient] = None


def _get_mongo_client() -> Optional[MongoClient]:
    """Cliente MongoDB reutilizable con pool mínimo."""
    global _mongo_client
    try:
        if _mongo_client is None:
            host = os.getenv("MONGO_HOST")
            port = int(os.getenv("MONGO_PORT", 27017))
            username = os.getenv("MONGO_USER", "")
            password = os.getenv("MONGO_PASS", "")

            conn_kwargs = {
                "host": host,
                "port": port,
                "serverSelectionTimeoutMS": 5000,
                "connectTimeoutMS": 5000,
                "socketTimeoutMS": 5000,
                "maxPoolSize": 5,
                "minPoolSize": 0,
                "maxIdleTimeMS": 30000,
            }
            if username and password:
                conn_kwargs["username"] = username
                conn_kwargs["password"] = password

            _mongo_client = MongoClient(**conn_kwargs)
            logger.debug(f"MongoDB conectado: {host}:{port}")
        return _mongo_client
    except Exception as e:
        logger.error(f"Error conectando a MongoDB: {e}")
        return None


def _close_mongo_client():
    global _mongo_client
    if _mongo_client:
        _mongo_client.close()
        _mongo_client = None


atexit.register(_close_mongo_client)


# ==================== NORMALIZACIÓN DE MARCA ====================

KNOWN_BRAND_GROUPS = [
    ["BRIGGS", "BRIGGS & STRATTON", "BRIGGS&STRATTON", "BRIGGS AND STRATTON"],
    ["ECHO", "ECHO INC"],
    ["HONDA", "HONDA MOTOR", "Honda Engines"],
    ["HUSTLER", "HUSTLER TURF"],
    ["SCAG", "SCAG POWER EQUIPMENT"],
    # Marcas que en Products están combinadas o con minúsculas: se escriben tal cual
    # aparecen en el catálogo porque la búsqueda ($in) distingue mayúsculas.
    ["RYOBI-RIDGID", "RYOBI", "RIDGID"],
    ["DEWALT / BLACK & DECKER", "DEWALT", "BLACK & DECKER", "BLACK AND DECKER"],
    ["Troy Bilt - MTD", "TROY BILT", "TROY-BILT", "MTD"],
    ["Tuff Torq", "TUFF TORQ"],
    ["Kohler Engines", "KOHLER"],
    ["DR Power Equipment", "DR POWER", "DR POWER EQUIPMENT"],
]


def _normalize_brand(brand: str) -> List[str]:
    """
    Genera variantes en MAYÚSCULAS de la marca para búsqueda flexible.
    """
    brand_clean = brand.strip().upper()
    variants = [brand_clean]

    # Si la marca (en cualquiera de sus formas conocidas) pertenece a un grupo,
    # agregar todas las variantes del grupo. Antes esto solo funcionaba si
    # brand_clean coincidía EXACTAMENTE con la forma corta (ej. "BRIGGS"), así que
    # "BRIGGS AND STRATTON" nunca lo activaba.
    for group in KNOWN_BRAND_GROUPS:
        if brand_clean in (g.upper() for g in group):
            variants.extend(group)
            break

    # Generar variantes con/sin & para marcas multipalabra. Antes solo cubría el
    # caso de exactamente 2 palabras ("BRIGGS AND" en vez de "BRIGGS AND STRATTON",
    # que tiene 3), dejando sin normalizar cualquier marca con "AND" de más de 2 palabras.
    if "&" in brand_clean:
        variants.append(brand_clean.replace("&", "").replace("  ", " ").strip())
        variants.append(brand_clean.replace("&", " ").replace("  ", " ").strip())
        variants.append(brand_clean.replace("&", "AND").replace("  ", " ").strip())
    elif " AND " in brand_clean:
        variants.append(brand_clean.replace(" AND ", " & "))
        variants.append(brand_clean.replace(" AND ", "&"))
        variants.append(brand_clean.replace(" AND ", " "))
    elif len(brand_clean.split()) == 2:
        w = brand_clean.split()
        variants += [f"{w[0]} & {w[1]}", f"{w[0]}&{w[1]}", f"{w[0]} AND {w[1]}"]

    # Eliminar duplicados manteniendo orden
    seen = set()
    unique = []
    for v in variants:
        if v not in seen:
            seen.add(v)
            unique.append(v)
    return unique


# ==================== BÚSQUEDA EN MONGODB ====================

_store_ids_cache = {"ids": None, "at": 0.0}


def _get_store_ids(collection) -> list:
    """STOREIDs de Products (distinct por índice, ~40 ms), cacheados 1 hora."""
    import time
    if _store_ids_cache["ids"] is None or time.time() - _store_ids_cache["at"] > 3600:
        _store_ids_cache["ids"] = [s for s in collection.distinct("STOREID") if s is not None]
        _store_ids_cache["at"] = time.time()
    return _store_ids_cache["ids"]

def search_products_by_brand_and_sku(brand: str, sku: str) -> List[Dict]:
    """
    Busca productos en la colección Products de MongoDB por BRAND y SKU/MPN.

    :param brand: Marca del producto (cualquier capitalización)
    :param sku: SKU o MPN del producto
    :return: Lista de productos encontrados
    """
    try:
        client = _get_mongo_client()
        if not client:
            logger.error("No se pudo conectar a MongoDB")
            return []

        db_name = os.getenv("MONGO_DBNAME", "Prontoweb")
        collection = client[db_name]["Products"]

        brand_variants = _normalize_brand(brand)
        logger.debug(f"Buscando brand={brand_variants}, sku/mpn={sku}")

        # Todos los índices útiles de Products empiezan por STOREID (STOREID+BRAND+MPN, STOREID+SKU).
        # Sin STOREID en el filtro Mongo usa el índice BRAND_1 y recorre todos los productos de la
        # marca (≈80 s para TORO), el socketTimeout de 5 s corta y parecía que el producto no existía.
        store_ids = _get_store_ids(collection)
        search_filter = {"$or": [
            {"STOREID": {"$in": store_ids}, "BRAND": {"$in": brand_variants}, "MPN": sku},
            {"STOREID": {"$in": store_ids}, "SKU": sku, "BRAND": {"$in": brand_variants}},
        ]}

        products = list(collection.find(search_filter))

        if products:
            logger.info(f"Se encontraron {len(products)} producto(s) para brand={brand}, sku={sku}")
            for p in products:
                logger.debug(
                    f"  → ID={p.get('ID')} | BRAND={p.get('BRAND')} "
                    f"| SKU={p.get('SKU')} | MPN={p.get('MPN')} | STOREID={p.get('STOREID')}"
                )
        else:
            logger.warning(f"Sin resultados para brand={brand}, sku={sku}")

            # Diagnóstico: ¿existe ese SKU/MPN con otra marca? (también con STOREID para usar índice)
            sku_sample = list(collection.find({"$or": [
                {"STOREID": {"$in": store_ids}, "SKU": sku},
                {"STOREID": {"$in": store_ids}, "MPN": sku},
            ]}, {"BRAND": 1}).limit(5))
            if sku_sample:
                logger.warning(f"  Ese SKU/MPN existe con otra(s) marca(s): {sorted({p.get('BRAND') for p in sku_sample})}")

        return products

    except Exception as e:
        logger.error(f"Error al buscar en MongoDB: {e}", exc_info=True)
        return []


# ==================== CREDENCIALES MYSQL ====================

def get_store_credentials(store_id: int) -> Dict:
    """
    Obtiene ACCESSTOKEN, STOREHASH y CLIENTID desde MySQL prontoweb.stores.

    :param store_id: ID de la tienda
    :return: Dict con las credenciales
    :raises ValueError: si no se encuentra la tienda o falla la conexión
    """
    connection = None
    try:
        connection = mysql.connector.connect(
            host=os.getenv("MYSQL_HOST"),
            user=os.getenv("MYSQL_USER"),
            password=os.getenv("MYSQL_PASSWORD"),
            database=os.getenv("MYSQL_DATABASE", "prontoweb"),
            connection_timeout=5,
        )

        cursor = connection.cursor(dictionary=True)
        cursor.execute(
            "SELECT ACCESSTOKEN, STOREHASH, CLIENTID FROM stores WHERE id = %s",
            (store_id,),
        )
        row = cursor.fetchone()

        if not row:
            raise ValueError(f"No se encontró la tienda con id={store_id}")

        logger.info(f"Credenciales obtenidas para store_id={store_id} | STOREHASH={row.get('STOREHASH')}")
        return {
            "access_token": row["ACCESSTOKEN"],
            "store_hash": row["STOREHASH"],
            "client_id": row["CLIENTID"],
        }

    except MySQLError as e:
        logger.error(f"Error MySQL para store_id={store_id}: {e}")
        raise ValueError(f"Error de base de datos: {e}")
    finally:
        if connection and connection.is_connected():
            cursor.close()
            connection.close()


# ==================== URL PÚBLICA DEL PRODUCTO ====================

# Tienda cuya URL se devuelve como "la URL del producto" (la 5 tiene todo el catálogo)
PRODUCT_URL_STORE_ID = int(os.getenv("PRODUCT_URL_STORE_ID", "5"))
_store_base_url_cache: Dict[str, Optional[str]] = {}


def get_store_base_url(store_id) -> Optional[str]:
    """Dominio público de la tienda (prontoweb.stores.URLSTORE), cacheado en memoria."""
    key = str(store_id)
    if key in _store_base_url_cache:
        return _store_base_url_cache[key]
    connection = None
    try:
        connection = mysql.connector.connect(
            host=os.getenv("MYSQL_HOST"),
            user=os.getenv("MYSQL_USER"),
            password=os.getenv("MYSQL_PASSWORD"),
            database=os.getenv("MYSQL_DATABASE", "prontoweb"),
            connection_timeout=5,
        )
        cursor = connection.cursor()
        cursor.execute("SELECT URLSTORE FROM stores WHERE id = %s", (store_id,))
        row = cursor.fetchone()
        base = (row[0] or "").strip().rstrip("/") if row else ""
        _store_base_url_cache[key] = base or None
    except Exception as e:
        logger.error(f"No se pudo leer URLSTORE de store_id={store_id}: {e}")
        return None
    finally:
        if connection and connection.is_connected():
            connection.close()
    return _store_base_url_cache[key]


def build_product_url(products: List[Dict], preferred_store_id: int = PRODUCT_URL_STORE_ID) -> Optional[str]:
    """
    URL pública del producto: dominio de la tienda + CUSTOM_URL.url del producto en Mongo.
    Usa la tienda `preferred_store_id` (5); si el producto no está ahí, la primera otra tienda que la tenga.
    """
    ordered = sorted(products or [], key=lambda p: str(p.get("STOREID")) != str(preferred_store_id))
    for product in ordered:
        path = ((product.get("CUSTOM_URL") or {}).get("url") or "").strip()
        base = get_store_base_url(product.get("STOREID")) if path else None
        if base:
            return f"{base}/{path.lstrip('/')}"
    return None


def get_product_url(brand: str, sku: str) -> Optional[str]:
    """URL pública del producto (ver build_product_url). None si no existe o no tiene URL."""
    try:
        return build_product_url(search_products_by_brand_and_sku(brand, sku))
    except Exception as e:
        logger.error(f"No se pudo armar la URL del producto {brand}/{sku}: {e}")
        return None


# ==================== BIGCOMMERCE API ====================

def _bc_headers(access_token: str, client_id: str = "") -> Dict:
    return {
        "X-Auth-Token": access_token,
        "Content-Type": "application/json",
        "Accept": "application/json",
    }


def get_product_images(
    product_id: int,
    access_token: str,
    store_hash: str,
    client_id: str,
) -> List[Dict]:
    """
    Retorna la lista de imágenes del producto en BigCommerce (v3).
    """
    url = f"https://api.bigcommerce.com/stores/{store_hash}/v3/catalog/products/{product_id}/images"
    try:
        resp = _http.get(url, headers=_bc_headers(access_token, client_id), timeout=10)
        if resp.status_code == 200:
            images = resp.json().get("data", [])
            logger.info(f"Producto {product_id}: {len(images)} imagen(es) actuales")
            return images
        elif resp.status_code == 204:
            return []
        else:
            logger.warning(f"BigCommerce GET images: status={resp.status_code} body={resp.text[:200]}")
            return []
    except Exception as e:
        logger.error(f"Error obteniendo imágenes del producto {product_id}: {e}")
        return []


def delete_product_image(
    product_id: int,
    image_id: int,
    access_token: str,
    store_hash: str,
    client_id: str,
) -> Tuple[bool, str]:
    """
    Elimina una imagen de un producto en BigCommerce (v3).

    :return: (éxito, mensaje)
    """
    url = f"https://api.bigcommerce.com/stores/{store_hash}/v3/catalog/products/{product_id}/images/{image_id}"
    try:
        resp = _http.delete(url, headers=_bc_headers(access_token), timeout=10)
        if resp.status_code == 204:
            logger.info(f"  ✓ Imagen {image_id} eliminada del producto {product_id}")
            return True, f"Imagen {image_id} eliminada"
        elif resp.status_code == 404:
            logger.warning(f"  ⚠ Imagen {image_id} no encontrada (404)")
            return False, f"Imagen {image_id} no encontrada"
        elif resp.status_code == 401:
            logger.error(f"  ✗ Error de autenticación al eliminar imagen {image_id}")
            return False, "Error de autenticación en BigCommerce"
        else:
            msg = f"status={resp.status_code} body={resp.text[:200]}"
            logger.warning(f"  ✗ No se pudo eliminar imagen {image_id}: {msg}")
            return False, msg
    except Exception as e:
        logger.error(f"Error eliminando imagen {image_id}: {e}")
        return False, str(e)


def upload_product_image(
    product_id: int,
    image_url: str,
    access_token: str,
    store_hash: str,
    client_id: str,
    is_thumbnail: bool = True,
    description: str = "",
    sort_order: int = 0,
) -> Tuple[bool, str]:
    """
    Sube una imagen a un producto en BigCommerce desde una URL pública (v3).
    La API v3 acepta image_url directamente sin necesidad de subir el archivo.

    :return: (éxito, mensaje o id de la imagen creada)
    """
    url = f"https://api.bigcommerce.com/stores/{store_hash}/v3/catalog/products/{product_id}/images"
    payload = {
        "image_url": image_url,
        "is_thumbnail": is_thumbnail,
        "description": description,
        "sort_order": sort_order,
    }
    try:
        resp = _http.post(
            url,
            headers=_bc_headers(access_token, client_id),
            json=payload,
            timeout=30,
        )
        if resp.status_code in (200, 201):
            data = resp.json().get("data", {})
            image_id = data.get("id", "?")
            logger.info(f"  ✓ Imagen subida al producto {product_id}: image_id={image_id}")
            return True, str(image_id)
        else:
            msg = f"status={resp.status_code} body={resp.text[:300]}"
            logger.error(f"  ✗ Error subiendo imagen al producto {product_id}: {msg}")
            return False, msg
    except Exception as e:
        logger.error(f"Error subiendo imagen al producto {product_id}: {e}")
        return False, str(e)


# ==================== IMÁGENES DE SITIOS EXTERNOS ====================

# Dominios desde donde BigCommerce sí descarga sin problema (nuestro Spaces)
OWN_IMAGE_HOSTS = ("digitaloceanspaces.com",)
_BROWSER_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
                  "Chrome/124.0 Safari/537.36",
    "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}
_rehost_cache: Dict[str, str] = {}


def _download_image(url: str, attempts: int = 3) -> bytes:
    """Descarga la imagen como lo haría un navegador, con reintentos."""
    import time
    last_error = None
    for attempt in range(1, attempts + 1):
        try:
            resp = requests.get(url, headers=_BROWSER_HEADERS, timeout=20)
            if resp.status_code == 200 and resp.content:
                return resp.content
            last_error = f"status={resp.status_code}"
        except Exception as e:
            last_error = str(e)
        time.sleep(attempt)  # 1 s, 2 s...
    raise RuntimeError(f"No se pudo descargar la imagen tras {attempts} intentos ({last_error})")


def _to_jpeg(data: bytes) -> bytes:
    """Valida que sea una imagen y la deja en JPEG (BigCommerce no acepta webp/avif); transparencia → fondo blanco."""
    import io
    from PIL import Image
    img = Image.open(io.BytesIO(data))
    img.load()
    if img.mode in ("RGBA", "LA", "P"):
        img = img.convert("RGBA")
        background = Image.new("RGB", img.size, (255, 255, 255))
        background.paste(img, mask=img.split()[-1])
        img = background
    elif img.mode != "RGB":
        img = img.convert("RGB")
    out = io.BytesIO()
    img.save(out, format="JPEG", quality=92, optimize=True)
    return out.getvalue()


def rehost_external_image(image_url: str, brand: str, sku: str, task_id: str = "") -> str:
    """
    Si la imagen no está en nuestro Spaces, la descarga, la valida, la pasa a JPEG y la sube a
    Spaces; devuelve esa URL para dársela a BigCommerce. Si algo falla devuelve la URL original
    (se intenta igual con ella) para no empeorar el caso actual.
    """
    from urllib.parse import urlparse
    import hashlib
    import re

    host = (urlparse(image_url).hostname or "").lower()
    if not host or any(host.endswith(own) for own in OWN_IMAGE_HOSTS):
        return image_url
    if image_url in _rehost_cache:
        return _rehost_cache[image_url]

    try:
        from app.services.spaces_service import upload_image_to_spaces
        jpeg = _to_jpeg(_download_image(image_url))
        safe = re.sub(r"[^A-Za-z0-9-]+", "-", f"{brand}_{sku}").strip("-")
        digest = hashlib.sha1(image_url.encode("utf-8")).hexdigest()[:12]
        new_url = upload_image_to_spaces(jpeg, f"rehost_{safe}_{digest}.jpg", "image/jpeg")
        logger.info(f"[{task_id}] Imagen externa ({host}) copiada a Spaces: {new_url}")
        _rehost_cache[image_url] = new_url
        return new_url
    except Exception as e:
        logger.error(f"[{task_id}] No se pudo copiar la imagen externa {image_url} a Spaces: {e}")
        return image_url


# ==================== CUSTOM FIELDS (v3) ====================

def _get_custom_fields(
    product_id: int,
    access_token: str,
    store_hash: str,
    client_id: str,
) -> List[Dict]:
    """Retorna todos los custom fields del producto."""
    url = f"https://api.bigcommerce.com/stores/{store_hash}/v3/catalog/products/{product_id}/custom-fields"
    try:
        resp = _http.get(url, headers=_bc_headers(access_token, client_id), timeout=10)
        if resp.status_code == 200:
            return resp.json().get("data", [])
        logger.warning(f"GET custom-fields status={resp.status_code} body={resp.text[:200]}")
        return []
    except Exception as e:
        logger.error(f"Error obteniendo custom fields del producto {product_id}: {e}")
        return []


def _create_custom_field(
    product_id: int,
    name: str,
    value: str,
    access_token: str,
    store_hash: str,
    client_id: str,
) -> Tuple[bool, str]:
    """Crea un nuevo custom field."""
    url = f"https://api.bigcommerce.com/stores/{store_hash}/v3/catalog/products/{product_id}/custom-fields"
    try:
        resp = _http.post(
            url,
            headers=_bc_headers(access_token, client_id),
            json={"name": name, "value": value},
            timeout=10,
        )
        if resp.status_code in (200, 201):
            field_id = resp.json().get("data", {}).get("id", "?")
            logger.info(f"  ✓ Custom field '{name}' creado (id={field_id}) en producto {product_id}")
            return True, str(field_id)
        msg = f"status={resp.status_code} body={resp.text[:200]}"
        logger.error(f"  ✗ Error creando custom field '{name}': {msg}")
        return False, msg
    except Exception as e:
        logger.error(f"Error creando custom field '{name}': {e}")
        return False, str(e)


def _update_custom_field(
    product_id: int,
    field_id: int,
    value: str,
    access_token: str,
    store_hash: str,
    client_id: str,
) -> Tuple[bool, str]:
    """Actualiza el valor de un custom field existente."""
    url = f"https://api.bigcommerce.com/stores/{store_hash}/v3/catalog/products/{product_id}/custom-fields/{field_id}"
    try:
        resp = _http.put(
            url,
            headers=_bc_headers(access_token, client_id),
            json={"value": value},
            timeout=10,
        )
        if resp.status_code == 200:
            logger.info(f"  ✓ Custom field id={field_id} actualizado a '{value}' en producto {product_id}")
            return True, str(field_id)
        msg = f"status={resp.status_code} body={resp.text[:200]}"
        logger.error(f"  ✗ Error actualizando custom field id={field_id}: {msg}")
        return False, msg
    except Exception as e:
        logger.error(f"Error actualizando custom field id={field_id}: {e}")
        return False, str(e)


def _delete_custom_field(
    product_id: int,
    field_id: int,
    access_token: str,
    store_hash: str,
    client_id: str,
) -> bool:
    """Elimina un custom field por id."""
    url = f"https://api.bigcommerce.com/stores/{store_hash}/v3/catalog/products/{product_id}/custom-fields/{field_id}"
    try:
        resp = _http.delete(url, headers=_bc_headers(access_token, client_id), timeout=10)
        return resp.status_code == 204
    except Exception as e:
        logger.error(f"Error eliminando custom field id={field_id}: {e}")
        return False


def upsert_custom_field(
    product_id: int,
    name: str,
    value: str,
    access_token: str,
    store_hash: str,
    client_id: str,
) -> Tuple[bool, str]:
    """
    Crea o actualiza el custom field 'name' con 'value'.
    Si hay duplicados los elimina y crea uno limpio.

    :return: (éxito, acción realizada)
    """
    existing = _get_custom_fields(product_id, access_token, store_hash, client_id)
    matches = [f for f in existing if f.get("name") == name]

    if len(matches) == 0:
        # No existe → crear
        ok, result = _create_custom_field(product_id, name, value, access_token, store_hash, client_id)
        return ok, "created" if ok else result

    elif len(matches) == 1:
        field = matches[0]
        if str(field.get("value", "")).strip() == str(value).strip():
            logger.info(f"  ─ Custom field '{name}' ya tiene valor '{value}', sin cambios")
            return True, "no_change"
        # Actualizar
        ok, result = _update_custom_field(product_id, field["id"], value, access_token, store_hash, client_id)
        return ok, "updated" if ok else result

    else:
        # Duplicados → eliminar todos y crear uno nuevo
        logger.warning(f"  Duplicados detectados para '{name}' ({len(matches)}), limpiando...")
        for f in matches:
            _delete_custom_field(product_id, f["id"], access_token, store_hash, client_id)
        ok, result = _create_custom_field(product_id, name, value, access_token, store_hash, client_id)
        return ok, "cleaned_and_created" if ok else result


# ==================== ORQUESTADOR PRINCIPAL ====================

def process_bigcommerce_image_update(
    brand: str,
    sku: str,
    processed_image_url: str,
    task_id: str,
    is_diagram: bool = False,
    is_thumbnail: bool = True,
    replace_existing: bool = False,
) -> Dict:
    """
    replace_existing: True = REEMPLAZO: después de subir la nueva se eliminan todas las imágenes que
                      el producto tenía (en cada tienda). Se usa en la primera imagen de cada subida;
                      las siguientes de la misma subida van con False para sumarse a la primera.
                      False = solo se borran si el producto tenía el logo del proveedor (__IMG=LOGO).

    Orquesta el proceso completo:
      1. Buscar producto en MongoDB
      2. Obtener credenciales de tienda desde MySQL
      3. Eliminar imágenes actuales del producto en BigCommerce
      4. Subir la imagen procesada nueva

    :param brand: Marca del producto
    :param sku: SKU o MPN del producto
    :param processed_image_url: URL pública de la imagen procesada
    :param task_id: ID de tarea (para logging)
    :param is_diagram: Si es True, el custom field __IMG queda en "DGR" (diagrama)
                        en vez de "NWM" (imagen normal)
    :param is_thumbnail: True = la imagen queda como PRINCIPAL del producto (is_thumbnail de
                        BigCommerce, la que sale en listados; solo puede haber una y BigCommerce
                        le quita la marca a la anterior) y va primera en la galería (sort_order 0).
                        False = se agrega como imagen secundaria, al final de la galería.
    :return: Resumen de resultados
    """
    img_field_value = "DGR" if is_diagram else "NWM"
    summary = {
        "task_id": task_id,
        "brand": brand,
        "sku": sku,
        "products_found": 0,
        "product_url": None,
        "stores_processed": [],
        "errors": [],
    }

    logger.info(f"[{task_id}] ── Iniciando actualización BigCommerce: brand={brand}, sku={sku}")

    # 1. Buscar productos en MongoDB
    products = search_products_by_brand_and_sku(brand, sku)
    if not products:
        msg = f"No se encontraron productos en MongoDB para brand={brand}, sku={sku}"
        logger.warning(f"[{task_id}] {msg}")
        summary["errors"].append(msg)
        return summary

    summary["products_found"] = len(products)
    summary["product_url"] = build_product_url(products)

    # Imágenes de sitios externos (Amazon, eBay, fabricantes...): BigCommerce las descarga desde sus
    # servidores y esos sitios suelen bloquearlo. Se descargan aquí una sola vez y se suben a nuestro
    # Spaces; a BigCommerce se le pasa esa copia.
    upload_url = rehost_external_image(processed_image_url, brand, sku, task_id)
    summary["bigcommerce_image_url"] = upload_url

    # 2. Procesar cada producto (puede estar en varias tiendas); las tiendas son independientes
    # entre sí, así que se procesan en paralelo
    def _update_store(product):
        bc_product_id = product.get("ID")
        store_id = product.get("STOREID")

        if not bc_product_id or not store_id:
            msg = f"Producto sin ID o STOREID: {product.get('_id')}"
            logger.warning(f"[{task_id}] {msg}")
            summary["errors"].append(msg)
            return None

        store_result = {
            "store_id": store_id,
            "bc_product_id": bc_product_id,
            "deleted_images": [],
            "uploaded_image_id": None,
            "error": None,
        }

        try:
            # 3. Obtener credenciales MySQL
            credentials = get_store_credentials(store_id)
            access_token = credentials["access_token"]
            store_hash = credentials["store_hash"]
            client_id = credentials["client_id"]

            logger.info(
                f"[{task_id}] Procesando store_id={store_id} | "
                f"store_hash={store_hash} | bc_product_id={bc_product_id}"
            )

            # 4. Obtener imágenes actuales
            existing_images = get_product_images(bc_product_id, access_token, store_hash, client_id)

            # 5. Solo borrar las imágenes existentes si el producto todavía tiene el logo
            # del proveedor (__IMG == "LOGO"). Si ya tiene una imagen real (NWM) o un
            # diagrama (DGR), o cualquier otro valor, se conserva y solo se agrega la nueva.
            existing_custom_fields = _get_custom_fields(bc_product_id, access_token, store_hash, client_id)
            current_img_value = next(
                (f.get("value") for f in existing_custom_fields if f.get("name") == "__IMG"), None
            )
            is_logo_placeholder = (current_img_value or "").strip().upper() == "LOGO"

            if replace_existing:
                # Reemplazo: las imágenes actuales se borran DESPUÉS de subir la nueva (si la subida
                # falla, el producto conserva las que tenía y nunca queda sin imagen)
                logger.info(
                    f"[{task_id}] Reemplazo → se subirá la nueva y luego se eliminarán las "
                    f"{len(existing_images)} imagen(es) existente(s)"
                )
            elif is_logo_placeholder:
                logger.info(
                    f"[{task_id}] __IMG='LOGO' → eliminando {len(existing_images)} imagen(es) existente(s)..."
                )
                for img in existing_images:
                    img_id = img.get("id")
                    if not img_id:
                        continue
                    success, msg = delete_product_image(
                        bc_product_id, img_id, access_token, store_hash, client_id
                    )
                    if success:
                        store_result["deleted_images"].append(img_id)
                        logger.info(f"[{task_id}] ✓ Eliminada imagen existente: {img_id}")
                    else:
                        logger.warning(f"[{task_id}] No se pudo eliminar imagen {img_id}: {msg}")
            else:
                logger.info(
                    f"[{task_id}] __IMG='{current_img_value}' (no es logo) → se conservan las "
                    f"{len(existing_images)} imagen(es) existente(s), solo se agrega la nueva"
                )

            # 6. Subir la imagen procesada nueva (description = PRODUCTNAME del producto)
            product_name = product.get("PRODUCTNAME", f"{brand} {sku}")
            logger.info(f"[{task_id}] Subiendo nueva imagen: {upload_url}")
            # Principal → primera en la galería; secundaria → después de las que quedan
            remaining = [] if replace_existing else [
                img for img in existing_images if img.get("id") not in store_result["deleted_images"]]
            sort_order = 0 if is_thumbnail else max([img.get("sort_order") or 0 for img in remaining] + [0]) + 1
            store_result["is_thumbnail"] = is_thumbnail
            success, result = upload_product_image(
                bc_product_id,
                upload_url,
                access_token,
                store_hash,
                client_id,
                is_thumbnail=is_thumbnail,
                description=product_name,
                sort_order=sort_order,
            )

            if success:
                store_result["uploaded_image_id"] = result
                logger.info(f"[{task_id}] ✅ Imagen actualizada en store={store_id}, product={bc_product_id}")

                if replace_existing:
                    for img in existing_images:
                        img_id = img.get("id")
                        if not img_id or str(img_id) == str(result):
                            continue
                        ok, msg = delete_product_image(bc_product_id, img_id, access_token, store_hash, client_id)
                        if ok:
                            store_result["deleted_images"].append(img_id)
                        else:
                            logger.warning(f"[{task_id}] No se pudo eliminar imagen anterior {img_id}: {msg}")
                    logger.info(f"[{task_id}] Reemplazo: {len(store_result['deleted_images'])} imagen(es) anterior(es) eliminada(s)")

                # 7. Upsert custom field __IMG = "NWM" (imagen) o "DGR" (diagrama)
                logger.info(f"[{task_id}] Actualizando custom field __IMG={img_field_value}...")
                cf_ok, cf_action = upsert_custom_field(
                    bc_product_id, "__IMG", img_field_value,
                    access_token, store_hash, client_id,
                )
                store_result["custom_field_img"] = cf_action if cf_ok else f"error: {cf_action}"
                if cf_ok:
                    logger.info(f"[{task_id}] ✅ Custom field __IMG={img_field_value} → {cf_action}")
                else:
                    logger.error(f"[{task_id}] ✗ Error en custom field __IMG: {cf_action}")
            else:
                store_result["error"] = f"Upload fallido: {result}"
                logger.error(f"[{task_id}] ✗ Upload fallido para store={store_id}: {result}")

        except ValueError as e:
            store_result["error"] = str(e)
            logger.error(f"[{task_id}] Error en store_id={store_id}: {e}")
        except Exception as e:
            store_result["error"] = str(e)
            logger.error(f"[{task_id}] Error inesperado en store_id={store_id}: {e}", exc_info=True)

        return store_result

    with ThreadPoolExecutor(max_workers=min(len(products), 8)) as pool:
        for store_result in pool.map(_update_store, products):
            if store_result is not None:
                summary["stores_processed"].append(store_result)

    logger.info(
        f"[{task_id}] ── Finalizado: {len(summary['stores_processed'])} tienda(s) procesada(s), "
        f"{len(summary['errors'])} error(es)"
    )
    return summary
