from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.security import OAuth2PasswordBearer
from sqlalchemy.orm import Session
from sqlalchemy import text, func
from jose import JWTError, jwt
from typing import List
import os
import re
import logging

logger = logging.getLogger(__name__)

from app.core.database import get_db
from app.core import security
from app.models import Usuario, Rol
from app import schemas
from app.core.logger import log_audit
from app.core.permisos import normalizar as permisos_normalizados, tiene_permiso
from app.core import pg_roles

NOMBRES_ROL_RESERVADOS = {"superadmin", "superadministrador", "admin", "administrador", "usuario"}
USERNAME_RE = r"^[a-zA-Z0-9_]{3,50}$"


def _es_super(user) -> bool:
    return bool(user.rol) and (user.rol.nombre or "").lower() in ["superadmin", "superadministrador"]


def _es_admin(user) -> bool:
    return bool(user.rol) and (user.rol.nombre or "").lower() in ["admin", "administrador"]


def _validar_proyectos(db, proyectos_ids, empresa_id, es_super):
    """Solo se pueden asignar proyectos que pertenezcan a la empresa del usuario."""
    from app.models.user import Proyecto
    proyectos = db.query(Proyecto).filter(Proyecto.id.in_(proyectos_ids)).all()
    if len(proyectos) != len(set(proyectos_ids)):
        raise HTTPException(status_code=400, detail="Uno o más proyectos no existen.")
    if not es_super:
        for pr in proyectos:
            if empresa_id is None or empresa_id not in pr.empresas_ids:
                raise HTTPException(status_code=403, detail=f"El proyecto '{pr.nombre}' no pertenece a la empresa del usuario.")
    return proyectos


def is_superadmin_user(user: Usuario):
    if not user.rol or user.rol.nombre.lower() not in ["superadmin", "superadministrador"]:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Se requiere rol de Superadministrador para realizar esta acción."
        )

def is_admin_or_superadmin_user(user: Usuario):
    if not user.rol or user.rol.nombre.lower() not in ["superadmin", "superadministrador", "admin", "administrador"]:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Se requiere rol de Administrador para realizar esta acción."
        )


oauth2_scheme = OAuth2PasswordBearer(tokenUrl="/api/token")

router = APIRouter(tags=["Usuarios"])

async def get_current_user(token: str = Depends(oauth2_scheme), db: Session = Depends(get_db)):

    credentials_exception = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Could not validate credentials",
        headers={"WWW-Authenticate": "Bearer"},
    )
    try:
        payload = jwt.decode(token, security.SECRET_KEY, algorithms=[security.ALGORITHM])
        username: str = payload.get("sub")
        if username is None:
            raise credentials_exception
    except jwt.ExpiredSignatureError:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Sesión expirada. Por favor inicie sesión nuevamente.",
            headers={"WWW-Authenticate": "Bearer"},
        )
    except JWTError:
        raise credentials_exception
        
    user = db.query(Usuario).filter(func.lower(Usuario.username) == func.lower(username)).first()
    if user is None:
        if payload.get("role") == "brigadista":
            op_id = payload.get("operador_temporal_id")
            from sqlalchemy import text
            op = db.execute(text("SELECT id, nombre, apellido, nombre_completo, empresa_id, proyecto_id, activo FROM seguridad.operador_temporal WHERE id = :id"), {"id": op_id}).fetchone()
            if op:
                if not op[6]:
                    raise HTTPException(
                        status_code=status.HTTP_403_FORBIDDEN,
                        detail="Acceso revocado: El Superadministrador ha deshabilitado el acceso a la empresa y proyecto para este operador."
                    )
                class BrigadistaUser:
                    id_usuario = None
                    id = None
                    username = payload.get("sub")
                    nombre = op[3] or f"{op[1]} {op[2]}"
                    id_empresa = op[4]
                    id_proyecto = op[5]
                    role = "brigadista"
                    rol = type('Rol', (), {'nombre': 'brigadista', 'permisos': {'crear_predio': True, 'ver_predio': True}})()
                    activo = True
                    is_brigadista = True
                    operador_temporal_id = op[0]
                return BrigadistaUser()
        raise credentials_exception
        
    if not user.activo:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Usuario inactivo o deshabilitado.",
            headers={"WWW-Authenticate": "Bearer"},
        )
    # Token emitido antes del último cambio de contraseña (o formato antiguo): se invalida
    if payload.get("pwd") != security.huella_password(user.password_hash):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Sesión expirada. Por favor inicie sesión nuevamente.",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return user

