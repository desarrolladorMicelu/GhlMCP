"""
REST API — OFIMA Celulares
Expone inventario, plan retoma y promociones.

GET  /stock                  → stock en bodegas (SQL Server OFIMA)
GET  /retoma                 → precios de retoma (PostgreSQL Railway)
GET  /promociones            → promociones cargadas (PostgreSQL Railway)
POST /promociones/importar   → reemplaza las promociones desde CSV/XLSX
GET  /promociones/plantilla  → descarga Plantilla.csv
GET  /promociones/ui         → interfaz web simple para importar y listar

Autenticación: header  X-API-Key: <API_REST_KEY>
               o query  ?key=<API_REST_KEY>

Arranque standalone:  uvicorn api:app --host 0.0.0.0 --port 8000
"""

import os
import logging
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Optional

import psycopg2
import psycopg2.extras
from fastapi import FastAPI, HTTPException, Security, Query, File, UploadFile
from fastapi.responses import FileResponse, HTMLResponse
from fastapi.security.api_key import APIKeyHeader
from dotenv import load_dotenv

from db_sqlserver import get_sqlserver_conn, rows_to_dicts
from mcp_server import mcp as mcp_instance
import busqueda
import gangazos
import promociones

load_dotenv()

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")

# ── Auth ──────────────────────────────────────────────────────────────────────

API_KEY_NAME   = "X-API-Key"
api_key_header = APIKeyHeader(name=API_KEY_NAME, auto_error=False)


def verify_api_key(
    header_key: Optional[str] = Security(api_key_header),
    key:        Optional[str] = Query(default=None, include_in_schema=False),
):
    expected = os.environ.get("API_REST_KEY", "")
    if not expected:
        raise HTTPException(status_code=500, detail="API_REST_KEY no configurada en el servidor.")
    token = header_key or key
    if not token or token != expected:
        raise HTTPException(status_code=403, detail="API Key inválida.")
    return token


# ── Conexión retoma ───────────────────────────────────────────────────────────

def get_precios_conn():
    url = (
        os.environ.get("PRECIOS_DATABASE_URL")
        or os.environ.get("POSTGRESQLCONNSTR_BASE_LISTA_PRECIOS")
    )
    if not url:
        raise HTTPException(
            status_code=500,
            detail="PRECIOS_DATABASE_URL no configurada.",
        )
    return psycopg2.connect(url.strip(), cursor_factory=psycopg2.extras.RealDictCursor)


# ── Constantes stock ──────────────────────────────────────────────────────────

BODEGAS_STOCK = ("BM", "TM", "TB", "BB", "BCAL", "BNQS")

ESTADOS = {
    "NU": "Nuevo",
    "AA": "Nuevo",
    "A":  "Grado A",
    "B":  "Grado B",
    "C":  "Grado C",
    "D":  "Grado D",
}

COLORES = {
    "NG":  "Negro",
    "BL":  "Blanco",
    "AZ":  "Azul",
    "RS":  "Rosa",
    "VE":  "Verde",
    "DO":  "Dorado",
    "LI":  "Lila/Morado",
    "MO":  "Morado",
    "AM":  "Amarillo",
    "RO":  "Rojo",
    "GR":  "Gris",
    "TTN": "Titanio Natural",
    "TTB": "Titanio Blanco",
    "TTK": "Titanio Negro",
    "0":   "Sin color",
}

CLASIFICACION_NOMBRES = {
    "A":  "Seminuevo Grado A",
    "A1": "Seminuevo Grado A1",
    "B":  "Usado Grado B",
    "B1": "Usado Grado B1",
    "C":  "Usado Grado C",
    "NU": "Nuevo",
    "AA": "Nuevo",
}

# ── SQL stock (todos los registros, sin filtro de nombre) ─────────────────────

