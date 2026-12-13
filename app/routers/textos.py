"""
Capa de TEXTOS / etiquetas (rótulos con ángulo, tamaño, color) del editor tipo QGIS.

Tabla: catastro.texto (geometría Point en UTM 17S / EPSG:32717).
Alcance multiempresa: un usuario solo lee y escribe textos de SU empresa;
únicamente el Superadministrador puede indicar otra empresa.
"""
import json
import logging
import re
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.permisos import require_permiso
from app.core.logger import log_audit
from app.models import Usuario
from app.routers.users import get_current_user

router = APIRouter(prefix="/textos", tags=["Capa de Textos"])

_COLOR_RE = re.compile(r"^#[0-9a-fA-F]{6}([0-9a-fA-F]{2})?$")
MAX_UPSERTS = 50000
MAX_DELETES = 50000

_TEXTO_DDL = [
    """
    CREATE TABLE IF NOT EXISTS catastro.texto (
        id SERIAL PRIMARY KEY,
        texto VARCHAR(500) NOT NULL,
        angulo DOUBLE PRECISION NOT NULL DEFAULT 0,
        escala DOUBLE PRECISION NOT NULL DEFAULT 1,
        color VARCHAR(9) NOT NULL DEFAULT '#0f172a',
        sin_simbolo BOOLEAN NOT NULL DEFAULT TRUE,
        capa_origen VARCHAR(255),
        atributos JSONB,
        geom geometry(Point, 32717) NOT NULL,
        empresa_id INT REFERENCES catastro.empresa(id) ON DELETE CASCADE,
        proyecto_id INT REFERENCES catastro.proyecto(id) ON DELETE SET NULL,
        creado_por INT REFERENCES seguridad.usuarios(id_usuario) ON DELETE SET NULL,
        modificado_por INT REFERENCES seguridad.usuarios(id_usuario) ON DELETE SET NULL,
        fecha_creacion TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        fecha_modificacion TIMESTAMP
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_texto_geom ON catastro.texto USING GIST (geom)",
    "CREATE INDEX IF NOT EXISTS idx_texto_empresa_proyecto ON catastro.texto (empresa_id, proyecto_id)",
]

# Bases (prod/test) en las que ya se verificó la tabla en este proceso
_tabla_verificada: set = set()


def _asegurar_tabla(db: Session) -> None:
    """Crea catastro.texto si no existe (una vez por base de datos y proceso)."""
    try:
        clave = db.get_bind().url.render_as_string(hide_password=True)
    except Exception:
        clave = "default"
    if clave in _tabla_verificada:
        return
    try:
        for ddl in _TEXTO_DDL:
            db.execute(text(ddl))
        db.commit()
        _tabla_verificada.add(clave)
    except Exception as e:
        db.rollback()
        logging.error(f"No se pudo crear/verificar catastro.texto: {e}")
        raise HTTPException(status_code=500, detail="No se pudo preparar la tabla de textos.")


def _es_superadmin(user: Usuario) -> bool:
    return bool(user.rol and user.rol.nombre.lower() in ["superadmin", "superadministrador"])


def _empresa_efectiva(user: Usuario, empresa_id_solicitada: Optional[int]) -> Optional[int]:
    """Empresa sobre la que se opera. Solo el superadmin puede elegir otra empresa."""
    if _es_superadmin(user):
        return empresa_id_solicitada if empresa_id_solicitada else user.id_empresa
    if user.id_empresa is None:
        raise HTTPException(status_code=403, detail="Tu usuario no tiene una empresa asignada.")
    return user.id_empresa


class TextoIn(BaseModel):
    id: Optional[int] = None  # None = texto nuevo
    texto: str = Field(..., min_length=1, max_length=500)
    angulo: float = Field(0, ge=-360, le=360)
    escala: float = Field(1, ge=0.2, le=5)
    color: str = "#0f172a"
    sin_simbolo: bool = True
    capa_origen: Optional[str] = Field(None, max_length=255)
    atributos: Optional[Dict[str, Any]] = None
    x: float
    y: float
    srid: int = 4326

    @field_validator("color")
    @classmethod
    def _validar_color(cls, v: str) -> str:
        if not _COLOR_RE.match(v or ""):
            return "#0f172a"
        return v

    @field_validator("srid")
    @classmethod
    def _validar_srid(cls, v: int) -> int:
        if v not in (4326, 32717):
            raise ValueError("srid debe ser 4326 (WGS84) o 32717 (UTM 17S)")
        return v


class SyncTextosRequest(BaseModel):
    empresa_id: Optional[int] = None
    proyecto_id: Optional[int] = None
    upserts: List[TextoIn] = Field(default_factory=list)
    deleted_ids: List[int] = Field(default_factory=list)


@router.get("")
def listar_textos(
    proyecto_id: Optional[int] = None,
    empresa_id: Optional[int] = None,
    db: Session = Depends(get_db),
    current_user: Usuario = Depends(get_current_user),
):
    """Textos de la empresa del usuario (y del proyecto indicado o sin proyecto), en WGS84."""
    _asegurar_tabla(db)
    emp = _empresa_efectiva(current_user, empresa_id)
    rows = db.execute(text("""
        SELECT id, texto, angulo, escala, color, sin_simbolo, capa_origen, atributos, proyecto_id,
               ST_X(ST_Transform(geom, 4326)) AS lng, ST_Y(ST_Transform(geom, 4326)) AS lat
        FROM catastro.texto
        WHERE (CAST(:emp AS INTEGER) IS NULL OR empresa_id = :emp)
          AND (CAST(:proy AS INTEGER) IS NULL OR proyecto_id = :proy OR proyecto_id IS NULL)
        ORDER BY id
    """), {"emp": emp, "proy": proyecto_id}).mappings().all()

    features = []
    for r in rows:
        atributos = r["atributos"]
        if isinstance(atributos, str):
            try:
                atributos = json.loads(atributos)
            except Exception:
                atributos = None
        features.append({
            "type": "Feature",
            "geometry": {"type": "Point", "coordinates": [r["lng"], r["lat"]]},
            "properties": {
                "id": r["id"],
                "texto": r["texto"],
                "angulo": r["angulo"],
                "escala": r["escala"],
                "color": r["color"],
                "sin_simbolo": r["sin_simbolo"],
                "capa_origen": r["capa_origen"],
                "proyecto_id": r["proyecto_id"],
                "atributos": atributos or {},
            },
        })
    return {"type": "FeatureCollection", "features": features}


@router.post("/sync", dependencies=[Depends(require_permiso("guardar_textos"))])
def sincronizar_textos(
    req: SyncTextosRequest,
    db: Session = Depends(get_db),
    current_user: Usuario = Depends(get_current_user),
):
    """
    Guarda los cambios de la capa de textos en una sola transacción:
    inserta los nuevos (sin id), actualiza los modificados (con id) y elimina deleted_ids.
    Solo afecta filas de la empresa del usuario.
    """
    _asegurar_tabla(db)
    if len(req.upserts) > MAX_UPSERTS or len(req.deleted_ids) > MAX_DELETES:
        raise HTTPException(status_code=413, detail="Demasiados textos en una sola sincronización.")

    emp = _empresa_efectiva(current_user, req.empresa_id)
    uid = current_user.id_usuario

    nuevos, existentes = [], []
    for t in req.upserts:
        fila = {
            "id": t.id,
            "texto": t.texto.strip(),
            "angulo": t.angulo,
            "escala": t.escala,
            "color": t.color,
            "sin_simbolo": t.sin_simbolo,
            "capa_origen": t.capa_origen,
            "atributos": json.dumps(t.atributos, default=str) if t.atributos else None,
            "x": t.x,
            "y": t.y,
            "srid": t.srid,
            "emp": emp,
            "proy": req.proyecto_id,
            "uid": uid,
        }
        (existentes if t.id else nuevos).append(fila)

    try:
        eliminados = 0
        if req.deleted_ids:
            res = db.execute(text("""
                DELETE FROM catastro.texto
                WHERE id = ANY(:ids) AND (CAST(:emp AS INTEGER) IS NULL OR empresa_id = :emp)
            """), {"ids": list(set(req.deleted_ids)), "emp": emp})
            eliminados = res.rowcount or 0

        actualizados = 0
        if existentes:
            res = db.execute(text("""
                UPDATE catastro.texto SET
                    texto = :texto, angulo = :angulo, escala = :escala, color = :color,
                    sin_simbolo = :sin_simbolo,
                    geom = ST_Transform(ST_SetSRID(ST_MakePoint(:x, :y), CAST(:srid AS INTEGER)), 32717),
                    modificado_por = :uid, fecha_modificacion = NOW()
                WHERE id = :id AND (CAST(:emp AS INTEGER) IS NULL OR empresa_id = :emp)
            """), existentes)
            actualizados = res.rowcount if res.rowcount and res.rowcount > 0 else len(existentes)

        if nuevos:
            db.execute(text("""
                INSERT INTO catastro.texto
                    (texto, angulo, escala, color, sin_simbolo, capa_origen, atributos, geom,
                     empresa_id, proyecto_id, creado_por)
                VALUES
                    (:texto, :angulo, :escala, :color, :sin_simbolo, :capa_origen, CAST(:atributos AS JSONB),
                     ST_Transform(ST_SetSRID(ST_MakePoint(:x, :y), CAST(:srid AS INTEGER)), 32717),
                     :emp, :proy, :uid)
            """), nuevos)

        db.commit()
    except HTTPException:
        db.rollback()
        raise
    except Exception as e:
        db.rollback()
        logging.error(f"Error sincronizando textos: {e}")
        raise HTTPException(status_code=400, detail="No se pudieron guardar los textos. Revisa los datos e intenta de nuevo.")

    try:
        log_audit(
            db, "INFO", "TEXTOS_SYNC",
            f"Capa de textos sincronizada por {current_user.username}: "
            f"{len(nuevos)} nuevos, {actualizados} actualizados, {eliminados} eliminados "
            f"(empresa {emp}, proyecto {req.proyecto_id})",
            uid,
        )
    except Exception:
        pass

    return {"success": True, "insertados": len(nuevos), "actualizados": actualizados, "eliminados": eliminados}