@router.get("/users/me/", response_model=schemas.Usuario)
async def read_users_me(current_user: Usuario = Depends(get_current_user)):
    from app.core.permisos import permisos_efectivos
    data = schemas.Usuario.model_validate(current_user)
    if data.rol is not None:
        data.rol.permisos = permisos_efectivos(getattr(current_user, "rol", None))
    return data

@router.get("/tools")
async def get_allowed_tools(current_user: Usuario = Depends(get_current_user)):
    """
    Retorna la lista de herramientas permitidas según el rol del usuario.
    """
    role_name = current_user.rol.nombre if current_user.rol else "usuario"
    
    # Por defecto, todos tienen acceso a estas herramientas
    allowed_tools = ["catastro2026:creardibujo"]
    
    if role_name in ["admin", "superadmin", "superadministrador"]:
        # Admin tiene acceso a herramientas extra
        allowed_tools.extend(["catastro2026:configurarempresa", "catastro2026:gestionusuarios"])
        
    return {"tools": allowed_tools, "role": role_name}

# --- CRUD de Roles ---

@router.get("/roles", response_model=List[schemas.RolSchema])
async def read_roles(db: Session = Depends(get_db), current_user: Usuario = Depends(get_current_user)):
    """
    Obtener la lista de roles del sistema.
    """
    from app.core.permisos import permisos_efectivos
    salida = []
    for r in db.query(Rol).order_by(Rol.id_rol).all():
        item = schemas.RolSchema.model_validate(r)
        item.permisos = permisos_efectivos(r)
        salida.append(item)
    return salida

@router.post("/roles", response_model=schemas.RolSchema, status_code=status.HTTP_201_CREATED)
async def create_role(role_in: schemas.RolCreate, db: Session = Depends(get_db), current_user: Usuario = Depends(get_current_user)):
    """
    Crear un nuevo rol en el sistema (solo Superadmin: los roles son globales).
    """
    is_superadmin_user(current_user)
    
    clean_name = role_in.nombre.strip()
    if not clean_name:
        raise HTTPException(status_code=400, detail="El nombre del rol no puede estar vacío")
    if clean_name.lower() in NOMBRES_ROL_RESERVADOS:
        raise HTTPException(status_code=400, detail=f"El nombre '{clean_name}' está reservado para roles del sistema.")
        
    existing = db.query(Rol).filter(func.lower(Rol.nombre) == clean_name.lower()).first()
    if existing:
        raise HTTPException(status_code=400, detail=f"Ya existe un rol con el nombre '{clean_name}'")
        
    new_role = Rol(
        nombre=clean_name,
        descripcion=role_in.descripcion.strip() if role_in.descripcion else "",
        permisos=permisos_normalizados(role_in.permisos)
    )
    db.add(new_role)
    try:
        db.commit()
        db.refresh(new_role)
        return new_role
    except Exception as e:
        db.rollback()
        raise HTTPException(status_code=500, detail=f"Error al crear el rol: {str(e)}")

