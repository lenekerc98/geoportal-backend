from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.orm import Session
from typing import List

from app.core.database import get_db
from app.models.user import Empresa
from app.routers.users import get_current_user
from app.models.user import Usuario
from app import schemas

router = APIRouter(
    prefix="/empresas",
    tags=["Empresas"]
)

def is_superadmin(user: Usuario):
    if not user.rol or user.rol.nombre.lower() not in ["superadmin", "superadministrador"]:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Se requiere rol de Superadmin para realizar esta acción."
        )

def is_superadmin_or_admin(user: Usuario):
    if not user.rol or user.rol.nombre.lower() not in ["superadmin", "superadministrador", "admin", "administrador"]:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Se requiere rol de Administrador para realizar esta acción."
        )

@router.get("", response_model=List[schemas.Empresa])
@router.get("/", response_model=List[schemas.Empresa])
def list_empresas(db: Session = Depends(get_db), current_user: Usuario = Depends(get_current_user)):
    # Lectura dinámica de empresas desde la base de datos según asignación y rol
    role_name = ""
    if hasattr(current_user, 'rol') and current_user.rol:
        role_name = str(current_user.rol.nombre).lower()
    elif hasattr(current_user, 'role'):
        role_name = str(current_user.role).lower()

    try:
        query = db.query(Empresa)
        if hasattr(Empresa, 'activo'):
            query = query.filter(Empresa.activo == True)

        if role_name in ["superadmin", "superadministrador"]:
            return query.order_by(Empresa.id).all()

        user_emp_id = getattr(current_user, 'id_empresa', None)
        if not user_emp_id and hasattr(current_user, 'empresa_id'):
            user_emp_id = getattr(current_user, 'empresa_id', None)

        if user_emp_id:
            return query.filter(Empresa.id == user_emp_id).all()

        if role_name in ["admin", "administrador"]:
            return query.order_by(Empresa.id).all()

        return []
    except Exception as e:
        import logging
        logging.error(f"Error en list_empresas: {e}")
        return []

@router.post("", response_model=schemas.Empresa)
@router.post("/", response_model=schemas.Empresa)
def create_empresa(empresa: schemas.EmpresaCreate, db: Session = Depends(get_db), current_user: Usuario = Depends(get_current_user)):
    is_superadmin(current_user)
    
    # Check if ruc exists
    if empresa.ruc:
        existing = db.query(Empresa).filter(Empresa.ruc == empresa.ruc).first()
        if existing:
            raise HTTPException(status_code=400, detail="El RUC ya está registrado para otra empresa.")
            
    empresa_data = empresa.model_dump(exclude={'proyectos_ids'})
    db_empresa = Empresa(**empresa_data)
    if empresa.proyectos_ids:
        from app.models.user import Proyecto
        proyectos = db.query(Proyecto).filter(Proyecto.id.in_(empresa.proyectos_ids)).all()
        db_empresa.proyectos.extend(proyectos)
    
    db.add(db_empresa)
    db.commit()
    db.refresh(db_empresa)
    return db_empresa

