"""
Instala la edición desde QGIS (grupos, RLS, triggers) en una base concreta.

Uso:
    python scripts/instalar_qgis_edicion.py test     # catastro-db-test (DATABASE_URL_TEST)
    python scripts/instalar_qgis_edicion.py prod     # producción (también se instala solo al arrancar el backend)
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from dotenv import load_dotenv  # noqa: E402

load_dotenv()
destino = (sys.argv[1] if len(sys.argv) > 1 else "").lower()
if destino not in ("test", "prod"):
    raise SystemExit("Indica 'test' o 'prod'.")
if destino == "prod" and "--si" not in sys.argv:
    raise SystemExit("Para producción añade --si (confirmación explícita).")

from sqlalchemy import create_engine  # noqa: E402
from app.core.qgis_edicion import instalar  # noqa: E402

url = os.getenv("DATABASE_URL_TEST") if destino == "test" else (os.getenv("DATABASE_URL_PROD") or os.getenv("DATABASE_URL"))
if not url:
    raise SystemExit("No hay URL de base de datos para " + destino)
ok = instalar(create_engine(url))
print("Instalación", "correcta" if ok else "FALLIDA (ver mensajes)")
sys.exit(0 if ok else 1)