@router.put("/roles/{id_rol}", response_model=schemas.RolSchema)
async def update_role(id_rol: int, role_update: schemas.RolUpdate, db: Session = Depends(get_db), current_user: Usuario = Depends(get_current_user)):
    """
    Actualizar permisos o descripción de un rol (solo Superadmin: los roles son globales).
    """
    is_superadmin_user(current_user)
    db_role = db.query(Rol).filter(Rol.id_rol == id_rol).first()
    if not db_role:
        raise HTTPException(status_code=404, detail="Rol no encontrado")

    if role_update.nombre is not None:
        clean_name = role_update.nombre.strip()
        if clean_name and clean_name.lower() != db_role.nombre.lower():
            # Los permisos se deciden por el nombre del rol: no se permite renombrar
            # un rol del sistema ni usar un nombre reservado (escalada a Superadmin).
            if id_rol in [1, 2, 3] or db_role.nombre.lower() in NOMBRES_ROL_RESERVADOS:
                raise HTTPException(status_code=400, detail="No se puede renombrar un rol base del sistema.")
            if clean_name.lower() in NOMBRES_ROL_RESERVADOS:
                raise HTTPException(status_code=400, detail=f"El nombre '{clean_name}' está reservado para roles del sistema.")
            existing = db.query(Rol).filter(func.lower(Rol.nombre) == clean_name.lower(), Rol.id_rol != id_rol).first()
            if existing:
                raise HTTPException(status_code=400, detail=f"Ya existe otro rol con el nombre '{clean_name}'")
            db_role.nombre = clean_name
    if role_update.descripcion is not None:
        db_role.descripcion = role_update.descripcion
    if role_update.permisos is not None:
        db_role.permisos = permisos_normalizados(role_update.permisos)
        
    db.commit()
    db.refresh(db_role)
    return db_role

@router.delete("/roles/{id_rol}", status_code=status.HTTP_200_OK)
async def delete_role(id_rol: int, db: Session = Depends(get_db), current_user: Usuario = Depends(get_current_user)):
    """
    Eliminar un rol personalizado (no se permite eliminar roles base del sistema).
    """
    is_superadmin_user(current_user)
    
    if id_rol in [1, 2, 3]:
        raise HTTPException(status_code=400, detail="No se pueden eliminar los roles base del sistema (Superadministrador, Administrador, Usuario).")
        
    db_role = db.query(Rol).filter(Rol.id_rol == id_rol).first()
    if not db_role:
        raise HTTPException(status_code=404, detail="Rol no encontrado")
        
    if db_role.nombre.lower() in ["superadmin", "superadministrador", "admin", "administrador", "usuario"]:
        raise HTTPException(status_code=400, detail="No se pueden eliminar los roles predeterminados del sistema.")
        
    users_with_role = db.query(Usuario).filter(Usuario.id_rol == id_rol).count()
    if users_with_role > 0:
        raise HTTPException(
            status_code=400, 
            detail=f"No se puede eliminar el rol porque tiene {users_with_role} usuario(s) asignado(s). Reasigne primero los usuarios a otro rol."
        )
        
    try:
        nombre_eliminado = db_role.nombre
        db.delete(db_role)
        db.commit()
        return {"detail": f"Rol '{nombre_eliminado}' eliminado correctamente", "id_rol": id_rol}
    except Exception as e:
        db.rollback()
        raise HTTPException(status_code=500, detail=f"Error al eliminar el rol: {str(e)}")

# --- CRUD de Usuarios ---

@router.get("/users", response_model=List[schemas.Usuario])
async def read_users(skip: int = 0, limit: int = 100, db: Session = Depends(get_db), current_user: Usuario = Depends(get_current_user)):
    """
    Obtener todos los usuarios.
    """
    q = db.query(Usuario)
    if _es_super(current_user):
        pass
    elif _es_admin(current_user):
        q = q.filter(Usuario.id_empresa == current_user.id_empresa)
    else:
        q = q.filter(Usuario.id_usuario == current_user.id_usuario)
    limit = max(1, min(limit, 1000))
    return q.order_by(Usuario.id_usuario).offset(skip).limit(limit).all()

@router.get("/users/{id_usuario}", response_model=schemas.Usuario)
async def read_user(id_usuario: int, db: Session = Depends(get_db), current_user: Usuario = Depends(get_current_user)):
    """
    Obtener un usuario específico por su ID.
    """
    db_user = db.query(Usuario).filter(Usuario.id_usuario == id_usuario).first()
    if db_user is None:
        raise HTTPException(status_code=404, detail="Usuario no encontrado")
    if not _es_super(current_user):
        mismo = db_user.id_usuario == current_user.id_usuario
        misma_empresa = _es_admin(current_user) and db_user.id_empresa == current_user.id_empresa
        if not (mismo or misma_empresa):
            raise HTTPException(status_code=404, detail="Usuario no encontrado")
    return db_user

