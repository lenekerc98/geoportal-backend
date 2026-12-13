"""
Conexión a PostgreSQL para herramientas de línea de comandos (ogr2ogr, pg_dump, psql)
sin poner la contraseña en los argumentos del proceso ni en los logs: se pasa
por la variable de entorno PGPASSWORD del proceso hijo.
"""
import os
from typing import Dict, Tuple

from sqlalchemy.engine import make_url


def _quote(v: str) -> str:
    return "'" + str(v).replace("\\", "\\\\").replace("'", "\\'") + "'"


def partes_conexion(url: str) -> Tuple[Dict[str, str], Dict[str, str]]:
    """Devuelve (parámetros sin contraseña, entorno con PGPASSWORD)."""
    u = make_url(url)
    params = {}
    if u.host:
        params["host"] = u.host
    if u.port:
        params["port"] = str(u.port)
    if u.database:
        params["dbname"] = u.database
    if u.username:
        params["user"] = u.username
    for k in ("sslmode",):
        if k in u.query:
            params[k] = str(u.query[k])
    env = os.environ.copy()
    if u.password:
        env["PGPASSWORD"] = str(u.password)
    return params, env


def ogr_pg_dsn(url: str) -> Tuple[str, Dict[str, str]]:
    """DSN 'PG:host=... dbname=...' para ogr2ogr + entorno con PGPASSWORD."""
    params, env = partes_conexion(url)
    dsn = "PG:" + " ".join(f"{k}={_quote(v)}" for k, v in params.items())
    return dsn, env


def libpq_dsn(url: str) -> Tuple[str, Dict[str, str]]:
    """Cadena 'host=... dbname=...' para --dbname de pg_dump/psql + entorno."""
    params, env = partes_conexion(url)
    return " ".join(f"{k}={_quote(v)}" for k, v in params.items()), env


def ocultar(texto: str, url: str) -> str:
    """Quita la contraseña de un texto (p. ej. stderr) por si alguna herramienta la repite."""
    try:
        pw = make_url(url).password
        if pw:
            return (texto or "").replace(str(pw), "***")
    except Exception:
        pass
    return texto or ""
