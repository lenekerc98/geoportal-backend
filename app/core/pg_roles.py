"""
Cuentas PostgreSQL para QGIS Desktop (solo lectura).

Antes cada usuario de la app tenía un rol PostgreSQL con escritura sobre
`seguridad` y `catastro`, lo que permitía saltarse todos los controles de la
API (e incluso tomar el usuario maestro `postgres`). Ahora:

- Solo se crea rol PostgreSQL si el rol de la app tiene el permiso `qgis_sync`.
- El rol PostgreSQL es miembro del grupo `qgis_lectura`, que solo tiene SELECT
  sobre el esquema `catastro`. Nunca recibe permisos sobre `seguridad`.
- Solo se modifican o eliminan roles que pertenecen al grupo `qgis_lectura`;
  jamás `postgres`, `rds*`, `pg_*` ni el usuario con el que se conecta la app.
"""
import logging
import re
from typing import Optional

from sqlalchemy import text

logger = logging.getLogger(__name__)

GRUPO_QGIS = "qgis_lectura"
GRUPO_EDITOR = "qgis_editor"
_NOMBRE_RE = re.compile(r"^[a-z_][a-z0-9_]{2,40}$")
_RESERVADOS = {"postgres", "public", "current_user", "session_user", "rdsadmin",
               "rds_superuser", "rdsrepladmin", "rds_iam", GRUPO_QGIS, "qgis_editor"}


def nombre_valido(username: Optional[str]) -> Optional[str]:
    """Devuelve el nombre de rol PostgreSQL seguro, o None si no es apto."""
    if not username:
        return None
    nombre = username.strip().lower()
    if not _NOMBRE_RE.match(nombre):
        return None
    if nombre in _RESERVADOS or nombre.startswith(("pg_", "rds")):
        return None
    return nombre


def _usuario_app(db) -> str:
    try:
        return (db.execute(text("SELECT current_user")).scalar() or "").lower()
    except Exception:
        return ""


def _es_rol_qgis(db, nombre: str) -> bool:
    row = db.execute(text("""
        SELECT 1 FROM pg_auth_members m
        JOIN pg_roles g ON g.oid = m.roleid
        JOIN pg_roles r ON r.oid = m.member
        WHERE g.rolname = :g AND r.rolname = :r
    """), {"g": GRUPO_QGIS, "r": nombre}).first()
    return row is not None


def _existe(db, nombre: str) -> bool:
    return db.execute(text("SELECT 1 FROM pg_roles WHERE rolname = :r"), {"r": nombre}).first() is not None


def asegurar_grupo(engine) -> None:
    """Grupos qgis_lectura / qgis_editor, RLS y triggers de edición (idempotente)."""
    from app.core.qgis_edicion import instalar
    instalar(engine)


def sincronizar(db, username: str, habilitado: bool, password: Optional[str] = None,
                activo: bool = True, editor: bool = False) -> Optional[str]:
    """
    Crea/actualiza/inhabilita la cuenta QGIS del usuario.
    Devuelve un mensaje de aviso (str) si algo no se pudo hacer, o None.
    """
    nombre = nombre_valido(username)
    if not nombre:
        return ("El nombre de usuario no es apto para una cuenta QGIS "
                "(solo minúsculas, números y _; 3-41 caracteres; no reservado).") if habilitado else None
    if nombre == _usuario_app(db):
        return "No se puede usar el usuario de conexión de la aplicación como cuenta QGIS."
    try:
        with db.begin_nested():
            existe = _existe(db, nombre)
            if existe and not _es_rol_qgis(db, nombre):
                # Rol ajeno (p. ej. espejo antiguo o rol del sistema): no se toca.
                return (f"Ya existe un rol PostgreSQL '{nombre}' que no fue creado para QGIS; "
                        "no se modificó. Revísalo con el administrador de la base.") if habilitado else None
            if habilitado:
                if not existe:
                    db.execute(text(f"CREATE ROLE {nombre} NOLOGIN IN ROLE {GRUPO_QGIS}"))
                if password:
                    db.execute(text(f"ALTER ROLE {nombre} WITH PASSWORD :p"), {"p": password})
                db.execute(text(f"ALTER ROLE {nombre} {'LOGIN' if activo else 'NOLOGIN'}"))
                # Edición desde QGIS solo con el permiso qgis_editar
                if editor:
                    db.execute(text(f"GRANT {GRUPO_EDITOR} TO {nombre}"))
                else:
                    db.execute(text(f"REVOKE {GRUPO_EDITOR} FROM {nombre}"))
                if not password and not existe:
                    return "Cuenta QGIS creada sin contraseña: se activará cuando el usuario cambie su contraseña."
            elif existe:
                db.execute(text(f"ALTER ROLE {nombre} NOLOGIN"))
    except Exception as e:
        logger.warning("No se pudo sincronizar la cuenta QGIS de %s: %s", nombre, e)
        return "No se pudo sincronizar la cuenta QGIS (ver registro del servidor)."
    return None


def renombrar(db, viejo: str, nuevo: str) -> None:
    a, b = nombre_valido(viejo), nombre_valido(nuevo)
    if not a:
        return
    try:
        with db.begin_nested():
            if _existe(db, a) and _es_rol_qgis(db, a):
                if b and not _existe(db, b):
                    db.execute(text(f"ALTER ROLE {a} RENAME TO {b}"))
                else:
                    db.execute(text(f"ALTER ROLE {a} NOLOGIN"))
    except Exception as e:
        logger.warning("No se pudo renombrar la cuenta QGIS %s: %s", a, e)


def eliminar(db, username: str) -> None:
    nombre = nombre_valido(username)
    if not nombre:
        return
    try:
        with db.begin_nested():
            if _existe(db, nombre) and _es_rol_qgis(db, nombre):
                # Las cuentas QGIS no son dueñas de objetos: basta DROP ROLE
                # (DROP OWNED requiere privilegios del rol en PostgreSQL 16+)
                db.execute(text(f"DROP ROLE {nombre}"))
    except Exception as e:
        logger.warning("No se pudo eliminar la cuenta QGIS %s: %s", nombre, e)