@router.post("/users", response_model=schemas.Usuario, status_code=status.HTTP_201_CREATED)
async def create_user(user: schemas.UsuarioCreate, db: Session = Depends(get_db), current_user: Usuario = Depends(get_current_user)):
    """
    Crear un nuevo usuario (solo Administrador o Superadmin).
    """
    is_admin_or_superadmin_user(current_user)
    # Validar que el nombre de usuario sea seguro para sentencias SQL
    if not re.match(USERNAME_RE, user.username):
        raise HTTPException(
            status_code=400,
            detail="El nombre de usuario debe tener 3-50 caracteres: letras, números y guiones bajos (sin espacios ni caracteres especiales)"
        )

    # Validar seguridad mínima de contraseña
    if not user.password or len(user.password.strip()) < 8:
        raise HTTPException(
            status_code=400,
            detail="La contraseña no puede estar vacía y debe tener al menos 8 caracteres."
        )

    # Verificar si el usuario ya existe en la base de datos de la app
    db_user = db.query(Usuario).filter(func.lower(Usuario.username) == user.username.lower()).first()
    if db_user:
        raise HTTPException(status_code=400, detail="El nombre de usuario ya está registrado")
    
    # Verificar si el rol especificado existe
    db_role = db.query(Rol).filter(Rol.id_rol == user.id_rol).first()
    if not db_role:
        raise HTTPException(status_code=400, detail="El rol especificado no existe")

    # Un administrador no puede crear Superadministradores
    cur_role = current_user.rol.nombre.lower() if current_user.rol else ""
    if cur_role in ["admin", "administrador"] and db_role.nombre.lower() in ["superadmin", "superadministrador"]:
        raise HTTPException(status_code=403, detail="Un Administrador no tiene permisos para crear usuarios Superadministradores.")
        
    hashed_password = security.get_password_hash(user.password)
    
    # Lógica de multitenant:
    # Si es Superadmin, puede asignar a cualquier empresa o a ninguna (None)
    # Si es Admin, obligatoriamente se le asigna la misma empresa que tiene el Admin
    empresa_asignar = user.id_empresa
    if current_user.rol and current_user.rol.nombre.lower() in ["admin", "administrador"]:
        empresa_asignar = current_user.id_empresa
        
    new_user = Usuario(
        username=user.username,
        password_hash=hashed_password,
        id_rol=user.id_rol,
        id_empresa=empresa_asignar,
        activo=True,
        nombres=user.nombres,
        apellidos=user.apellidos,
        cedula=user.cedula,
        correo=user.correo
    )
    
    if user.proyectos_ids:
        new_user.proyectos.extend(_validar_proyectos(db, user.proyectos_ids, empresa_asignar, _es_super(current_user)))

    db.add(new_user)

    # Cuenta PostgreSQL de solo lectura para QGIS, solo si el rol tiene qgis_sync
    if tiene_permiso(type("U", (), {"rol": db_role})(), "qgis_sync"):
        aviso = pg_roles.sincronizar(db, user.username, True, password=user.password,
                                     editor=tiene_permiso(type("U", (), {"rol": db_role})(), "qgis_editar"))
        if aviso:
            log_audit(db, "WARNING", "QGIS_ROLE", aviso)

    db.commit()
    db.refresh(new_user)
    return new_user

