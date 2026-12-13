from fastapi import APIRouter, Depends, HTTPException, status, BackgroundTasks, Request, UploadFile, File, Response, Form
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session
from sqlalchemy import text
from typing import List, Dict, Any, Optional
from pydantic import BaseModel
import os
import uuid
import shutil
import zipfile
import subprocess
from osgeo import ogr, osr, gdal
import psycopg2
import logging
import functools
import math
import re
from datetime import timezone

from app.core.database import get_db
from app.core.permisos import require_permiso, es_superadmin
from app.core.acceso import (empresa_efectiva, assert_empresa, puede_ver_empresa, assert_predio_access,
                              assert_predio_access_por_codigo, registrar_staging, validar_staging, liberar_staging)
from app.routers.users import get_current_user
from app.models import Usuario
from app import schemas


def _emp_filtro(user):
    """None para el Superadministrador (sin filtro); si no, la empresa del usuario (-1 si no tiene)."""
    if es_superadmin(user):
        return None
    emp = getattr(user, "id_empresa", None)
    return emp if emp is not None else -1


def _assert_capa(db, user, tabla_db: str, escritura: bool = False):
    """Capas adicionales: propias de la empresa o globales (empresa_id NULL, solo lectura)."""
    row = db.execute(text("SELECT id, empresa_id FROM catastro.capas_adicionales WHERE tabla_db = :t"), {"t": tabla_db}).first()
    if row is None:
        raise HTTPException(status_code=404, detail="Capa no encontrada")
    if es_superadmin(user):
        return row
    propia = row[1] is not None and row[1] == getattr(user, "id_empresa", None)
    if propia or (row[1] is None and not escritura):
        return row
    raise HTTPException(status_code=404 if not escritura or row[1] is not None else 403,
                        detail="Capa no encontrada" if row[1] is not None else "Solo el Superadministrador puede modificar capas globales.")


def _assert_elemento(db, user, elemento_id: int):
    row = db.execute(text("""SELECT ca.tabla_db FROM catastro.elementos_adicionales ea
                             JOIN catastro.capas_adicionales ca ON ea.capa_id = ca.id WHERE ea.id = :id"""),
                     {"id": elemento_id}).first()
    if row is None:
        raise HTTPException(status_code=404, detail="Elemento no encontrado")
    _assert_capa(db, user, row[0], escritura=True)
from app.core.ortofoto_service import procesar_ortofoto_background, PROGRESS_STORE
from app.core.catalogacion_service import run_catalogacion_masiva
from app.core.logger import log_audit
import threading
import json
from app.services.shapefile_service import procesar_shapefile, analizar_shapefile, confirmar_importacion_shapefile, reconstruir_topologia_predio

from app.core.file_utils import check_path_exists, get_gdal_path, is_s3_path

base_orto_dir = os.getenv("DIR_ORTOFOTOS_ORIGINALES", r"C:\LNCZ\proyecto-catastro-2026\Ortofotos")
UPLOAD_TEMP_DIR = os.path.join(os.getcwd(), "Temp") if is_s3_path(base_orto_dir) else os.path.join(base_orto_dir, "Temp")
os.makedirs(UPLOAD_TEMP_DIR, exist_ok=True)

router = APIRouter(prefix="/gis", tags=["GIS / Datos Espaciales"])

@router.get("/seleccionar-archivo")
def seleccionar_archivo():
    """
    Función deprecada por motivos de seguridad en servidores web.
    Utilice la carga de archivos drag-and-drop o selección estándar HTTP.
    """
    raise HTTPException(status_code=400, detail="El selector local ha sido deprecado por seguridad. Utilice la carga web estándar.")

from typing import Optional

@router.get("/sectores")
def get_sectores_disponibles(
    empresa_id: Optional[int] = None,
    proyecto_id: Optional[int] = None,
    db: Session = Depends(get_db),
    current_user: Any = Depends(get_current_user)
):
    """
    Obtener lista de sectores únicos registrados en los predios de la base de datos.
    """
    try:
        effective_emp = empresa_efectiva(current_user, empresa_id, requerida=False)
        sql = """
            SELECT DISTINCT TRIM(sector) as sec
            FROM catastro.predio 
            WHERE sector IS NOT NULL AND TRIM(sector) != ''
        """
        params = {}
        if effective_emp is not None:
            sql += " AND empresa_id = :empresa_id"
            params["empresa_id"] = effective_emp
        if proyecto_id:
            sql += " AND proyecto_id = :proyecto_id"
            params["proyecto_id"] = proyecto_id
            
        sql += " ORDER BY sec ASC"
        
        result = db.execute(text(sql), params).fetchall()
        sectores = [row[0] for row in result if row[0] and str(row[0]).strip()]
        return sectores
    except Exception as e:
        logging.error(f"Error obteniendo sectores: {e}")
        return []

@router.get("/predios")
async def get_predios_geojson(
    fecha_inicio: Optional[str] = None,
    fecha_fin: Optional[str] = None,
    fecha_historica: Optional[str] = None,
    empresa_id: Optional[int] = None,
    proyecto_id: Optional[int] = None,
    db: Session = Depends(get_db), 
    current_user: Any = Depends(get_current_user)
):
    """
    Obtener todos los predios en formato GeoJSON FeatureCollection para el visor del mapa (Direct JSON Streaming).
    """
    query = text("""
        SELECT json_build_object(
            'type', 'FeatureCollection',
            'features', COALESCE(json_agg(
                json_build_object(
                    'type', 'Feature',
                    'id', id,
                    'geometry', ST_AsGeoJSON(ST_Transform(geom, 4326))::json,
                    'properties', json_build_object(
                        'cod_catastral', cod_catastral,
                        'id', id,
                        'posesionario_id', posesionario_id,
                        'empresa_id', empresa_id,
                        'area_ha', area_ha,
                        'cedula', cedula,
                        'nombre_posesionario', nombre_posesionario,
                        'estado', estado,
                        'fecha_creacion', fecha_creacion,
                        'fecha_baja', fecha_baja,
                        'predio_padre_id', predio_padre_id,
                        'proyecto_id', proyecto_id,
                        'sector', sector,
                        'parroquia', parroquia,
                        'codigo_carta', codigo_carta,
                        'nombre_carta', nombre_carta,
                        'cuadricula_carta', cuadricula_carta,
                        'nombre_predio', nombre_predio,
                        'texto_interno', texto_interno,
                        'textos_internos_json', textos_internos_json
                    )
                )
            ), '[]'::json)
        )::text
        FROM catastro.v_predio_completo
        WHERE (CAST(:empresa_id AS INTEGER) IS NULL OR empresa_id = :empresa_id)
        AND (CAST(:proyecto_id AS INTEGER) IS NULL OR proyecto_id = :proyecto_id OR proyecto_id IS NULL)
        {0}
        {1}
        {2};
    """.format(
        "AND fecha_creacion >= :fecha_inicio" if fecha_inicio else "",
        "AND fecha_creacion <= :fecha_fin" if fecha_fin else "",
        "AND fecha_creacion <= :fecha_historica AND (fecha_baja IS NULL OR fecha_baja > :fecha_historica)" if fecha_historica else "AND (fecha_baja IS NULL OR fecha_baja > CURRENT_TIMESTAMP) AND (fecha_creacion IS NULL OR fecha_creacion < CURRENT_DATE + INTERVAL '1 day')"
    ))
    try:
        role_name = current_user.rol.nombre if (hasattr(current_user, 'rol') and current_user.rol) else getattr(current_user, 'role', '')
        if role_name and role_name.lower() in ["superadmin", "superadministrador"]:
            target_empresa_id = empresa_id
        else:
            target_empresa_id = current_user.id_empresa
            
        params = {"empresa_id": target_empresa_id, "proyecto_id": proyecto_id}
        if fecha_inicio: params["fecha_inicio"] = fecha_inicio
        if fecha_fin: params["fecha_fin"] = fecha_fin
        if fecha_historica: params["fecha_historica"] = fecha_historica
        
        result = db.execute(query, params).scalar()
        return Response(content=result or '{"type": "FeatureCollection", "features": []}', media_type="application/json")
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Error al obtener datos espaciales de predios: {str(e)}"
        )

@router.post("/posesionarios", response_model=schemas.Posesionario, status_code=status.HTTP_201_CREATED, dependencies=[Depends(require_permiso("editar_predio"))])
async def create_posesionario(pos: schemas.PosesionarioBase, db: Session = Depends(get_db), current_user: Any = Depends(get_current_user)):
    """
    Crear un nuevo posesionario. Si la cédula ya existe, devuelve el existente.
    Si no tiene cédula, busca por nombre o crea uno nuevo sin cédula.
    """
    cedula_clean = pos.cedula.strip() if pos.cedula and pos.cedula.strip() else None
    nombre_clean = pos.nombre.strip() if pos.nombre else ""
    
    if cedula_clean:
        query_check = text("SELECT id, cedula, nombre FROM catastro.posesionario WHERE cedula = :cedula")
        existing = db.execute(query_check, {"cedula": cedula_clean}).mappings().first()
        if existing:
            return dict(existing)
    elif nombre_clean:
        query_check_nom = text("SELECT id, cedula, nombre FROM catastro.posesionario WHERE LOWER(TRIM(nombre)) = LOWER(TRIM(:nombre)) LIMIT 1")
        existing = db.execute(query_check_nom, {"nombre": nombre_clean}).mappings().first()
        if existing:
            return dict(existing)
        
    query = text("""
        INSERT INTO catastro.posesionario (cedula, nombre, empresa_id) 
        VALUES (:cedula, :nombre, :empresa_id) RETURNING id, cedula, nombre;
    """)
    try:
        emp_id = getattr(current_user, 'id_empresa', None)
        result = db.execute(query, {
            "cedula": cedula_clean,
            "nombre": nombre_clean,
            "empresa_id": emp_id
        }).mappings().first()
        db.commit()
        return dict(result)
    except Exception as e:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(e))

@router.get("/posesionarios")
async def listar_posesionarios(
    empresa_id: Optional[int] = None,
    q: Optional[str] = None,
    db: Session = Depends(get_db), 
    current_user: Any = Depends(get_current_user)
):
    """
    Listar posesionarios para caché y autocompletado en la aplicación móvil y geoportal.
    """
    target_emp_id = empresa_id if es_superadmin(current_user) else _emp_filtro(current_user)
    sql = "SELECT id, cedula, nombre FROM catastro.posesionario WHERE 1=1"
    params = {}
    if target_emp_id:
        sql += " AND (empresa_id = :emp_id OR empresa_id IS NULL)"
        params["emp_id"] = target_emp_id
    if q and q.strip():
        sql += " AND (cedula ILIKE :q OR nombre ILIKE :q)"
        params["q"] = f"%{q.strip()}%"
    sql += " ORDER BY nombre ASC LIMIT 2000"
    
    rows = db.execute(text(sql), params).mappings().all()
    return [dict(r) for r in rows]

@router.get("/posesionarios/buscar/{cedula}")
async def buscar_posesionario(cedula: str, db: Session = Depends(get_db), current_user: Any = Depends(get_current_user)):
    """
    Buscar un posesionario por su cédula para autocompletar formularios.
    """
    query = text("""SELECT id, cedula, nombre FROM catastro.posesionario WHERE cedula = :cedula
                     AND (CAST(:emp AS INTEGER) IS NULL OR empresa_id = :emp OR empresa_id IS NULL)""")
    result = db.execute(query, {"cedula": cedula, "emp": _emp_filtro(current_user)}).mappings().first()
    if not result:
        raise HTTPException(status_code=404, detail="Posesionario no encontrado")
    return dict(result)

@router.get("/codigos/buscar/{codigo}", response_model=schemas.CodigoCatastral)
async def buscar_codigo(codigo: str, db: Session = Depends(get_db), current_user: Any = Depends(get_current_user)):
    """
    Buscar información de un código catastral para autocompletar formularios.
    """
    query = text("""
        SELECT p.cod_catastral as codigo, p.posesionario_id, po.cedula as cedula_posesionario, po.nombre as nombre_posesionario
        FROM catastro.predio p
        LEFT JOIN catastro.posesionario po ON p.posesionario_id = po.id
        WHERE p.cod_catastral = :codigo
          AND (CAST(:emp AS INTEGER) IS NULL OR p.empresa_id = :emp)
    """)
    result = db.execute(query, {"codigo": codigo, "emp": _emp_filtro(current_user)}).mappings().first()
    if not result:
        raise HTTPException(status_code=404, detail="Código Catastral no encontrado")
    return dict(result)

def _generar_vertices_y_linderos(db: Session, predio_id: int, colindantes: Optional[List[str]] = None, rumbos: Optional[List[str]] = None):
    # Generar topología ordenada con P01 al norte, sentido horario y rumbos calculados
    reconstruir_topologia_predio(db, predio_id, colindantes, rumbos)


from pydantic import BaseModel
from typing import Optional

class ConflictCheckRequest(BaseModel):
    cod_catastral: Optional[str] = None
    geojson: Optional[dict] = None
    es_utm: Optional[bool] = True
    empresa_id: Optional[int] = None

@router.post("/predios/verificar-conflicto")
async def check_predio_conflict(req: ConflictCheckRequest, db: Session = Depends(get_db), current_user: Any = Depends(get_current_user)):
    """
    Verifica si existe un predio con el mismo código catastral en la base central.
    """
    resultado = {
        "conflicto": False,
        "tipo": None,
        "predio_existente": None
    }

    if req.cod_catastral and req.cod_catastral.strip():
        cod = req.cod_catastral.strip()
        existente = db.execute(text("""
            SELECT p.id, p.cod_catastral, p.area_ha, p.creador_nombre, p.fecha_creacion,
                   pos.nombre as posesionario_nombre
            FROM catastro.predio p
            LEFT JOIN catastro.posesionario pos ON p.posesionario_id = pos.id
            WHERE p.cod_catastral = :cod
              AND (p.fecha_baja IS NULL OR p.fecha_baja > CURRENT_TIMESTAMP)
            ORDER BY p.id DESC
            LIMIT 1
        """), {"cod": cod}).fetchone()

        if existente:
            resultado["conflicto"] = True
            resultado["tipo"] = "CODIGO_DUPLICADO"
            resultado["predio_existente"] = {
                "id": existente[0],
                "cod_catastral": existente[1],
                "area_ha": float(existente[2] or 0.0),
                "creador": existente[3] or "Sistema",
                "fecha": str(existente[4]) if existente[4] else None,
                "posesionario": existente[5] or "Sin Posesionario"
            }
            return resultado

    return resultado


class DetectarUbicacionRequest(BaseModel):
    geojson: Optional[dict] = None
    geom_text: Optional[str] = None
    lat: Optional[float] = None
    lng: Optional[float] = None
    x: Optional[float] = None
    y: Optional[float] = None
    es_utm: Optional[bool] = True
    empresa_id: Optional[int] = None

@router.post("/detectar-ubicacion")
@router.post("/predios/detectar-ubicacion")
async def detectar_ubicacion(req: DetectarUbicacionRequest, db: Session = Depends(get_db)):
    """
    Fase 2: Detección espacial automática por PostGIS.
    Determina Provincia (12), Cantón (06), Parroquia (50 Catarama, 51 Ricaurte, 52 Pijullo)
    y sugiere Sector para autocompletar la clave catastral de 19 dígitos.
    """
    import json
    pt_geom_sql = None
    params = {}

    if req.lat is not None and req.lng is not None:
        pt_geom_sql = "ST_Transform(ST_SetSRID(ST_Point(:lng, :lat), 4326), 32717)"
        params["lng"] = float(req.lng)
        params["lat"] = float(req.lat)
    elif req.x is not None and req.y is not None:
        pt_geom_sql = "ST_SetSRID(ST_Point(:x, :y), 32717)"
        params["x"] = float(req.x)
        params["y"] = float(req.y)
    elif req.geojson:
        params["geojson"] = json.dumps(req.geojson)
        if getattr(req, "es_utm", True):
            pt_geom_sql = "ST_Centroid(ST_SetSRID(ST_GeomFromGeoJSON(:geojson), 32717))"
        else:
            pt_geom_sql = "ST_Centroid(ST_Transform(ST_SetSRID(ST_GeomFromGeoJSON(:geojson), 4326), 32717))"
    elif req.geom_text and req.geom_text.strip():
        # Intentar extraer primer par de coordenadas
        lines = [line.strip() for line in req.geom_text.strip().splitlines() if line.strip()]
        for line in lines:
            parts = [p for p in re.split(r'[\s,;]+', line) if p]
            if len(parts) >= 2:
                try:
                    c0, c1 = float(parts[0]), float(parts[1])
                    if abs(c0) <= 180 and abs(c1) <= 90:
                        pt_geom_sql = "ST_Transform(ST_SetSRID(ST_Point(:c0, :c1), 4326), 32717)"
                    else:
                        pt_geom_sql = "ST_SetSRID(ST_Point(:c0, :c1), 32717)"
                    params["c0"] = c0
                    params["c1"] = c1
                    break
                except ValueError:
                    continue

    if not pt_geom_sql:
        # Fallback predeterminado a Catarama Urdaneta
        return {
            "cod_provincia": "12",
            "provincia": "LOS RÍOS",
            "cod_canton": "06",
            "canton": "URDANETA",
            "cod_parroquia": "50",
            "parroquia": "CATARAMA",
            "id_provincia": 12,
            "id_canton": 127,
            "id_ciudad": 807,
            "sector": None,
            "cod_sector": "01",
            "prefijo_clave": "120650"
        }

    # 1. Consulta territorial: Verificar si la coordenada está dentro del cantón Urdaneta (1206)
    sql_check_canton = text(f"""
        SELECT 
            ST_Intersects({pt_geom_sql}, geom) as dentro_canton,
            round(CAST(ST_Distance({pt_geom_sql}, geom) AS numeric), 1) as dist_canton_m
        FROM catastro.cantones
        WHERE codigo_dpa = '1206'
        LIMIT 1;
    """)
    canton_check = db.execute(sql_check_canton, params).fetchone()
    dentro_urdaneta = bool(canton_check and canton_check[0])
    dist_m = float(canton_check[1]) if (canton_check and canton_check[1] is not None) else 0.0

    if not dentro_urdaneta and dist_m > 30.0:
        return {
            "fuera_de_urdaneta": True,
            "fuera_de_rango": True,
            "distancia_metros": dist_m,
            "mensaje": f"⚠️ Coordenada Fuera de Rango: La ubicación se encuentra fuera de los límites territoriales del cantón Urdaneta ({dist_m:.0f}m fuera de la frontera cantonal).",
            "cod_provincia": "12",
            "provincia": "LOS RÍOS",
            "cod_canton": "06",
            "canton": "URDANETA",
            "cod_parroquia": None,
            "parroquia": None,
            "id_provincia": 12,
            "id_canton": 127,
            "id_ciudad": None,
            "sector": None,
            "cod_sector": None,
            "prefijo_clave": None
        }

    # Consulta espacial con las 3 parroquias de Urdaneta (120650, 120651, 120652)
    sql_parr = text(f"""
        SELECT 
            c.id as id_ciudad,
            UPPER(c.nombre) as parroquia,
            c.codigo_dpa,
            RIGHT(c.codigo_dpa, 2) as cod_parroquia
        FROM catastro.ciudades c
        WHERE c.codigo_dpa LIKE '1206%'
        ORDER BY 
            CASE WHEN ST_Intersects({pt_geom_sql}, c.geom) THEN 0 ELSE 1 END,
            ST_Distance({pt_geom_sql}, c.geom) ASC
        LIMIT 1;
    """)
    parr_row = db.execute(sql_parr, params).fetchone()

    id_ciudad = getattr(parr_row, "id_ciudad", 807) if parr_row else 807
    parroquia_nom = getattr(parr_row, "parroquia", "CATARAMA") if parr_row else "CATARAMA"
    cod_parroquia = getattr(parr_row, "cod_parroquia", "50") if parr_row else "50"

    # Consulta para sugerir sector de predios cercanos
    sector_sugerido = None
    try:
        sql_sec = text(f"""
            SELECT sector, round(CAST(ST_Distance({pt_geom_sql}, geom) AS numeric), 1) as dist_m
            FROM catastro.predio
            WHERE sector IS NOT NULL AND TRIM(sector) <> '' AND TRIM(UPPER(sector)) <> 'RURAL' AND geom IS NOT NULL
            ORDER BY ST_Distance({pt_geom_sql}, geom) ASC
            LIMIT 1;
        """)
        sec_row = db.execute(sql_sec, params).fetchone()
        if sec_row and sec_row[1] is not None and float(sec_row[1]) <= 800.0:
            sector_sugerido = str(sec_row[0]).strip().upper()
    except Exception as e:
        pass

    return {
        "cod_provincia": "12",
        "provincia": "LOS RÍOS",
        "cod_canton": "06",
        "canton": "URDANETA",
        "cod_parroquia": cod_parroquia,
        "parroquia": parroquia_nom,
        "id_provincia": 12,
        "id_canton": 127,
        "id_ciudad": id_ciudad,
        "sector": sector_sugerido,
        "cod_sector": "01",
        "prefijo_clave": f"1206{cod_parroquia}"
    }