STOCK_SQL = """
    SELECT
        RTRIM(MvPrecio.[CODPRODUC])         AS codigo,
        RTRIM(MvPrecio.[CODPRECIO])         AS clasificacion,
        MvPrecio.[PRECIO]                   AS precio,
        RTRIM(MtMercia.[DESCRIPCIO])        AS descripcion,
        RTRIM(MtMercia.[CLASIFICA2])        AS marca,
        RTRIM(MtMercia.[CODLINEA])          AS categoria_general,
        RTRIM(MtMercia.[CODSBLIN])          AS categoria_especifica,
        MtMercia.[HABILITADO]               AS habilitado,
        RTRIM(MtMercia.[UBICACION])         AS ano_salida,
        RTRIM(ts.[XCOLOR])                  AS color,
        COUNT(s.[SERIE])                    AS stock,
        STRING_AGG(RTRIM(s.[BODEGA]), ', ') AS bodegas
    FROM
        MvPrecio
    INNER JOIN
        MtMercia ON RTRIM(MvPrecio.[CODPRODUC]) = RTRIM(MtMercia.[CODIGO])
    LEFT JOIN
        MTSERIES s WITH (NOLOCK) ON RTRIM(s.[CODIGO]) = RTRIM(MvPrecio.[CODPRODUC])
                                  AND s.[EXISTE] = 1
                                  AND s.[BODEGA] IN ('BM','TM','TB','BB','BCAL','BNQS')
    LEFT JOIN
        XMYCT_TECNICO_SERIES ts WITH (NOLOCK) ON s.[SERIE] = ts.[XSERIE]
                                              AND RTRIM(ts.[XESTADO]) = RTRIM(MvPrecio.[CODPRECIO])
    WHERE
        RTRIM(MtMercia.[CODSBLIN]) = 'SMPH'
        AND MvPrecio.[PRECIO] > 0
    GROUP BY
        RTRIM(MvPrecio.[CODPRODUC]),
        RTRIM(MvPrecio.[CODPRECIO]),
        MvPrecio.[PRECIO],
        RTRIM(MtMercia.[DESCRIPCIO]),
        RTRIM(MtMercia.[CLASIFICA2]),
        RTRIM(MtMercia.[CODLINEA]),
        RTRIM(MtMercia.[CODSBLIN]),
        MtMercia.[HABILITADO],
        RTRIM(MtMercia.[UBICACION]),
        RTRIM(ts.[XCOLOR])
    ORDER BY
        RTRIM(MtMercia.[DESCRIPCIO]), RTRIM(MvPrecio.[CODPRECIO])
"""

def _formato_cop(valor) -> str:
    """Formatea 2350000 como $2.350.000 (sin redondear centavos reales)."""
    texto = f"{float(valor):,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
    if texto.endswith(",00"):
        texto = texto[:-3]
    return "$" + texto


def _promos_para(codigo: str, descripcion: str, promos: list[dict]) -> list[dict]:
    """
    Busca promociones para un producto de stock.

    Prioridad:
      1. SKU igual al código OFIMA (normalizado).
      2. Nombre igual a la descripción OFIMA (normalizado).
      3. Nombre específico (3+ palabras) contenido en la descripción.
    """
    codigo_n = busqueda.normalizar(codigo)
    descripcion_n = busqueda.normalizar(descripcion)

    candidatas = []
    for promo in promos:
        sku_n = busqueda.normalizar(promo["sku"])
        nombre_n = busqueda.normalizar(promo["nombre"])
        nombre_terminos = busqueda.tokenizar(promo["nombre"])

        if sku_n and codigo_n and sku_n == codigo_n:
            prioridad = 0
        elif nombre_n and descripcion_n and nombre_n == descripcion_n:
            prioridad = 1
        elif (
            len(nombre_terminos) >= 3
            and busqueda.coincide(descripcion, nombre_terminos)
        ):
            prioridad = 2
        else:
            continue

        candidatas.append((prioridad, -len(nombre_terminos), promo))

    candidatas.sort(key=lambda item: (item[0], item[1]))
    return [promo for _, _, promo in candidatas]


