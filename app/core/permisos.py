"""
Permisos granulares por rol (v2).

Cada rol guarda en seguridad.roles.permisos un JSON con claves booleanas
del CATALOGO más la marca "_v": 2. Con la marca, cualquier clave ausente
o en false se NIEGA.

Roles antiguos (sin "_v": 2) se interpretan con las claves heredadas
(geoportal, edicion_predios, gestion_datos, ...), conservando lo que el rol
podía hacer antes: clave heredada ausente = permitido, salvo los permisos de
administración, que solo se conceden por defecto a Admin/Administrador.

El Superadministrador siempre tiene todos los permisos.
"""
import logging
from typing import Dict, Optional

from fastapi import Depends, HTTPException
from sqlalchemy import text

logger = logging.getLogger(__name__)

PERMISOS_VERSION = 2

CATALOGO = {
    # Consulta
    "ver_geoportal": "Ver el geoportal / mapa",
    "buscar_predio": "Buscar predios y ver fichas",
    "catastro_4d": "Catastro histórico (4D)",
    "ver_referencias_sql": "Capas de referencia",
    # Predios
    "crear_predio": "Crear predios",
    "editar_predio": "Editar predios, vértices y linderos",
    "fraccionar_predio": "Fraccionar predios",
    "baja_predio": "Dar de baja / eliminar predios",
    # Edición QGIS
    "edicion_qgis": "Editor tipo QGIS (dibujo libre)",
    "guardar_textos": "Guardar textos / etiquetas y subir shapes de texto",
    # Datos
    "capas_adicionales": "Capas adicionales (estilos, elementos)",
    "importar_shapefile": "Importar shapefiles / archivos",
    "ortofotos": "Ortofotos",
    "capas_limitrofes": "Capas limítrofes",
    "exportar_datos": "Exportar / descargar datos",
    # Administración
    "gestion_usuarios": "Gestión de usuarios y roles",
    "gestion_empresas": "Gestión de empresas y proyectos",
    "cartas_topograficas": "Cartas topográficas y CAD",
    "parametros_sistema": "Parámetros del sistema",
    "qgis_sync": "Conexión con QGIS Desktop (ver)",
    "qgis_editar": "Editar predios desde QGIS Desktop",
}

# Clave heredada -> claves nuevas que habilita
_LEGADO = {
    "geoportal": ["ver_geoportal", "buscar_predio", "ver_referencias_sql"],
    "catastro_4d": ["catastro_4d"],
    "edicion_predios": ["crear_predio", "editar_predio", "fraccionar_predio",
                        "baja_predio", "edicion_qgis", "guardar_textos"],
    "gestion_datos": ["capas_adicionales", "importar_shapefile", "ortofotos",
                      "capas_limitrofes", "exportar_datos"],
    "cartas_topograficas": ["cartas_topograficas"],
    "gestion_usuarios": ["gestion_usuarios"],
    "gestion_empresas": ["gestion_empresas"],
    "qgis_sync": ["qgis_sync"],
}

# Permisos que un rol antiguo NO obtiene por omisión (solo admins)
_SOLO_ADMIN_POR_DEFECTO = {
    "gestion_usuarios", "gestion_empresas", "parametros_sistema", "qgis_sync", "qgis_editar",
}

SUPERADMIN_NOMBRES = {"superadmin", "superadministrador"}
ADMIN_NOMBRES = {"admin", "administrador"}


def _nombre_rol(rol) -> str:
    return (getattr(rol, "nombre", None) or "").strip().lower()


def es_superadmin(user) -> bool:
    return _nombre_rol(getattr(user, "rol", None)) in SUPERADMIN_NOMBRES


def todos(valor: bool = True) -> Dict[str, bool]:
    return {k: valor for k in CATALOGO}


def normalizar(permisos: Optional[dict]) -> dict:
    """Deja solo claves del catálogo (bool) y marca la versión."""
    permisos = permisos if isinstance(permisos, dict) else {}
    out = {k: bool(permisos.get(k, False)) for k in CATALOGO}
    out["_v"] = PERMISOS_VERSION
    return out


def permisos_desde_legado(nombre_rol: str, permisos: Optional[dict]) -> dict:
    """Traduce un JSON antiguo al catálogo v2 conservando el acceso actual."""
    nombre = (nombre_rol or "").strip().lower()
    permisos = permisos if isinstance(permisos, dict) else {}
    if nombre in SUPERADMIN_NOMBRES or nombre in ADMIN_NOMBRES:
        out = todos(True)
        # Un false explícito heredado se respeta también en admins
        for legado, claves in _LEGADO.items():
            if permisos.get(legado) is False:
                for k in claves:
                    out[k] = False
        if nombre in SUPERADMIN_NOMBRES:
            out = todos(True)
    else:
        out = {}
        for k in CATALOGO:
            out[k] = k not in _SOLO_ADMIN_POR_DEFECTO
        for legado, claves in _LEGADO.items():
            if legado in permisos:
                for k in claves:
                    out[k] = bool(permisos.get(legado))
    # Claves nuevas explícitas (p. ej. brigadista: crear_predio) mandan
    for k in CATALOGO:
        if k in permisos and isinstance(permisos.get(k), bool):
            out[k] = permisos[k]
    out["_v"] = PERMISOS_VERSION
    return out


def permisos_efectivos(rol) -> dict:
    if rol is None:
        return normalizar({})
    nombre = _nombre_rol(rol)
    if nombre in SUPERADMIN_NOMBRES:
        out = todos(True)
        out["_v"] = PERMISOS_VERSION
        return out
    permisos = getattr(rol, "permisos", None)
    if isinstance(permisos, dict) and permisos.get("_v") == PERMISOS_VERSION:
        return normalizar(permisos)
    return permisos_desde_legado(nombre, permisos)


def tiene_permiso(user, clave: str) -> bool:
    if user is None:
        return False
    if es_superadmin(user):
        return True
    return bool(permisos_efectivos(getattr(user, "rol", None)).get(clave))


def require_permiso(*claves: str):
    """Dependencia FastAPI: exige TODAS las claves indicadas."""
    from app.routers.users import get_current_user  # evitar import circular

    async def _dep(current_user=Depends(get_current_user)):
        faltan = [c for c in claves if not tiene_permiso(current_user, c)]
        if faltan:
            etiquetas = ", ".join(CATALOGO.get(c, c) for c in faltan)
            raise HTTPException(
                status_code=403,
                detail=f"Tu rol no tiene permiso para: {etiquetas}.",
            )
        return current_user

    return _dep


def migrar_permisos_roles(engine) -> None:
    """Convierte (una sola vez) los roles antiguos al formato v2."""
    import json
    try:
        with engine.begin() as conn:
            filas = conn.execute(text(
                "SELECT id_rol, nombre, permisos FROM seguridad.roles"
            )).fetchall()
            for id_rol, nombre, permisos in filas:
                if isinstance(permisos, str):
                    try:
                        permisos = json.loads(permisos)
                    except Exception:
                        permisos = {}
                if isinstance(permisos, dict) and permisos.get("_v") == PERMISOS_VERSION:
                    continue
                nuevos = permisos_desde_legado(nombre, permisos)
                conn.execute(
                    text("UPDATE seguridad.roles SET permisos = :p WHERE id_rol = :id"),
                    {"p": json.dumps(nuevos), "id": id_rol},
                )
                logger.info("Permisos del rol '%s' migrados a v2", nombre)
    except Exception as e:  # no impedir el arranque
        logger.warning("No se pudo migrar permisos de roles: %s", e)