@router.post("/predios", status_code=status.HTTP_201_CREATED, dependencies=[Depends(require_permiso("crear_predio"))])
async def create_predio(predio: schemas.PredioCreate, db: Session = Depends(get_db), current_user: Any = Depends(get_current_user)):
    """
    Crear un nuevo predio ingresando la geometría en formato GeoJSON.
    """
    import json

    # Multiempresa: solo el Superadministrador puede elegir la empresa
    if not es_superadmin(current_user):
        predio.empresa_id = empresa_efectiva(current_user, None)

    # Idempotencia de la sincronización offline: no duplicar si ya llegó
    offline_id = (predio.offline_id or "").strip()[:64] or None
    if offline_id:
        db.execute(text("""CREATE TABLE IF NOT EXISTS catastro.predio_offline_sync (
            offline_id VARCHAR(64) PRIMARY KEY, predio_id INTEGER, fecha TIMESTAMP DEFAULT CURRENT_TIMESTAMP)"""))
        db.commit()
        prev = db.execute(text("SELECT predio_id FROM catastro.predio_offline_sync WHERE offline_id = :o"), {"o": offline_id}).first()
        if prev:
            raise HTTPException(status_code=409, detail={"message": "duplicado: el predio ya fue sincronizado", "id": prev[0], "duplicado": True})
    
    # Validación: prevenir códigos dummy fuera de rango (ej. 1206509999999999999)
    if predio.cod_catastral:
        clean_cod = str(predio.cod_catastral).strip()
        if "999999" in clean_cod or clean_cod.endswith("9999999999999") or clean_cod.startswith("1206509999") or clean_cod.startswith("1206519999") or clean_cod.startswith("1206529999"):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"⚠️ Coordenada Fuera de Rango: El predio con clave {clean_cod} está fuera de los límites territoriales de Urdaneta."
            )
            
    # Validación territorial espacial: El predio debe estar dentro de los límites del cantón Urdaneta (1206)
    if predio.geom_geojson:
        import json
        geom_json_str = json.dumps(predio.geom_geojson)
        srid = 32717 if getattr(predio, 'es_utm', True) else 4326
        sql_in_canton = text(f"""
            SELECT ST_Intersects(
                ST_Transform(ST_SetSRID(ST_GeomFromGeoJSON(:geom_json), {srid}), 32717),
                geom
            ) as intersecta
            FROM catastro.cantones
            WHERE codigo_dpa = '1206'
            LIMIT 1;
        """)
        try:
            with db.begin_nested():
                chk = db.execute(sql_in_canton, {"geom_json": geom_json_str}).fetchone()
            if chk and not chk[0]:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="⚠️ Coordenada Fuera de Rango: El predio contiene coordenadas fuera de los límites territoriales del cantón Urdaneta. No se puede registrar este predio."
                )
        except HTTPException:
            raise
        except Exception as e_chk:
            logging.warning(f"Validación territorial omitida por esquema/BD: {e_chk}")
    
    # Lógica de reordenamiento de polígono (P01 Nor-Oeste y sentido horario)
    if predio.geom_geojson and predio.geom_geojson.get("type") == "Polygon":
        coords = predio.geom_geojson.get("coordinates", [[]])[0]
        if len(coords) > 2:
            # Eliminar último punto si es igual al primero
            if coords[0] == coords[-1]:
                coords.pop()

            # 1. Asegurar sentido horario (área signada > 0 es antihorario)
            def signed_area(pts):
                pts_c = pts + [pts[0]]
                return sum(pts_c[i][0] * pts_c[i+1][1] - pts_c[i+1][0] * pts_c[i][1] for i in range(len(pts_c)-1)) / 2.0

            if signed_area(coords) > 0:
                coords.reverse()

            # 2. Vértice Nor-Oeste (NW): maximiza normY - normX
            min_x = min(c[0] for c in coords)
            max_x = max(c[0] for c in coords)
            min_y = min(c[1] for c in coords)
            max_y = max(c[1] for c in coords)
            span_x = (max_x - min_x) if (max_x - min_x) > 1e-6 else 1.0
            span_y = (max_y - min_y) if (max_y - min_y) > 1e-6 else 1.0

            best_idx = 0
            best_score = -float('inf')
            for idx, (x, y) in enumerate(coords):
                norm_x = (x - min_x) / span_x
                norm_y = (y - min_y) / span_y
                score = norm_y - norm_x
                if score > best_score + 1e-5:
                    best_score = score
                    best_idx = idx
                elif abs(score - best_score) <= 1e-5:
                    cur_x, cur_y = coords[best_idx]
                    if y > cur_y or (abs(y - cur_y) <= 1e-5 and x < cur_x):
                        best_idx = idx

            new_coords = coords[best_idx:] + coords[:best_idx]
            new_coords.append(new_coords[0]) # Cerrar
            predio.geom_geojson["coordinates"][0] = new_coords

    # Si llega una Polilínea (LineString), la cerramos y convertimos a Polígono
    if predio.geom_geojson.get("type") == "LineString":
        coords = predio.geom_geojson.get("coordinates", [])
        if coords and len(coords) > 2:
            if coords[0] != coords[-1]:
                coords.append(coords[0]) # Cerrar
            # Transformar a Polígono
            predio.geom_geojson = {
                "type": "Polygon",
                "coordinates": [coords]
            }

    geojson_str = json.dumps(predio.geom_geojson)
    
    geom_sql = "ST_Transform(ST_SetSRID(ST_GeomFromGeoJSON(:geojson), 4326), 32717)"
    if predio.es_utm:
        geom_sql = "ST_SetSRID(ST_GeomFromGeoJSON(:geojson), 32717)"
        
    # Obtener la empresa dinámicamente desde la base de datos
    empresa_to_use = predio.empresa_id
    if empresa_to_use:
        emp_exists = db.execute(text("SELECT id FROM catastro.empresa WHERE id = :id"), {"id": empresa_to_use}).fetchone()
        if not emp_exists:
            empresa_to_use = None
    if not empresa_to_use:
        user_emp = getattr(current_user, 'id_empresa', None)
        if user_emp:
            emp_exists = db.execute(text("SELECT id FROM catastro.empresa WHERE id = :id"), {"id": user_emp}).fetchone()
            if emp_exists:
                empresa_to_use = user_emp
    if not empresa_to_use:
        first_emp = db.execute(text("SELECT id FROM catastro.empresa ORDER BY id ASC LIMIT 1")).fetchone()
        if first_emp:
            empresa_to_use = first_emp[0]
    
    user_id = None
    if hasattr(current_user, 'id_usuario'):
        user_id = current_user.id_usuario
    elif hasattr(current_user, 'id'):
        user_id = current_user.id
    elif isinstance(current_user, dict):
        user_id = current_user.get('id_usuario') or current_user.get('id')
    
    query_codigo = text("""
        INSERT INTO catastro.codigo_catastral (codigo, posesionario_id, empresa_id, activo)
        VALUES (:codigo, :posesionario_id, :empresa_id, true)
        ON CONFLICT (codigo) DO UPDATE SET posesionario_id = COALESCE(EXCLUDED.posesionario_id, catastro.codigo_catastral.posesionario_id);
    """)
    db.execute(query_codigo, {"codigo": predio.cod_catastral, "posesionario_id": predio.posesionario_id, "empresa_id": empresa_to_use})

    geom_4326_sql = "ST_SetSRID(ST_GeomFromGeoJSON(:geojson), 4326)"
    if predio.es_utm:
        geom_4326_sql = "ST_Transform(ST_SetSRID(ST_GeomFromGeoJSON(:geojson), 32717), 4326)"
        
    cod_prov = predio.cod_catastral[0:2] if predio.cod_catastral else None
    cod_cant = predio.cod_catastral[0:4] if predio.cod_catastral else None
    cod_parr = predio.cod_catastral[0:6] if predio.cod_catastral else None

    query_dpa = text("""
        SELECT 
          (SELECT id FROM catastro.provincias WHERE codigo_dpa = :cod_prov LIMIT 1) as id_provincia,
          (SELECT id FROM catastro.cantones WHERE codigo_dpa = :cod_cant LIMIT 1) as id_canton,
          (SELECT id FROM catastro.ciudades WHERE codigo_dpa = :cod_parr LIMIT 1) as id_ciudad
    """)
    dpa_res = db.execute(query_dpa, {"cod_prov": cod_prov, "cod_cant": cod_cant, "cod_parr": cod_parr}).fetchone()
    id_prov = getattr(dpa_res, "id_provincia", None) if dpa_res else None
    id_cant = getattr(dpa_res, "id_canton", None) if dpa_res else None
    id_ciud = getattr(dpa_res, "id_ciudad", None) if dpa_res else None
    parroquia_final = predio.parroquia.strip().upper() if getattr(predio, 'parroquia', None) else None
    if not id_ciud and parroquia_final:
        ciud_match = db.execute(text("SELECT id FROM catastro.ciudades WHERE UPPER(nombre) = UPPER(:nom) LIMIT 1"), {"nom": parroquia_final}).fetchone()
        if ciud_match:
            id_ciud = ciud_match[0]

    # Fase 2: Detección espacial automática si aún falta id_ciudad o parroquia
    if not id_ciud or not parroquia_final:
        try:
            with db.begin_nested():
                auto_ciud = db.execute(text(f"""
                    SELECT c.id, UPPER(c.nombre), RIGHT(c.codigo_dpa, 2)
                    FROM catastro.ciudades c
                    WHERE c.codigo_dpa LIKE '1206%'
                    ORDER BY 
                        CASE WHEN ST_Intersects({geom_sql}, c.geom) THEN 0 ELSE 1 END,
                        ST_Distance({geom_sql}, c.geom) ASC
                    LIMIT 1;
                """), {"geojson": geojson_str}).fetchone()
            if auto_ciud:
                id_ciud = auto_ciud[0]
                if not parroquia_final:
                    parroquia_final = auto_ciud[1]
                if not id_prov:
                    id_prov = 12
                if not id_cant:
                    id_cant = 127
        except Exception as e:
            logging.warning(f"Error en detección espacial de parroquia: {e}")

    is_brig = getattr(current_user, 'is_brigadista', False) or getattr(current_user, 'role', '') == 'brigadista'
    tipo_creador = 'BRIGADISTA' if is_brig else 'REGISTRADO'
    op_id = getattr(current_user, 'operador_temporal_id', None)
    creador_nom = getattr(current_user, 'nombre', None) or getattr(current_user, 'username', 'Desconocido')
    if is_brig and not str(creador_nom).endswith('(Brigadista)'):
        creador_nom = f"{creador_nom} (Brigadista)"

    query = text(f"""
        INSERT INTO catastro.predio (posesionario_id, cod_catastral, geom, area_ha, empresa_id, proyecto_id, id_provincia, id_canton, id_ciudad, creado_por, operador_temporal_id, tipo_creador, creador_nombre, sector, parroquia, nombre_predio, texto_interno, textos_internos_json)
        VALUES (:posesionario_id, :cod_catastral, {geom_sql}, ST_Area({geom_sql}) / 10000.0, :empresa_id, :proyecto_id, :id_provincia, :id_canton, :id_ciudad, :creado_por, :op_id, :tipo_creador, :creador_nom, :sector, :parroquia, :nombre_predio, :texto_interno, CAST(:textos_internos_json AS JSONB))
        RETURNING id;
    """)
    try:
        txts_json_str = json.dumps(predio.textos_internos_json, ensure_ascii=False) if getattr(predio, 'textos_internos_json', None) is not None else "[]"
        result = db.execute(query, {
            "posesionario_id": predio.posesionario_id,
            "cod_catastral": predio.cod_catastral,
            "geojson": geojson_str,
            "empresa_id": empresa_to_use,
            "proyecto_id": predio.proyecto_id,
            "id_provincia": id_prov,
            "id_canton": id_cant,
            "id_ciudad": id_ciud,
            "creado_por": user_id,
            "op_id": op_id,
            "tipo_creador": tipo_creador,
            "creador_nom": creador_nom,
            "sector": predio.sector.strip().upper() if predio.sector else None,
            "parroquia": parroquia_final,
            "nombre_predio": predio.nombre_predio.strip() if getattr(predio, 'nombre_predio', None) else None,
            "texto_interno": getattr(predio, 'texto_interno', None),
            "textos_internos_json": txts_json_str
        })
        new_id = result.scalar()
        
        # Generar linderos y vértices automáticamente
        _generar_vertices_y_linderos(db, new_id, predio.colindantes, predio.rumbos)

        if offline_id:
            db.execute(text("INSERT INTO catastro.predio_offline_sync (offline_id, predio_id) VALUES (:o, :p) ON CONFLICT DO NOTHING"),
                       {"o": offline_id, "p": new_id})
        
        db.commit()
        desc_predio = f"con código catastral {predio.cod_catastral}" if predio.cod_catastral else f"{new_id}"
        user_nom = getattr(current_user, 'username', None) or (current_user.get('username') if isinstance(current_user, dict) else 'Usuario')
        user_uid = getattr(current_user, 'id_usuario', None) or (current_user.get('id_usuario') if isinstance(current_user, dict) else None)
        log_audit(db, "INFO", "PREDIO_CREATED", f"Predio {desc_predio} creado por {user_nom}", user_uid)
        return {"message": "Predio creado exitosamente", "id": new_id}
    except Exception as e:
        db.rollback()
        raise HTTPException(status_code=400, detail=f"Error al crear predio: {str(e)}")