# ── App ───────────────────────────────────────────────────────────────────────

mcp_http_asgi = mcp_instance.http_app(
    path="/",
    transport="http",
    stateless_http=True,
    json_response=True,
)
mcp_sse_asgi = mcp_instance.http_app(path="/", transport="sse")


@asynccontextmanager
async def lifespan(app):
    async with mcp_http_asgi.lifespan(app):
        async with mcp_sse_asgi.lifespan(app):
            yield


app = FastAPI(
    title="OFIMA Celulares API",
    description="Expone inventario, precios de retoma, promociones y MCP.",
    version="2.2.0",
    docs_url="/docs",
    redoc_url="/redoc",
    lifespan=lifespan,
)

app.mount("/mcp", mcp_http_asgi)
app.mount("/sse", mcp_sse_asgi)


# ── GET /stock ────────────────────────────────────────────────────────────────

@app.get(
    "/stock",
    tags=["Stock"],
    summary="Stock disponible en bodegas (con búsqueda)",
    description=(
        "Devuelve los equipos con stock en las bodegas de OFIMA, agrupados por "
        "código + estado + color, con precio de venta, unidades y bodegas.\n\n"
        "Búsqueda con el parámetro `q` (opcional): todos los términos deben aparecer "
        "como palabras completas e insensible a mayúsculas/acentos.\n"
        "- `q=iphone 15` -> solo iPhone 15 base (sin Plus/Pro/Pro Max)\n"
        "- `q=iphone 15 pro` -> solo 15 Pro (sin base ni Pro Max)\n"
        "- `q=iphone 15 pro max` -> solo 15 Pro Max\n"
        "- `q=iphone pro max` -> todos los Pro Max (sin importar generación)\n"
        "- `q=iphone` -> toda la familia iPhone\n"
        "La unidad de capacidad (GB/TB) se ignora: `q=iphone 14 pro max 256 gb` "
        "busca `iphone 14 pro max 256`.\n"
        "Sin `q` devuelve todo el stock.\n\n"
        "Por defecto solo devuelve variantes con stock mayor a 0; usa "
        "`incluir_sin_stock=true` para incluir las agotadas.\n\n"
        "Cada variante incluye `precio` como precio final a ofrecer. Si "
        "`precio_es_promocional` es true, `precio_antes` trae el precio anterior "
        "y `promo_mensaje` la frase lista para el cliente. Las promociones que no "
        "tienen stock se devuelven en `promociones_sin_stock`.\n\n"
        "Los gangazos se agregan a `data` con `es_gangazo=true`, `nota` (el "
        "defecto), `precio_antes`, `precio` y `gangazo_mensaje`."
    ),
)
def get_stock(
    q: Optional[str] = Query(
        default=None,
        description="Nombre o parte del nombre del equipo. Ej: 'iphone 15', 'iphone pro max'.",
    ),
    incluir_promociones: bool = Query(
        default=True,
        description="Cruza el stock con las promociones cargadas.",
    ),
    incluir_gangazos: bool = Query(
        default=True,
        description="Agrega los gangazos cargados al resultado.",
    ),
    incluir_sin_stock: bool = Query(
        default=False,
        description="Incluye variantes con stock 0. Por defecto se omiten.",
    ),
    key: str = Security(verify_api_key),
):
    conn = get_sqlserver_conn()
    cur  = conn.cursor()
    try:
        cur.execute(STOCK_SQL)
        raw = rows_to_dicts(cur)
    except Exception as e:
        logging.error(f"[/stock] {e}")
        raise HTTPException(status_code=500, detail=f"Error consultando stock: {e}")
    finally:
        cur.close()
        conn.close()

    result = []
    for row in raw:
        bodegas_raw    = row.get("bodegas") or ""
        bodegas_unicas = sorted(set(b.strip() for b in bodegas_raw.split(",") if b.strip()))
        clasificacion  = (row["clasificacion"] or "").strip() or "0"
        color          = (row["color"]         or "").strip() or "0"
        result.append({
            "codigo":        (row["codigo"]      or "").strip() or "0",
            "descripcion":   (row["descripcion"] or "").strip() or "0",
            "estado":        clasificacion,
            "estado_nombre": CLASIFICACION_NOMBRES.get(clasificacion, clasificacion),
            "color":         color,
            "color_nombre":  COLORES.get(color, color),
            "stock":         row["stock"] if row["stock"] is not None else 0,
            "bodegas":       bodegas_unicas,
            "precio":        float(row["precio"]) if row["precio"] is not None else 0,
        })

    if not incluir_sin_stock:
        result = [row for row in result if (row["stock"] or 0) > 0]

    promos: list[dict] = []
    if incluir_promociones:
        try:
            promos = promociones.listar(usar_cache=True)
        except Exception as e:
            logging.warning(f"[/stock] No se pudieron cargar promociones: {e}")

    cache: dict[str, list[dict]] = {}
    promos_match: set[str] = set()
    for row in result:
        codigo = row["codigo"]
        if codigo not in cache:
            cache[codigo] = _promos_para(codigo, row["descripcion"], promos)
        promos_match.update(promo["sku"] for promo in cache[codigo])

    q_busqueda = busqueda.limpiar_consulta(q)
    result = busqueda.filtrar(result, q_busqueda, lambda r: r["descripcion"])

    for row in result:
        coincidencias = cache.get(row["codigo"], [])
        row["en_promo"] = bool(coincidencias)
        row["promociones"] = coincidencias
        row["precio_antes"] = None
        row["precio_es_promocional"] = False
        row["promo_mensaje"] = None

        if coincidencias:
            promo = coincidencias[0]
            row["precio"] = float(promo["valor_descuento"])
            row["precio_antes"] = float(promo["valor_antes"])
            row["precio_es_promocional"] = True
            row["promo_mensaje"] = (
                f'Está en promo: antes {_formato_cop(promo["valor_antes"])} '
                f'y ahora {_formato_cop(promo["valor_descuento"])}.'
            )

    lista_gangazos: list[dict] = []
    if incluir_gangazos:
        try:
            lista_gangazos = gangazos.listar(usar_cache=True)
        except Exception as e:
            logging.warning(f"[/stock] No se pudieron cargar gangazos: {e}")

    gangazos_match = busqueda.filtrar(
        lista_gangazos,
        q_busqueda,
        lambda g: f'{g["referencia"]} {g["nombre"]}',
    )

    gangazos_vigentes: list[dict] = []
    for g in gangazos_match:
        nota = (g.get("nota") or "").strip()
        resumen = (g.get("nota_resumen") or "").strip()
        if resumen:
            detalle = f'Tiene un detalle: {resumen}'
        elif nota:
            detalle = f'Tiene un detalle: {nota}'
        else:
            detalle = "Tiene un detalle físico o funcional."
        if not detalle.endswith("."):
            detalle += "."

        mensaje = (
            f'{detalle} Está en {_formato_cop(g["precio_ahora"])} '
            f'(antes {_formato_cop(g["precio_antes"])}).'
        )
        result.append({
            "codigo":                 f'G-{g["serie"]}',
            "descripcion":            f'{g["referencia"]} {g["nombre"]}'.strip(),
            "estado":                 "G",
            "estado_nombre":          "Gangazo",
            "estado_original":        g["estado"],
            "color":                  "",
            "color_nombre":           g["nombre"],
            "stock":                  1,
            "bodegas":                [g["bodega"]] if g["bodega"] else [],
            "precio":                 float(g["precio_ahora"]),
            "precio_antes":           float(g["precio_antes"]),
            "precio_es_promocional":  False,
            "en_promo":               False,
            "promociones":            [],
            "promo_mensaje":          None,
            "es_gangazo":             True,
            "serie":                  g["serie"],
            "nota":                   g["nota"],
            "nota_codigos":           g.get("nota_codigos", []),
            "nota_titulos":           g.get("nota_titulos", []),
            "nota_resumen":           g.get("nota_resumen"),
            "nota_match":             g.get("nota_match"),
            "bateria":                g["bateria"],
            "descuento":              float(g["descuento"]) if g["descuento"] is not None else None,
            "gangazo_mensaje":        mensaje,
        })
        gangazos_vigentes.append({
            "referencia":   g["referencia"],
            "nombre":       g["nombre"],
            "serie":        g["serie"],
            "nota":         g["nota"],
            "nota_resumen": g.get("nota_resumen"),
            "nota_codigos": g.get("nota_codigos", []),
            "nota_match":   g.get("nota_match"),
            "bateria":      g["bateria"],
            "bodega":       g["bodega"],
            "precio_antes": float(g["precio_antes"]),
            "precio_ahora": float(g["precio_ahora"]),
            "descuento":    float(g["descuento"]) if g["descuento"] is not None else None,
            "mensaje":      mensaje,
        })

    promos_sin_stock: list[dict] = []
    if q and promos:
        terminos = busqueda.tokenizar(q_busqueda)
        for promo in promos:
            if not terminos or promo["sku"] in promos_match:
                continue
            if not busqueda.coincide(f'{promo["sku"]} {promo["nombre"]}', terminos):
                continue
            promos_sin_stock.append({**promo, "en_stock": False})

    promociones_vigentes: list[dict] = []
    vistos: set[tuple[str, str]] = set()
    for row in result:
        if not row.get("en_promo"):
            continue
        if (row.get("stock") or 0) <= 0:
            continue
        for promo in row["promociones"]:
            clave = (row["codigo"], promo["sku"])
            if clave in vistos:
                continue
            vistos.add(clave)
            promociones_vigentes.append({
                "codigo": row["codigo"],
                "descripcion": row["descripcion"],
                "estado": row["estado"],
                "estado_nombre": row["estado_nombre"],
                "sku": promo["sku"],
                "nombre": promo["nombre"],
                "valor_antes": promo["valor_antes"],
                "valor_descuento": promo["valor_descuento"],
                "mensaje": (
                    f'{promo["nombre"]} está en promo: antes '
                    f'{_formato_cop(promo["valor_antes"])} y ahora '
                    f'{_formato_cop(promo["valor_descuento"])}.'
                ),
            })

    disponible = bool(result)
    respuesta = {
        "query":                 q or None,
        "disponible":            disponible,
        "total_variantes":       len(result),
        "total_unidades":        sum(row["stock"] for row in result),
        "total_promociones":     len(promociones_vigentes) + len(promos_sin_stock),
        "total_gangazos":        len(gangazos_vigentes),
        "data":                  result,
        "promociones_vigentes":  promociones_vigentes,
        "resumen_promociones":   " ".join(p["mensaje"] for p in promociones_vigentes) or None,
        "promociones_sin_stock": promos_sin_stock,
        "gangazos_vigentes":     gangazos_vigentes,
        "resumen_gangazos":      " ".join(g["mensaje"] for g in gangazos_vigentes) or None,
    }
    if not disponible and promos_sin_stock:
        respuesta["mensaje"] = (
            f"No hay stock en bodegas para '{q}', pero hay promociones registradas."
        )
    elif not disponible and q:
        respuesta["mensaje"] = (
            f"No hay stock ni promociones para '{q}'. Verifica el nombre del equipo."
        )

    return respuesta