@router.put("/users/{id_usuario}", response_model=schemas.Usuario)
async def update_user(id_usuario: int, user_update: schemas.UsuarioUpdate, db: Session = Depends(get_db), current_user: Usuario = Depends(get_current_user)):
    """
    Actualizar un usuario existente de forma parcial y sincronizar cambios en PostgreSQL.
    """
    db_user = db.query(Usuario).filter(Usuario.id_usuario == id_usuario).first()
    if db_user is None:
        raise HTTPException(status_code=404, detail="Usuario no encontrado")

    cur_role = current_user.rol.nombre.lower() if current_user.rol else ""
    is_admin = cur_role in ["admin", "administrador"]
    is_super = cur_role in ["superadmin", "superadministrador"]

    # Validación de control de acceso:
    if current_user.id_usuario != id_usuario and not (is_admin or is_super):
        raise HTTPException(status_code=403, detail="No tienes permisos para modificar otros usuarios.")

    if is_admin and not is_super:
        if db_user.id_empresa != current_user.id_empresa:
            raise HTTPException(status_code=403, detail="No puedes modificar usuarios de otra empresa.")
        if db_user.rol and db_user.rol.nombre.lower() in ["superadmin", "superadministrador"]:
            raise HTTPException(status_code=403, detail="No puedes modificar a un Superadministrador.")
        if user_update.id_rol is not None:
            trg = db.query(Rol).filter(Rol.id_rol == user_update.id_rol).first()
            if trg and trg.nombre.lower() in ["superadmin", "superadministrador"]:
                raise HTTPException(status_code=403, detail="No puedes asignar el rol de Superadministrador.")

    if not (is_admin or is_super):
        if user_update.id_rol is not None and user_update.id_rol != db_user.id_rol:
            raise HTTPException(status_code=403, detail="No tienes permisos para modificar tu rol.")
        if user_update.activo is not None and user_update.activo != db_user.activo:
            raise HTTPException(status_code=403, detail="No tienes permisos para modificar el estado activo.")
        if user_update.id_empresa is not None and user_update.id_empresa != db_user.id_empresa:
            raise HTTPException(status_code=403, detail="No tienes permisos para cambiar de empresa.")
    
    old_username = db_user.username
    es_propio = current_user.id_usuario == id_usuario

    # Nombre de usuario: solo un Admin/Superadmin puede cambiarlo, y nunca el propio
    if user_update.username is not None and user_update.username != db_user.username:
        if es_propio or not (is_admin or is_super):
            raise HTTPException(status_code=403, detail="No puedes cambiar tu propio nombre de usuario.")
        if not re.match(USERNAME_RE, user_update.username):
            raise HTTPException(
                status_code=400, 
                detail="El nombre de usuario debe tener 3-50 caracteres: letras, números y guiones bajos"
            )
        existing_user = db.query(Usuario).filter(func.lower(Usuario.username) == user_update.username.lower(), Usuario.id_usuario != id_usuario).first()
        if existing_user:
            raise HTTPException(status_code=400, detail="El nombre de usuario ya está registrado")
        pg_roles.renombrar(db, old_username, user_update.username)
        db_user.username = user_update.username
        
    # Si se actualiza el rol
    if user_update.id_rol is not None:
        db_role = db.query(Rol).filter(Rol.id_rol == user_update.id_rol).first()
        if not db_role:
            raise HTTPException(status_code=400, detail="El rol especificado no existe")
        db_user.id_rol = user_update.id_rol
        db_user.rol = db_role
        
    # Si se actualiza la contraseña: el propio usuario debe confirmar la actual
    if user_update.password is not None:
        if len(user_update.password.strip()) < 8:
            raise HTTPException(status_code=400, detail="La contraseña debe tener al menos 8 caracteres.")
        if es_propio:
            if not user_update.password_actual or not security.verify_password(user_update.password_actual, db_user.password_hash):
                raise HTTPException(status_code=403, detail="La contraseña actual no es correcta.")
        db_user.password_hash = security.get_password_hash(user_update.password)
        
    # Si se actualiza el estado activo
    if user_update.activo is not None:
        db_user.activo = user_update.activo

    if user_update.nombres is not None:
        db_user.nombres = user_update.nombres
    if user_update.apellidos is not None:
        db_user.apellidos = user_update.apellidos
    if user_update.cedula is not None:
        db_user.cedula = user_update.cedula
    if user_update.correo is not None:
        db_user.correo = user_update.correo

    # Si se actualiza la empresa
    if current_user.rol and current_user.rol.nombre.lower() in ["superadministrador", "superadmin"]:
        if hasattr(user_update, "id_empresa") and user_update.id_empresa is not None:
            db_user.id_empresa = user_update.id_empresa
        # si envían explícitamente id_empresa como nulo, podríamos permitir limpiar la empresa
        # pero BaseModel exclude_unset en algunos casos no envía None, lo omitimos si no es None
        # si queremos que superadmin limpie la empresa, lo podemos forzar si id_empresa == "" o -1
        # por ahora, si envía id_empresa, se lo asignamos
        if "id_empresa" in user_update.model_dump(exclude_unset=True):
            db_user.id_empresa = user_update.id_empresa
            
    if user_update.proyectos_ids is not None:
        if not (is_admin or is_super):
            raise HTTPException(status_code=403, detail="No tienes permisos para modificar tus proyectos.")
        db_user.proyectos = _validar_proyectos(db, user_update.proyectos_ids, db_user.id_empresa, is_super)

    # Cuenta QGIS (solo lectura) según el permiso qgis_sync del rol
    aviso = pg_roles.sincronizar(
        db, db_user.username, tiene_permiso(db_user, "qgis_sync"),
        password=user_update.password, activo=bool(db_user.activo),
        editor=tiene_permiso(db_user, "qgis_editar")
    )
    if aviso and tiene_permiso(db_user, "qgis_sync"):
        log_audit(db, "WARNING", "QGIS_ROLE", aviso)

    try:
        db.commit()
        db.refresh(db_user)
    except Exception as e:
        db.rollback()
        logger.exception("Error actualizando usuario %s", id_usuario)
        raise HTTPException(status_code=500, detail="Error al guardar el usuario.")
        
    return db_user

