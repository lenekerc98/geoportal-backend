import os
from datetime import datetime, timedelta
from typing import Optional
from jose import JWTError, jwt
import bcrypt
from dotenv import load_dotenv

load_dotenv()

import hashlib

SECRET_KEY = os.getenv("SECRET_KEY")
if not SECRET_KEY or len(SECRET_KEY) < 32:
    # Sin valor por defecto: con una clave conocida cualquiera podría firmar tokens de Superadmin.
    raise RuntimeError("SECRET_KEY no está configurada (o tiene menos de 32 caracteres). Defínela en las variables de entorno.")

ALGORITHM = os.getenv("ALGORITHM", "HS256")
# Duración de la sesión web (minutos). 12 h por defecto.
ACCESS_TOKEN_EXPIRE_MINUTES = int(os.getenv("ACCESS_TOKEN_EXPIRE_MINUTES", "720"))
# Operadores de campo (app móvil offline): días. Revocable desactivando al operador.
BRIGADISTA_TOKEN_DAYS = int(os.getenv("BRIGADISTA_TOKEN_DAYS", "30"))


def huella_password(password_hash: str) -> str:
    """Huella corta del hash: al cambiar la contraseña se invalidan los tokens anteriores."""
    return hashlib.sha256((SECRET_KEY + (password_hash or "")).encode("utf-8")).hexdigest()[:16]

def verify_password(plain_password: str, hashed_password: str) -> bool:
    try:
        return bcrypt.checkpw(plain_password.encode('utf-8'), hashed_password.encode('utf-8'))
    except Exception:
        return False

def get_password_hash(password: str) -> str:
    salt = bcrypt.gensalt()
    return bcrypt.hashpw(password.encode('utf-8'), salt).decode('utf-8')

def create_access_token(data: dict, expires_delta: Optional[timedelta] = None):
    to_encode = data.copy()
    if expires_delta:
        expire = datetime.utcnow() + expires_delta
    else:
        expire = datetime.utcnow() + timedelta(minutes=15)
    to_encode.update({"exp": expire})
    encoded_jwt = jwt.encode(to_encode, SECRET_KEY, algorithm=ALGORITHM)
    return encoded_jwt
