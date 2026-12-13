"""
Claves de cifrado simétrico (Fernet) para secretos guardados en la base (p. ej. contraseña SMTP).

- SMTP_SECRET_KEY: clave actual (cifra y descifra).
- SMTP_SECRET_KEY_OLD: clave anterior, solo para descifrar lo ya guardado (rotación).
No hay valor por defecto en el código.
"""
import os

from cryptography.fernet import Fernet, MultiFernet


def get_fernet() -> MultiFernet:
    claves = [os.getenv("SMTP_SECRET_KEY"), os.getenv("SMTP_SECRET_KEY_OLD")]
    claves = [c.strip() for c in claves if c and c.strip()]
    if not claves:
        raise RuntimeError("SMTP_SECRET_KEY no está configurada en las variables de entorno.")
    return MultiFernet([Fernet(c.encode()) for c in claves])