@router.put("/predios/{id}", dependencies=[Depends(require_permiso("editar_predio"))])
async def update_predio(id: int, predio: schemas.PredioUpdate, db: Session = Depends(get_db), current_user: Any = Depends(get_current_user)):
    """
    Actualizar un predio. Si se envía geometría, se actualiza, lo que dispara los triggers para regenerar linderos.
    """
    import json

    assert_predio_access(db, current_user, id)
    if not es_superadmin(current_user):
        # No se permite mover un predio a otra empresa
        predio.empresa_id = None
    
    updates = []
    params = {"id": id}
    
    if predio.posesionario_id is not None:
        updates.append("posesionario_id = :posesionario_id")
        params["posesionario_id"] = predio.posesionario_id
        
    if predio.cod_catastral is not None:
        clean_cod = str(predio.cod_catastral).strip()
        if "999999" in clean_cod or clean_cod.endswith("9999999999999") or clean_cod.startswith("1206509999") or clean_cod.startswith("1206519999") or clean_cod.startswith("1206529999"):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"El predio con código {clean_cod} está fuera del rango territorial o zona catastral válida. No se permite actualizar a este código."
            )
        updates.append("cod_catastral = :cod_catastral")
        params["cod_catastral"] = predio.cod_catastral
        
        # Asegurar que exista en codigo_catastral y sincronizar posesionario_id
        query_codigo = text("""
            INSERT INTO catastro.codigo_catastral (codigo, posesionario_id, activo, empresa_id)
            VALUES (:cod_catastral, :posesionario_id, true, :empresa_id)
            ON CONFLICT (codigo) DO UPDATE SET 
                posesionario_id = COALESCE(EXCLUDED.posesionario_id, catastro.codigo_catastral.posesionario_id);
        """)
        emp_to_use = predio.empresa_id
        if emp_to_use:
            emp_exists = db.execute(text("SELECT id FROM catastro.empresa WHERE id = :id"), {"id": emp_to_use}).fetchone()
            if not emp_exists:
                emp_to_use = None
        if not emp_to_use:
            user_emp = getattr(current_user, 'id_empresa', None)
            if user_emp:
                emp_exists = db.execute(text("SELECT id FROM catastro.empresa WHERE id = :id"), {"id": user_emp}).fetchone()
                if emp_exists:
                    emp_to_use = user_emp
        if not emp_to_use:
            first_emp = db.execute(text("SELECT id FROM catastro.empresa ORDER BY id ASC LIMIT 1")).fetchone()
            if first_emp:
                emp_to_use = first_emp[0]
        db.execute(query_codigo, {"cod_catastral": predio.cod_catastral, "posesionario_id": predio.posesionario_id, "empresa_id": emp_to_use})
        
        # Sincronizar DPA cuando cambia el código catastral
        cod_prov = predio.cod_catastral[0:2] if len(predio.cod_catastral) >= 2 else None
        cod_cant = predio.cod_catastral[0:4] if len(predio.cod_catastral) >= 4 else None
        cod_parr = predio.cod_catastral[0:6] if len(predio.cod_catastral) >= 6 else None
        if cod_parr:
            dpa_res = db.execute(text("""
                SELECT 
                  (SELECT id FROM catastro.provincias WHERE codigo_dpa = :cod_prov LIMIT 1) as id_provincia,
                  (SELECT id FROM catastro.cantones WHERE codigo_dpa = :cod_cant LIMIT 1) as id_canton,
                  (SELECT id FROM catastro.ciudades WHERE codigo_dpa = :cod_parr LIMIT 1) as id_ciudad
            """), {"cod_prov": cod_prov, "cod_cant": cod_cant, "cod_parr": cod_parr}).fetchone()
            if dpa_res and dpa_res.id_ciudad:
                updates.append("id_provincia = :id_provincia")
                updates.append("id_canton = :id_canton")
                updates.append("id_ciudad = :id_ciudad")
                params["id_provincia"] = getattr(dpa_res, "id_provincia", None)
                params["id_canton"] = getattr(dpa_res, "id_canton", None)
                params["id_ciudad"] = getattr(dpa_res, "id_ciudad", None)
        
    if predio.empresa_id is not None:
        updates.append("empresa_id = :empresa_id")
        params["empresa_id"] = predio.empresa_id

    if predio.proyecto_id is not None:
        updates.append("proyecto_id = :proyecto_id")
        params["proyecto_id"] = predio.proyecto_id

    if predio.fecha_adjudicacion is not None:
        updates.append("fecha_adjudicacion = :fecha_adjudicacion")
        params["fecha_adjudicacion"] = predio.fecha_adjudicacion

    if predio.numero_tramite is not None:
        updates.append("numero_tramite = :numero_tramite")
        params["numero_tramite"] = predio.numero_tramite

    if predio.institucion is not None:
        updates.append("institucion = :institucion")
        params["institucion"] = predio.institucion
        
    if predio.estado is not None:
        updates.append("estado = :estado")
        params["estado"] = predio.estado
        
    fields_set = getattr(predio, 'model_fields_set', None) or getattr(predio, '__fields_set__', set())
    if "sector" in fields_set or predio.sector is not None:
        updates.append("sector = :sector")
        params["sector"] = predio.sector.strip().upper() if (predio.sector and predio.sector.strip()) else None
        
    if "parroquia" in fields_set or predio.parroquia is not None:
        updates.append("parroquia = :parroquia")
        params["parroquia"] = predio.parroquia.strip().upper() if (predio.parroquia and predio.parroquia.strip()) else None

    if "nombre_predio" in fields_set or getattr(predio, 'nombre_predio', None) is not None:
        updates.append("nombre_predio = :nombre_predio")
        params["nombre_predio"] = predio.nombre_predio.strip() if (predio.nombre_predio and predio.nombre_predio.strip()) else None

    if "texto_interno" in fields_set or getattr(predio, 'texto_interno', None) is not None:
        updates.append("texto_interno = :texto_interno")
        params["texto_interno"] = predio.texto_interno

    if "textos_internos_json" in fields_set or getattr(predio, 'textos_internos_json', None) is not None:
        updates.append("textos_internos_json = CAST(:textos_internos_json AS JSONB)")
        params["textos_internos_json"] = json.dumps(predio.textos_internos_json or [], ensure_ascii=False)
        
    if predio.geom_geojson is not None:
        params["geojson"] = json.dumps(predio.geom_geojson)
        geom_sql = "ST_Transform(ST_SetSRID(ST_GeomFromGeoJSON(:geojson), 4326), 32717)"
        geom_4326_sql = "ST_SetSRID(ST_GeomFromGeoJSON(:geojson), 4326)"
        
        if getattr(predio, 'es_utm', False):
            geom_sql = "ST_SetSRID(ST_GeomFromGeoJSON(:geojson), 32717)"
            geom_4326_sql = "ST_Transform(ST_SetSRID(ST_GeomFromGeoJSON(:geojson), 32717), 4326)"
            
        updates.append(f"geom = {geom_sql}")
        updates.append(f"area_ha = ST_Area({geom_sql}) / 10000.0")

    # Deduplicar columnas para prevenir SyntaxError en PostgreSQL (multiple assignments to same column)
    unique_updates = []
    seen_cols = set()
    for u in updates:
        col = u.split("=")[0].strip()
        if col not in seen_cols:
            seen_cols.add(col)
            unique_updates.append(u)
    updates = unique_updates
        
    if not updates:
        return {"message": "No hay campos para actualizar"}

    user_nom = getattr(current_user, 'username', None) or (current_user.get('username') if isinstance(current_user, dict) else 'Usuario')
    user_uid = getattr(current_user, 'id_usuario', None) or getattr(current_user, 'id', None) or (current_user.get('id_usuario') if isinstance(current_user, dict) else None)

    updates.append("modificado_por = :mod_por")
    updates.append("fecha_modificacion = NOW()")
    params["mod_por"] = user_uid

    query = text(f"""
        UPDATE catastro.predio
        SET {', '.join(updates)}
        WHERE id = :id
    """)
    
    try:
        if predio.geom_geojson is not None:
            db.execute(text("""
                INSERT INTO catastro.predio_historial (predio_id, area_ha, geom, modificado_por, observacion)
                SELECT id, area_ha, geom, :uid, 'Geometría previa a actualización manual'
                FROM catastro.predio
                WHERE id = :id AND geom IS NOT NULL
            """), {"uid": user_uid, "id": id})

        result = db.execute(query, params)
        if result.rowcount == 0:
            raise HTTPException(status_code=404, detail="Predio no encontrado")
            
        if predio.geom_geojson is not None or predio.colindantes is not None or predio.rumbos is not None:
            _generar_vertices_y_linderos(db, id, predio.colindantes, predio.rumbos)
            
        db.commit()
        cod_desc = predio.cod_catastral
        if not cod_desc:
            r = db.execute(text("SELECT cod_catastral FROM catastro.predio WHERE id = :id"), {"id": id}).fetchone()
            if r and r[0]:
                cod_desc = r[0]
        desc_predio = f"con código catastral {cod_desc}" if cod_desc else f"{id}"
        log_audit(db, "INFO", "PREDIO_UPDATED", f"Predio {desc_predio} actualizado por {user_nom}", user_uid)
        return {"message": "Predio actualizado exitosamente"}
    except Exception as e:
        db.rollback()
        raise HTTPException(status_code=400, detail=f"Error al actualizar predio: {str(e)}")

@router.delete("/predios/{id}", dependencies=[Depends(require_permiso("baja_predio"))])
async def delete_predio(id: int, db: Session = Depends(get_db), current_user: Any = Depends(get_current_user)):
    """
    Da de baja lógica un predio (Catastro 4D) preservando su historial y aislando por empresa (Anti-BOLA).
    """
    row = db.execute(text("""
        SELECT cod_catastral, empresa_id
        FROM catastro.predio
        WHERE id = :id
          AND (fecha_baja IS NULL OR fecha_baja > CURRENT_TIMESTAMP)
    """), {"id": id}).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Predio no encontrado")

    role_name = current_user.rol.nombre.lower() if (hasattr(current_user, 'rol') and current_user.rol) else ""
    if role_name not in ["superadmin", "superadministrador"]:
        user_emp = getattr(current_user, 'id_empresa', None)
        if user_emp is None or row.empresa_id != user_emp:
            raise HTTPException(status_code=403, detail="No tienes permisos para eliminar predios de otra empresa.")

    cod_desc = row[0] if (row and row[0]) else id
    desc_predio = f"con código catastral {cod_desc}" if (row and row[0]) else f"{id}"
    user_uid = getattr(current_user, 'id_usuario', None) or getattr(current_user, 'id', None) or (current_user.get('id_usuario') if isinstance(current_user, dict) else None)
    user_nom = getattr(current_user, 'username', None) or (current_user.get('username') if isinstance(current_user, dict) else 'Usuario')
    try:
        db.execute(text("""
            INSERT INTO catastro.predio_historial (predio_id, area_ha, geom, modificado_por, observacion)
            SELECT id, area_ha, geom, :uid, 'Baja lógica (eliminación) de predio'
            FROM catastro.predio
            WHERE id = :id AND geom IS NOT NULL
        """), {"uid": user_uid, "id": id})

        result = db.execute(text("""
            UPDATE catastro.predio
            SET fecha_baja = CURRENT_DATE,
                estado = 'Inactivo',
                modificado_por = :uid,
                fecha_modificacion = NOW()
            WHERE id = :id
              AND (fecha_baja IS NULL OR fecha_baja > CURRENT_TIMESTAMP)
        """), {"id": id, "uid": user_uid})
        if result.rowcount == 0:
            raise HTTPException(status_code=404, detail="Predio no encontrado")

        db.execute(text("""
            UPDATE catastro.vertice
            SET fecha_baja = CURRENT_DATE, estado = 'Inactivo'
            WHERE predio_id = :id
              AND (fecha_baja IS NULL OR fecha_baja > CURRENT_TIMESTAMP)
        """), {"id": id})
        db.execute(text("""
            UPDATE catastro.linea_lindero
            SET fecha_baja = CURRENT_DATE, estado = 'Inactivo'
            WHERE predio_id = :id
              AND (fecha_baja IS NULL OR fecha_baja > CURRENT_TIMESTAMP)
        """), {"id": id})

        db.commit()
        log_audit(db, "WARNING", "PREDIO_DELETED", f"Predio {desc_predio} dado de baja lógica por {user_nom}", user_uid)
        return {"message": "Predio dado de baja exitosamente"}
    except HTTPException:
        db.rollback()
        raise
    except Exception as e:
        db.rollback()
        raise HTTPException(status_code=400, detail=f"Error al eliminar predio: {str(e)}")

@router.get("/vertices")
async def get_vertices_geojson(
    fecha_historica: Optional[str] = None,
    empresa_id: Optional[int] = None,
    db: Session = Depends(get_db), 
    current_user: Any = Depends(get_current_user)
):
    """
    Obtener todos los vértices en formato GeoJSON FeatureCollection (Direct JSON Streaming).
    """
    query = text("""
        SELECT json_build_object(
            'type', 'FeatureCollection',
            'features', COALESCE(json_agg(
                json_build_object(
                    'type', 'Feature',
                    'id', id,
                    'geometry', ST_AsGeoJSON(ST_Transform(geom, 4326))::json,
                    'properties', json_build_object(
                        'id', id,
                        'predio_id', predio_id,
                        'codigo', codigo,
                        'coord_x', coord_x,
                        'coord_y', coord_y,
                        'cod_catastral', cod_catastral,
                        'estado', estado,
                        'fecha_creacion', fecha_creacion,
                        'fecha_baja', fecha_baja
                    )
                )
            ), '[]'::json)
        )::text
        FROM catastro.vertice
        WHERE (CAST(:empresa_id AS INTEGER) IS NULL OR empresa_id = :empresa_id)
        {0};
    """.format(
        "AND fecha_creacion <= :fecha_historica AND (fecha_baja IS NULL OR fecha_baja > :fecha_historica)" if fecha_historica else "AND (fecha_baja IS NULL OR fecha_baja > CURRENT_TIMESTAMP) AND (fecha_creacion IS NULL OR fecha_creacion < CURRENT_DATE + INTERVAL '1 day')"
    ))
    try:
        role_name = current_user.rol.nombre if (hasattr(current_user, 'rol') and current_user.rol) else getattr(current_user, 'role', '')
        if role_name and role_name.lower() in ["superadmin", "superadministrador"]:
            target_empresa_id = empresa_id
        else:
            target_empresa_id = current_user.id_empresa
            
        params = {"empresa_id": target_empresa_id}
        if fecha_historica: params["fecha_historica"] = fecha_historica
        result = db.execute(query, params).scalar()
        return Response(content=result or '{"type": "FeatureCollection", "features": []}', media_type="application/json")
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Error al obtener vértices: {str(e)}"
        )

@router.get("/lineas")
async def get_lineas_geojson(
    fecha_historica: Optional[str] = None,
    empresa_id: Optional[int] = None,
    db: Session = Depends(get_db), 
    current_user: Any = Depends(get_current_user)
):
    """
    Obtener todas las líneas de lindero en formato GeoJSON FeatureCollection (Direct JSON Streaming).
    """
    query = text("""
        SELECT json_build_object(
            'type', 'FeatureCollection',
            'features', COALESCE(json_agg(
                json_build_object(
                    'type', 'Feature',
                    'id', id,
                    'geometry', ST_AsGeoJSON(ST_Transform(geom, 4326))::json,
                    'properties', json_build_object(
                        'id', id,
                        'predio_id', predio_id,
                        'longitud', longitud,
                        'rumbo', rumbo,
                        'colindante', colindante,
                        'cod_catastral', cod_catastral,
                        'tramo', tramo,
                        'estado', estado,
                        'fecha_creacion', fecha_creacion,
                        'fecha_baja', fecha_baja
                    )
                )
            ), '[]'::json)
        )::text
        FROM catastro.linea_lindero
        WHERE (CAST(:empresa_id AS INTEGER) IS NULL OR empresa_id = :empresa_id)
        {0};
    """.format(
        "AND fecha_creacion <= :fecha_historica AND (fecha_baja IS NULL OR fecha_baja > :fecha_historica)" if fecha_historica else "AND (fecha_baja IS NULL OR fecha_baja > CURRENT_TIMESTAMP) AND (fecha_creacion IS NULL OR fecha_creacion < CURRENT_DATE + INTERVAL '1 day')"
    ))
    try:
        role_name = current_user.rol.nombre if (hasattr(current_user, 'rol') and current_user.rol) else getattr(current_user, 'role', '')
        if role_name and role_name.lower() in ["superadmin", "superadministrador"]:
            target_empresa_id = empresa_id
        else:
            target_empresa_id = current_user.id_empresa
            
        params = {"empresa_id": target_empresa_id}
        if fecha_historica: params["fecha_historica"] = fecha_historica
        result = db.execute(query, params).scalar()
        return Response(content=result or '{"type": "FeatureCollection", "features": []}', media_type="application/json")
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Error al obtener linderos: {str(e)}"
        )

def _reordenar_vertices_y_linderos_desde_izquierda(vertices_rows, linderos_rows):
    if not vertices_rows or len(vertices_rows) < 3:
        return vertices_rows, linderos_rows
    
    verts = [dict(v) for v in vertices_rows]
    lins = [dict(l) for l in linderos_rows]
    n = len(verts)
    
    # 1. Signed area
    signed_area = 0.0
    for i in range(n):
        x1, y1 = float(verts[i].get('coord_x') or 0), float(verts[i].get('coord_y') or 0)
        x2, y2 = float(verts[(i + 1) % n].get('coord_x') or 0), float(verts[(i + 1) % n].get('coord_y') or 0)
        signed_area += (x1 * y2 - x2 * y1)
    signed_area *= 0.5
    is_clockwise = signed_area < 0
    
    # 2. Vértice inicial P01: el más al Noroeste (norm_y - norm_x máximo) para consistencia con PostGIS
    xs = [float(v.get('coord_x') or 0) for v in verts]
    ys = [float(v.get('coord_y') or 0) for v in verts]
    min_x, max_x = min(xs), max(xs)
    min_y, max_y = min(ys), max(ys)
    dx = (max_x - min_x) or 1.0
    dy = (max_y - min_y) or 1.0

    leftmost_idx = 0
    best_nw_score = -float('inf')
    for i in range(n):
        norm_x = (xs[i] - min_x) / dx
        norm_y = (ys[i] - min_y) / dy
        nw_score = norm_y - norm_x
        if nw_score > best_nw_score:
            best_nw_score = nw_score
            leftmost_idx = i
            
    ordered_verts = []
    ordered_lins = []
    if is_clockwise:
        for i in range(n):
            idx = (leftmost_idx + i) % n
            ordered_verts.append(verts[idx])
            if idx < len(lins):
                ordered_lins.append(lins[idx])
    else:
        for i in range(n):
            idx = (leftmost_idx - i + n) % n
            ordered_verts.append(verts[idx])
            lin_idx = (idx - 1 + n) % n
            if lin_idx < len(lins):
                ordered_lins.append(lins[lin_idx])
                
    prefix = 'V' if (ordered_verts[0].get('codigo') or '').startswith('V') else 'P'
    for i, v in enumerate(ordered_verts):
        v['codigo'] = f"{prefix}{str(i+1).zfill(2)}"
        
    for i in range(len(ordered_lins)):
        curr_code = ordered_verts[i]['codigo']
        next_code = ordered_verts[(i+1)%n]['codigo']
        ordered_lins[i]['tramo'] = f"{curr_code} - {next_code}"
        
    return ordered_verts, ordered_lins

@router.get("/predios/detalle/{cod_catastral}", response_model=schemas.PredioDetalleEspacial)
async def get_predio_detalle_completo(cod_catastral: str, db: Session = Depends(get_db), current_user: Usuario = Depends(get_current_user)):
    """
    Obtener el detalle espacial completo de un predio (Polígono, Vértices y Linderos) 
    conectado por el Código Catastral.
    """
    # 1. Obtener datos del predio y su geometría en formato WKT (Transformado a WGS84 para Leaflet)
    q_predio = text("""
        SELECT p.id, p.cod_catastral, p.area_ha, p.posesionario_id, po.nombre as nombre_posesionario, po.cedula, p.estado, p.fecha_creacion, p.fecha_baja, p.predio_padre_id, p.angulo_texto, p.codigo_carta, p.nombre_carta, p.cuadricula_carta, p.sector, p.parroquia, p.nombre_predio, p.texto_interno, p.textos_internos_json, ST_AsText(ST_Transform(p.geom, 4326)) as geom_wkt
        FROM catastro.predio p
        LEFT JOIN catastro.posesionario po ON p.posesionario_id = po.id
        WHERE p.cod_catastral = :cod_catastral
          AND (CAST(:emp AS INTEGER) IS NULL OR p.empresa_id = :emp)
        ORDER BY (CASE WHEN p.fecha_baja IS NULL OR p.fecha_baja > CURRENT_TIMESTAMP THEN 0 ELSE 1 END), p.id DESC
        LIMIT 1
    """)
    predio_row = db.execute(q_predio, {"cod_catastral": cod_catastral, "emp": _emp_filtro(current_user)}).mappings().first()
    if not predio_row:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Predio catastral no encontrado en el sistema"
        )
        
    predio_id = predio_row["id"]
    
    # 2. Obtener los vértices del predio
    q_vertices = text("""
        SELECT id, predio_id, cod_catastral, codigo, coord_x, coord_y, ST_AsText(ST_Transform(geom, 4326)) as geom_wkt
        FROM catastro.vertice 
        WHERE predio_id = :predio_id
        ORDER BY codigo
    """)
    vertices_rows = db.execute(q_vertices, {"predio_id": predio_id}).mappings().all()
    
    # 3. Obtener las líneas de lindero (lados/tramos)
    q_linderos = text("""
        SELECT id, predio_id, cod_catastral, longitud, rumbo, colindante, tramo, ST_AsText(ST_Transform(geom, 4326)) as geom_wkt
        FROM catastro.linea_lindero 
        WHERE predio_id = :predio_id
        ORDER BY id
    """)
    linderos_rows = db.execute(q_linderos, {"predio_id": predio_id}).mappings().all()
    has_any_colindante = any(l["colindante"] and str(l["colindante"]).strip() for l in linderos_rows)
    if (not linderos_rows or not has_any_colindante) and predio_row.get("geom_wkt"):
        try:
            reconstruir_topologia_predio(db, predio_id)
            db.commit()
            vertices_rows = db.execute(q_vertices, {"predio_id": predio_id}).mappings().all()
            linderos_rows = db.execute(q_linderos, {"predio_id": predio_id}).mappings().all()
        except Exception:
            db.rollback()
    vertices_rows, linderos_rows = _reordenar_vertices_y_linderos_desde_izquierda(vertices_rows, linderos_rows)
    
    # 4. Autodeteccion espacial de la Carta Topografica si no esta registrada
    final_cod_carta = predio_row["codigo_carta"]
    final_nom_carta = predio_row["nombre_carta"]
    final_cuad_carta = predio_row["cuadricula_carta"]
    
    if not final_nom_carta:
        try:
            q_intersect = text("""
                SELECT c.nombre_archivo, ct.codigo, ct.nombre, ct.cuadricula, ct.escala
                FROM catastro.capas_cad_cartas c
                LEFT JOIN catastro.cartas_topograficas ct ON ct.nombre_archivo = c.nombre_archivo
                WHERE ST_DWithin(c.geom, (SELECT geom FROM catastro.predio WHERE id = :pid), 10000)
                ORDER BY c.geom <-> (SELECT geom FROM catastro.predio WHERE id = :pid)
                LIMIT 1
            """)
            inter_row = db.execute(q_intersect, {"pid": predio_id}).mappings().first()
            if inter_row:
                final_cod_carta = inter_row["codigo"] or inter_row["cuadricula"] or "NIV-D3"
                final_nom_carta = inter_row["nombre"] or inter_row["nombre_archivo"].replace('.dxf', '').upper()
                final_cuad_carta = inter_row["cuadricula"] or final_cod_carta
        except Exception:
            pass

    # Formatear datos de acuerdo al esquema Pydantic
    predio_data = schemas.Predio(
        id=predio_row["id"],
        cod_catastral=predio_row["cod_catastral"],
        area_ha=float(predio_row["area_ha"]),
        posesionario_id=predio_row["posesionario_id"],
        nombre_posesionario=predio_row["nombre_posesionario"],
        cedula=predio_row["cedula"],
        angulo_texto=float(predio_row["angulo_texto"]) if predio_row["angulo_texto"] is not None else 0.0,
        codigo_carta=final_cod_carta,
        nombre_carta=final_nom_carta,
        cuadricula_carta=final_cuad_carta,
        sector=predio_row["sector"],
        parroquia=predio_row["parroquia"],
        nombre_predio=predio_row.get("nombre_predio"),
        texto_interno=predio_row.get("texto_interno"),
        textos_internos_json=predio_row.get("textos_internos_json"),
        geom_wkt=predio_row["geom_wkt"]
    )
    
    vertices_list = [
        schemas.Vertice(
            id=v["id"],
            predio_id=v["predio_id"],
            cod_catastral=v["cod_catastral"],
            codigo=v["codigo"],
            coord_x=float(v["coord_x"]) if v["coord_x"] is not None else 0.0,
            coord_y=float(v["coord_y"]) if v["coord_y"] is not None else 0.0,
            geom_wkt=v["geom_wkt"]
        ) for v in vertices_rows
    ]
    
    linderos_list = [
        schemas.Lindero(
            id=l["id"],
            predio_id=l["predio_id"],
            cod_catastral=l["cod_catastral"],
            longitud=float(l["longitud"]) if l["longitud"] is not None else 0.0,
            rumbo=l["rumbo"],
            colindante=l["colindante"],
            geom_wkt=l["geom_wkt"]
        ) for l in linderos_rows
    ]
    
    return schemas.PredioDetalleEspacial(
        predio=predio_data,
        vertices=vertices_list,
        linderos=linderos_list
    )