@router.put("/{empresa_id}", response_model=schemas.Empresa)
def update_empresa(empresa_id: int, emp: schemas.EmpresaUpdate, db: Session = Depends(get_db), current_user: Usuario = Depends(get_current_user)):
    is_superadmin_or_admin(current_user)
    
    if current_user.rol.nombre.lower() == "admin" and current_user.id_empresa != empresa_id:
        raise HTTPException(status_code=403, detail="No tienes permisos para editar otra empresa.")
        
    db_empresa = db.query(Empresa).filter(Empresa.id == empresa_id).first()
    if not db_empresa:
        raise HTTPException(status_code=404, detail="Empresa no encontrada")
    
    if emp.nombre is not None: db_empresa.nombre = emp.nombre
    if emp.ruc is not None: db_empresa.ruc = emp.ruc
    if emp.telefono is not None: db_empresa.telefono = emp.telefono
    if emp.correo is not None: db_empresa.correo = emp.correo
    if emp.direccion is not None: db_empresa.direccion = emp.direccion
    if emp.provincia is not None: db_empresa.provincia = emp.provincia
    if emp.canton is not None: db_empresa.canton = emp.canton
    if emp.ciudad is not None: db_empresa.ciudad = emp.ciudad
    if emp.sector is not None: db_empresa.sector = emp.sector
    if emp.parametros is not None: db_empresa.parametros = emp.parametros
    if emp.logo_url is not None: db_empresa.logo_url = emp.logo_url
    if emp.bandera_url is not None: db_empresa.bandera_url = emp.bandera_url
    # Alcalde y director se pueden vaciar: si el campo viene en el cuerpo (aunque sea null o ""),
    # se guarda tal cual; si no viene, no se toca (p. ej. desde el gestor de empresas).
    for campo in ("nombre_alcalde", "nombre_director"):
        if campo in emp.model_fields_set:
            valor = getattr(emp, campo)
            setattr(db_empresa, campo, (valor.strip() or None) if isinstance(valor, str) else None)
    if emp.sbu_actual is not None: db_empresa.sbu_actual = emp.sbu_actual
    if emp.valor_m2_urbano is not None: db_empresa.valor_m2_urbano = emp.valor_m2_urbano
    if emp.valor_m2_rural is not None: db_empresa.valor_m2_rural = emp.valor_m2_rural
    
    if emp.proyectos_ids is not None:
        from app.models.user import Proyecto
        proyectos = db.query(Proyecto).filter(Proyecto.id.in_(emp.proyectos_ids)).all()
        db_empresa.proyectos = proyectos
    
    db.commit()
    db.refresh(db_empresa)
    return db_empresa

import os
import shutil
from fastapi import UploadFile, File

@router.post("/{empresa_id}/upload-images", response_model=schemas.Empresa)
def upload_empresa_images(
    empresa_id: int, 
    logo: UploadFile = File(None),
    bandera: UploadFile = File(None),
    db: Session = Depends(get_db), 
    current_user: Usuario = Depends(get_current_user)
):
    is_superadmin_or_admin(current_user)
    if current_user.rol.nombre.lower() == "admin" and current_user.id_empresa != empresa_id:
        raise HTTPException(status_code=403, detail="No tienes permisos para editar otra empresa.")
        
    db_empresa = db.query(Empresa).filter(Empresa.id == empresa_id).first()
    if not db_empresa:
        raise HTTPException(status_code=404, detail="Empresa no encontrada")

    uploads_dir = os.path.join(os.path.dirname(__file__), "..", "..", "uploads", "empresas")
    os.makedirs(uploads_dir, exist_ok=True)

    import uuid
    ALLOWED_EXTS = {".png", ".jpg", ".jpeg", ".webp"}

    if logo and logo.filename:
        logo_ext = os.path.splitext(logo.filename)[1].lower()
        if logo_ext not in ALLOWED_EXTS:
            raise HTTPException(status_code=400, detail=f"Extensión de logo no permitida ({logo_ext}). Solo: {', '.join(ALLOWED_EXTS)}")
        filename = f"logo_{empresa_id}_{uuid.uuid4().hex[:12]}{logo_ext}"
        file_path = os.path.join(uploads_dir, filename)
        with open(file_path, "wb") as buffer:
            shutil.copyfileobj(logo.file, buffer)
        db_empresa.logo_url = f"/uploads/empresas/{filename}"

    if bandera and bandera.filename:
        bandera_ext = os.path.splitext(bandera.filename)[1].lower()
        if bandera_ext not in ALLOWED_EXTS:
            raise HTTPException(status_code=400, detail=f"Extensión de bandera no permitida ({bandera_ext}). Solo: {', '.join(ALLOWED_EXTS)}")
        filename = f"bandera_{empresa_id}_{uuid.uuid4().hex[:12]}{bandera_ext}"
        file_path = os.path.join(uploads_dir, filename)
        with open(file_path, "wb") as buffer:
            shutil.copyfileobj(bandera.file, buffer)
        db_empresa.bandera_url = f"/uploads/empresas/{filename}"

    db.commit()
    db.refresh(db_empresa)
    return db_empresa

@router.delete("/{empresa_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_empresa(empresa_id: int, db: Session = Depends(get_db), current_user: Usuario = Depends(get_current_user)):
    is_superadmin(current_user)
    
    db_empresa = db.query(Empresa).filter(Empresa.id == empresa_id).first()
    if not db_empresa:
        raise HTTPException(status_code=404, detail="Empresa no encontrada")
        
    db.delete(db_empresa)
    db.commit()
    return None