# ── GET /retoma ───────────────────────────────────────────────────────────────

@app.get(
    "/retoma",
    tags=["Retoma"],
    summary="Precios de recepción del plan retoma (con búsqueda)",
    description=(
        "Devuelve los equipos habilitados con precio de recepción configurado "
        "(plan retoma), con nombre, marca, categoría, año de salida, condición y "
        "cuánto recibe el cliente al entregar el equipo como parte de pago.\n\n"
        "Búsqueda con el parámetro `q` (opcional): todos los términos deben aparecer "
        "como palabras completas e insensible a mayúsculas/acentos (busca en nombre "
        "y marca).\n"
        "- `q=iphone 15` -> solo iPhone 15 base (sin Plus/Pro/Pro Max)\n"
        "- `q=iphone 15 pro` -> solo 15 Pro (sin base ni Pro Max)\n"
        "- `q=iphone 15 pro max` -> solo 15 Pro Max\n"
        "- `q=iphone pro max` -> todos los Pro Max (sin importar generación)\n"
        "- `q=iphone` -> toda la familia iPhone\n"
        "La unidad de capacidad (GB/TB) se ignora: `q=iphone 14 pro max 256 gb` "
        "busca `iphone 14 pro max 256`.\n"
        "Sin `q` devuelve todos los precios de retoma."
    ),
)
def get_retoma(
    q: Optional[str] = Query(
        default=None,
        description="Nombre o parte del nombre del equipo. Ej: 'iphone 15', 'iphone pro max'.",
    ),
    key: str = Security(verify_api_key),
):
    conn = get_precios_conn()
    cur  = conn.cursor()
    try:
        cur.execute(
            """
            SELECT
                "NOMBRE_LARGO"              AS nombre,
                "MARCA"                     AS marca,
                "CATEGORIA_ESPECIFICA"      AS categoria,
                "CLASIFICACION_SEMI"        AS clasificacion,
                "PRECIO_RECIBE"             AS precio_recibe,
                TRIM("ANO_SALIDA")          AS ano_salida
            FROM producto
            WHERE "HABILITADO" = true
              AND "PRECIO_RECIBE" IS NOT NULL
              AND "PRECIO_RECIBE" != 0
            ORDER BY TRIM("ANO_SALIDA") DESC, "NOMBRE_LARGO", "CLASIFICACION_SEMI"
            """
        )
        rows = [dict(r) for r in cur.fetchall()]
    except Exception as e:
        logging.error(f"[/retoma] {e}")
        raise HTTPException(status_code=500, detail=f"Error consultando retoma: {e}")
    finally:
        cur.close()
        conn.close()

    result = []
    for row in rows:
        clf = (row["clasificacion"] or "").strip()
        result.append({
            "nombre":                 row["nombre"],
            "marca":                  row["marca"],
            "categoria":              row["categoria"],
            "ano_salida":             row["ano_salida"],
            "clasificacion":          clf,
            "clasificacion_nombre":   CLASIFICACION_NOMBRES.get(clf, clf),
            "precio_recibe":          row["precio_recibe"],
        })

    q_busqueda = busqueda.limpiar_consulta(q)
    result = busqueda.filtrar(result, q_busqueda, lambda r: f'{r["nombre"]} {r["marca"] or ""}')

    return {
        "query": q or None,
        "total": len(result),
        "data":  result,
    }