@router.get("/predios/detalle-id/{predio_id}", response_model=schemas.PredioDetalleEspacial)
async def get_predio_detalle_por_id(predio_id: int, db: Session = Depends(get_db), current_user: Usuario = Depends(get_current_user)):
    """
    Obtener el detalle espacial completo de un predio (Polígono, Vértices y Linderos) 
    conectado por el ID del Predio en la base de datos.
    """
    # 1. Obtener datos del predio y su geometría en formato WKT
    q_predio = text("""
        SELECT p.id, p.cod_catastral, p.area_ha, p.posesionario_id, po.nombre as nombre_posesionario, po.cedula, p.angulo_texto, p.codigo_carta, p.nombre_carta, p.cuadricula_carta, p.sector, p.parroquia, p.nombre_predio, p.texto_interno, p.textos_internos_json, ST_AsText(p.geom) as geom_wkt
        FROM catastro.predio p
        LEFT JOIN catastro.posesionario po ON p.posesionario_id = po.id
        WHERE p.id = :predio_id
          AND (CAST(:emp AS INTEGER) IS NULL OR p.empresa_id = :emp)
    """)
    predio_row = db.execute(q_predio, {"predio_id": predio_id, "emp": _emp_filtro(current_user)}).mappings().first()
    if not predio_row:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Predio con ID {predio_id} no encontrado en el sistema"
        )
        
    # 2. Obtener los vértices del predio
    q_vertices = text("""
        SELECT id, predio_id, cod_catastral, codigo, coord_x, coord_y, ST_AsText(geom) as geom_wkt
        FROM catastro.vertice 
        WHERE predio_id = :predio_id
        ORDER BY codigo
    """)
    vertices_rows = db.execute(q_vertices, {"predio_id": predio_id}).mappings().all()
    
    # 3. Obtener las líneas de lindero (lados/tramos)
    q_linderos = text("""
        SELECT id, predio_id, cod_catastral, longitud, rumbo, colindante, tramo, ST_AsText(geom) as geom_wkt
        FROM catastro.linea_lindero 
        WHERE predio_id = :predio_id
        ORDER BY id
    """)
    linderos_rows = db.execute(q_linderos, {"predio_id": predio_id}).mappings().all()
    has_any_colindante = any(l["colindante"] and str(l["colindante"]).strip() for l in linderos_rows)
    if (not linderos_rows or not has_any_colindante) and predio_row.get("geom_wkt"):
        try:
            reconstruir_topologia_predio(db, predio_id)
            db.commit()
            vertices_rows = db.execute(q_vertices, {"predio_id": predio_id}).mappings().all()
            linderos_rows = db.execute(q_linderos, {"predio_id": predio_id}).mappings().all()
        except Exception:
            db.rollback()
    vertices_rows, linderos_rows = _reordenar_vertices_y_linderos_desde_izquierda(vertices_rows, linderos_rows)
    
    # 4. Autodeteccion espacial de la Carta Topografica si no esta registrada
    final_cod_carta = predio_row["codigo_carta"]
    final_nom_carta = predio_row["nombre_carta"]
    final_cuad_carta = predio_row["cuadricula_carta"]
    
    if not final_nom_carta:
        try:
            q_intersect = text("""
                SELECT c.nombre_archivo, ct.codigo, ct.nombre, ct.cuadricula, ct.escala
                FROM catastro.capas_cad_cartas c
                LEFT JOIN catastro.cartas_topograficas ct ON ct.nombre_archivo = c.nombre_archivo
                WHERE ST_DWithin(c.geom, (SELECT geom FROM catastro.predio WHERE id = :pid), 10000)
                ORDER BY c.geom <-> (SELECT geom FROM catastro.predio WHERE id = :pid)
                LIMIT 1
            """)
            inter_row = db.execute(q_intersect, {"pid": predio_id}).mappings().first()
            if inter_row:
                final_cod_carta = inter_row["codigo"] or inter_row["cuadricula"] or "NIV-D3"
                final_nom_carta = inter_row["nombre"] or inter_row["nombre_archivo"].replace('.dxf', '').upper()
                final_cuad_carta = inter_row["cuadricula"] or final_cod_carta
        except Exception:
            pass

    # Formatear datos de acuerdo al esquema Pydantic
    predio_data = schemas.Predio(
        id=predio_row["id"],
        cod_catastral=predio_row["cod_catastral"],
        area_ha=float(predio_row["area_ha"]),
        posesionario_id=predio_row["posesionario_id"],
        nombre_posesionario=predio_row["nombre_posesionario"],
        cedula=predio_row["cedula"],
        angulo_texto=float(predio_row["angulo_texto"]) if predio_row["angulo_texto"] is not None else 0.0,
        codigo_carta=final_cod_carta,
        nombre_carta=final_nom_carta,
        cuadricula_carta=final_cuad_carta,
        sector=predio_row["sector"],
        parroquia=predio_row["parroquia"],
        nombre_predio=predio_row.get("nombre_predio"),
        texto_interno=predio_row.get("texto_interno"),
        textos_internos_json=predio_row.get("textos_internos_json"),
        geom_wkt=predio_row["geom_wkt"]
    )
    
    vertices_list = [
        schemas.Vertice(
            id=v["id"],
            predio_id=v["predio_id"],
            cod_catastral=v["cod_catastral"],
            codigo=v["codigo"],
            coord_x=float(v["coord_x"]),
            coord_y=float(v["coord_y"]),
            geom_wkt=v["geom_wkt"]
        ) for v in vertices_rows
    ]
    
    linderos_list = [
        schemas.Lindero(
            id=l["id"],
            predio_id=l["predio_id"],
            cod_catastral=l["cod_catastral"],
            longitud=float(l["longitud"]),
            rumbo=l["rumbo"],
            colindante=l["colindante"],
            tramo=l["tramo"],
            geom_wkt=l["geom_wkt"]
        ) for l in linderos_rows
    ]
    
    return schemas.PredioDetalleEspacial(
        predio=predio_data,
        vertices=vertices_list,
        linderos=linderos_list
    )

@router.put("/predios/{predio_id}/angulo", status_code=status.HTTP_200_OK, dependencies=[Depends(require_permiso("editar_predio"))])
async def update_predio_angulo(predio_id: int, angulo_data: schemas.PredioAnguloUpdate, db: Session = Depends(get_db), current_user: Usuario = Depends(get_current_user)):
    """
    Actualizar el ángulo de texto de un predio específico.
    """
    assert_predio_access(db, current_user, predio_id)
    query = text("UPDATE catastro.predio SET angulo_texto = :angulo WHERE id = :id")
    result = db.execute(query, {"angulo": angulo_data.angulo_texto, "id": predio_id})
    if result.rowcount == 0:
        raise HTTPException(status_code=404, detail="Predio no encontrado")
    db.commit()
    return {"message": "Ángulo actualizado exitosamente"}

@router.get("/codigos-catastrales/faltantes")
async def get_codigos_catastrales_faltantes(current_user: Usuario = Depends(get_current_user)):
    """
    Retorna la lista de predios que aún no han sido impresos en reportes masivos.
    """
    json_path = os.path.join(os.path.dirname(os.path.dirname(__file__)), "predios_faltantes.json")
    if os.path.exists(json_path):
        with open(json_path, "r", encoding="utf-8") as f:
            return json.load(f)
    return []

@router.get("/codigos-catastrales", response_model=List[schemas.CodigoCatastral])
async def get_codigos_catastrales(
    fecha_inicio: Optional[str] = None,
    fecha_fin: Optional[str] = None,
    empresa_id: Optional[int] = None,
    proyecto_id: Optional[int] = None,
    solo_con_predio: bool = True,
    db: Session = Depends(get_db), 
    current_user: Usuario = Depends(get_current_user)
):
    """
    Obtener la lista de todos los códigos catastrales registrados, incluyendo la cédula y nombre del posesionario.
    """
    role_name = current_user.rol.nombre if (hasattr(current_user, 'rol') and current_user.rol) else getattr(current_user, 'role', '')
    if role_name and role_name.lower() in ["superadmin", "superadministrador"]:
        target_empresa_id = empresa_id
    else:
        target_empresa_id = current_user.id_empresa

    query = text("""
        SELECT DISTINCT cc.codigo, cc.activo,
               COALESCE(p.fecha_creacion::timestamp, cc.fecha_creacion) AS fecha_creacion,
               COALESCE(p.posesionario_id, cc.posesionario_id) AS posesionario_id,
               pos.cedula AS cedula_posesionario, pos.nombre AS nombre_posesionario,
               e.nombre AS empresa_nombre,
               p.id AS predio_id,
               p.area_ha,
               COALESCE(cc.empresa_id, p.empresa_id) AS empresa_id,
               p.proyecto_id,
               p.sector,
               p.parroquia
        FROM catastro.codigo_catastral cc
        LEFT JOIN catastro.predio p ON cc.codigo = p.cod_catastral AND (p.fecha_baja IS NULL OR p.fecha_baja > CURRENT_TIMESTAMP)
        LEFT JOIN catastro.posesionario pos ON COALESCE(p.posesionario_id, cc.posesionario_id) = pos.id
        LEFT JOIN catastro.empresa e ON COALESCE(cc.empresa_id, p.empresa_id) = e.id
        WHERE (CAST(:empresa_id AS INTEGER) IS NULL OR cc.empresa_id = :empresa_id OR p.empresa_id = :empresa_id)
          AND (CAST(:proyecto_id AS INTEGER) IS NULL OR p.proyecto_id = :proyecto_id OR p.proyecto_id IS NULL)
        {0}
        {1}
        {2}
        ORDER BY COALESCE(p.fecha_creacion::timestamp, cc.fecha_creacion) DESC, p.id DESC NULLS LAST
    """.format(
        "AND COALESCE(p.fecha_creacion, DATE(cc.fecha_creacion)) >= DATE(:fecha_inicio)" if fecha_inicio else "",
        "AND COALESCE(p.fecha_creacion, DATE(cc.fecha_creacion)) <= DATE(:fecha_fin)" if fecha_fin else "",
        "AND p.id IS NOT NULL" if solo_con_predio else ""
    ))
    try:
        params = {"empresa_id": target_empresa_id, "proyecto_id": proyecto_id}
        if fecha_inicio: params["fecha_inicio"] = fecha_inicio
        if fecha_fin: params["fecha_fin"] = fecha_fin
        rows = db.execute(query, params).mappings().all()
        return [
            schemas.CodigoCatastral(
                codigo=r["codigo"],
                activo=r["activo"],
                posesionario_id=r["posesionario_id"],
                fecha_creacion=(
                    r["fecha_creacion"].replace(tzinfo=timezone.utc)
                    if r["fecha_creacion"] and hasattr(r["fecha_creacion"], "tzinfo")
                    else r["fecha_creacion"]
                ),
                cedula_posesionario=r["cedula_posesionario"],
                nombre_posesionario=r["nombre_posesionario"],
                empresa_nombre=r["empresa_nombre"],
                predio_id=r["predio_id"],
                area_ha=float(r["area_ha"]) if r["area_ha"] is not None else None,
                empresa_id=r["empresa_id"],
                proyecto_id=r["proyecto_id"],
                sector=r["sector"],
                parroquia=r["parroquia"]
            ) for r in rows
        ]
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Error al obtener códigos catastrales: {str(e)}"
        )

@router.post("/codigos-catastrales", response_model=schemas.CodigoCatastral, status_code=status.HTTP_201_CREATED, dependencies=[Depends(require_permiso("crear_predio"))])
async def create_codigo_catastral(payload: schemas.CodigoCatastralBase, db: Session = Depends(get_db), current_user: Usuario = Depends(get_current_user)):
    """
    Registrar un nuevo código catastral en la tabla maestra, opcionalmente asociado a un posesionario.
    """
    # Check if exists
    q_check = text("SELECT codigo FROM catastro.codigo_catastral WHERE codigo = :codigo AND empresa_id = :empresa_id")
    exists = db.execute(q_check, {"codigo": payload.codigo, "empresa_id": current_user.id_empresa}).scalar()
    if exists:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"El código catastral '{payload.codigo}' ya existe"
        )
    
    # Check if posesionario_id exists if provided
    if payload.posesionario_id:
        q_pos = text("SELECT id FROM catastro.posesionario WHERE id = :id")
        pos_exists = db.execute(q_pos, {"id": payload.posesionario_id}).scalar()
        if not pos_exists:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"El posesionario con ID {payload.posesionario_id} no existe"
            )
            
    q_insert = text("""
        INSERT INTO catastro.codigo_catastral (codigo, activo, posesionario_id, empresa_id)
        VALUES (:codigo, :activo, :posesionario_id, :empresa_id)
        RETURNING codigo, activo, posesionario_id, fecha_creacion
    """)
    try:
        res = db.execute(q_insert, {
            "codigo": payload.codigo, 
            "activo": payload.activo,
            "posesionario_id": payload.posesionario_id,
            "empresa_id": current_user.id_empresa
        }).mappings().first()
        
        # Get posesionario details
        cedula_p, nombre_p = None, None
        if payload.posesionario_id:
            q_p_details = text("SELECT cedula, nombre FROM catastro.posesionario WHERE id = :id")
            p_row = db.execute(q_p_details, {"id": payload.posesionario_id}).mappings().first()
            if p_row:
                cedula_p = p_row["cedula"]
                nombre_p = p_row["nombre"]
                
        db.commit()
        return schemas.CodigoCatastral(
            codigo=res["codigo"],
            activo=res["activo"],
            posesionario_id=res["posesionario_id"],
            fecha_creacion=res["fecha_creacion"],
            cedula_posesionario=cedula_p,
            nombre_posesionario=nombre_p
        )
    except Exception as e:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Error al registrar código catastral: {str(e)}"
        )

@router.delete("/codigos-catastrales/{codigo}", status_code=status.HTTP_204_NO_CONTENT, dependencies=[Depends(require_permiso("baja_predio"))])
async def delete_codigo_catastral(codigo: str, db: Session = Depends(get_db), current_user: Usuario = Depends(get_current_user)):
    """
    Eliminar un código catastral verificando aislamiento de empresa (Anti-BOLA).
    """
    q_check = text("SELECT codigo, empresa_id FROM catastro.codigo_catastral WHERE codigo = :codigo")
    row = db.execute(q_check, {"codigo": codigo}).fetchone()
    if not row:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"El código catastral '{codigo}' no existe"
        )

    role_name = current_user.rol.nombre.lower() if current_user.rol else ""
    if role_name not in ["superadmin", "superadministrador"]:
        if current_user.id_empresa is None or row.empresa_id != current_user.id_empresa:
            raise HTTPException(status_code=403, detail="No tienes permisos para eliminar códigos catastrales de otra empresa.")

    # La FK es ON DELETE CASCADE: borrar el código eliminaría físicamente predios,
    # vértices y linderos (saltándose la baja lógica y el historial). Se impide.
    en_uso = db.execute(text("SELECT COUNT(*) FROM catastro.predio WHERE cod_catastral = :codigo"), {"codigo": codigo}).scalar() or 0
    if en_uso:
        raise HTTPException(
            status_code=409,
            detail=f"El código '{codigo}' está asignado a {en_uso} predio(s). Da de baja los predios en lugar de borrar el código."
        )
    
    q_delete = text("DELETE FROM catastro.codigo_catastral WHERE codigo = :codigo")
    try:
        db.execute(q_delete, {"codigo": codigo})
        db.commit()
    except Exception as e:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Error al eliminar código catastral: {str(e)}"
        )

import threading
from app.core.database import SessionLocal

def _run_gdal_thread(task_id: str, ruta_absoluta: str, dpa_data: dict):
    """Wrapper para correr el proceso pesado con su propia conexión DB."""
    db = SessionLocal()
    try:
        procesar_ortofoto_background(task_id, ruta_absoluta, db, dpa_data)
    finally:
        db.close()