@router.delete("/users/{id_usuario}", status_code=status.HTTP_200_OK)
async def delete_user(id_usuario: int, db: Session = Depends(get_db), current_user: Usuario = Depends(get_current_user)):
    """
    Eliminar un usuario y borrar su cuenta de PostgreSQL asociada (solo Admin/Superadmin).
    """
    is_admin_or_superadmin_user(current_user)
    if current_user.id_usuario == id_usuario:
        raise HTTPException(status_code=400, detail="No puedes eliminar tu propia cuenta de usuario.")

    db_user = db.query(Usuario).filter(Usuario.id_usuario == id_usuario).first()
    if db_user is None:
        raise HTTPException(status_code=404, detail="Usuario no encontrado")

    cur_role = current_user.rol.nombre.lower() if current_user.rol else ""
    if cur_role in ["admin", "administrador"]:
        if db_user.id_empresa != current_user.id_empresa:
            raise HTTPException(status_code=403, detail="No puedes eliminar usuarios de otra empresa.")
        if db_user.rol and db_user.rol.nombre.lower() in ["superadmin", "superadministrador"]:
            raise HTTPException(status_code=403, detail="No puedes eliminar a un Superadministrador.")
        
    username_to_delete = db_user.username
    
    # Eliminar de la base de datos de la app
    db.delete(db_user)
    db.commit()
    
    # Eliminar la cuenta QGIS (solo si fue creada para QGIS; nunca roles ajenos)
    pg_roles.eliminar(db, username_to_delete)
    try:
        db.commit()
    except Exception:
        db.rollback()
        
    return {"detail": "Usuario eliminado correctamente"}


# --- Gestión de Operadores de Campo / Brigadistas (Móvil) ---

from pydantic import BaseModel
from typing import Optional

class OperadorTemporalUpdate(BaseModel):
    activo: Optional[bool] = None
    empresa_id: Optional[int] = None
    proyecto_id: Optional[int] = None