# ── Gangazos ──────────────────────────────────────────────────────────────────

async def _importar_gangazos(file: UploadFile) -> dict:
    try:
        contenido = await file.read()
        items = gangazos.parsear(file.filename or "", contenido)
        total = gangazos.reemplazar(items)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except RuntimeError as e:
        raise HTTPException(status_code=500, detail=str(e))
    except Exception as e:
        logging.error(f"[gangazos/importar] {e}")
        raise HTTPException(status_code=500, detail=f"Error importando gangazos: {e}")

    return {
        "ok": True,
        "total": total,
        "data": [
            {
                "referencia":   g["referencia"],
                "estado":       g["estado"],
                "nombre":       g["nombre"],
                "serie":        g["serie"],
                "nota":         g["nota"],
                "bateria":      g["bateria"],
                "bodega":       g["bodega"],
                "precio_antes": float(g["precio_antes"]),
                "precio_ahora": float(g["precio_ahora"]),
                "descuento":    float(g["descuento"]) if g["descuento"] is not None else None,
            }
            for g in items
        ],
    }


@app.get("/gangazos/plantilla", include_in_schema=False)
def descargar_plantilla_gangazos():
    ruta = Path(__file__).with_name("Plantilla_gangazos.csv")
    if not ruta.exists():
        raise HTTPException(status_code=404, detail="Plantilla_gangazos.csv no encontrada.")
    return FileResponse(ruta, media_type="text/csv", filename="Plantilla_gangazos.csv")


