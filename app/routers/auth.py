import os
import time
import threading
from fastapi import APIRouter, Depends, HTTPException, status, Request
from fastapi.security import OAuth2PasswordRequestForm
from sqlalchemy.orm import Session
from sqlalchemy import func
from datetime import timedelta

from app.core.database import get_db
from app.core import security
from app.models import Usuario
from app import schemas
from app.core.security import ACCESS_TOKEN_EXPIRE_MINUTES
from app.core.logger import log_audit

router = APIRouter(tags=["Autenticación"])

# --- Límite de intentos de login (en memoria, por IP y por usuario) ---
_MAX_INTENTOS = int(os.getenv("LOGIN_MAX_INTENTOS", "8"))
_VENTANA_SEG = int(os.getenv("LOGIN_VENTANA_SEG", "900"))
_intentos = {}
_lock_intentos = threading.Lock()


def _ip_cliente(request: Request) -> str:
    fwd = request.headers.get("x-forwarded-for")
    if fwd:
        return fwd.split(",")[0].strip()
    return request.client.host if request.client else "0.0.0.0"


def _bloqueado(claves) -> bool:
    ahora = time.time()
    with _lock_intentos:
        for k in claves:
            lst = [t for t in _intentos.get(k, []) if ahora - t < _VENTANA_SEG]
            _intentos[k] = lst
            if len(lst) >= _MAX_INTENTOS:
                return True
    return False


def _registrar_fallo(claves) -> None:
    ahora = time.time()
    with _lock_intentos:
        if len(_intentos) > 20000:
            _intentos.clear()
        for k in claves:
            _intentos.setdefault(k, []).append(ahora)


def _limpiar(claves) -> None:
    with _lock_intentos:
        for k in claves:
            _intentos.pop(k, None)


@router.post("/token", response_model=schemas.Token)
def login_for_access_token(request: Request, form_data: OAuth2PasswordRequestForm = Depends(), db: Session = Depends(get_db)):
    # Buscar el usuario en la base de datos
    clean_username = form_data.username.strip()
    claves = [f"ip:{_ip_cliente(request)}", f"user:{clean_username.lower()}"]
    if _bloqueado(claves):
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Demasiados intentos fallidos. Espera unos minutos e inténtalo de nuevo.",
        )
    user = db.query(Usuario).filter(func.lower(Usuario.username) == func.lower(clean_username)).first()
    
    # Verificar credenciales
    if not user or not security.verify_password(form_data.password, user.password_hash):
        _registrar_fallo(claves)
        log_audit(db, "WARNING", "LOGIN_FAILED", f"Intento fallido: usuario {clean_username[:50]} incorrecto.")
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Incorrect username or password",
            headers={"WWW-Authenticate": "Bearer"},
        )
    
    if not user.activo:
        raise HTTPException(status_code=400, detail="Usuario inactivo")
    _limpiar(claves[1:])
    token_minutes = ACCESS_TOKEN_EXPIRE_MINUTES
    access_token_expires = timedelta(minutes=token_minutes)
    
    # Obtener el nombre del rol y permisos para incluirlos en el token
    role_name = user.rol.nombre if user.rol else "user"
    from app.core.permisos import permisos_efectivos
    user_permisos = permisos_efectivos(user.rol)

    default_center = user.empresa.parametros.get("defaultCenter") if user.empresa and user.empresa.parametros else None
    access_token = security.create_access_token(
        data={
            "sub": user.username,
            "role": role_name,
            "empresa_id": user.id_empresa,
            "defaultCenter": default_center,
            "permisos": user_permisos,
            "pwd": security.huella_password(user.password_hash)
        },
        expires_delta=access_token_expires
    )
    
    log_audit(db, "INFO", "LOGIN_SUCCESS", f"Sesión iniciada exitosamente por {form_data.username}.")
    return {"access_token": access_token, "token_type": "bearer"}

from pydantic import BaseModel
from typing import Optional
from fastapi import Request

class BrigadistaLoginRequest(BaseModel):
    nombre: str
    apellido: str
    dispositivo_uuid: str
    dispositivo_modelo: Optional[str] = "Móvil Android"

