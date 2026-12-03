"""
Búsqueda de productos por tokens para los endpoints /stock y /retoma.

Diseñada para que una IA busque de forma precisa:
  - "iphone 15"         -> solo el iPhone 15 base (NO Plus, Pro ni Pro Max)
  - "iphone 15 pro"     -> solo 15 Pro (NO el base ni el Pro Max)
  - "iphone 15 pro max" -> solo 15 Pro Max
  - "iphone 16"         -> solo el iPhone 16 base
  - "iphone pro max"    -> todos los Pro Max (sin importar generación)
  - "iphone"            -> toda la familia iPhone (consulta sin generación)

Reglas:
  * Normaliza: mayúsculas, sin acentos, separa letras de números ("15PRO" -> "15 PRO").
  * Todos los términos de la consulta deben aparecer como palabras completas.
    Así "15" NO hace match con "150" ni con "1500".
  * Si la consulta trae una variante (Pro, Max, Plus, Ultra, Mini), el producto
    debe tener exactamente esas variantes: "13 pro" no devuelve "13 pro max".
  * Si la consulta trae una generación pero no variante ("13"), el producto debe
    ser la base, sin Pro/Plus/Ultra/Mini/Max.
"""

import re
import unicodedata

_BOUNDARY_RE = re.compile(r"(?<=[A-Z])(?=[0-9])|(?<=[0-9])(?=[A-Z])")
_NON_ALNUM_RE = re.compile(r"[^A-Z0-9]+")
_SPACES_RE = re.compile(r"\s+")

_STORAGE_UNIT_RE = re.compile(r"(?<=\d)\s*(?:GB|TB)\b", re.IGNORECASE)
_STANDALONE_UNIT_RE = re.compile(r"\b(?:GB|TB)\b", re.IGNORECASE)
_CONDITION_RE = re.compile(
    r"\b(?:NUEVO|NUEVA|SEMINUEVO|SEMINUEVA|USADO|USADA|GANGAZO)\b",
    re.IGNORECASE,
)

_VARIANTES = {"PRO", "MAX", "PLUS", "ULTRA", "MINI"}


def limpiar_consulta(texto: str) -> str:
    """
    Limpia la consulta para buscar por modelo.

    - Quita la unidad de capacidad pero conserva el número:
      "iphone 14 pro max 256 gb" -> "iphone 14 pro max 256"
    - Quita la condición (nuevo/seminuevo/usado) porque se filtra con `estado`:
      "iphone 17 seminuevo" -> "iphone 17"
    """
    if not texto:
        return ""
    t = _STORAGE_UNIT_RE.sub("", str(texto))
    t = _STANDALONE_UNIT_RE.sub(" ", t)
    t = _CONDITION_RE.sub(" ", t)
    return _SPACES_RE.sub(" ", t).strip()


def normalizar(texto: str) -> str:
    """Mayúsculas, sin acentos, sin signos, con separación letra/número."""
    if not texto:
        return ""
    t = unicodedata.normalize("NFKD", str(texto))
    t = "".join(c for c in t if not unicodedata.combining(c))
    t = t.upper()
    t = _NON_ALNUM_RE.sub(" ", t)
    t = _BOUNDARY_RE.sub(" ", t)
    return _SPACES_RE.sub(" ", t).strip()


def tokenizar(texto: str) -> list[str]:
    """Convierte un texto en su lista de tokens normalizados."""
    n = normalizar(texto)
    return n.split(" ") if n else []


def coincide(texto: str, terminos: list[str]) -> bool:
    """
    True si TODOS los términos aparecen como tokens completos del texto y las
    variantes coinciden exactamente.

    - "iphone 13"         -> solo 13 base (no Pro ni Pro Max)
    - "iphone 13 pro"     -> solo 13 Pro (no Pro Max)
    - "iphone 13 pro max" -> solo 13 Pro Max
    - "iphone pro max"    -> todos los Pro Max (sin generación)
    - "iphone"            -> toda la familia (consulta sin generación)
    """
    if not terminos:
        return True

    tokens = set(tokenizar(texto))
    if not all(t in tokens for t in terminos):
        return False

    variantes_query = set(terminos) & _VARIANTES
    variantes_producto = tokens & _VARIANTES

    if variantes_query:
        return variantes_query == variantes_producto

    if any(ch.isdigit() for token in terminos for ch in token):
        return not variantes_producto

    return True


def filtrar(items, texto, get_nombre):
    """
    Filtra `items` quedándose con los que contienen todos los términos de `texto`.

    Args:
        items: iterable de elementos.
        texto: consulta del usuario (ej. "iphone 15"). Vacía o None devuelve todo.
        get_nombre: callable que extrae el texto buscable de cada item.
    """
    terminos = tokenizar(texto)
    if not terminos:
        return list(items)
    return [item for item in items if coincide(get_nombre(item), terminos)]