@app.get(
    "/gangazos",
    tags=["Gangazos"],
    summary="Gangazos cargados",
    description=(
        "Devuelve los equipos con defecto cargados desde Excel/CSV. Incluye "
        "referencia, estado, color, serie, nota del defecto, batería, bodega, "
        "precio antes, precio ahora y descuento."
    ),
)
def get_gangazos(
    q: Optional[str] = Query(
        default=None,
        description="Referencia, color, nota o serie. Ej: 'iphone 13 pro max'.",
    ),
    key: str = Security(verify_api_key),
):
    try:
        data = gangazos.listar()
    except Exception as e:
        logging.error(f"[/gangazos] {e}")
        raise HTTPException(status_code=500, detail=f"Error consultando gangazos: {e}")

    q_busqueda = busqueda.limpiar_consulta(q)
    data = busqueda.filtrar(
        data,
        q_busqueda,
        lambda g: (
            f'{g["referencia"]} {g["nombre"] or ""} '
            f'{g["nota"] or ""} {g["serie"] or ""}'
        ),
    )

    return {
        "query": q or None,
        "total": len(data),
        "data":  data,
    }


@app.post(
    "/gangazos/importar",
    tags=["Gangazos"],
    summary="Reemplaza los gangazos desde CSV/XLSX",
    description=(
        "Recibe un archivo con las columnas Referencia.1, ESTAD, NOMBRE, Serie, "
        "NOTA, Baterí, BODEG, PRECIO ANTES, PRECIO AHOR y DESCUENTO. Borra los "
        "gangazos actuales y guarda los del archivo en una sola transacción."
    ),
)
async def importar_gangazos(
    file: UploadFile = File(
        ...,
        description="Archivo CSV o XLSX con las columnas de gangazos.",
    ),
    key: str = Security(verify_api_key),
):
    return await _importar_gangazos(file)