@router.get("/operadores-temporales")
async def list_operadores_temporales(db: Session = Depends(get_db), current_user: Usuario = Depends(get_current_user)):
    is_admin_or_superadmin_user(current_user)

    cur_role = current_user.rol.nombre.lower() if current_user.rol else ""
    is_super = cur_role in ["superadmin", "superadministrador"]

    query = """
        SELECT 
            op.id, 
            op.nombre, 
            op.apellido, 
            op.nombre_completo, 
            op.dispositivo_uuid, 
            op.dispositivo_modelo, 
            op.ip_registro, 
            op.empresa_id, 
            e.nombre as empresa_nombre,
            op.proyecto_id, 
            p.nombre as proyecto_nombre,
            op.activo, 
            op.fecha_creacion, 
            op.ultimo_acceso
        FROM seguridad.operador_temporal op
        LEFT JOIN catastro.empresa e ON e.id = op.empresa_id
        LEFT JOIN catastro.proyecto p ON p.id = op.proyecto_id
    """
    params = {}
    if not is_super and getattr(current_user, 'id_empresa', None):
        query += " WHERE op.empresa_id = :emp_id"
        params["emp_id"] = current_user.id_empresa

    query += " ORDER BY op.id DESC"

    rows = db.execute(text(query), params).fetchall()
    results = []
    for r in rows:
        results.append({
            "id": r[0],
            "nombre": r[1],
            "apellido": r[2],
            "nombre_completo": r[3] or f"{r[1]} {r[2]}",
            "dispositivo_uuid": r[4],
            "dispositivo_modelo": r[5],
            "ip_registro": r[6],
            "empresa_id": r[7],
            "empresa_nombre": r[8] or ("Empresa #" + str(r[7]) if r[7] else "Sin Empresa"),
            "proyecto_id": r[9],
            "proyecto_nombre": r[10] or ("Proyecto #" + str(r[9]) if r[9] else "Sin Proyecto"),
            "activo": bool(r[11]),
            "fecha_creacion": r[12].isoformat() if r[12] else None,
            "ultimo_acceso": r[13].isoformat() if r[13] else None
        })
    return results

@router.put("/operadores-temporales/{id}")
async def update_operador_temporal(id: int, data: OperadorTemporalUpdate, db: Session = Depends(get_db), current_user: Usuario = Depends(get_current_user)):
    is_admin_or_superadmin_user(current_user)

    cur_role = current_user.rol.nombre.lower() if current_user.rol else ""
    is_super = cur_role in ["superadmin", "superadministrador"]

    op = db.execute(text("SELECT id, empresa_id FROM seguridad.operador_temporal WHERE id = :id"), {"id": id}).fetchone()
    if not op:
        raise HTTPException(status_code=404, detail="Operador de campo no encontrado")

    if not is_super and getattr(current_user, 'id_empresa', None) and op[1] != current_user.id_empresa:
        raise HTTPException(status_code=403, detail="No tienes permisos para modificar operadores de otra empresa.")

    updates = []
    params = {"id": id}
    if data.activo is not None:
        updates.append("activo = :activo")
        params["activo"] = data.activo
    if data.empresa_id is not None:
        updates.append("empresa_id = :empresa_id")
        params["empresa_id"] = data.empresa_id
    if data.proyecto_id is not None:
        updates.append("proyecto_id = :proyecto_id")
        params["proyecto_id"] = data.proyecto_id

    if updates:
        db.execute(text(f"UPDATE seguridad.operador_temporal SET {', '.join(updates)} WHERE id = :id"), params)
        db.commit()
        log_audit(db, "INFO", "UPDATE_OPERADOR", f"Operador temporal ID {id} actualizado por {getattr(current_user, 'username', 'admin')}: activo={data.activo}")

    return {"detail": "Operador actualizado correctamente", "id": id}

@router.delete("/operadores-temporales/{id}")
async def delete_operador_temporal(id: int, db: Session = Depends(get_db), current_user: Usuario = Depends(get_current_user)):
    is_superadmin_user(current_user)
    db.execute(text("DELETE FROM seguridad.operador_temporal WHERE id = :id"), {"id": id})
    db.commit()
    log_audit(db, "INFO", "DELETE_OPERADOR", f"Operador temporal ID {id} eliminado por Superadmin")
    return {"detail": "Operador eliminado correctamente", "id": id}
