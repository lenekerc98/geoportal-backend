import os as _os
_SUPER_USER = _os.getenv("SUPERADMIN_USERNAME")
_SUPER_PASS = _os.getenv("SUPERADMIN_PASSWORD")
if not _SUPER_USER or not _SUPER_PASS or len(_SUPER_PASS) < 12:
    raise SystemExit("Define SUPERADMIN_USERNAME y SUPERADMIN_PASSWORD (mín. 12 caracteres) en el entorno antes de ejecutar este script.")
import os
import sys

# Añadir el directorio actual al PYTHONPATH para que reconozca "app"
sys.path.append(os.path.dirname(os.path.abspath(__file__)))

from sqlalchemy.orm import Session
from sqlalchemy import text
from app.core.database import SessionLocal, engine
from app.models.user import Rol, Usuario, Empresa
from app.core.security import get_password_hash

def seed_db():
    db = SessionLocal()
    try:
        # 1. Crear roles básicos si no existen
        roles_necesarios = [
            (1, "Superadmin", "Administrador principal del sistema con acceso total"),
            (2, "Admin", "Administrador de empresa"),
            (3, "Usuario", "Usuario estándar del sistema")
        ]
        
        for id_rol, nombre, desc in roles_necesarios:
            rol_existente = db.query(Rol).filter(Rol.id_rol == id_rol).first()
            if not rol_existente:
                nuevo_rol = Rol(id_rol=id_rol, nombre=nombre, descripcion=desc)
                db.add(nuevo_rol)
                print(f"Rol {nombre} creado.")

        # 2. Crear empresa principal si no existe
        empresa_existente = db.query(Empresa).filter(Empresa.nombre == "Catastro Principal").first()
        if not empresa_existente:
            empresa_existente = Empresa(
                nombre="Catastro Principal",
                ruc="0000000000001",
                correo="admin@catastro.local",
                parametros={}
            )
            db.add(empresa_existente)
            db.flush() # Para obtener el ID
            print("Empresa 'Catastro Principal' creada.")

        # 3. Crear usuario Icedeno
        usuario_existente = db.query(Usuario).filter(Usuario.username == _SUPER_USER).first()
        if not usuario_existente:
            admin_user = Usuario(
                username=_SUPER_USER,
                password_hash=get_password_hash(_SUPER_PASS),
                id_rol=1, # Superadmin
                id_empresa=None, # Superadmin puede ver todo
                activo=True
            )
            db.add(admin_user)
            print(f"Usuario '{_SUPER_USER}' (Superadmin) creado correctamente.")
            
            # Ya no se crea un rol PostgreSQL (y nunca SUPERUSER): el acceso desde QGIS
            # es de solo lectura y se gestiona con el permiso qgis_sync (app/core/pg_roles.py).

        db.commit()
        print("\n¡Base de datos inicializada con éxito! Ya puedes iniciar sesión.")

    except Exception as e:
        db.rollback()
        print(f"Error: {e}")
    finally:
        db.close()

if __name__ == "__main__":
    print("Conectando a la base de datos (revisa tu .env)...")
    seed_db()
