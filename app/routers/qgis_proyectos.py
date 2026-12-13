"""
Persistencia en PostgreSQL de Proyectos / Espacios de Trabajo del Editor Web Tipo QGIS.

Tabla: catastro.qgis_proyecto
Guarda líneas de linderos (con simbología de trazo), polígonos de trabajo y configuración
de simbología/etiquetado/orden de capas, con aislamiento estricto por empresa_id.
"""
import json
import logging
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.core.acceso import empresa_efectiva, es_superadmin
from app.core.database import get_db
from app.core.logger import log_audit
from app.core.permisos import require_permiso
from app.models import Usuario
from app.routers.users import get_current_user

router = APIRouter(prefix="/qgis-proyectos", tags=["Proyectos QGIS Web"])

_DDL = [
    """
    CREATE TABLE IF NOT EXISTS catastro.qgis_proyecto (
        id SERIAL PRIMARY KEY,
        nombre VARCHAR(200) NOT NULL,
        empresa_id INT REFERENCES catastro.empresa(id) ON DELETE CASCADE,
        proyecto_id INT REFERENCES catastro.proyecto(id) ON DELETE SET NULL,
        lineas_json JSONB NOT NULL DEFAULT '[]'::jsonb,
        poligonos_json JSONB NOT NULL DEFAULT '[]'::jsonb,
        config_simbologia JSONB NOT NULL DEFAULT '{}'::jsonb,
        total_lineas INT NOT NULL DEFAULT 0,
        total_poligonos INT NOT NULL DEFAULT 0,
        creado_por INT REFERENCES seguridad.usuarios(id_usuario) ON DELETE SET NULL,
        modificado_por INT REFERENCES seguridad.usuarios(id_usuario) ON DELETE SET NULL,
        fecha_creacion TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        fecha_modificacion TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_qgis_proy_emp ON catastro.qgis_proyecto (empresa_id, proyecto_id)",
]

_verificada: set = set()


def _asegurar_tabla(db: Session) -> None:
    try:
        clave = db.get_bind().url.render_as_string(hide_password=True)
    except Exception:
        clave = "default"
    if clave in _verificada:
        return
    try:
        for stmt in _DDL:
            db.execute(text(stmt))
        db.commit()
        _verificada.add(clave)
    except Exception as exc:
        db.rollback()
        logging.error("No se pudo preparar catastro.qgis_proyecto: %s", exc)
        raise HTTPException(status_code=500, detail="No se pudo preparar la tabla de proyectos QGIS.")


class QgisProyectoPayload(BaseModel):
    id: Optional[int] = None
    nombre: str = Field(..., min_length=1, max_length=200)
    empresa_id: Optional[int] = None
    proyecto_id: Optional[int] = None
    lineas: List[Dict[str, Any]] = Field(default_factory=list)
    poligonos: List[Dict[str, Any]] = Field(default_factory=list)
    config_simbologia: Dict[str, Any] = Field(default_factory=dict)


@router.get("")
def listar_proyectos_qgis(
    empresa_id: Optional[int] = None,
    proyecto_id: Optional[int] = None,
    db: Session = Depends(get_db),
    current_user: Usuario = Depends(get_current_user),
):
    _asegurar_tabla(db)
    emp = empresa_efectiva(current_user, empresa_id, requerida=not es_superadmin(current_user))
    rows = db.execute(
        text("""
            SELECT p.id, p.nombre, p.empresa_id, p.proyecto_id,
                   p.total_lineas, p.total_poligonos,
                   p.fecha_creacion, p.fecha_modificacion,
                   u.username AS autor
            FROM catastro.qgis_proyecto p
            LEFT JOIN seguridad.usuarios u ON COALESCE(p.modificado_por, p.creado_por) = u.id_usuario
            WHERE (CAST(:emp AS INTEGER) IS NULL OR p.empresa_id = :emp)
              AND (CAST(:proy AS INTEGER) IS NULL OR p.proyecto_id = :proy OR p.proyecto_id IS NULL)
            ORDER BY COALESCE(p.fecha_modificacion, p.fecha_creacion) DESC, p.id DESC
            LIMIT 100
        """),
        {"emp": emp, "proy": proyecto_id},
    ).mappings().all()

    return [
        {
            "id": r["id"],
            "nombre": r["nombre"],
            "empresa_id": r["empresa_id"],
            "proyecto_id": r["proyecto_id"],
            "total_lineas": r["total_lineas"],
            "total_poligonos": r["total_poligonos"],
            "autor": r["autor"] or "Sistema",
            "fecha_modificacion": (r["fecha_modificacion"] or r["fecha_creacion"]).isoformat()
            if (r["fecha_modificacion"] or r["fecha_creacion"])
            else None,
        }
        for r in rows
    ]


@router.get("/{qgis_id}")
def obtener_proyecto_qgis(
    qgis_id: int,
    db: Session = Depends(get_db),
    current_user: Usuario = Depends(get_current_user),
):
    _asegurar_tabla(db)
    row = db.execute(
        text("""
            SELECT id, nombre, empresa_id, proyecto_id,
                   lineas_json, poligonos_json, config_simbologia,
                   total_lineas, total_poligonos, fecha_modificacion
            FROM catastro.qgis_proyecto
            WHERE id = :id
        """),
        {"id": qgis_id},
    ).mappings().first()

    if not row:
        raise HTTPException(status_code=404, detail="Proyecto QGIS no encontrado.")
    if not es_superadmin(current_user) and row["empresa_id"] != getattr(current_user, "id_empresa", None):
        raise HTTPException(status_code=404, detail="Proyecto QGIS no encontrado.")

    def _ensure_obj(val, fallback):
        if val is None:
            return fallback
        if isinstance(val, str):
            try:
                return json.loads(val)
            except Exception:
                return fallback
        return val

    return {
        "id": row["id"],
        "nombre": row["nombre"],
        "empresa_id": row["empresa_id"],
        "proyecto_id": row["proyecto_id"],
        "lineas": _ensure_obj(row["lineas_json"], []),
        "poligonos": _ensure_obj(row["poligonos_json"], []),
        "config_simbologia": _ensure_obj(row["config_simbologia"], {}),
        "total_lineas": row["total_lineas"],
        "total_poligonos": row["total_poligonos"],
        "fecha_modificacion": row["fecha_modificacion"].isoformat() if row["fecha_modificacion"] else None,
    }


@router.post("", dependencies=[Depends(require_permiso("edicion_qgis"))])
def guardar_proyecto_qgis(
    payload: QgisProyectoPayload,
    db: Session = Depends(get_db),
    current_user: Usuario = Depends(get_current_user),
):
    _asegurar_tabla(db)
    if len(payload.lineas) > 30000 or len(payload.poligonos) > 10000:
        raise HTTPException(status_code=400, detail="El proyecto excede el límite de geometrías por lote.")

    emp = empresa_efectiva(current_user, payload.empresa_id, requerida=not es_superadmin(current_user))
    uid = getattr(current_user, "id_usuario", None)
    nombre_limpio = payload.nombre.strip()
    lineas_str = json.dumps(payload.lineas)
    poligonos_str = json.dumps(payload.poligonos)
    config_str = json.dumps(payload.config_simbologia or {})

    target_id = payload.id
    if not target_id:
        # Si ya existe un proyecto con el mismo nombre en la misma empresa, actualizarlo
        existing = db.execute(
            text("""
                SELECT id FROM catastro.qgis_proyecto
                WHERE LOWER(TRIM(nombre)) = LOWER(:n)
                  AND (CAST(:emp AS INTEGER) IS NULL AND empresa_id IS NULL OR empresa_id = :emp)
                LIMIT 1
            """),
            {"n": nombre_limpio, "emp": emp},
        ).first()
        if existing:
            target_id = existing[0]

    if target_id:
        owner = db.execute(
            text("SELECT empresa_id FROM catastro.qgis_proyecto WHERE id = :id"),
            {"id": target_id},
        ).first()
        if not owner:
            raise HTTPException(status_code=404, detail="Proyecto QGIS no encontrado.")
        if not es_superadmin(current_user) and owner[0] != getattr(current_user, "id_empresa", None):
            raise HTTPException(status_code=404, detail="Proyecto QGIS no encontrado.")

        db.execute(
            text("""
                UPDATE catastro.qgis_proyecto
                SET nombre = :nombre,
                    proyecto_id = COALESCE(:proy, proyecto_id),
                    lineas_json = CAST(:lin AS JSONB),
                    poligonos_json = CAST(:pol AS JSONB),
                    config_simbologia = CAST(:cfg AS JSONB),
                    total_lineas = :tl,
                    total_poligonos = :tp,
                    modificado_por = :uid,
                    fecha_modificacion = CURRENT_TIMESTAMP
                WHERE id = :id
            """),
            {
                "nombre": nombre_limpio,
                "proy": payload.proyecto_id,
                "lin": lineas_str,
                "pol": poligonos_str,
                "cfg": config_str,
                "tl": len(payload.lineas),
                "tp": len(payload.poligonos),
                "uid": uid,
                "id": target_id,
            },
        )
        db.commit()
        log_audit(db, "INFO", "QGIS_PROYECTO_ACTUALIZADO", f"Proyecto QGIS '{nombre_limpio}' actualizado (ID {target_id}).", uid)
        return {"id": target_id, "nombre": nombre_limpio, "actualizado": True}

    res = db.execute(
        text("""
            INSERT INTO catastro.qgis_proyecto (
                nombre, empresa_id, proyecto_id,
                lineas_json, poligonos_json, config_simbologia,
                total_lineas, total_poligonos, creado_por, modificado_por
            )
            VALUES (
                :nombre, :emp, :proy,
                CAST(:lin AS JSONB), CAST(:pol AS JSONB), CAST(:cfg AS JSONB),
                :tl, :tp, :uid, :uid
            )
            RETURNING id
        """),
        {
            "nombre": nombre_limpio,
            "emp": emp,
            "proy": payload.proyecto_id,
            "lin": lineas_str,
            "pol": poligonos_str,
            "cfg": config_str,
            "tl": len(payload.lineas),
            "tp": len(payload.poligonos),
            "uid": uid,
        },
    )
    new_id = res.scalar()
    db.commit()
    log_audit(db, "INFO", "QGIS_PROYECTO_CREADO", f"Proyecto QGIS '{nombre_limpio}' creado (ID {new_id}).", uid)
    return {"id": new_id, "nombre": nombre_limpio, "actualizado": False}


@router.delete("/{qgis_id}", dependencies=[Depends(require_permiso("edicion_qgis"))])
def eliminar_proyecto_qgis(
    qgis_id: int,
    db: Session = Depends(get_db),
    current_user: Usuario = Depends(get_current_user),
):
    _asegurar_tabla(db)
    row = db.execute(
        text("SELECT nombre, empresa_id FROM catastro.qgis_proyecto WHERE id = :id"),
        {"id": qgis_id},
    ).first()
    if not row:
        raise HTTPException(status_code=404, detail="Proyecto QGIS no encontrado.")
    if not es_superadmin(current_user) and row[1] != getattr(current_user, "id_empresa", None):
        raise HTTPException(status_code=404, detail="Proyecto QGIS no encontrado.")

    db.execute(text("DELETE FROM catastro.qgis_proyecto WHERE id = :id"), {"id": qgis_id})
    db.commit()
    log_audit(db, "INFO", "QGIS_PROYECTO_ELIMINADO", f"Proyecto QGIS '{row[0]}' eliminado.", getattr(current_user, "id_usuario", None))
    return {"ok": True}