@router.post("/ortofotos/procesar", status_code=status.HTTP_202_ACCEPTED, dependencies=[Depends(require_permiso("ortofotos"))])
async def procesar_ortofoto(request: Request, current_user: Usuario = Depends(get_current_user)):
    """
    Endpoint para procesar una ortofoto y generar sus pirámides en segundo plano.
    Espera un JSON de la forma: {"nombre_archivo": "...", "id_provincia": 1, ...}
    """
    body = await request.json()
    nombre_archivo = body.get("nombre_archivo", "")
    dpa_data = {
        "id_provincia": body.get("id_provincia"),
        "id_canton": body.get("id_canton"),
        "id_ciudad": body.get("id_ciudad")
    }
    
    if not nombre_archivo:
        raise HTTPException(status_code=400, detail="Debe proporcionar el nombre del archivo")

    # Solo un nombre de archivo simple dentro de DIR_ORTOFOTOS_ORIGINALES (sin rutas ni ..)
    if (os.path.basename(nombre_archivo) != nombre_archivo or ".." in nombre_archivo
            or nombre_archivo.lower().startswith("/vsi") or not _TILE_NAME_RE.match(nombre_archivo)):
        raise HTTPException(status_code=400, detail="Nombre de archivo de ortofoto inválido.")

    base_dir = os.getenv("DIR_ORTOFOTOS_ORIGINALES")
    if not base_dir:
        raise HTTPException(status_code=500, detail="El directorio de ortofotos no está configurado en el servidor.")
    ruta_absoluta = get_gdal_path(base_dir, nombre_archivo)
    
    # Check if the path exists (either local or via boto3 for S3)
    # Note: If it's a /vsis3/ path, we can't use check_path_exists easily unless we parse it.
    # We will just assume it's valid, GDAL will fail later if it's not.
    if not is_s3_path(base_dir) and not os.path.exists(ruta_absoluta) and not ruta_absoluta.startswith("/vsis3/"):
        raise HTTPException(status_code=404, detail=f"El archivo no existe en el servidor: {nombre_archivo}")
        
    # Generar un ID único para rastrear esta tarea
    task_id = str(uuid.uuid4())
    
    # Arrancar GDAL en un hilo 100% independiente para no bloquear el servidor
    hilo = threading.Thread(target=_run_gdal_thread, args=(task_id, ruta_absoluta, dpa_data))
    hilo.daemon = True
    hilo.start()
    
    return {
        "mensaje": f"Procesamiento iniciado en segundo plano para {nombre_archivo}", 
        "task_id": task_id
    }

@router.get("/ortofotos/progreso/{task_id}")
def obtener_progreso(task_id: str):
    """
    Devuelve el porcentaje de progreso de GDAL (0 a 100).
    Si hay error devuelve -1.
    """
    if task_id not in PROGRESS_STORE:
        return {"progreso": 0, "estado": "esperando"}
        
    progreso = PROGRESS_STORE[task_id]
    estado = "procesando"
    
    if isinstance(progreso, str) and progreso.startswith("ERROR:"):
        return {"progreso": -1, "estado": "error", "detalle": progreso}
        
    if progreso == 100:
        estado = "completado"
    elif progreso < 0:
        estado = "error"
        
    return {"progreso": progreso, "estado": estado}

@router.get("/s3/list")
def list_s3_files(db: Session = Depends(get_db), current_user: Usuario = Depends(get_current_user)):
    """Lista las ortofotos en S3 y marca cuáles están procesadas."""
    try:
        from app.core.file_utils import list_ortofotos
        base_dir = os.getenv("DIR_ORTOFOTOS_ORIGINALES", "")
        if not base_dir:
            return {"files": []}
            
        archivos_s3 = list_ortofotos(base_dir)
        
        # Consultar cuáles ya existen en la base de datos
        q = text("SELECT nombre_archivo FROM catastro.ortofotos_catalogo")
        procesados_db = {row[0] for row in db.execute(q).fetchall()}
        
        resultados = []
        for arch in archivos_s3:
            resultados.append({
                "filename": arch,
                "procesado": arch in procesados_db
            })
            
        return {"files": resultados}
    except Exception as e:
        print("Error en /s3/list:", e)
        raise HTTPException(status_code=500, detail=str(e))

@router.post("/import-shapefile", dependencies=[Depends(require_permiso("importar_shapefile"))])
async def import_shapefile(
    empresa_id: int,
    mapping: str,
    renames: str = "{}",
    fecha_creacion: Optional[str] = None,
    proyecto_id: Optional[int] = Form(None),
    import_type: str = Form("catastro_base"),
    nombre_capa: str = Form(None),
    limite_assignments: Optional[str] = Form(None),
    sector_default: Optional[str] = Form(None),
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
    current_user: Usuario = Depends(get_current_user)
):
    """
    Importa un shapefile (ZIP) y genera tablas dinámicas, posesionarios, predios, vértices y linderos.
    mapping debe ser un JSON string: '{"cedula": "NUMERO_IDE", ...}'
    renames debe ser un JSON string: '{"OLD_COL": "NEW_COL"}'
    """
    if not file.filename.endswith('.zip'):
        raise HTTPException(status_code=400, detail="El archivo debe ser un .zip que contenga el shapefile.")
        
    try:
        mapeo = json.loads(mapping)
        renombrar = json.loads(renames)
    except Exception:
        raise HTTPException(status_code=400, detail="Los parámetros mapping y renames deben ser JSON válidos.")
        
    # Guardar ZIP temporal
    safe_filename = os.path.basename(file.filename)
    temp_zip_path = os.path.join(UPLOAD_TEMP_DIR, f"{uuid.uuid4().hex}_{safe_filename}")
    with open(temp_zip_path, "wb") as buffer:
        shutil.copyfileobj(file.file, buffer)
        
    try:
        # Convertir empresa_id 0 a None para permitir capas globales / sin empresa
        real_empresa_id = empresa_efectiva(current_user, empresa_id)
        
        assign_dict = None
        if limite_assignments:
            try:
                assign_dict = json.loads(limite_assignments)
            except Exception:
                assign_dict = None

        # Llamar al servicio
        resultados = procesar_shapefile(
            temp_zip_path, real_empresa_id, mapeo, renombrar, db, import_type, nombre_capa, 
            user_id=current_user.id_usuario, fecha_creacion=fecha_creacion,
            proyecto_id=proyecto_id,
            limite_assignments=assign_dict,
            sector_default=sector_default
        )
        log_audit(db, "INFO", "SHAPEFILE_IMPORTED", f"Shapefile importado en tabla {resultados['tabla_cruda']}", current_user.id_usuario)
        return {"message": "Shapefile importado exitosamente", "data": resultados}
    except ValueError as ve:
        err_msg = str(ve)
        if isinstance(ve, UnicodeDecodeError) or "codec can't decode" in err_msg or "ogr2ogr" in err_msg:
            import traceback
            log_audit(
                db, 
                "ERROR", 
                "SHAPEFILE_IMPORT_ERROR", 
                f"Error inesperado al procesar shapefile: {err_msg}\n\nTraceback:\n{traceback.format_exc()}", 
                current_user.id_usuario, 
                enviar_alerta=True
            )
            raise HTTPException(
                status_code=500, 
                detail="Error inesperado al procesar el archivo. El equipo de soporte ha sido notificado por correo. Por favor, consulte con soporte técnico."
            )
        raise HTTPException(status_code=400, detail=err_msg)
    except Exception as e:
        import traceback
        log_audit(
            db, 
            "ERROR", 
            "SHAPEFILE_IMPORT_ERROR", 
            f"Error crítico al procesar shapefile: {str(e)}\n\nTraceback:\n{traceback.format_exc()}", 
            current_user.id_usuario, 
            enviar_alerta=True
        )
        raise HTTPException(
            status_code=500, 
            detail="Error inesperado al procesar el archivo. El equipo de soporte ha sido notificado por correo. Por favor, consulte con soporte técnico."
        )
    finally:
        if os.path.exists(temp_zip_path):
            os.remove(temp_zip_path)


class ConfirmarImportacionRequest(BaseModel):
    staging_table: str
    empresa_id: int
    mapping: Dict[str, str]
    conflict_actions: Dict[str, str] = {}
    conflict_overrides: Optional[Dict[str, Dict[str, Any]]] = {}
    selected_new_ids: List[int] = []
    fecha_creacion: Optional[str] = None
    proyecto_id: Optional[int] = None
    task_id: Optional[str] = None
    sector_default: Optional[str] = None

@router.post("/analizar-shapefile", dependencies=[Depends(require_permiso("importar_shapefile"))])
async def endpoint_analizar_shapefile(
    empresa_id: int,
    mapping: str,
    renames: str = "{}",
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
    current_user: Usuario = Depends(get_current_user)
):
    """
    Analiza un shapefile contra catastro.predio para detectar conflictos y nuevos predios.
    """
    if not file.filename.endswith('.zip'):
        raise HTTPException(status_code=400, detail="El archivo debe ser un .zip que contenga el shapefile.")
    try:
        mapeo = json.loads(mapping)
        renombrar = json.loads(renames)
    except Exception:
        raise HTTPException(status_code=400, detail="Los parámetros mapping y renames deben ser JSON válidos.")

    safe_filename = os.path.basename(file.filename)
    temp_zip_path = os.path.join(UPLOAD_TEMP_DIR, f"{uuid.uuid4().hex}_{safe_filename}")
    with open(temp_zip_path, "wb") as buffer:
        shutil.copyfileobj(file.file, buffer)

    try:
        real_empresa_id = empresa_efectiva(current_user, empresa_id)
        res = analizar_shapefile(temp_zip_path, real_empresa_id, mapeo, renombrar, db)
        registrar_staging(db, res.get("staging_table"), current_user, real_empresa_id)
        return res
    except HTTPException:
        raise
    except Exception as e:
        import traceback
        logging.error(f"Error analizando shapefile: {e}\n{traceback.format_exc()}")
        raise HTTPException(status_code=400, detail="No se pudo analizar el shapefile. Revisa el archivo y el mapeo de columnas.")
    finally:
        if os.path.exists(temp_zip_path):
            os.remove(temp_zip_path)

@router.post("/confirmar-importacion", dependencies=[Depends(require_permiso("importar_shapefile"))])
def endpoint_confirmar_importacion(
    req: ConfirmarImportacionRequest,
    db: Session = Depends(get_db),
    current_user: Usuario = Depends(get_current_user)
):
    """
    Confirma y ejecuta la importación aplicando las acciones del usuario (reemplazar/omitir/crear).
    """
    validar_staging(db, req.staging_table, current_user)
    try:
        real_empresa_id = empresa_efectiva(current_user, req.empresa_id)
        res = confirmar_importacion_shapefile(
            staging_table=req.staging_table,
            empresa_id=real_empresa_id,
            mapping=req.mapping,
            conflict_actions=req.conflict_actions,
            conflict_overrides=req.conflict_overrides,
            selected_new_ids=req.selected_new_ids,
            db=db,
            user_id=current_user.id_usuario,
            fecha_creacion=req.fecha_creacion,
            task_id=req.task_id,
            proyecto_id=req.proyecto_id,
            sector_default=req.sector_default
        )
        liberar_staging(db, req.staging_table)
        log_audit(db, "INFO", "SHAPEFILE_CONFIRMED", f"Importación confirmada: {res}", current_user.id_usuario)
        msg = "Importación finalizada con éxito"
        if res.get("codigos_ajustados", 0) > 0:
            msg += f". Se diferenciaron automáticamente {res['codigos_ajustados']} códigos repetidos."
        return {"message": msg, "data": res}
    except Exception as e:
        import traceback
        logging.error(f"Error confirmando importación: {e}\n{traceback.format_exc()}")
        raise HTTPException(status_code=400, detail=str(e))


@router.get("/shapefile/progreso/{task_id}")
def obtener_progreso_shapefile(task_id: str):
    from app.core.ortofoto_service import PROGRESS_STORE
    if task_id not in PROGRESS_STORE:
        return {"progress": 0, "status": "Iniciando...", "current": 0, "total": 0}
    return PROGRESS_STORE[task_id]

@router.get("/capas-adicionales")
async def get_capas_adicionales(
    empresa_id: int = None,
    db: Session = Depends(get_db),
    current_user: Usuario = Depends(get_current_user)
):
    """
    Obtiene la lista de capas adicionales para una empresa.
    """
    if current_user.rol.nombre.lower() != "superadministrador" and current_user.rol.nombre.lower() != "superadmin":
        empresa_id = current_user.id_empresa
    
    query = "SELECT id, nombre_capa, tabla_db, tipo_geometria, empresa_id, fecha_subida, CASE WHEN tipo_capa IS NULL OR tipo_capa = 'capa_adicional' THEN 'adicional' ELSE tipo_capa END as tipo_capa, COALESCE(color, '#a855f7') as color, COALESCE(opacidad, 0.35) as opacidad, COALESCE(borde_color, '#7e22ce') as borde_color, COALESCE(borde_grosor, 2) as borde_grosor FROM catastro.capas_adicionales"
    params = {}
    if empresa_id:
        query += " WHERE empresa_id = :empresa_id"
        params["empresa_id"] = empresa_id
        
    query += " ORDER BY fecha_subida DESC"
    
    try:
        res = db.execute(text(query), params).mappings().all()
        return [dict(r) for r in res]
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@router.get("/capa-adicional/{tabla_db}")
def get_capa_adicional_geojson(
    tabla_db: str,
    db: Session = Depends(get_db),
    current_user: Usuario = Depends(get_current_user)
):
    """
    Obtiene el GeoJSON optimizado de una capa adicional desde la tabla unificada.
    """
    _assert_capa(db, current_user, tabla_db, escritura=False)
    query = """
        SELECT json_build_object(
            'type', 'FeatureCollection',
            'features', coalesce(json_agg(
                json_build_object(
                    'type', 'Feature',
                    'id', ea.id,
                    'geometry', ST_AsGeoJSON(ST_Transform(ea.geom, 4326))::json,
                    'properties', ea.propiedades
                )
            ), '[]'::json)
        )::text
        FROM catastro.elementos_adicionales ea
        JOIN catastro.capas_adicionales ca ON ea.capa_id = ca.id
        WHERE ca.tabla_db = :tabla_db;
    """
    try:
        result = db.execute(text(query), {"tabla_db": tabla_db}).scalar()
        return Response(content=result or '{"type": "FeatureCollection", "features": []}', media_type="application/json")
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error obteniendo capa: {str(e)}")


class CapaEstiloUpdate(BaseModel):
    color: Optional[str] = None
    opacidad: Optional[float] = None
    borde_color: Optional[str] = None
    borde_grosor: Optional[int] = None

@router.put("/capas-adicionales/{tabla_db}/estilo", dependencies=[Depends(require_permiso("capas_adicionales"))])
async def update_capa_estilo(
    tabla_db: str,
    estilo: CapaEstiloUpdate,
    db: Session = Depends(get_db),
    current_user: Usuario = Depends(get_current_user)
):
    """
    Actualiza los atributos visuales (color, opacidad, borde) de una capa adicional o de límite.
    """
    _assert_capa(db, current_user, tabla_db, escritura=True)
    updates = []
    params = {"tabla_db": tabla_db}
    if estilo.color is not None:
        updates.append("color = :color")
        params["color"] = estilo.color
    if estilo.opacidad is not None:
        updates.append("opacidad = :opacidad")
        params["opacidad"] = estilo.opacidad
    if estilo.borde_color is not None:
        updates.append("borde_color = :borde_color")
        params["borde_color"] = estilo.borde_color
    if estilo.borde_grosor is not None:
        updates.append("borde_grosor = :borde_grosor")
        params["borde_grosor"] = estilo.borde_grosor

    if updates:
        sql = f"UPDATE catastro.capas_adicionales SET {', '.join(updates)} WHERE tabla_db = :tabla_db"
        db.execute(text(sql), params)
        db.commit()
    return {"message": "Estilo de capa actualizado correctamente"}

@router.delete("/capa-adicional/{tabla_db}", dependencies=[Depends(require_permiso("capas_adicionales"))])
async def delete_capa_adicional(
    tabla_db: str,
    db: Session = Depends(get_db),
    current_user: Usuario = Depends(get_current_user)
):
    row = db.execute(text("SELECT id, empresa_id FROM catastro.capas_adicionales WHERE tabla_db = :tabla_db"), {"tabla_db": tabla_db}).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Capa no encontrada")

    role_name = current_user.rol.nombre.lower() if current_user.rol else ""
    if role_name not in ["superadmin", "superadministrador"]:
        if current_user.id_empresa is None or row.empresa_id != current_user.id_empresa:
            raise HTTPException(status_code=403, detail="No tienes permisos para eliminar capas de otra empresa.")

    try:
        db.execute(
            text("DELETE FROM catastro.capas_adicionales WHERE tabla_db = :tabla_db"),
            {"tabla_db": tabla_db}
        )
        db.commit()
        return {"message": "Capa eliminada exitosamente"}
    except Exception as e:
        db.rollback()
        raise HTTPException(status_code=500, detail=str(e))

@router.delete("/elemento-adicional/{elemento_id}", dependencies=[Depends(require_permiso("capas_adicionales"))])
async def delete_elemento_adicional(
    elemento_id: int,
    db: Session = Depends(get_db),
    current_user: Usuario = Depends(get_current_user)
):
    _assert_elemento(db, current_user, elemento_id)
    try:
        db.execute(
            text("DELETE FROM catastro.elementos_adicionales WHERE id = :id"),
            {"id": elemento_id}
        )
        db.commit()
        return {"message": "Elemento eliminado exitosamente"}
    except Exception as e:
        db.rollback()
        raise HTTPException(status_code=500, detail=str(e))

class ElementoEstiloUpdate(BaseModel):
    color: Optional[str] = None
    opacidad: Optional[float] = None
    borde_color: Optional[str] = None
    borde_grosor: Optional[int] = None

@router.put("/elemento-adicional/{elemento_id}/estilo", dependencies=[Depends(require_permiso("capas_adicionales"))])
async def update_elemento_estilo(
    elemento_id: int,
    estilo: ElementoEstiloUpdate,
    db: Session = Depends(get_db),
    current_user: Usuario = Depends(get_current_user)
):
    """
    Actualiza el estilo visual individual (color, opacidad, borde) de un elemento adicional dentro de sus propiedades JSONB.
    """
    _assert_elemento(db, current_user, elemento_id)
    try:
        estilo_dict = {k: v for k, v in estilo.dict().items() if v is not None}
        if not estilo_dict:
            return {"message": "Sin cambios"}
        
        # Merge estilo into propiedades JSONB
        sql = """
            UPDATE catastro.elementos_adicionales
            SET propiedades = coalesce(propiedades, '{}'::jsonb) || jsonb_build_object('_estilo', :estilo_json::jsonb)
            WHERE id = :id
        """
        db.execute(text(sql), {"id": elemento_id, "estilo_json": json.dumps(estilo_dict)})
        db.commit()
        return {"message": "Estilo individual actualizado correctamente"}
    except Exception as e:
        db.rollback()
        raise HTTPException(status_code=500, detail=str(e))

@router.delete("/elemento-adicional/{elemento_id}/estilo", dependencies=[Depends(require_permiso("capas_adicionales"))])
async def reset_elemento_estilo(
    elemento_id: int,
    db: Session = Depends(get_db),
    current_user: Usuario = Depends(get_current_user)
):
    """
    Elimina el estilo personalizado individual para volver al estilo por defecto de la capa.
    """
    _assert_elemento(db, current_user, elemento_id)
    try:
        sql = """
            UPDATE catastro.elementos_adicionales
            SET propiedades = propiedades - '_estilo'
            WHERE id = :id
        """
        db.execute(text(sql), {"id": elemento_id})
        db.commit()
        return {"message": "Estilo personalizado reseteado"}
    except Exception as e:
        db.rollback()
        raise HTTPException(status_code=500, detail=str(e))