@router.post("/login-brigadista")
def login_brigadista(req: BrigadistaLoginRequest, request: Request, db: Session = Depends(get_db)):
    from sqlalchemy import text
    
    ip = _ip_cliente(request)
    claves_brig = [f"ip_brig:{ip}", f"dev_brig:{(req.dispositivo_uuid or '').strip()[:64]}"]
    if _bloqueado(claves_brig):
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Demasiados intentos de acceso móvil. Inténtalo más tarde.",
        )
    if not (req.nombre or "").strip() or not (req.apellido or "").strip() or len((req.dispositivo_uuid or "").strip()) < 8:
        _registrar_fallo(claves_brig)
        raise HTTPException(status_code=400, detail="Datos de operador o identificador de dispositivo inválidos.")

    # Empresa Urdaneta (ILIKE '%urdaneta%') o, si no existe, la primera empresa registrada.
    # (catastro.empresa no tiene columna 'activo')
    emp = db.execute(text("SELECT id, nombre FROM catastro.empresa ORDER BY (CASE WHEN nombre ILIKE '%urdaneta%' THEN 0 ELSE 1 END), id LIMIT 1")).fetchone()
    emp_id = emp[0] if emp else 2
    emp_nombre = emp[1] if emp else "Gobierno Autónomo Descentralizado Urdaneta."

    # Proyecto de Urdaneta (ej. id 3 'Censo Catastral Rural')
    proj = db.execute(text("""
        SELECT p.id, p.nombre 
        FROM catastro.proyecto p
        JOIN catastro.empresa_proyecto ep ON ep.proyecto_id = p.id
        WHERE ep.empresa_id = :emp_id
        LIMIT 1
    """), {"emp_id": emp_id}).fetchone()

    if not proj:
        proj = db.execute(text("SELECT id, nombre FROM catastro.proyecto WHERE estado = 'Activo' ORDER BY id ASC LIMIT 1")).fetchone()

    proj_id = proj[0] if proj else 3
    proj_nombre = proj[1] if proj else "Censo Catastral Urdaneta"

    nombre_clean = req.nombre.strip()
    apellido_clean = req.apellido.strip()
    uuid_clean = req.dispositivo_uuid.strip()

    existente = db.execute(text("""
        SELECT id, activo, empresa_id, proyecto_id FROM seguridad.operador_temporal 
        WHERE dispositivo_uuid = :uuid AND LOWER(nombre) = LOWER(:nom) AND LOWER(apellido) = LOWER(:ape)
    """), {"uuid": uuid_clean, "nom": nombre_clean, "ape": apellido_clean}).fetchone()

    if existente:
        op_id = existente[0]
        op_activo = bool(existente[1])
        op_emp = existente[2]
        op_proj = existente[3]

        if not op_activo:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Acceso pendiente o deshabilitado: Su usuario de campo aún no ha sido activado por el Superadministrador. Solicite la activación de su casilla de verificación (check) para acceder."
            )

        # Utilizar la empresa y proyecto asignados por el Superadministrador
        emp_id = op_emp if op_emp else emp_id
        proj_id = op_proj if op_proj else proj_id

        emp_row = db.execute(text("SELECT nombre FROM catastro.empresa WHERE id = :eid"), {"eid": emp_id}).fetchone()
        if emp_row:
            emp_nombre = emp_row[0]

        proj_row = db.execute(text("SELECT nombre FROM catastro.proyecto WHERE id = :pid"), {"pid": proj_id}).fetchone()
        if proj_row:
            proj_nombre = proj_row[0]

        db.execute(text("""
            UPDATE seguridad.operador_temporal 
            SET ultimo_acceso = CURRENT_TIMESTAMP, ip_registro = :ip, dispositivo_modelo = :mod
            WHERE id = :id
        """), {"ip": ip, "mod": req.dispositivo_modelo, "id": op_id})
    else:
        # Nuevo registro desde móvil: se guarda con activo = False a la espera de activación del Superadministrador
        ins = db.execute(text("""
            INSERT INTO seguridad.operador_temporal (nombre, apellido, dispositivo_uuid, dispositivo_modelo, ip_registro, empresa_id, proyecto_id, activo)
            VALUES (:nom, :ape, :uuid, :mod, :ip, :eid, :pid, false)
            RETURNING id
        """), {
            "nom": nombre_clean,
            "ape": apellido_clean,
            "uuid": uuid_clean,
            "mod": req.dispositivo_modelo,
            "ip": ip,
            "eid": emp_id,
            "pid": proj_id
        })
        op_id = ins.scalar()
        db.commit()
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Dispositivo registrado exitosamente. Por seguridad, el Superadministrador debe habilitar su casilla de acceso (check) en el panel web antes de iniciar sesión."
        )

    db.commit()

    nombre_completo = f"{nombre_clean} {apellido_clean}"
    username_sub = f"brigadista_{op_id}"

    # Token con 30 días para que no se cierre en campo
    expires_delta = timedelta(days=security.BRIGADISTA_TOKEN_DAYS)
    access_token = security.create_access_token(
        data={
            "sub": username_sub,
            "role": "brigadista",
            "operador_temporal_id": op_id,
            "nombre": nombre_completo,
            "empresa_id": emp_id,
            "proyecto_id": proj_id,
            "permisos": {"crear_predio": True, "ver_predio": True}
        },
        expires_delta=expires_delta
    )

    log_audit(db, "INFO", "LOGIN_BRIGADISTA", f"Brigadista {nombre_completo} ingresó desde {ip} ({req.dispositivo_modelo or 'Móvil'}).")

    return {
        "access_token": access_token,
        "token_type": "bearer",
        "role": "brigadista",
        "username": username_sub,
        "nombre": nombre_completo,
        "empresaId": emp_id,
        "empresaNombre": emp_nombre,
        "activeProyectoId": proj_id,
        "activeProyectoNombre": proj_nombre,
        "operador_temporal_id": op_id
    }
