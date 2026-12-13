"""
Controles de acceso multiempresa comunes para los routers.

- empresa_efectiva(): el empresa_id que manda el cliente solo se respeta
  para el Superadministrador; el resto opera siempre sobre SU empresa.
- assert_predio_access(): verifica que el predio pertenezca a la empresa
  del usuario antes de leerlo o modificarlo.
- Registro de tablas staging de importación: solo se aceptan tablas
  `catastro.stg_xxxxxxxx` creadas por el mismo usuario y empresa.
"""
import re
from typing import Optional

from fastapi import HTTPException
from sqlalchemy import text

from app.core.permisos import es_superadmin

STAGING_RE = re.compile(r"^catastro\.stg_[0-9a-f]{8}$")


def empresa_usuario(user) -> Optional[int]:
    return getattr(user, "id_empresa", None)


def empresa_efectiva(user, empresa_id_cliente: Optional[int] = None, requerida: bool = True) -> Optional[int]:
    """Empresa sobre la que puede operar el usuario."""
    if es_superadmin(user):
        if empresa_id_cliente in (0, None):
            return None
        return int(empresa_id_cliente)
    emp = empresa_usuario(user)
    if emp is None and requerida:
        raise HTTPException(status_code=403, detail="Tu usuario no tiene una empresa asignada.")
    return emp


def puede_ver_empresa(user, empresa_id: Optional[int]) -> bool:
    if es_superadmin(user):
        return True
    return empresa_id is not None and empresa_id == empresa_usuario(user)


def assert_empresa(user, empresa_id: Optional[int]) -> None:
    if not puede_ver_empresa(user, empresa_id):
        raise HTTPException(status_code=403, detail="No tienes acceso a datos de otra empresa.")


def assert_predio_access(db, user, predio_id) -> int:
    """Devuelve el empresa_id del predio o lanza 404/403."""
    row = db.execute(text("SELECT empresa_id FROM catastro.predio WHERE id = :id"), {"id": predio_id}).first()
    if row is None:
        raise HTTPException(status_code=404, detail="Predio no encontrado")
    if not puede_ver_empresa(user, row[0]):
        # 404 para no revelar la existencia de predios de otras empresas
        raise HTTPException(status_code=404, detail="Predio no encontrado")
    return row[0]


def assert_predio_access_por_codigo(db, user, codigo: str) -> int:
    row = db.execute(
        text("SELECT empresa_id FROM catastro.predio WHERE cod_catastral = :c ORDER BY id DESC LIMIT 1"),
        {"c": codigo},
    ).first()
    if row is None:
        raise HTTPException(status_code=404, detail="Predio no encontrado")
    if not puede_ver_empresa(user, row[0]):
        raise HTTPException(status_code=404, detail="Predio no encontrado")
    return row[0]


# ---------------- Tablas staging de importación ----------------

_STAGING_DDL = """
    CREATE TABLE IF NOT EXISTS catastro.staging_registro (
        tabla VARCHAR(64) PRIMARY KEY,
        usuario_id INTEGER,
        username VARCHAR(100),
        empresa_id INTEGER,
        fecha_creacion TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    )
"""


def registrar_staging(db, tabla: str, user, empresa_id: Optional[int]) -> None:
    if not STAGING_RE.match(tabla or ""):
        raise HTTPException(status_code=500, detail="Nombre de tabla staging inesperado.")
    db.execute(text(_STAGING_DDL))
    db.execute(
        text("""INSERT INTO catastro.staging_registro (tabla, usuario_id, username, empresa_id)
                VALUES (:t, :u, :n, :e) ON CONFLICT (tabla) DO NOTHING"""),
        {"t": tabla, "u": getattr(user, "id_usuario", None),
         "n": getattr(user, "username", None), "e": empresa_id},
    )
    db.commit()


def validar_staging(db, tabla: str, user) -> None:
    """Solo tablas stg_ registradas por este mismo usuario (o superadmin)."""
    if not STAGING_RE.match(tabla or ""):
        raise HTTPException(status_code=400, detail="Tabla de importación inválida.")
    db.execute(text(_STAGING_DDL))
    row = db.execute(
        text("SELECT usuario_id, username FROM catastro.staging_registro WHERE tabla = :t"), {"t": tabla}
    ).first()
    if row is None:
        raise HTTPException(status_code=400, detail="La importación no existe o ya fue procesada. Vuelve a analizar el archivo.")
    if not es_superadmin(user) and row[1] != getattr(user, "username", None):
        raise HTTPException(status_code=403, detail="Esta importación pertenece a otro usuario.")


def liberar_staging(db, tabla: str) -> None:
    try:
        db.execute(text("DELETE FROM catastro.staging_registro WHERE tabla = :t"), {"t": tabla})
        db.commit()
    except Exception:
        db.rollback()