@router.post("/upload", dependencies=[Depends(require_permiso("importar_shapefile"))])
async def upload_file_drag_drop(
    background_tasks: BackgroundTasks,
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
    current_user: Usuario = Depends(get_current_user)
):
    """
    Endpoint universal para recibir archivos arrastrados (Drag & Drop) protegido por JWT.
    """
    if not file.filename:
        raise HTTPException(status_code=400, detail="No se envió ningún archivo")

    clean_filename = os.path.basename(file.filename)
    temp_path = os.path.join(UPLOAD_TEMP_DIR, f"{uuid.uuid4().hex}_{clean_filename}")
    with open(temp_path, "wb") as buffer:
        shutil.copyfileobj(file.file, buffer)

    ext = clean_filename.split('.')[-1].lower()

    # 1. ES ORTOFOTO
    if ext in ['tif', 'tiff', 'ecw', 'jp2']:
        from app.core.permisos import tiene_permiso
        if not tiene_permiso(current_user, "ortofotos"):
            os.remove(temp_path)
            raise HTTPException(status_code=403, detail="Tu rol no tiene permiso para: Ortofotos.")
        task_id = str(uuid.uuid4())
        background_tasks.add_task(_run_gdal_thread, task_id, temp_path, {})
        return {
            "mensaje": "Ortofoto recibida. Procesando en segundo plano...",
            "task_id": task_id,
            "tipo": "raster"
        }

    # 2. ES VECTOR (Shapefile comprimido o GeoJSON)
    elif ext in ['zip', 'geojson']:
        try:
            target_files = [temp_path]
            extract_dir = None
            
            if ext == 'zip':
                extract_dir = os.path.join(UPLOAD_TEMP_DIR, str(uuid.uuid4()))
                os.makedirs(extract_dir, exist_ok=True)
                with zipfile.ZipFile(temp_path, 'r') as zip_ref:
                    infos = zip_ref.infolist()
                    if len(infos) > 200 or sum(i.file_size for i in infos) > 500 * 1024 * 1024:
                        raise HTTPException(status_code=400, detail="El archivo ZIP excede el límite permitido de seguridad (500 MB descomprimidos o >200 archivos).")
                    base_extract_abs = os.path.abspath(extract_dir)
                    for member in zip_ref.namelist():
                        dest = os.path.abspath(os.path.join(base_extract_abs, member))
                        if not dest.startswith(base_extract_abs + os.sep) and dest != base_extract_abs:
                            raise HTTPException(status_code=400, detail="Archivo ZIP malformado o inseguro (Zip Slip detectado)")
                    zip_ref.extractall(extract_dir)
                
                # Buscar el .shp
                shp_files = [f for f in os.listdir(extract_dir) if f.endswith('.shp')]
                if not shp_files:
                    raise Exception("No se encontró ningún archivo .shp dentro del ZIP.")
                target_files = [os.path.join(extract_dir, f) for f in shp_files]

            # Abrir con OGR (GDAL)
            ogr.UseExceptions()
            
            features_insertados = 0
            features_actualizados = 0
            capas_procesadas = []
            
            for target_file in target_files:
                ds = ogr.Open(target_file)
                if ds is None:
                    continue
    
                layer = ds.GetLayer()
                geom_type = layer.GetGeomType()
                
                srs = layer.GetSpatialRef()
                srid_origen = 32717  # sin .prj se asume el sistema del proyecto (UTM 17S)
                if srs:
                    srs.AutoIdentifyEPSG()
                    epsg = srs.GetAuthorityCode(None)
                    if epsg: srid_origen = int(epsg)
    
                tipo_detectado = ""
                tabla_destino = ""
                
                if geom_type in [ogr.wkbPolygon, ogr.wkbMultiPolygon, ogr.wkbPolygon25D, ogr.wkbMultiPolygon25D]:
                    tipo_detectado = "Polígonos (Predios)"
                    tabla_destino = "catastro.predio"
                elif geom_type in [ogr.wkbLineString, ogr.wkbMultiLineString, ogr.wkbLineString25D, ogr.wkbMultiLineString25D]:
                    tipo_detectado = "Líneas (Linderos)"
                    tabla_destino = "catastro.linea_lindero"
                elif geom_type in [ogr.wkbPoint, ogr.wkbMultiPoint, ogr.wkbPoint25D, ogr.wkbMultiPoint25D]:
                    tipo_detectado = "Puntos (Vértices)"
                    tabla_destino = "catastro.vertice"
                else:
                    # Ignorar capas no soportadas
                    continue
                    
                capa_nombre = tabla_destino.split('.')[1]
                if capa_nombre not in capas_procesadas:
                    capas_procesadas.append(capa_nombre)
    
                # Insertar o actualizar cada feature
                for feature in layer:
                    geom = feature.GetGeometryRef()
                    if not geom: continue
                    
                    wkt = geom.ExportToWkt()
                    
                    feat_id = None
                    if feature.GetFieldIndex("id") >= 0:
                        feat_id = feature.GetField("id")
                        
                    if feat_id:
                        query = text(f"""
                            UPDATE {tabla_destino} 
                            SET geom = ST_Transform(ST_GeomFromText(:wkt, :srid_origen), 32717)
                            WHERE id = :id
                              AND (CAST(:emp AS INTEGER) IS NULL OR empresa_id = :emp)
                        """)
                        res = db.execute(query, {"wkt": wkt, "srid_origen": srid_origen, "id": feat_id, "emp": _emp_filtro(current_user)})
                        if res.rowcount > 0:
                            features_actualizados += 1
                            if tabla_destino == "catastro.predio":
                                _generar_vertices_y_linderos(db, feat_id)
                        else:
                            # Si no existe, lo insertamos solo si es predio (lineas y puntos fallarían por FK)
                            if tabla_destino == "catastro.predio":
                                query = text(f"""
                                    INSERT INTO {tabla_destino} (geom, empresa_id)
                                    VALUES (ST_Transform(ST_GeomFromText(:wkt, :srid_origen), 32717), :emp_ins)
                                    RETURNING id
                                """)
                                res_ins = db.execute(query, {"wkt": wkt, "srid_origen": srid_origen, "emp_ins": getattr(current_user, "id_empresa", None)})
                                features_insertados += 1
                                new_id = res_ins.scalar()
                                _generar_vertices_y_linderos(db, new_id)
                    else:
                        # Sin ID, inserción nueva (solo si es predio para evitar error de FK)
                        if tabla_destino == "catastro.predio":
                            query = text(f"""
                                INSERT INTO {tabla_destino} (geom, empresa_id)
                                VALUES (ST_Transform(ST_GeomFromText(:wkt, :srid_origen), 32717), :emp_ins)
                                RETURNING id
                            """)
                            res_ins = db.execute(query, {"wkt": wkt, "srid_origen": srid_origen, "emp_ins": getattr(current_user, "id_empresa", None)})
                            features_insertados += 1
                            new_id = res_ins.scalar()
                            _generar_vertices_y_linderos(db, new_id)

            db.commit()
            
            if extract_dir: shutil.rmtree(extract_dir)
            os.remove(temp_path)
            
            msg = f"Vector procesado. Insertados: {features_insertados}, Actualizados: {features_actualizados}."
            log_audit(db, "INFO", "PROCESAR_VECTOR", msg)
            
            return {
                "mensaje": msg,
                "tipo": "vector",
                "capa": capas_procesadas[0] if capas_procesadas else "predio"
            }
            
        except Exception as e:
            db.rollback()
            log_audit(db, "ERROR", "PROCESAR_VECTOR_FALLIDO", f"Error al procesar vector: {str(e)}")
            raise HTTPException(status_code=500, detail=f"Error al procesar vector: {str(e)}")
            
    else:
        os.remove(temp_path)
        log_audit(db, "WARNING", "UPLOAD_FORMATO_INVALIDO", "Intento de subir formato no soportado")
        raise HTTPException(status_code=400, detail="Formato no soportado. Usa .tif, .ecw, .zip (shapefile) o .geojson")

@router.delete("/ortofotos/{filename}", dependencies=[Depends(require_permiso("ortofotos"))])
async def delete_ortofoto(filename: str, db: Session = Depends(get_db), current_user: Any = Depends(get_current_user)):
    """Elimina una ortofoto del servidor y la base de datos."""
    filename = os.path.basename(filename)
    q_search = text("SELECT ruta_completa FROM catastro.ortofotos_catalogo WHERE nombre_archivo = :fname")
    result = db.execute(q_search, {"fname": filename}).fetchone()
    
    if not result:
        raise HTTPException(status_code=404, detail="Ortofoto no encontrada")
        
    ruta = result[0]
    
    # 1. Eliminar de BD
    q_delete = text("DELETE FROM catastro.ortofotos_catalogo WHERE nombre_archivo = :fname")
    db.execute(q_delete, {"fname": filename})
    db.commit()
    
    # 2. Eliminar archivos locales o en S3 e invalidar cachés de teselas
    _TILE_SOURCE_CACHE.pop(filename, None)
    try:
        generate_tile_bytes.cache_clear()
    except Exception:
        pass
    try:
        if is_s3_path(ruta):
            import boto3
            from app.core.file_utils import get_s3_bucket_and_prefix
            s3 = boto3.client("s3")
            b_orig, k_orig = get_s3_bucket_and_prefix(ruta)
            if b_orig and k_orig:
                s3.delete_object(Bucket=b_orig, Key=k_orig)
            comp_dir = os.getenv("DIR_ORTOFOTOS_COMPLEMENTOS", "")
            if is_s3_path(comp_dir):
                b_comp, p_comp = get_s3_bucket_and_prefix(comp_dir)
                nombre_base = os.path.splitext(filename)[0]
                for suffix in (f"{nombre_base}.vrt", f"{nombre_base}.vrt.ovr"):
                    k_comp = f"{p_comp.rstrip('/')}/{suffix}" if p_comp else suffix
                    s3.delete_object(Bucket=b_comp, Key=k_comp)
        else:
            if os.path.exists(ruta): os.remove(ruta)
            if os.path.exists(ruta + ".ovr"): os.remove(ruta + ".ovr")
            if os.path.exists(ruta + ".vrt"): os.remove(ruta + ".vrt")
            if os.path.exists(ruta + ".vrt.ovr"): os.remove(ruta + ".vrt.ovr")
    except Exception as e:
        print(f"Error borrando archivo: {e}")
        
    # 3. Recrear VRT Maestro
    try:
        from app.core.ortofoto_service import VRT_FILE
        from osgeo import gdal
        gdal.UseExceptions()
        fotos_db = db.execute(text("SELECT ruta_completa FROM catastro.ortofotos_catalogo WHERE tipo_archivo != 'vrt'")).fetchall()
        rutas_vrt = [f[0] for f in fotos_db if os.path.exists(f[0])]
        if rutas_vrt:
            gdal.BuildVRT(VRT_FILE, rutas_vrt)
        elif os.path.exists(VRT_FILE):
            os.remove(VRT_FILE) # Si no quedan ortofotos, borrar el maestro
    except Exception as e:
        print(f"Error reconstruyendo VRT al borrar: {e}")
        
    log_audit(db, "INFO", "ELIMINAR_ORTOFOTO", f"Ortofoto eliminada: {filename}")
        
    return {"mensaje": f"Ortofoto {filename} eliminada correctamente"}

@router.post("/ortofotos/catalogar-masivo", dependencies=[Depends(require_permiso("ortofotos"))])
async def iniciar_catalogacion_masiva(db: Session = Depends(get_db), current_user: Usuario = Depends(get_current_user)):
    """Inicia el proceso de catalogación masiva (Mosaico y Pirámides) en segundo plano."""
    if not current_user.id_empresa:
        raise HTTPException(status_code=400, detail="Debe seleccionar o pertenecer a una empresa para catalogar")
        
    task_id = run_catalogacion_masiva(db, current_user.id_empresa)
    return {"message": "Proceso de catalogación masiva iniciado", "task_id": task_id}


# --- TILE SERVER (Ortofotos) ---

def get_vrt_path():
    try:
        from app.core.database import SessionLocal
        db = SessionLocal()
        result = db.execute(text("SELECT ruta_completa FROM catastro.ortofotos_catalogo WHERE nombre_archivo = 'ortofotos.vrt'")).fetchone()
        db.close()
        if result:
            rc = result[0]
            if rc.startswith("s3://"):
                return get_gdal_path(rc)
            elif os.path.exists(rc):
                return rc
    except Exception as e:
        print("Error obteniendo VRT de la BD:", e)
        
    fallback = os.getenv("DIR_ORTOFOTOS_COMPLEMENTOS")
    if fallback:
        return get_gdal_path(fallback, "ortofotos.vrt")
    return None

VRT_FILE = get_vrt_path()

@router.get("/catalog")
def get_catalog(
    empresa_id: Optional[int] = None,
    proyecto_id: Optional[int] = None,
    current_user: Usuario = Depends(get_current_user), 
    db: Session = Depends(get_db)
):
    """Devuelve los cuadros rojos del catálogo en formato GeoJSON para pintar en la web"""
    try:
        role_name = current_user.rol.nombre if (hasattr(current_user, 'rol') and current_user.rol) else getattr(current_user, 'role', '')
        if role_name and role_name.lower() in ["superadmin", "superadministrador"]:
            target_empresa_id = empresa_id
        else:
            target_empresa_id = current_user.id_empresa

        query = text("""
            SELECT 
                id, 
                nombre_archivo, 
                ruta_completa, 
                ST_AsGeoJSON(ST_Transform(geom, 4326))::json as geometry 
            FROM catastro.ortofotos_catalogo
            WHERE nombre_archivo != 'ortofotos.vrt' 
              AND (CAST(:empresa_id AS INTEGER) IS NULL OR empresa_id = :empresa_id)
              AND (CAST(:proyecto_id AS INTEGER) IS NULL OR proyecto_id = :proyecto_id OR proyecto_id IS NULL)
        """)
        rows = db.execute(query, {"empresa_id": target_empresa_id, "proyecto_id": proyecto_id}).mappings().fetchall()
        
        features = []
        for row in rows:
            feature = {
                "type": "Feature",
                "properties": {
                    "id": row["id"],
                    "nombre_archivo": row["nombre_archivo"],
                    "ruta_completa": row["ruta_completa"]
                },
                "geometry": row["geometry"]
            }
            features.append(feature)
            
        return JSONResponse(content={
            "type": "FeatureCollection",
            "features": features
        })
    except Exception as e:
        return JSONResponse(status_code=500, content={"error": str(e)})

def num2deg(xtile, ytile, zoom):
    n = 2.0 ** zoom
    lon_deg = xtile / n * 360.0 - 180.0
    lat_rad = math.atan(math.sinh(math.pi * (1 - 2 * ytile / n)))
    lat_deg = math.degrees(lat_rad)
    return lon_deg, lat_deg

def tile_bounds_web_mercator(x, y, z):
    R = 6378137.0 
    origin_shift = 2.0 * math.pi * R / 2.0
    initial_resolution = 2.0 * math.pi * R / 256.0
    res = initial_resolution / (2.0 ** z)
    
    minx = (x * 256.0) * res - origin_shift
    maxy = origin_shift - (y * 256.0) * res
    maxx = ((x + 1) * 256.0) * res - origin_shift
    miny = origin_shift - ((y + 1) * 256.0) * res
    return minx, miny, maxx, maxy

tile_semaphore = threading.Semaphore(max(6, (os.cpu_count() or 4) * 2))

@functools.lru_cache(maxsize=1024)
def generate_tile_bytes(z: int, x: int, y: int, source_file: str) -> bytes:
    with tile_semaphore:
        minx, miny, maxx, maxy = tile_bounds_web_mercator(x, y, z)
        # Respetar CRS nativo del GeoTIFF/VRT; solo usar EPSG:32717 como fallback si carece de metadatos SRS
        src_srs = None
        try:
            ds_probe = gdal.Open(source_file)
            if ds_probe is not None and not ds_probe.GetProjection():
                src_srs = "EPSG:32717"
            ds_probe = None
        except Exception:
            src_srs = "EPSG:32717"

        warp_kwargs = dict(
            format="MEM",
            outputBounds=[minx, miny, maxx, maxy],
            dstSRS="EPSG:3857",
            width=256,
            height=256,
            resampleAlg="nearest",
            srcNodata="0 0 0",
            dstAlpha=True
        )
        if src_srs:
            warp_kwargs["srcSRS"] = src_srs
        warp_opts = gdal.WarpOptions(**warp_kwargs)
        
        ds = gdal.Warp("", source_file, options=warp_opts)
        if ds is None:
            print(f"GDAL Warp failed for {source_file}: {gdal.GetLastErrorMsg()}")
            return None
            
        band_count = ds.RasterCount
        band_list = None
        if band_count > 4:
            band_list = [1, 2, 3, band_count]  
        elif band_count == 4:
            band_list = [1, 2, 3, 4] 
        elif band_count == 3:
            band_list = [1, 2, 3] 
            
        png_opts = gdal.TranslateOptions(format="PNG", bandList=band_list)
        png_path = f"/vsimem/tile_{z}_{x}_{y}_{abs(hash(source_file))}.png"
        png_ds = gdal.Translate(png_path, ds, options=png_opts)
        if png_ds is None:
            print(f"GDAL Translate failed: {gdal.GetLastErrorMsg()}")
            return None
        png_ds = None 
        
        f = gdal.VSIFOpenL(png_path, "rb")
        if f is None: 
            print(f"VSIFOpenL failed: {gdal.GetLastErrorMsg()}")
            return None
        gdal.VSIFSeekL(f, 0, 2)
        size = gdal.VSIFTellL(f)
        gdal.VSIFSeekL(f, 0, 0)
        png_data = gdal.VSIFReadL(1, size, f)
        gdal.VSIFCloseL(f)
        gdal.Unlink(png_path)
        ds = None
        
        return bytes(png_data)

# Cache en memoria para rutas de archivos y no saturar la base de datos por cada tile
_TILE_SOURCE_CACHE = {}
_TILE_NAME_RE = re.compile(r"^[\w][\w \-\.\(\)]{0,200}\.(tif|tiff|ecw|jp2|vrt)$", re.IGNORECASE)


def _ortofoto_en_catalogo(filename: str) -> bool:
    """Solo se sirven ortofotos registradas en el catálogo (evita path traversal / SSRF)."""
    if not filename or not _TILE_NAME_RE.match(filename):
        return False
    if any(t in filename for t in ("/", "\\", "..")) or filename.lower().startswith("/vsi"):
        return False
    from app.core.database import SessionLocal
    with SessionLocal() as db_session:
        row = db_session.execute(text("SELECT 1 FROM catastro.ortofotos_catalogo WHERE nombre_archivo = :f LIMIT 1"),
                                 {"f": filename}).first()
    return row is not None

