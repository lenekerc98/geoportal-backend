import os
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware

from app.core.database import engine, Base, SessionLocal
from app.core.init_db import configure_gdal, init_db_schema
from app.core.logger import log_audit
from app.models.user import Rol, Usuario
from app.models.log import Log
from app.routers import auth, users, config, gis, system, empresas, proyectos, dibujo, textos, qgis_proyectos

# Configurar soporte para GDAL / Proj
configure_gdal()

# Inicializar extensiones, esquemas e índices de base de datos
init_db_schema(engine)

# Crear tablas del ORM
Base.metadata.create_all(bind=engine)

# Convertir permisos de roles antiguos al catálogo granular v2 (idempotente)
from app.core.permisos import migrar_permisos_roles
migrar_permisos_roles(engine)

# Grupo PostgreSQL de solo lectura para cuentas de QGIS Desktop
from app.core.pg_roles import asegurar_grupo as asegurar_grupo_qgis
asegurar_grupo_qgis(engine)

# Hilo que regenera vértices/linderos y audita los cambios hechos desde QGIS
if os.getenv("QGIS_WORKER", "true").lower() == "true":
    from app.core.qgis_edicion import iniciar_worker as iniciar_worker_qgis
    iniciar_worker_qgis()

# /docs, /redoc y /openapi.json solo si ENABLE_API_DOCS=true (desactivados en producción)
_docs = os.getenv("ENABLE_API_DOCS", "false").lower() == "true"
app = FastAPI(
    title="Catastro API 2026",
    description="API de servicios catastrales y geográficos",
    version="1.0.0",
    docs_url="/docs" if _docs else None,
    redoc_url="/redoc" if _docs else None,
    openapi_url="/openapi.json" if _docs else None,
)

# Manejador global de excepciones no controladas
@app.exception_handler(Exception)
async def global_exception_handler(request: Request, exc: Exception):
    db = SessionLocal()
    try:
        log_audit(db, "ERROR", f"FALLA_INTERNA: {request.url.path}", str(exc)[:2000])
    finally:
        db.close()
        
    return JSONResponse(
        status_code=500,
        content={"detail": "Ha ocurrido un error inesperado en el servidor. Los administradores han sido notificados."}
    )

# Configuración de orígenes permitidos (CORS)
frontend_url_env = os.getenv("FRONTEND_URL", "*")
default_allowed_origins = [
    "http://localhost:5173",
    "https://localhost:5173",
    "http://127.0.0.1:5173",
    "https://127.0.0.1:5173",
    "http://localhost:3000",
    "https://localhost:3000",
    "http://127.0.0.1:3000",
    "https://127.0.0.1:3000",
    "http://localhost:8000",
    "https://localhost:8000",
    "https://localhost",
    "http://localhost",
    "capacitor://localhost",
    "ionic://localhost"
]

origins = list(default_allowed_origins)
if frontend_url_env and frontend_url_env != "*":
    for u in frontend_url_env.split(","):
        trimmed = u.strip()
        if trimmed and trimmed not in origins:
            origins.append(trimmed)

# Si FRONTEND_URL está definida, solo se aceptan esos orígenes (+ desarrollo y app móvil).
# Si no, se mantiene la compatibilidad con cualquier origen pero SIN credenciales (cookies):
# la autenticación es por cabecera Bearer, que un sitio ajeno no puede leer.
_frontend_definido = bool(frontend_url_env and frontend_url_env != "*")
origin_regex = None if _frontend_definido else r"(https?://.*|capacitor://.*|ionic://.*)"

app.add_middleware(
    CORSMiddleware,
    allow_origins=origins,
    allow_origin_regex=origin_regex,
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Middleware de cabeceras HTTP de seguridad
@app.middleware("http")
async def add_security_headers(request: Request, call_next):
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "SAMEORIGIN"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    response.headers["X-XSS-Protection"] = "1; mode=block"
    if request.url.scheme == "https" or request.headers.get("x-forwarded-proto") == "https":
        response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
    return response

# Compresión GZIP para respuestas GeoJSON y JSON grandes
app.add_middleware(GZipMiddleware, minimum_size=1000)

@app.get("/")
def read_root():
    return {"status": "ok", "message": "Geoportal API is running"}

# Registro de routers de la API
app.include_router(config.router, prefix="/api")
app.include_router(auth.router, prefix="/api")
app.include_router(users.router, prefix="/api")
app.include_router(empresas.router, prefix="/api")
app.include_router(proyectos.router, prefix="/api")
app.include_router(gis.router, prefix="/api")
app.include_router(system.router, prefix="/api")
app.include_router(dibujo.router, prefix="/api")
app.include_router(textos.router, prefix="/api")
app.include_router(qgis_proyectos.router, prefix="/api")

# Directorio estático de uploads
uploads_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "uploads"))
os.makedirs(os.path.join(uploads_dir, "empresas"), exist_ok=True)
app.mount("/uploads", StaticFiles(directory=uploads_dir), name="uploads")
