# Reglas de Ahorro de Tokens

1. **Lectura parcial obligatoria**: Nunca leas archivos completos mayores a 150 líneas (especialmente `gis.py`, `shapefile_service.py`, `init_db.py`). Localiza primero la función o línea exacta con `Select-String` / `rg -n` y usa `read_file` con `StartLine` y `EndLine` (máximo 100 líneas por lectura).
2. **Carpetas ignoradas**: Nunca listes, busques ni leas dentro de `Temp/`, `uploads/`, `venv/`, `node_modules/`, `__pycache__/`, `_backup_scripts/`, `Ortofotos/`, `SHAPE_ATLAS/`.
3. **Salidas de terminal cortas**: Limita siempre la salida de comandos (`Select-Object -First 25`) para evitar volcar miles de líneas al contexto.
4. **Respuestas directas**: Responde de forma breve y concisa. Al editar código, usa `edit_file` con bloques pequeños; evita reescribir archivos completos con `write_file`.