@router.get("/tiles/{z}/{x}/{y}.png")
def get_tile(z: int, x: int, y: int, filename: str = None):
    gdal.UseExceptions()
    
    try:
        source_file = VRT_FILE
        if filename:
            if filename not in _TILE_SOURCE_CACHE and not _ortofoto_en_catalogo(filename):
                return Response(status_code=404)
            if len(_TILE_SOURCE_CACHE) > 5000:
                _TILE_SOURCE_CACHE.clear()
            if filename in _TILE_SOURCE_CACHE:
                source_file = _TILE_SOURCE_CACHE[filename]
            else:
                base_orig = os.getenv("DIR_ORTOFOTOS_ORIGINALES")
                comp_dir = os.getenv("DIR_ORTOFOTOS_COMPLEMENTOS")
                
                # Check if VRT exists in complementos
                nombre_base = os.path.splitext(filename)[0]
                vrt_name = f"{nombre_base}.vrt"
                
                s3_vrt_path = f"{comp_dir.rstrip('/')}/{vrt_name}" if is_s3_path(comp_dir or "") else os.path.join(comp_dir or "", vrt_name)
                
                if comp_dir and check_path_exists(s3_vrt_path):
                    source_file = get_gdal_path(comp_dir, vrt_name)
                elif base_orig:
                    source_file = get_gdal_path(base_orig, filename)
                else:
                    # Fallback to DB on demand without holding a persistent session per tile
                    from app.core.database import SessionLocal
                    with SessionLocal() as db_session:
                        q = text("SELECT ruta_completa FROM catastro.ortofotos_catalogo WHERE nombre_archivo = :fname")
                        result = db_session.execute(q, {"fname": filename}).fetchone()
                        if result:
                            rc = result[0]
                            source_file = get_gdal_path(rc) if is_s3_path(rc) else rc
                
                _TILE_SOURCE_CACHE[filename] = source_file
                    
        png_data = generate_tile_bytes(z, x, y, source_file)
        
        if not png_data:
            return Response(status_code=404, headers={"Cache-Control": "public, max-age=3600"})
            
        return Response(content=png_data, media_type="image/png", headers={
            "Cache-Control": "public, max-age=604800, immutable"
        })
        
    except Exception:
        logging.exception("Error generando tesela %s/%s/%s", z, x, y)
        return Response(status_code=500, content="Tile error")





@router.put("/predios/{id_o_codigo}/carta-topografica", status_code=status.HTTP_200_OK, dependencies=[Depends(require_permiso("editar_predio"))])
async def update_predio_carta(
    id_o_codigo: str, 
    carta_data: schemas.PredioCartaUpdate, 
    db: Session = Depends(get_db), 
    current_user: Usuario = Depends(get_current_user)
):
    """
    Actualizar el código, nombre y cuadrícula de la carta topográfica en el predio.
    Soporta ID numérico o código catastral. También registra automáticamente la carta en el catálogo global si no existe.
    """
    if id_o_codigo.isdigit():
        assert_predio_access(db, current_user, int(id_o_codigo))
    else:
        assert_predio_access_por_codigo(db, current_user, id_o_codigo)
    cod_carta = (carta_data.codigo_carta or "").strip()
    nom_carta = (carta_data.nombre_carta or "").strip()
    cuad_carta = (carta_data.cuadricula_carta or "ZONA 17S").strip()
    sec = carta_data.sector.strip().upper() if carta_data.sector and carta_data.sector.strip() else None
    parr = carta_data.parroquia.strip().upper() if carta_data.parroquia and carta_data.parroquia.strip() else None

    if id_o_codigo.isdigit():
        query = text("""
            UPDATE catastro.predio 
            SET codigo_carta = :codigo, nombre_carta = :nombre, cuadricula_carta = :cuadricula,
                sector = :sector, parroquia = COALESCE(:parroquia, parroquia)
            WHERE id = :id_or_cod
        """)
        params = {"codigo": cod_carta or None, "nombre": nom_carta or None, "cuadricula": cuad_carta or None, "sector": sec, "parroquia": parr, "id_or_cod": int(id_o_codigo)}
    else:
        query = text("""
            UPDATE catastro.predio 
            SET codigo_carta = :codigo, nombre_carta = :nombre, cuadricula_carta = :cuadricula,
                sector = :sector, parroquia = COALESCE(:parroquia, parroquia)
            WHERE cod_catastral = :id_or_cod
              AND (CAST(:emp AS INTEGER) IS NULL OR empresa_id = :emp)
        """)
        params = {"codigo": cod_carta or None, "nombre": nom_carta or None, "cuadricula": cuad_carta or None, "sector": sec, "parroquia": parr, "id_or_cod": id_o_codigo, "emp": _emp_filtro(current_user)}
    
    result = db.execute(query, params)
    if result.rowcount == 0:
        raise HTTPException(status_code=404, detail="Predio no encontrado")
        
    # Auto-registrar en catalogo global si tiene codigo o nombre
    if cod_carta or nom_carta:
        try:
            check_q = text("SELECT id FROM catastro.cartas_topograficas WHERE (codigo = :codigo AND :codigo != '') OR (nombre = :nombre AND :nombre != '')")
            existing = db.execute(check_q, {"codigo": cod_carta or "", "nombre": nom_carta or ""}).fetchone()
            if not existing and (cod_carta or nom_carta):
                ins_q = text("""
                    INSERT INTO catastro.cartas_topograficas (codigo, nombre, cuadricula)
                    VALUES (:codigo, :nombre, :cuadricula)
                """)
                db.execute(ins_q, {"codigo": cod_carta or "S/C", "nombre": nom_carta or "SIN NOMBRE", "cuadricula": cuad_carta})
        except Exception as e:
            logging.warning(f"Error auto-registrando en cartas_topograficas: {e}")
            
    db.commit()
    return {"message": "Carta topográfica actualizada exitosamente", "codigo_carta": cod_carta, "nombre_carta": nom_carta, "cuadricula_carta": cuad_carta}

@router.get("/cartas-topograficas", response_model=List[schemas.CartaTopografica])
async def get_cartas_topograficas(db: Session = Depends(get_db), current_user: Usuario = Depends(get_current_user)):
    """
    Obtener el catálogo global de cartas topográficas registradas en la base de datos.
    """
    query = text("SELECT id, codigo, nombre, cuadricula, escala, fecha_creacion FROM catastro.cartas_topograficas ORDER BY nombre ASC, codigo ASC")
    res = db.execute(query).mappings().all()
    return [schemas.CartaTopografica(**dict(r)) for r in res]

@router.post("/cartas-topograficas", response_model=schemas.CartaTopografica, status_code=status.HTTP_201_CREATED, dependencies=[Depends(require_permiso("cartas_topograficas"))])
async def create_carta_topografica(carta: schemas.CartaTopograficaCreate, db: Session = Depends(get_db), current_user: Usuario = Depends(get_current_user)):
    """
    Registrar una nueva carta topográfica en el catálogo global.
    """
    query = text("""
        INSERT INTO catastro.cartas_topograficas (codigo, nombre, cuadricula, escala)
        VALUES (:codigo, :nombre, :cuadricula, :escala)
        RETURNING id, codigo, nombre, cuadricula, escala, fecha_creacion
    """)
    res = db.execute(query, {
        "codigo": carta.codigo.strip(),
        "nombre": carta.nombre.strip(),
        "cuadricula": carta.cuadricula or "ZONA 17S",
        "escala": carta.escala or "1:50000"
    }).mappings().first()
    db.commit()
    return schemas.CartaTopografica(**dict(res))


from app.services.cad_service import procesar_archivo_dxf

@router.post("/import-dxf", dependencies=[Depends(require_permiso("cartas_topograficas"))])
def import_dxf_file(
    file: UploadFile = File(...),
    srid: int = Form(32717),
    codigo: Optional[str] = Form(None),
    nombre: Optional[str] = Form(None),
    cuadricula: Optional[str] = Form(None),
    escala: Optional[str] = Form("1:50000"),
    db: Session = Depends(get_db),
    current_user: Usuario = Depends(get_current_user)
):
    """
    Importa un archivo CAD .dxf y almacena sus entidades vectoriales clasificadas por capa en PostGIS.
    """
    if not file.filename.lower().endswith('.dxf'):
        raise HTTPException(status_code=400, detail="El archivo debe tener extension .dxf")

    safe_filename = os.path.basename(file.filename)
    temp_path = os.path.join(UPLOAD_TEMP_DIR, f"{uuid.uuid4().hex}_{safe_filename}")
    with open(temp_path, "wb") as buffer:
        shutil.copyfileobj(file.file, buffer)

    try:
        resultado = procesar_archivo_dxf(
            temp_path,
            nombre_archivo=safe_filename,
            db=db,
            srid=srid,
            codigo=codigo,
            nombre=nombre,
            cuadricula=cuadricula,
            escala=escala
        )
        log_audit(db, "INFO", "CAD_IMPORTED", f"Archivo CAD {safe_filename} importado exitosamente", current_user.id_usuario)
        _CAD_GEOJSON_CACHE.clear()
        return {"message": "Archivo CAD DXF importado exitosamente", "data": resultado}
    except ValueError as ve:
        err_msg = str(ve)
        if isinstance(ve, UnicodeDecodeError) or "codec can't decode" in err_msg or "ogr2ogr" in err_msg:
            import traceback
            log_audit(
                db, 
                "ERROR", 
                "SHAPEFILE_IMPORT_ERROR", 
                f"Error inesperado al procesar shapefile: {err_msg}\n\nTraceback:\n{traceback.format_exc()}", 
                current_user.id_usuario, 
                enviar_alerta=True
            )
            raise HTTPException(
                status_code=500, 
                detail="Error inesperado al procesar el archivo. El equipo de soporte ha sido notificado por correo. Por favor, consulte con soporte técnico."
            )
        raise HTTPException(status_code=400, detail=err_msg)
    except Exception as e:
        import traceback
        log_audit(
            db, 
            "ERROR", 
            "SHAPEFILE_IMPORT_ERROR", 
            f"Error crítico al procesar shapefile: {str(e)}\n\nTraceback:\n{traceback.format_exc()}", 
            current_user.id_usuario, 
            enviar_alerta=True
        )
        raise HTTPException(
            status_code=500, 
            detail="Error inesperado al procesar el archivo. El equipo de soporte ha sido notificado por correo. Por favor, consulte con soporte técnico."
        )
    finally:
        if os.path.exists(temp_path):
            os.remove(temp_path)

class CartaMetadataUpdate(BaseModel):
    nombre_archivo: str
    codigo: Optional[str] = None
    nombre: Optional[str] = None
    cuadricula: Optional[str] = None
    escala: Optional[str] = "1:50000"

@router.put("/cad-archivos/metadata", dependencies=[Depends(require_permiso("cartas_topograficas"))])
def update_cad_metadata(
    data: CartaMetadataUpdate,
    db: Session = Depends(get_db),
    current_user: Usuario = Depends(get_current_user)
):
    """
    Actualiza el nombre, codigo, cuadricula y escala de una carta topografica CAD vinculada por nombre_archivo.
    """
    nombre_arch = data.nombre_archivo.strip()
    final_codigo = (data.codigo or "").strip().upper()
    final_nombre = (data.nombre or "").strip().upper()
    final_cuad = (data.cuadricula or "").strip().upper()
    final_escala = (data.escala or "1:50000").strip()

    db.execute(text("""
        INSERT INTO catastro.cartas_topograficas (nombre_archivo, codigo, nombre, cuadricula, escala, fecha_creacion)
        VALUES (:nombre_archivo, :codigo, :nombre, :cuadricula, :escala, NOW())
        ON CONFLICT (nombre_archivo) DO UPDATE
        SET codigo = EXCLUDED.codigo,
            nombre = EXCLUDED.nombre,
            cuadricula = EXCLUDED.cuadricula,
            escala = EXCLUDED.escala;
    """), {
        "nombre_archivo": nombre_arch,
        "codigo": final_codigo,
        "nombre": final_nombre,
        "cuadricula": final_cuad,
        "escala": final_escala
    })
    db.commit()
    _CAD_GEOJSON_CACHE.clear()
    log_audit(db, "UPDATE", "CARTA_METADATA_UPDATED", f"Metadatos de carta {final_nombre} actualizados", current_user.id_usuario)
    return {"message": "Metadatos actualizados correctamente", "data": data.dict()}

class DefaultCartaRequest(BaseModel):
    empresa_id: int
    nombre_archivo: Optional[str] = None

@router.post("/cad-archivos/predeterminada", dependencies=[Depends(require_permiso("cartas_topograficas"))])
async def set_default_cad_archivo(
    req: DefaultCartaRequest,
    db: Session = Depends(get_db),
    current_user: Any = Depends(get_current_user)
):
    req.empresa_id = empresa_efectiva(current_user, req.empresa_id)
    emp = db.execute(text("SELECT id, nombre, parametros FROM catastro.empresa WHERE id = :id"), {"id": req.empresa_id}).mappings().first()
    if not emp:
        raise HTTPException(status_code=404, detail="Empresa no encontrada")
    
    params = dict(emp["parametros"] or {})
    if req.nombre_archivo and req.nombre_archivo.strip():
        params["carta_predeterminada"] = req.nombre_archivo.strip()
    else:
        params.pop("carta_predeterminada", None)
    
    import json
    db.execute(
        text("UPDATE catastro.empresa SET parametros = :params WHERE id = :id"),
        {"id": req.empresa_id, "params": json.dumps(params)}
    )
    db.commit()
    log_audit(db, "UPDATE", "CARTA_DEFAULT_SET", f"Carta {req.nombre_archivo} configurada como predeterminada para {emp['nombre']}", current_user.id_usuario)
    return {"message": "Carta predeterminada actualizada", "carta_predeterminada": params.get("carta_predeterminada"), "parametros": params}

@router.get("/cad-archivos")
async def get_cad_archivos(empresa_id: Optional[int] = None, db: Session = Depends(get_db), current_user: Any = Depends(get_current_user)):
    """
    Obtiene la lista de archivos CAD importados y sus capas detectadas vinculadas exactamente por nombre_archivo.
    """
    target_empresa_id = empresa_efectiva(current_user, empresa_id, requerida=False)
    default_carta = None
    if target_empresa_id:
        emp = db.execute(text("SELECT parametros FROM catastro.empresa WHERE id = :id"), {"id": target_empresa_id}).mappings().first()
        if emp and emp.get("parametros"):
            default_carta = emp["parametros"].get("carta_predeterminada")

    query = text("""
        SELECT 
            COALESCE(c.nombre_archivo, ct.nombre_archivo) as nombre_archivo,
            COALESCE(c.formato_origen, 'dxf') as formato_origen,
            COUNT(c.id) as total_elementos,
            COALESCE(array_agg(DISTINCT c.capa_cad) FILTER (WHERE c.capa_cad IS NOT NULL), ARRAY[]::varchar[]) as capas,
            COALESCE(MAX(c.fecha_subida), MAX(ct.fecha_creacion)) as fecha_subida,
            COALESCE(MAX(ct.codigo), '') as codigo,
            COALESCE(MAX(ct.nombre), '') as nombre,
            COALESCE(MAX(ct.cuadricula), '') as cuadricula,
            COALESCE(MAX(ct.escala), '1:50000') as escala,
            MAX(ct.id) as carta_id
        FROM catastro.capas_cad_cartas c
        FULL OUTER JOIN catastro.cartas_topograficas ct ON LOWER(ct.nombre_archivo) = LOWER(c.nombre_archivo)
        WHERE COALESCE(c.nombre_archivo, ct.nombre_archivo) IS NOT NULL
        GROUP BY COALESCE(c.nombre_archivo, ct.nombre_archivo), c.formato_origen
        ORDER BY fecha_subida DESC NULLS LAST
    """)
    rows = db.execute(query).mappings().all()
    return [
        {
            "nombre_archivo": r["nombre_archivo"],
            "formato_origen": r["formato_origen"] or "dxf",
            "total_elementos": r["total_elementos"] or 0,
            "capas": sorted(r["capas"]) if r["capas"] else [],
            "fecha_subida": r["fecha_subida"],
            "codigo": r["codigo"] or "",
            "nombre": r["nombre"] or "",
            "cuadricula": r["cuadricula"] or "",
            "escala": r["escala"] or "1:50000",
            "carta_id": r["carta_id"],
            "es_predeterminada": bool(default_carta and r["nombre_archivo"] and r["nombre_archivo"].strip().lower() == default_carta.strip().lower())
        } for r in rows
    ]

_CAD_GEOJSON_CACHE = {}