@app.get("/gangazos/ui/lista", include_in_schema=False)
def ui_lista_gangazos():
    try:
        data = gangazos.listar()
    except Exception as e:
        logging.error(f"[/gangazos/ui/lista] {e}")
        raise HTTPException(status_code=500, detail=f"Error consultando gangazos: {e}")
    return {"total": len(data), "data": data}


@app.post("/gangazos/ui/importar", include_in_schema=False)
async def ui_importar_gangazos(file: UploadFile = File(...)):
    return await _importar_gangazos(file)


@app.post("/gangazos/ui/borrar", include_in_schema=False)
def ui_borrar_gangazos():
    try:
        borrados = gangazos.borrar()
    except Exception as e:
        logging.error(f"[/gangazos/ui/borrar] {e}")
        raise HTTPException(status_code=500, detail=f"Error borrando gangazos: {e}")
    return {"ok": True, "borrados": borrados}


# ── Promociones ───────────────────────────────────────────────────────────────

def _html_promociones() -> str:
    ruta = Path(__file__).with_name("promociones_ui.html")
    if not ruta.exists():
        raise HTTPException(status_code=500, detail="promociones_ui.html no encontrado.")
    return ruta.read_text(encoding="utf-8")


async def _importar_archivo(file: UploadFile) -> dict:
    try:
        contenido = await file.read()
        productos = promociones.parsear(file.filename or "", contenido)
        total = promociones.reemplazar(productos)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except RuntimeError as e:
        raise HTTPException(status_code=500, detail=str(e))
    except Exception as e:
        logging.error(f"[promociones/importar] {e}")
        raise HTTPException(status_code=500, detail=f"Error importando promociones: {e}")

    return {
        "ok": True,
        "total": total,
        "data": [
            {
                "sku": p["sku"],
                "nombre": p["nombre"],
                "valor_antes": float(p["valor_antes"]),
                "valor_descuento": float(p["valor_descuento"]),
            }
            for p in productos
        ],
    }


@app.get("/", response_class=HTMLResponse, include_in_schema=False)
@app.get("/promociones/ui", response_class=HTMLResponse, include_in_schema=False)
def interfaz_promociones():
    return HTMLResponse(_html_promociones())


@app.get("/promociones/plantilla", include_in_schema=False)
def descargar_plantilla():
    ruta = Path(__file__).with_name("Plantilla.csv")
    if not ruta.exists():
        raise HTTPException(status_code=404, detail="Plantilla.csv no encontrada.")
    return FileResponse(ruta, media_type="text/csv", filename="Plantilla.csv")


@app.get(
    "/promociones",
    tags=["Promociones"],
    summary="Promociones cargadas",
    description=(
        "Devuelve las promociones guardadas (SKU, nombre, valor antes y valor descuento). "
        "Búsqueda opcional con `q`: todos los términos deben aparecer como palabras "
        "completas en el SKU o el nombre."
    ),
)
def get_promociones(
    q: Optional[str] = Query(
        default=None,
        description="Nombre, SKU o parte de ellos. Ej: 'iphone 15'.",
    ),
    key: str = Security(verify_api_key),
):
    try:
        data = promociones.listar()
    except Exception as e:
        logging.error(f"[/promociones] {e}")
        raise HTTPException(status_code=500, detail=f"Error consultando promociones: {e}")

    data = busqueda.filtrar(data, q, lambda r: f'{r["sku"]} {r["nombre"]}')

    return {
        "query": q or None,
        "total": len(data),
        "data":  data,
    }


@app.post(
    "/promociones/importar",
    tags=["Promociones"],
    summary="Reemplaza las promociones desde CSV/XLSX",
    description=(
        "Recibe un archivo con encabezado SKU ;NOMBRE ;VALOR ANTES ;VALOR DESCUENTO. "
        "Borra todas las promociones actuales y guarda las del archivo en una sola "
        "transacción."
    ),
)
async def importar_promociones(
    file: UploadFile = File(
        ...,
        description="Archivo CSV o XLSX con columnas SKU;NOMBRE;VALOR ANTES;VALOR DESCUENTO.",
    ),
    key: str = Security(verify_api_key),
):
    return await _importar_archivo(file)


@app.get("/promociones/ui/lista", include_in_schema=False)
def ui_lista_promociones():
    try:
        data = promociones.listar()
    except Exception as e:
        logging.error(f"[/promociones/ui/lista] {e}")
        raise HTTPException(status_code=500, detail=f"Error consultando promociones: {e}")
    return {"total": len(data), "data": data}


@app.post("/promociones/ui/importar", include_in_schema=False)
async def ui_importar_promociones(file: UploadFile = File(...)):
    return await _importar_archivo(file)


@app.post("/promociones/ui/borrar", include_in_schema=False)
def ui_borrar_promociones():
    try:
        borrados = promociones.borrar()
    except Exception as e:
        logging.error(f"[/promociones/ui/borrar] {e}")
        raise HTTPException(status_code=500, detail=f"Error borrando promociones: {e}")
    return {"ok": True, "borrados": borrados}


# ── Entrypoint standalone ─────────────────────────────────────────────────────

if __name__ == "__main__":
    import uvicorn
    port = int(os.environ.get("PORT", 8000))
    uvicorn.run("api:app", host="0.0.0.0", port=port, reload=True)