@router.get("/cad-layers/geojson")
async def get_cad_layers_geojson(
    archivo: Optional[str] = None,
    layers: Optional[str] = None,
    simplify: Optional[float] = 1.0,
    bbox: Optional[str] = None,
    db: Session = Depends(get_db),
    current_user: Usuario = Depends(get_current_user)
):
    """
    Obtiene el GeoJSON de las entidades CAD de forma ultra-optimizada con simplificacion geometrica, filtrado por bbox y cache en memoria.
    """
    cache_key = f"{archivo}_{layers}_{simplify}_{bbox}"
    if cache_key in _CAD_GEOJSON_CACHE:
        return Response(
            content=_CAD_GEOJSON_CACHE[cache_key],
            media_type="application/json",
            headers={"Cache-Control": "public, max-age=1800"}
        )

    where_clauses = ["geom IS NOT NULL"]
    params = {}

    if not archivo or not archivo.strip():
        archivo = "NIV-D3catarama-D1ventanas-C2puertopechiche-C4puebloviejo.dxf"

    if archivo:
        where_clauses.append("nombre_archivo = :archivo")
        params["archivo"] = archivo

    if layers:
        layer_list = [l.strip().upper() for l in layers.split(",") if l.strip()]
        if layer_list:
            where_clauses.append("UPPER(capa_cad) = ANY(:layer_list)")
            params["layer_list"] = layer_list

    if bbox:
        try:
            parts = [float(x.strip()) for x in bbox.split(",")]
            if len(parts) == 4:
                min_x, min_y, max_x, max_y = parts
                where_clauses.append("ST_Intersects(geom, ST_Transform(ST_MakeEnvelope(:min_x, :min_y, :max_x, :max_y, 4326), 32717))")
                params["min_x"] = min_x
                params["min_y"] = min_y
                params["max_x"] = max_x
                params["max_y"] = max_y
        except Exception:
            pass

    where_sql = " AND ".join(where_clauses)
    
    geom_expr = "ST_Transform(geom, 4326)"
    if simplify and float(simplify) > 0:
        geom_expr = f"ST_Transform(ST_Simplify(geom, {float(simplify)}), 4326)"

    query = f"""
        SELECT json_build_object(
            'type', 'FeatureCollection',
            'features', coalesce(json_agg(
                json_build_object(
                    'type', 'Feature',
                    'id', id,
                    'geometry', ST_AsGeoJSON({geom_expr})::json,
                    'properties', json_build_object(
                        'id', id,
                        'archivo', nombre_archivo,
                        'capa_cad', capa_cad,
                        'tipo_geometria', tipo_geometria,
                        'texto', texto,
                        'color', color
                    )
                )
            ), '[]'::json)
        )::text
        FROM catastro.capas_cad_cartas
        WHERE {where_sql};
    """

    try:
        result = db.execute(text(query), params).scalar()
        content_res = result or '{"type": "FeatureCollection", "features": []}'
        if len(_CAD_GEOJSON_CACHE) > 500:
            _CAD_GEOJSON_CACHE.clear()
        _CAD_GEOJSON_CACHE[cache_key] = content_res

        return Response(
            content=content_res, 
            media_type="application/json",
            headers={"Cache-Control": "public, max-age=1800"}
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error obteniendo GeoJSON CAD: {str(e)}")

@router.delete("/cad-archivos/{nombre_archivo}/capas/{capa_cad}")
async def delete_cad_capa(
    nombre_archivo: str,
    capa_cad: str,
    db: Session = Depends(get_db),
    current_user: Any = Depends(get_current_user)
):
    role_name = current_user.rol.nombre.lower() if (current_user.rol and current_user.rol.nombre) else ""
    has_perm = role_name in ["superadmin", "superadministrador", "admin", "administrador"]
    if not has_perm and current_user.rol and current_user.rol.permisos:
        has_perm = bool(current_user.rol.permisos.get("cartas_topograficas"))
    if not has_perm:
        raise HTTPException(status_code=403, detail="No tienes permisos para eliminar capas CAD.")

    clean_file = nombre_archivo.strip()
    clean_capa = capa_cad.strip()
    try:
        db.execute(
            text("DELETE FROM catastro.capas_cad_cartas WHERE (LOWER(nombre_archivo) = LOWER(:archivo) OR nombre_archivo = :archivo) AND (LOWER(capa_cad) = LOWER(:capa) OR capa_cad = :capa)"),
            {"archivo": clean_file, "capa": clean_capa}
        )
        count = db.execute(
            text("SELECT COUNT(*) FROM catastro.capas_cad_cartas WHERE LOWER(nombre_archivo) = LOWER(:archivo)"),
            {"archivo": clean_file}
        ).scalar()
        if count == 0:
            db.execute(
                text("DELETE FROM catastro.cartas_topograficas WHERE LOWER(nombre_archivo) = LOWER(:archivo) OR nombre_archivo = :archivo"),
                {"archivo": clean_file}
            )
        db.commit()
        _CAD_GEOJSON_CACHE.clear()
        log_audit(db, "DELETE", "CAD_CAPA_DELETED", f"Capa {clean_capa} de {clean_file} eliminada por {current_user.username}", current_user.id_usuario)
        return {"message": f"Capa {capa_cad} eliminada exitosamente"}
    except Exception as e:
        db.rollback()
        raise HTTPException(status_code=500, detail=str(e))

@router.delete("/cad-archivos/{nombre_archivo}")
async def delete_cad_archivo(nombre_archivo: str, db: Session = Depends(get_db), current_user: Any = Depends(get_current_user)):
    """
    Elimina un archivo CAD y todas sus capas asociadas (requiere Administrador o Superadmin).
    """
    role_name = current_user.rol.nombre.lower() if (current_user.rol and current_user.rol.nombre) else ""
    has_perm = role_name in ["superadmin", "superadministrador", "admin", "administrador"]
    if not has_perm and current_user.rol and current_user.rol.permisos:
        has_perm = bool(current_user.rol.permisos.get("cartas_topograficas"))
    if not has_perm:
        raise HTTPException(status_code=403, detail="Se requiere rol de Administrador para eliminar archivos CAD.")

    clean_file = nombre_archivo.strip()
    try:
        db.execute(text("DELETE FROM catastro.capas_cad_cartas WHERE LOWER(nombre_archivo) = LOWER(:archivo) OR nombre_archivo = :archivo"), {"archivo": clean_file})
        db.execute(text("DELETE FROM catastro.cartas_topograficas WHERE LOWER(nombre_archivo) = LOWER(:archivo) OR nombre_archivo = :archivo"), {"archivo": clean_file})
        
        db.execute(text("""
            UPDATE catastro.empresa 
            SET parametros = parametros - 'carta_predeterminada'
            WHERE parametros->>'carta_predeterminada' = :archivo
               OR LOWER(parametros->>'carta_predeterminada') = LOWER(:archivo)
        """), {"archivo": clean_file})
        
        db.commit()
        _CAD_GEOJSON_CACHE.clear()
        log_audit(db, "DELETE", "CAD_FILE_DELETED", f"Archivo CAD {clean_file} eliminado por {current_user.username}", current_user.id_usuario)
        return {"message": f"Archivo CAD {nombre_archivo} eliminado exitosamente"}
    except Exception as e:
        db.rollback()
        raise HTTPException(status_code=500, detail=str(e))


class FraccionarRequest(BaseModel):
    matrizId: int
    lote1: dict
    lote2: dict

@router.post("/predios/fraccionar", dependencies=[Depends(require_permiso("fraccionar_predio"))])
async def fraccionar_predio(
    req: FraccionarRequest,
    db: Session = Depends(get_db),
    current_user: Any = Depends(get_current_user)
):
    """
    Fraccionamiento catastral atómico:
    1. El lote matriz se mantiene vigente con su geometría general hasta fin de año (fecha_baja = 'YYYY-12-31').
    2. Se crea el Lote 1 (remanente con nueva geometría) con vigencia a partir del siguiente año fiscal ('YYYY+1-01-01').
    3. Se crea el Lote 2 (fracción desmembrada) con vigencia a partir del siguiente año fiscal ('YYYY+1-01-01').
    """
    from datetime import datetime
    import json
    curr_year = datetime.now().year
    end_curr_year = f"{curr_year}-12-31 23:59:59"
    next_fiscal_year = f"{curr_year + 1}-01-01 00:00:00"

    # 1. Verificar lote matriz
    # Bloquear la fila del matriz para evitar dos fraccionamientos simultáneos
    matriz = db.execute(text("SELECT * FROM catastro.predio WHERE id = :id FOR UPDATE"), {"id": req.matrizId}).mappings().first()
    if not matriz:
        raise HTTPException(status_code=404, detail="Predio matriz no encontrado")
    if not es_superadmin(current_user) and matriz.get("empresa_id") != getattr(current_user, "id_empresa", None):
        raise HTTPException(status_code=404, detail="Predio matriz no encontrado")
    fb = matriz.get("fecha_baja")
    if (matriz.get("estado") or "").lower() == "inactivo" or (fb is not None and str(fb) <= datetime.now().date().isoformat()):
        raise HTTPException(status_code=409, detail="El predio matriz ya no está vigente; no se puede fraccionar.")

    user_id = getattr(current_user, 'id_usuario', None) or getattr(current_user, 'id', None)
    if es_superadmin(current_user):
        empresa_to_use = req.lote2.get("empresa_id") or matriz.get("empresa_id") or getattr(current_user, 'id_empresa', None)
    else:
        empresa_to_use = matriz.get("empresa_id")
    proyecto_to_use = req.lote2.get("proyecto_id") or matriz.get("proyecto_id")

    try:
        # Guardar geometría matriz en historial
        db.execute(text("""
            INSERT INTO catastro.predio_historial (predio_id, area_ha, geom, modificado_por, observacion)
            SELECT id, area_ha, geom, :uid, 'Geometría previa a fraccionamiento catastral'
            FROM catastro.predio WHERE id = :id
        """), {"uid": user_id, "id": req.matrizId})

        # Dar de baja al predio matriz al final del año fiscal
        db.execute(text("""
            UPDATE catastro.predio 
            SET fecha_baja = :fb, estado = 'Activo'
            WHERE id = :id
        """), {"fb": end_curr_year, "id": req.matrizId})

        # Posesionario para Lote 2
        lote2_pos_id = req.lote2.get("posesionario_id")
        if not lote2_pos_id and req.lote2.get("cedula") and req.lote2.get("nombre"):
            # Buscar o crear posesionario
            pos_row = db.execute(text("SELECT id FROM catastro.posesionario WHERE cedula = :c"), {"c": req.lote2["cedula"].strip()}).fetchone()
            if pos_row:
                lote2_pos_id = pos_row[0]
            else:
                ins_pos = db.execute(text("""
                    INSERT INTO catastro.posesionario (cedula, nombre, empresa_id)
                    VALUES (:c, :n, :e) RETURNING id
                """), {"c": req.lote2["cedula"].strip(), "n": req.lote2["nombre"].strip(), "e": empresa_to_use}).fetchone()
                lote2_pos_id = ins_pos[0]

        # Inserción Lote 1 (Remanente con nueva geometría a partir del próximo año)
        l1_geom_str = json.dumps(req.lote1["geometry"])
        l1_cod = req.lote1["cod_catastral"].strip()
        db.execute(text("""
            INSERT INTO catastro.codigo_catastral (codigo, posesionario_id, empresa_id, activo)
            VALUES (:c, :p, :e, true) ON CONFLICT (codigo) DO NOTHING
        """), {"c": l1_cod, "p": matriz.get("posesionario_id"), "e": empresa_to_use})

        ins_l1 = db.execute(text("""
            INSERT INTO catastro.predio (
                posesionario_id, cod_catastral, geom, area_ha, empresa_id, proyecto_id,
                id_provincia, id_canton, id_ciudad, creado_por, predio_padre_id, fecha_creacion, estado
            )
            VALUES (
                :posesionario_id, :cod_catastral, ST_Transform(ST_SetSRID(ST_GeomFromGeoJSON(:geom), 4326), 32717),
                :area_ha, :empresa_id, :proyecto_id, :id_provincia, :id_canton, :id_ciudad, :creado_por,
                :predio_padre_id, :fecha_creacion, 'Activo'
            ) RETURNING id
        """), {
            "posesionario_id": matriz.get("posesionario_id"),
            "cod_catastral": l1_cod,
            "geom": l1_geom_str,
            "area_ha": req.lote1.get("area_ha") or 0.0,
            "empresa_id": empresa_to_use,
            "proyecto_id": proyecto_to_use,
            "id_provincia": matriz.get("id_provincia"),
            "id_canton": matriz.get("id_canton"),
            "id_ciudad": matriz.get("id_ciudad"),
            "creado_por": user_id,
            "predio_padre_id": req.matrizId,
            "fecha_creacion": next_fiscal_year
        })
        lote1_id = ins_l1.scalar()
        _generar_vertices_y_linderos(db, lote1_id)

        # Inserción Lote 2 (Fracción desmembrada a partir del próximo año)
        l2_geom_str = json.dumps(req.lote2["geometry"])
        l2_cod = req.lote2["cod_catastral"].strip()
        db.execute(text("""
            INSERT INTO catastro.codigo_catastral (codigo, posesionario_id, empresa_id, activo)
            VALUES (:c, :p, :e, true) ON CONFLICT (codigo) DO NOTHING
        """), {"c": l2_cod, "p": lote2_pos_id, "e": empresa_to_use})

        ins_l2 = db.execute(text("""
            INSERT INTO catastro.predio (
                posesionario_id, cod_catastral, geom, area_ha, empresa_id, proyecto_id,
                id_provincia, id_canton, id_ciudad, creado_por, predio_padre_id, fecha_creacion, estado
            )
            VALUES (
                :posesionario_id, :cod_catastral, ST_Transform(ST_SetSRID(ST_GeomFromGeoJSON(:geom), 4326), 32717),
                :area_ha, :empresa_id, :proyecto_id, :id_provincia, :id_canton, :id_ciudad, :creado_por,
                :predio_padre_id, :fecha_creacion, 'Activo'
            ) RETURNING id
        """), {
            "posesionario_id": lote2_pos_id,
            "cod_catastral": l2_cod,
            "geom": l2_geom_str,
            "area_ha": req.lote2.get("area_ha") or 0.0,
            "empresa_id": empresa_to_use,
            "proyecto_id": proyecto_to_use,
            "id_provincia": matriz.get("id_provincia"),
            "id_canton": matriz.get("id_canton"),
            "id_ciudad": matriz.get("id_ciudad"),
            "creado_por": user_id,
            "predio_padre_id": req.matrizId,
            "fecha_creacion": next_fiscal_year
        })
        lote2_id = ins_l2.scalar()
        _generar_vertices_y_linderos(db, lote2_id)

        db.commit()
        log_audit(db, "INFO", "PREDIO_FRACCIONADO", f"Predio {matriz.get('cod_catastral')} fraccionado en Lotes {l1_cod} y {l2_cod}", user_id)

        # Nombre posesionario lote 2
        lote2_pos_nombre = req.lote2.get("nombre") or ""
        if lote2_pos_id and not lote2_pos_nombre:
            p_n = db.execute(text("SELECT nombre FROM catastro.posesionario WHERE id = :p"), {"p": lote2_pos_id}).fetchone()
            if p_n: lote2_pos_nombre = p_n[0]

        return {
            "success": True,
            "message": "Fraccionamiento registrado exitosamente",
            "matriz_id": req.matrizId,
            "lote1_id": lote1_id,
            "lote2_id": lote2_id,
            "lote1_cod": l1_cod,
            "lote2_cod": l2_cod,
            "lote1_titular": matriz.get("nombre_posesionario") or "Mismo Titular",
            "lote2_titular": lote2_pos_nombre,
            "vigencia": next_fiscal_year,
            "vigencia_matriz_hasta": end_curr_year
        }
    except Exception as e:
        db.rollback()
        raise HTTPException(status_code=400, detail=f"Error en fraccionamiento atómico: {str(e)}")

@router.get("/predios/{predio_id}/historial")
async def get_predio_historial(
    predio_id: int,
    db: Session = Depends(get_db),
    current_user: Any = Depends(get_current_user)
):
    """
    Obtiene el historial de versiones geométricas (catastro.predio_historial) de un predio.
    """
    assert_predio_access(db, current_user, predio_id)
    rows = db.execute(text("""
        SELECT h.id, h.predio_id, h.area_ha, h.modificado_por, h.observacion, h.fecha_registro,
               u.username AS usuario_nombre,
               ST_AsGeoJSON(ST_Transform(h.geom, 4326))::json AS geometry
        FROM catastro.predio_historial h
        LEFT JOIN seguridad.usuarios u ON h.modificado_por = u.id_usuario
        WHERE h.predio_id = :pid
        ORDER BY h.fecha_registro DESC, h.id DESC
    """), {"pid": predio_id}).mappings().all()
    return [
        {
            "id": r["id"],
            "predio_id": r["predio_id"],
            "area_ha": float(r["area_ha"]) if r["area_ha"] is not None else None,
            "modificado_por": r["modificado_por"],
            "usuario_nombre": r["usuario_nombre"],
            "observacion": r["observacion"],
            "fecha_registro": r["fecha_registro"].isoformat() if r["fecha_registro"] else None,
            "geometry": r["geometry"],
        }
        for r in rows
    ]


@router.put("/posesionarios/{id}", dependencies=[Depends(require_permiso("editar_predio"))])
async def update_posesionario(id: int, pos: schemas.PosesionarioBase, db: Session = Depends(get_db), current_user: Any = Depends(get_current_user)):
    """Actualizar nombre o cédula de un posesionario"""
    row = db.execute(text("SELECT empresa_id FROM catastro.posesionario WHERE id = :id"), {"id": id}).first()
    if row is None:
        raise HTTPException(status_code=404, detail="Posesionario no encontrado")
    if not es_superadmin(current_user):
        if row[0] is not None and row[0] != getattr(current_user, "id_empresa", None):
            raise HTTPException(status_code=404, detail="Posesionario no encontrado")
        if row[0] is None:
            # Posesionario compartido: solo se edita si todos sus predios son de mi empresa
            ajeno = db.execute(text("""SELECT 1 FROM catastro.predio WHERE posesionario_id = :id
                                      AND empresa_id IS DISTINCT FROM :e LIMIT 1"""),
                               {"id": id, "e": getattr(current_user, "id_empresa", None)}).first()
            if ajeno:
                raise HTTPException(status_code=403, detail="Este posesionario tiene predios en otra empresa; solo el Superadministrador puede editarlo.")
    cedula_clean = pos.cedula.strip() if pos.cedula and pos.cedula.strip() else None
    nombre_clean = pos.nombre.strip() if pos.nombre else ""
    db.execute(text("UPDATE catastro.posesionario SET nombre = :nombre, cedula = :cedula WHERE id = :id"), {
        "nombre": nombre_clean,
        "cedula": cedula_clean,
        "id": id
    })
    db.commit()
    return {"status": "ok", "message": "Posesionario actualizado exitosamente"}

@router.put("/predios/{id}/linderos", dependencies=[Depends(require_permiso("editar_predio"))])
async def update_predio_linderos(id: int, payload: schemas.PredioLinderosUpdate, db: Session = Depends(get_db), current_user: Any = Depends(get_current_user)):
    """Actualizar colindantes y rumbos de los linderos de un predio"""
    assert_predio_access(db, current_user, id)
    for lindero in payload.linderos:
        db.execute(text("""
            UPDATE catastro.linea_lindero 
            SET colindante = :col,
                rumbo = COALESCE(:rum, rumbo)
            WHERE id = :lid AND predio_id = :pid
        """), {
            "col": lindero.colindante or "",
            "rum": lindero.rumbo,
            "lid": lindero.id,
            "pid": id
        })
    db.commit()
    return {"status": "ok", "message": "Linderos actualizados exitosamente"}

@router.get("/referencias-prediales-sql", dependencies=[Depends(require_permiso("ver_referencias_sql"))])
async def get_referencias_prediales_sql(
    force_refresh: bool = False,
    current_user: Any = Depends(get_current_user)
):
    """
    Obtiene los Puntos de Referencia Predial (RCX, RCY) directamente desde el
    esquema 'interoperabilidad.referencias_prediales' de PostgreSQL (sincronizado con SQL Server).
    """
    from app.services.sqlserver_service import get_referencias_prediales
    from app.core.permisos import tiene_permiso
    # Solo roles con permiso administrativo pueden forzar resincronización pesada contra SQL Server
    allow_force = bool(force_refresh and (es_superadmin(current_user) or tiene_permiso(current_user, "parametros_sistema")))
    try:
        return get_referencias_prediales(force_sync=allow_force)
    except Exception as e:
        logging.error(f"Error consultando referencias prediales: {e}")
        raise HTTPException(
            status_code=500,
            detail=f"No se pudieron obtener las referencias prediales: {str(e)}"
        )

@router.post("/match-referencia-espacial")
async def match_referencia_espacial(
    payload: Dict[str, Any],
    current_user: Any = Depends(get_current_user)
):
    """
    Dado un polígono dibujado por el usuario (en GeoJSON o texto de coordenadas),
    busca en PostgreSQL mediante PostGIS (ST_Contains) si dicho polígono
    encierra algún Punto de Referencia de SQL Server para autocompletar código y propietario.
    """
    from app.services.sqlserver_service import find_referencia_en_poligono
    geom = payload.get("geom_geojson") or payload.get("geometry")
    geom_text = payload.get("geom_text")

    # Si llega como texto plano de coordenadas "X Y\nX Y\n..."
    if not geom and geom_text and isinstance(geom_text, str):
        pts = []
        for line in geom_text.strip().splitlines():
            parts = line.strip().split()
            if len(parts) >= 2:
                try:
                    pts.append([float(parts[0]), float(parts[1])])
                except ValueError:
                    pass
        if len(pts) >= 3:
            if pts[0] != pts[-1]:
                pts.append(pts[0])
            geom = {"type": "Polygon", "coordinates": [pts]}

    if not geom or not isinstance(geom, dict):
        # Si el payload es directamente el GeoJSON
        if isinstance(payload, dict) and payload.get("type") in ["Polygon", "MultiPolygon"]:
            geom = payload
        else:
            return {"encontrado": False, "referencia": None}

    srid = 32717 if payload.get("es_utm", True) else 4326
    match = find_referencia_en_poligono(geom, srid=srid)
    return {"encontrado": bool(match), "referencia": match}

