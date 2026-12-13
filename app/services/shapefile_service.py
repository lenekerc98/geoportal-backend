from app.core.ortofoto_service import PROGRESS_STORE
import os
import uuid
import shutil
import zipfile
import subprocess
import re
import unicodedata
import datetime
import json
from sqlalchemy import text
from sqlalchemy.orm import Session
import logging
from typing import Dict, Any, List, Optional
import math
from shapely import wkt
import shapely



def calcular_rumbo_py(x1: float, y1: float, x2: float, y2: float) -> Optional[str]:
    """Calcula el rumbo topográfico de la línea (x1,y1) -> (x2,y2) en formato N/S dd° mm' ss" E/W"""
    dx = x2 - x1
    dy = y2 - y1
    if abs(dx) < 1e-9 and abs(dy) < 1e-9:
        return None
    azimuth_rad = math.atan2(dx, dy)
    if azimuth_rad < 0:
        azimuth_rad += 2 * math.pi
    azimuth_deg = math.degrees(azimuth_rad)
    
    if 0 <= azimuth_deg <= 90:
        quadrant = "NE"
        rumbo_deg = azimuth_deg
    elif 90 < azimuth_deg <= 180:
        quadrant = "SE"
        rumbo_deg = 180.0 - azimuth_deg
    elif 180 < azimuth_deg <= 270:
        quadrant = "SW"
        rumbo_deg = azimuth_deg - 180.0
    else:
        quadrant = "NW"
        rumbo_deg = 360.0 - azimuth_deg
        
    d = int(math.floor(rumbo_deg))
    m = int(math.floor((rumbo_deg - d) * 60.0))
    s = round(((rumbo_deg - d) * 60.0 - m) * 60.0)
    if s == 60:
        s = 0
        m += 1
    if m == 60:
        m = 0
        d += 1
        
    return f"{quadrant[0]} {d}° {m}' {s}\" {quadrant[1]}"


def limpiar_codigo_catastral(val) -> str:
    """
    Limpia y preserva el código catastral como texto exacto.
    Evita y repara la notación científica generada por DBF/Excel (ej. '1.20651510500704e+18' -> '1206515105007040000').
    """
    if val is None:
        return ""
    if isinstance(val, float):
        val_str = f"{val:.0f}" if val.is_integer() else str(val)
    else:
        val_str = str(val).strip()

    if not val_str or '*' in val_str or val_str.lower() in ['nan', 'none', 'null', 's/c', 's/d', 's/n']:
        return ""

    if 'e+' in val_str.lower():
        try:
            from decimal import Decimal
            d = Decimal(val_str)
            val_str = f"{d:.0f}"
        except Exception:
            pass
    elif val_str.endswith('.0') and val_str[:-2].replace('-', '').isdigit():
        val_str = val_str[:-2]
    return val_str.strip()


def procesar_topologia_predio(geom_wkt: str):
    """
    Dada la geometría WKT en EPSG:32717 UTM:
    1. Obtiene el polígono principal.
    2. Extrae los vértices del anillo exterior sin repetición del último vértice.
    3. Asegura el sentido horario (CW): de izquierda a derecha en el norte.
    4. Identifica el vértice P01: el punto más al norte (mayor Y). Si hay empate, el más a la izquierda (menor X).
    5. Reordena la lista empezando en P01 en sentido horario.
    6. Retorna:
       - vertices: list of dict(codigo='P01', coord_x=..., coord_y=...)
       - linderos: list of dict(tramo='P01 - P02', x1=..., y1=..., x2=..., y2=..., longitud=..., rumbo=...)
    """
    try:
        geom = wkt.loads(geom_wkt)
    except Exception as e:
        logging.warning(f"Error parseando WKT: {e}")
        return [], []

    if geom.geom_type == 'MultiPolygon':
        poly = max(geom.geoms, key=lambda p: p.area)
    elif geom.geom_type == 'Polygon':
        poly = geom
    else:
        return [], []

    raw_coords = list(poly.exterior.coords)
    if len(raw_coords) < 4:
        return [], []

    coords = raw_coords[:-1]

    # Sentido horario (Clockwise)
    if shapely.is_ccw(poly.exterior):
        coords.reverse()

    # P01: Vértice Nor-Oeste (NW) de acuerdo a la norma catastral y topográfica.
    # Normalizamos en el Bounding Box: normY maximiza el Norte [0, 1] y normX minimiza el Este [0, 1].
    # Score = normY - normX (el vértice que esté más al norte de izquierda a derecha).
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

    rotated = coords[best_idx:] + coords[:best_idx]
    n = len(rotated)

    vertices_list = []
    linderos_list = []

    for i in range(n):
        p1 = rotated[i]
        p2 = rotated[(i + 1) % n]
        cod_v = f"P{i+1:02d}"
        cod_v_next = f"P{((i+1)%n)+1:02d}"
        tramo = f"{cod_v} - {cod_v_next}"
        
        dist = math.sqrt((p2[0] - p1[0])**2 + (p2[1] - p1[1])**2)
        rumbo = calcular_rumbo_py(p1[0], p1[1], p2[0], p2[1])

        vertices_list.append({
            "codigo": cod_v,
            "coord_x": round(p1[0], 4),
            "coord_y": round(p1[1], 4),
        })

        linderos_list.append({
            "tramo": tramo,
            "x1": round(p1[0], 4),
            "y1": round(p1[1], 4),
            "x2": round(p2[0], 4),
            "y2": round(p2[1], 4),
            "longitud": round(dist, 4),
            "rumbo": rumbo
        })

    return vertices_list, linderos_list


def reconstruir_topologia_predio(
    db: Session, 
    predio_id: int, 
    colindantes: Optional[List[str]] = None, 
    rumbos: Optional[List[str]] = None,
    linderos_meta: Optional[List[Dict[str, Any]]] = None
) -> Dict[str, int]:
    """
    Regenera los vértices y linderos del predio indicado:
    - P01 como vértice más al norte (y a la izquierda en caso de empate).
    - Recorrido en sentido horario (CW).
    - Nomenclatura P01, P02...
    - Cálculo de rumbo topográfico y tramo para cada lindero.
    """
    predio_row = db.execute(
        text("SELECT id, cod_catastral, empresa_id, fecha_creacion, fecha_baja, ST_AsText(geom) as geom_wkt FROM catastro.predio WHERE id = :pid"),
        {"pid": predio_id}
    ).mappings().first()

    if not predio_row or not predio_row["geom_wkt"]:
        return {"vertices_creados": 0, "lineas_creadas": 0}

    cod_catastral = predio_row["cod_catastral"]
    empresa_id = predio_row["empresa_id"]
    predio_fecha_creacion = predio_row["fecha_creacion"]
    predio_fecha_baja = predio_row["fecha_baja"]
    geom_wkt = predio_row["geom_wkt"]

    vertices_list, linderos_list = procesar_topologia_predio(geom_wkt)
    if not vertices_list:
        return {"vertices_creados": 0, "lineas_creadas": 0}

    # Limpiar vértices y linderos anteriores
    db.execute(text("DELETE FROM catastro.vertice WHERE predio_id = :pid"), {"pid": predio_id})
    db.execute(text("DELETE FROM catastro.linea_lindero WHERE predio_id = :pid"), {"pid": predio_id})

    # Insertar Vértices en lote preservando vigencia temporal 4D del predio
    q_vert = text("""
        INSERT INTO catastro.vertice (predio_id, cod_catastral, codigo, coord_x, coord_y, geom, empresa_id, fecha_creacion, fecha_baja)
        VALUES (:pid, :cod, :codigo, :x, :y, ST_SetSRID(ST_MakePoint(:x, :y), 32717), :emp_id, COALESCE(:fecha_creacion, CURRENT_DATE), :fecha_baja)
    """)
    v_params = [
        {
            "pid": predio_id,
            "cod": cod_catastral,
            "codigo": v["codigo"],
            "x": v["coord_x"],
            "y": v["coord_y"],
            "emp_id": empresa_id,
            "fecha_creacion": predio_fecha_creacion,
            "fecha_baja": predio_fecha_baja
        }
        for v in vertices_list
    ]
    if v_params:
        db.execute(q_vert, v_params)

    # Insertar Linderos en lote preservando vigencia temporal 4D del predio
    q_lin = text("""
        INSERT INTO catastro.linea_lindero (predio_id, cod_catastral, longitud, rumbo, tramo, colindante, geom, empresa_id, fecha_creacion, fecha_baja)
        VALUES (:pid, :cod, :longitud, :rumbo, :tramo, :colindante, ST_SetSRID(ST_MakeLine(ST_MakePoint(:x1, :y1), ST_MakePoint(:x2, :y2)), 32717), :emp_id, COALESCE(:fecha_creacion, CURRENT_DATE), :fecha_baja)
    """)
    l_params = []
    meta_by_tramo = {}
    if linderos_meta:
        for m in linderos_meta:
            tr_k = str(m.get("tramo") or "").strip()
            if tr_k:
                meta_by_tramo[tr_k] = m

    for idx, l in enumerate(linderos_list):
        val_col = ""
        if colindantes and idx < len(colindantes) and colindantes[idx]:
            raw_c = str(colindantes[idx]).strip()
            # Limpiar prefijo cardinal y medidas entre parentesis
            raw_c = re.sub(r'^(norte|sur|este|oeste)\s*:\s*', '', raw_c, flags=re.IGNORECASE)
            val_col = re.sub(r'\s*\([\d\.]+\s*m\)', '', raw_c).strip()
        elif linderos_meta:
            m_item = meta_by_tramo.get(l["tramo"]) or (linderos_meta[idx] if idx < len(linderos_meta) else None)
            if m_item and m_item.get("colindante"):
                val_col = str(m_item.get("colindante")).strip()
        val_rumbo = l["rumbo"]
        if rumbos and idx < len(rumbos) and rumbos[idx]:
            val_rumbo = str(rumbos[idx]).strip()

        # Detección espacial automática de colindante si no viene especificado manualmente
        if not val_col:
            try:
                vecino_row = db.execute(text("""
                    SELECT 
                        CASE 
                            WHEN pos.nombre IS NOT NULL AND TRIM(pos.nombre) NOT IN ('', 'S/D', 'SIN NOMBRE') 
                            THEN TRIM(pos.nombre)
                            WHEN p.cod_catastral IS NOT NULL AND NOT (p.cod_catastral LIKE '%TEMP-%' OR p.cod_catastral = 'S/C')
                            THEN 'PREDIO ' || TRIM(p.cod_catastral)
                            ELSE 'PROP. PRIVADA'
                        END as vecino_nombre
                    FROM catastro.predio p
                    LEFT JOIN catastro.posesionario pos ON p.posesionario_id = pos.id
                    WHERE p.id != :pid
                      AND (p.fecha_baja IS NULL OR p.fecha_baja > CURRENT_TIMESTAMP)
                      AND ST_DWithin(p.geom, ST_SetSRID(ST_MakeLine(ST_MakePoint(:x1, :y1), ST_MakePoint(:x2, :y2)), 32717), 1.2)
                    ORDER BY ST_Length(ST_Intersection(ST_Buffer(ST_SetSRID(ST_MakeLine(ST_MakePoint(:x1, :y1), ST_MakePoint(:x2, :y2)), 32717), 0.5), ST_CollectionExtract(ST_MakeValid(p.geom), 3))) DESC
                    LIMIT 1
                """), {"pid": predio_id, "x1": l["x1"], "y1": l["y1"], "x2": l["x2"], "y2": l["y2"]}).mappings().first()
                if vecino_row and vecino_row["vecino_nombre"]:
                    val_col = str(vecino_row["vecino_nombre"]).strip()
            except Exception as e_vec:
                logging.debug(f"Aviso en detección de colindante espacial: {e_vec}")

        l_params.append({
            "pid": predio_id,
            "cod": cod_catastral,
            "longitud": l["longitud"],
            "rumbo": val_rumbo,
            "tramo": l["tramo"],
            "colindante": val_col,
            "x1": l["x1"],
            "y1": l["y1"],
            "x2": l["x2"],
            "y2": l["y2"],
            "emp_id": empresa_id,
            "fecha_creacion": predio_fecha_creacion,
            "fecha_baja": predio_fecha_baja
        })
    if l_params:
        db.execute(q_lin, l_params)

    return {
        "vertices_creados": len(vertices_list),
        "lineas_creadas": len(linderos_list)
    }


def _completar_colindantes_vacios(db: Session, predio_ids: List[int]):
    """Completa únicamente colindantes vacíos entre predios vecinos sin sobrescribir los ya asignados."""
    if not predio_ids:
        return
    try:
        rows = db.execute(text("""
            SELECT id, predio_id, ST_AsText(geom) as gwkt
            FROM catastro.linea_lindero
            WHERE predio_id = ANY(:pids)
              AND (colindante IS NULL OR TRIM(colindante) = '')
              AND geom IS NOT NULL
        """), {"pids": predio_ids}).mappings().all()

        for row in rows:
            try:
                vecino_row = db.execute(text("""
                    SELECT 
                        CASE 
                            WHEN pos.nombre IS NOT NULL AND TRIM(pos.nombre) NOT IN ('', 'S/D', 'SIN NOMBRE') 
                            THEN TRIM(pos.nombre)
                            WHEN p.nombre_predio IS NOT NULL AND TRIM(p.nombre_predio) != ''
                            THEN TRIM(p.nombre_predio)
                            WHEN p.cod_catastral IS NOT NULL AND NOT (p.cod_catastral LIKE '%TEMP-%' OR p.cod_catastral = 'S/C')
                            THEN 'PREDIO ' || TRIM(p.cod_catastral)
                            ELSE 'PROP. PRIVADA'
                        END as vecino_nombre
                    FROM catastro.predio p
                    LEFT JOIN catastro.posesionario pos ON p.posesionario_id = pos.id
                    WHERE p.id != :pid
                      AND (p.fecha_baja IS NULL OR p.fecha_baja > CURRENT_TIMESTAMP)
                      AND ST_DWithin(p.geom, ST_GeomFromText(:gwkt, 32717), 1.2)
                    ORDER BY ST_Length(ST_Intersection(ST_Buffer(ST_GeomFromText(:gwkt, 32717), 0.5), ST_CollectionExtract(ST_MakeValid(p.geom), 3))) DESC
                    LIMIT 1
                """), {"pid": row["predio_id"], "gwkt": row["gwkt"]}).mappings().first()
                if vecino_row and vecino_row["vecino_nombre"]:
                    db.execute(text("UPDATE catastro.linea_lindero SET colindante = :col WHERE id = :lid"), {
                        "col": str(vecino_row["vecino_nombre"]).strip(),
                        "lid": row["id"]
                    })
            except Exception:
                pass
    except Exception as e:
        logging.debug(f"Aviso en _completar_colindantes_vacios: {e}")


def _resolve_ogr2ogr_exe() -> str:
    found = shutil.which("ogr2ogr")
    if found:
        return found
    for candidate in (
        r"C:\Program Files\QGIS 4.0.2\bin\ogr2ogr.exe",
        r"C:\Program Files\QGIS 3.36.0\bin\ogr2ogr.exe",
        r"C:\Program Files\QGIS 3.34.0\bin\ogr2ogr.exe",
    ):
        if os.path.exists(candidate):
            return candidate
    return "ogr2ogr"

def resolver_contexto_empresa_proyecto(db: Session, empresa_id: Optional[int], proyecto_id: Optional[int] = None):
    """
    Determina proyecto_id, id_provincia e id_canton por defecto a partir de la empresa o proyecto.
    """
    resolved_proyecto_id = proyecto_id
    resolved_id_provincia = None
    resolved_id_canton = None

    if empresa_id:
        try:
            emp = db.execute(text("SELECT id, provincia, canton, proyecto_id FROM catastro.empresa WHERE id = :eid"), {"eid": empresa_id}).mappings().first()
            if emp:
                if not resolved_proyecto_id and emp.get("proyecto_id"):
                    resolved_proyecto_id = emp["proyecto_id"]
                
                if emp.get("provincia"):
                    prov_row = db.execute(text("SELECT id FROM catastro.provincias WHERE lower(nombre) = lower(:p) LIMIT 1"), {"p": emp["provincia"].strip()}).mappings().first()
                    if prov_row:
                        resolved_id_provincia = prov_row["id"]
                        
                if emp.get("canton"):
                    cant_row = db.execute(text("SELECT id FROM catastro.cantones WHERE lower(nombre) = lower(:c) LIMIT 1"), {"c": emp["canton"].strip()}).mappings().first()
                    if cant_row:
                        resolved_id_canton = cant_row["id"]
        except Exception as e:
            logging.warning(f"Error resolviendo contexto empresa-proyecto: {e}")

    return resolved_proyecto_id, resolved_id_provincia, resolved_id_canton

def resolver_dpa_predio(val_cod: str, default_prov: Optional[int], default_cant: Optional[int], db: Session):
    """
    Si el código catastral tiene prefijo DPA válido (primeros 2 dígitos provincia, primeros 4 cantón),
    lo utiliza; si no, utiliza los predeterminados de la empresa/proyecto.
    """
    id_prov = default_prov
    id_cant = default_cant
    if val_cod and not str(val_cod).startswith("TEMP-") and len(str(val_cod)) >= 4 and str(val_cod)[:4].isdigit():
        p_code = str(val_cod)[:2]
        c_code = str(val_cod)[:4]
        try:
            p_row = db.execute(text("SELECT id FROM catastro.provincias WHERE codigo_dpa = :cd LIMIT 1"), {"cd": p_code}).mappings().first()
            if p_row:
                id_prov = p_row["id"]
            c_row = db.execute(text("SELECT id FROM catastro.cantones WHERE codigo_dpa = :cd LIMIT 1"), {"cd": c_code}).mappings().first()
            if c_row:
                id_cant = c_row["id"]
        except Exception as e:
            logging.warning(f"Error resolviendo DPA por código catastral {val_cod}: {e}")
    return id_prov, id_cant

def get_db_connection_url(db: Session = None) -> str:
    """
    Obtiene la URL de conexión PostgreSQL exacta y funcional para ogr2ogr.
    Prioriza la sesión activa de SQLAlchemy (soporta dinámicamente PROD o TEST), luego variables de entorno.
    """
    url = ""
    if db is not None:
        try:
            url = db.bind.url.render_as_string(hide_password=False)
        except Exception:
            pass
    if not url:
        url = os.getenv("DATABASE_URL_PROD") or os.getenv("DATABASE_URL") or os.getenv("DATABASE_URL_TEST") or ""
    if url.startswith("postgresql+psycopg2://"):
        url = url.replace("postgresql+psycopg2://", "postgresql://")
    elif url.startswith("postgres://"):
        url = url.replace("postgres://", "postgresql://")
    return url


def procesar_shapefile(
    file_path: str, 
    empresa_id: int,
    mapping: Dict[str, str],
    renames: Dict[str, str],
    db: Session,
    import_type: str = "catastro_base",
    nombre_capa: str = None,
    user_id: int = None,
    fecha_creacion: str = None,
    proyecto_id: int = None,
    task_id: Optional[str] = None,
    limite_assignments: Optional[Dict[str, str]] = None,
    sector_default: Optional[str] = None
) -> Dict[str, Any]:
    """
    Procesa un shapefile (.zip), lo importa a una tabla temporal en PostGIS y luego
    sincroniza Posesionarios, Predios, Vértices y Linderos.
    """
    temp_dir = os.path.join(os.getcwd(), "Temp", f"shape_{uuid.uuid4().hex}")
    os.makedirs(temp_dir, exist_ok=True)
    
    if not fecha_creacion:
        import datetime
        fecha_creacion = datetime.date.today().isoformat()
    resolved_proyecto_id, default_prov, default_cant = resolver_contexto_empresa_proyecto(db, empresa_id, proyecto_id)

    try:
        # 1. Extraer ZIP con protección Zip Slip
        with zipfile.ZipFile(file_path, 'r') as zip_ref:
            base_dir_abs = os.path.abspath(temp_dir)
            for member in zip_ref.namelist():
                dest_path = os.path.abspath(os.path.join(base_dir_abs, member))
                if not dest_path.startswith(base_dir_abs + os.sep) and dest_path != base_dir_abs:
                    raise ValueError(f"Extracción insegura cancelada (Zip Slip): {member}")
            zip_ref.extractall(temp_dir)
            
        # 2. Buscar archivo .shp
        shp_file = None
        for root, dirs, files in os.walk(temp_dir):
            for file in files:
                if file.lower().endswith(".shp"):
                    shp_file = os.path.join(root, file)
                    break
            if shp_file:
                break
                
        if not shp_file:
            raise ValueError("No se encontró ningún archivo .shp en el ZIP")

        base_shp = os.path.splitext(shp_file)[0]
        missing_parts = []
        dbf_file = None
        shx_file = None
        for ext in [".dbf", ".DBF"]:
            if os.path.exists(base_shp + ext):
                dbf_file = base_shp + ext
                break
        for ext in [".shx", ".SHX"]:
            if os.path.exists(base_shp + ext):
                shx_file = base_shp + ext
                break

        if not dbf_file:
            missing_parts.append(".dbf")
        if not shx_file:
            missing_parts.append(".shx")
        if missing_parts:
            raise ValueError(f"El shapefile está incompleto. Faltan los componentes obligatorios: {', '.join(missing_parts)}")
            
        # 3. Importar a PostGIS usando ogr2ogr
        tabla_raw = f"shape_{uuid.uuid4().hex[:8]}"
        schema_raw = "catastro"
        tabla_completa = f"{schema_raw}.{tabla_raw}"
        
        db_url = get_db_connection_url(db)
        if not db_url:
            raise RuntimeError("No se encontró la cadena de conexión a la base de datos (DATABASE_URL_PROD / DATABASE_URL).")
            
        # Manejo robusto de codificación de caracteres en DBF
        cpg_file = None
        for ext in [".cpg", ".CPG", ".Cpg"]:
            if os.path.exists(base_shp + ext):
                cpg_file = base_shp + ext
                break

        cpg_val = None
        if cpg_file:
            try:
                with open(cpg_file, 'r', errors='ignore') as f:
                    cpg_val = f.read().strip()
            except Exception:
                pass

        # Validar si el DBF realmente es UTF-8 o contiene bytes en LATIN1/CP1252 (como 'ñ' 0xd1, tildes)
        detected_encoding = "LATIN1"
        if dbf_file and os.path.exists(dbf_file):
            try:
                import struct
                with open(dbf_file, "rb") as f:
                    header = f.read(32)
                    if len(header) >= 12:
                        num_records, header_len, record_len = struct.unpack("<IHH", header[4:12])
                        f.seek(header_len)
                        es_utf8 = True
                        records_to_test = min(500, num_records)
                        for _ in range(records_to_test):
                            chunk = f.read(record_len)
                            if not chunk:
                                break
                            try:
                                chunk.decode("utf-8")
                            except UnicodeDecodeError:
                                es_utf8 = False
                                break
                        if es_utf8 and (cpg_val or "").upper() in ["UTF-8", "UTF8"]:
                            detected_encoding = "UTF-8"
                        elif es_utf8 and not cpg_val:
                            detected_encoding = "UTF-8"
                        else:
                            detected_encoding = "LATIN1"
            except Exception as check_err:
                logging.warning(f"Error analizando cabecera DBF: {check_err}")
                detected_encoding = cpg_val if cpg_val else "LATIN1"
        else:
            detected_encoding = cpg_val if cpg_val else "LATIN1"

        encoding_flags = ["-oo", f"ENCODING={detected_encoding}"]

        from app.core.pg_cli import ogr_pg_dsn, ocultar
        pg_dsn, pg_env = ogr_pg_dsn(db_url)
        # B1: reproyectar siempre a UTM 17S; sin .prj se asume que ya está en 32717
        tiene_prj = os.path.exists(os.path.splitext(shp_file)[0] + ".prj") if str(shp_file).lower().endswith(".shp") else True
        srs_flags = ["-t_srs", "EPSG:32717"] if tiene_prj else ["-a_srs", "EPSG:32717"]
        cmd = [
            _resolve_ogr2ogr_exe(),
            "-f", "PostgreSQL",
            pg_dsn,
            shp_file,
            *srs_flags,
            *encoding_flags,
            "-fieldTypeToString", "All",
            "-lco", f"SCHEMA={schema_raw}",
            "-nln", tabla_raw,
            "-lco", "GEOMETRY_NAME=geom",
            "-lco", "FID=ogc_fid",
            "-lco", "PRECISION=NO",
            "-unsetFieldWidth",
            "-nlt", "PROMOTE_TO_MULTI",
            "-dim", "2",
            "-overwrite"
        ]
        
        logging.info(f"Ejecutando ogr2ogr con encoding={detected_encoding} hacia {schema_raw}.{tabla_raw}")
        result = subprocess.run(cmd, capture_output=True, env=pg_env, timeout=1800)
        stderr_str = ocultar(result.stderr.decode('utf-8', errors='replace') if result.stderr else "", db_url)
        stdout_str = result.stdout.decode('utf-8', errors='replace') if result.stdout else ""
        
        if result.returncode != 0:
            logging.error(f"Error en ogr2ogr (código {result.returncode}): {stderr_str}")
            raise RuntimeError(f"Error al procesar el archivo espacial con ogr2ogr: {stderr_str[:500]}")
            
        import re
        import unicodedata

        SAFE_IDENT = re.compile(r"^[a-zA-Z0-9_]+$")

        # 3.4 Obtener las columnas reales existentes en la tabla importada por ogr2ogr
        col_query = text("""
            SELECT column_name 
            FROM information_schema.columns 
            WHERE table_schema = :schema AND table_name = :table
        """)
        col_rows = db.execute(col_query, {"schema": schema_raw, "table": tabla_raw}).fetchall()
        existing_cols = [r[0] for r in col_rows]
        col_fid = "ogc_fid" if "ogc_fid" in existing_cols else "id"

        # Sanitizar y validar de inmediato todas las geometrías de staging (corrige auto-intersecciones de anillos OGC)
        try:
            db.execute(text(f"""
                UPDATE {tabla_completa}
                SET geom = ST_CollectionExtract(ST_MakeValid(ST_Force2D(ST_SetSRID(geom, 32717))), 3)
                WHERE geom IS NOT NULL;
            """))
            db.commit()
        except Exception as e_mv:
            db.rollback()
            logging.warning(f"Aviso sanitizando staging geom con ST_MakeValid: {e_mv}")

        def normalize_col_key(s: str) -> str:
            if not s:
                return ""
            n = ''.join(c for c in unicodedata.normalize('NFD', str(s)) if unicodedata.category(c) != 'Mn')
            return re.sub(r'[^a-zA-Z0-9_]', '_', n).lower().strip('_')

        # Construir tabla de búsqueda rápida (minúsculas, normalizada y truncada a 10 caracteres por DBF)
        col_lookup: Dict[str, str] = {}
        for c in existing_cols:
            c_low = c.lower()
            c_norm = normalize_col_key(c)
            col_lookup[c_low] = c
            col_lookup[c_norm] = c
            if len(c_low) > 10:
                col_lookup[c_low[:10]] = c
            if len(c_norm) > 10:
                col_lookup[c_norm[:10]] = c

        def resolver_columna(col_name: str) -> str:
            if not col_name:
                return None
            c_str = str(col_name).strip()
            if c_str in existing_cols:
                return c_str
            c_low = c_str.lower()
            if c_low in col_lookup:
                return col_lookup[c_low]
            c_norm = normalize_col_key(c_str)
            if c_norm in col_lookup:
                return col_lookup[c_norm]
            if len(c_low) > 10 and c_low[:10] in col_lookup:
                return col_lookup[c_low[:10]]
            if len(c_norm) > 10 and c_norm[:10] in col_lookup:
                return col_lookup[c_norm[:10]]
            for k, real_col in col_lookup.items():
                if k and (k in c_norm or c_norm in k):
                    return real_col
            return None

        # 3.5 Renombrar columnas con resolución dinámica
        for old_col, new_col in list(renames.items()):
            if old_col and new_col and old_col != new_col:
                real_old = resolver_columna(old_col)
                if not real_old:
                    logging.warning(f"Columna para renombrar '{old_col}' no encontrada en {tabla_completa}")
                    continue
                if not SAFE_IDENT.match(str(new_col)):
                    logging.warning(f"Nombre de columna nuevo inválido '{new_col}'")
                    continue
                try:
                    db.execute(text(f'ALTER TABLE {tabla_completa} RENAME COLUMN "{real_old}" TO "{new_col}"'))
                    if real_old in existing_cols:
                        existing_cols.remove(real_old)
                    existing_cols.append(new_col)
                    col_lookup[new_col.lower()] = new_col
                    col_lookup[normalize_col_key(new_col)] = new_col
                    # Actualizar mapping
                    for k, v in list(mapping.items()):
                        if v and (v == old_col or v == real_old or v.lower() == old_col.lower()):
                            mapping[k] = new_col
                except Exception as ren_err:
                    logging.warning(f"Error al renombrar columna {real_old} a {new_col}: {ren_err}")

        # 4. Inyectar empresa_id a la tabla original cruda
        db.execute(text(f"ALTER TABLE {tabla_completa} ADD COLUMN IF NOT EXISTS empresa_id INT"))
        db.execute(text(f"UPDATE {tabla_completa} SET empresa_id = :empresa_id"), {"empresa_id": empresa_id})
        
        # Resolver columnas de mapeo
        col_cedula = resolver_columna(mapping.get("cedula"))
        col_nombre = resolver_columna(mapping.get("nombre_posesionario"))
        col_apellidos = resolver_columna(mapping.get("apellidos")) or resolver_columna("apellidos") or resolver_columna("apellido")
        col_codigo = resolver_columna(mapping.get("cod_catastral"))
        col_fecha_adju = resolver_columna(mapping.get("fecha_adjudicacion"))
        col_tramite = resolver_columna(mapping.get("numero_tramite"))
        col_institucion = resolver_columna(mapping.get("institucion"))
        col_sector = resolver_columna(mapping.get("sector")) or resolver_columna("sector")

        if col_cedula and not SAFE_IDENT.match(str(col_cedula)): col_cedula = None
        if col_nombre and not SAFE_IDENT.match(str(col_nombre)): col_nombre = None
        if col_apellidos and (not SAFE_IDENT.match(str(col_apellidos)) or col_apellidos == col_nombre): col_apellidos = None
        if col_codigo and not SAFE_IDENT.match(str(col_codigo)): col_codigo = None
        if col_fecha_adju and not SAFE_IDENT.match(str(col_fecha_adju)): col_fecha_adju = None
        if col_tramite and not SAFE_IDENT.match(str(col_tramite)): col_tramite = None
        if col_institucion and not SAFE_IDENT.match(str(col_institucion)): col_institucion = None
        if col_sector and not SAFE_IDENT.match(str(col_sector)): col_sector = None

        logging.info(f"Columnas resueltas: cedula={col_cedula}, nombre={col_nombre}, apellidos={col_apellidos}, codigo={col_codigo}, fecha_adju={col_fecha_adju}, tramite={col_tramite}, institucion={col_institucion}, sector={col_sector}")
        
        resultados = {
            "tabla_cruda": tabla_completa,
            "posesionarios_creados": 0,
            "predios_creados": 0,
            "vertices_creados": 0,
            "lineas_creadas": 0
        }
        
        # Flujo 1: Capa Adicional o Límites (Cantonal / Parroquial)
        if import_type in ["capa_adicional", "adicional", "limite_cantonal", "limite_parroquial"]:
            color_default = "#a855f7"
            borde_default = "#7e22ce"
            nombre_final = nombre_capa
            tipo_capa_db = "adicional" if import_type in ["capa_adicional", "adicional"] else import_type

            if import_type == "limite_cantonal":
                color_default = "#ef4444"  # Rojo para límite cantonal
                borde_default = "#b91c1c"
                if not nombre_final:
                    nombre_final = "Límite Cantonal"
            elif import_type == "limite_parroquial":
                color_default = "#06b6d4"  # Cyan para límite parroquial
                borde_default = "#0891b2"
                if not nombre_final:
                    nombre_final = "Límite Parroquial"
            elif not nombre_final:
                nombre_final = "Capa Sin Nombre"

            res_capa = db.execute(
                text("""
                    INSERT INTO catastro.capas_adicionales 
                    (nombre_capa, tabla_db, empresa_id, tipo_capa, color, borde_color, opacidad, borde_grosor) 
                    VALUES (:nombre, :tabla, :emp_id, :tipo_capa, :color, :borde_color, 0.35, 2) 
                    RETURNING id
                """),
                {
                    "nombre": nombre_final, 
                    "tabla": tabla_completa, 
                    "emp_id": empresa_id,
                    "tipo_capa": tipo_capa_db,
                    "color": color_default,
                    "borde_color": borde_default
                }
            ).mappings().first()
            
            capa_id = res_capa["id"]
            
            db.execute(
                text(f"""
                    INSERT INTO catastro.elementos_adicionales (capa_id, geom, propiedades)
                    SELECT 
                        :capa_id,
                        ST_Force2D(ST_SetSRID(geom, 32717)),
                        (row_to_json(t)::jsonb - 'geom' - 'id') || jsonb_build_object(
                            'codigo_catastral', COALESCE(
                                NULLIF(TRIM(row_to_json(t)::jsonb->>'codigo_catastral'), ''),
                                NULLIF(TRIM(row_to_json(t)::jsonb->>'cod_catastral'), ''),
                                NULLIF(TRIM(row_to_json(t)::jsonb->>'cod_cat'), ''),
                                NULLIF(TRIM(row_to_json(t)::jsonb->>'clave_cata'), ''),
                                ''
                            )
                        )
                    FROM {tabla_completa} t
                """),
                {"capa_id": capa_id}
            )

            # Sincronización topológica con cantones / ciudades si es límite
            try:
                # 1. Asignaciones manuales explícitas desde el visualizador previo
                if limite_assignments and isinstance(limite_assignments, dict):
                    raw_fids = db.execute(text(f"SELECT {col_fid} as fid FROM {tabla_completa} ORDER BY {col_fid} ASC")).fetchall()
                    row_fids = [r[0] for r in raw_fids]
                    for idx_str, dpa_code in limite_assignments.items():
                        if not dpa_code:
                            continue
                        try:
                            poly_idx = int(idx_str)
                            if poly_idx < len(row_fids):
                                target_fid = row_fids[poly_idx]
                                dpa_str = str(dpa_code).strip()
                                if import_type == "limite_cantonal":
                                    db.execute(text(f"""
                                        UPDATE catastro.cantones 
                                        SET geom = (SELECT ST_Multi(ST_Force2D(ST_SetSRID(geom, 32717))) FROM {tabla_completa} WHERE {col_fid} = :tfid)
                                        WHERE codigo_dpa = :dpa
                                    """), {"tfid": target_fid, "dpa": dpa_str})

                                    cant_info = db.execute(text("SELECT nombre FROM catastro.cantones WHERE codigo_dpa = :dpa"), {"dpa": dpa_str}).fetchone()
                                    nom_c = cant_info[0] if cant_info else "Urdaneta"

                                    db.execute(text(f"""
                                        UPDATE catastro.elementos_adicionales ea
                                        SET propiedades = ea.propiedades || jsonb_build_object(
                                            'nombre', :nom,
                                            'canton', :nom,
                                            'codigo_dpa', :dpa,
                                            'tipo_limite', 'Límite Cantonal'
                                        )
                                        WHERE ea.capa_id = :cid AND ea.id = (
                                            SELECT id FROM catastro.elementos_adicionales WHERE capa_id = :cid ORDER BY id ASC OFFSET :off LIMIT 1
                                        )
                                    """), {"cid": capa_id, "nom": nom_c, "dpa": dpa_str, "off": poly_idx})

                                elif import_type == "limite_parroquial":
                                    db.execute(text(f"""
                                        UPDATE catastro.ciudades 
                                        SET geom = (SELECT ST_Multi(ST_Force2D(ST_SetSRID(geom, 32717))) FROM {tabla_completa} WHERE {col_fid} = :tfid)
                                        WHERE codigo_dpa = :dpa
                                    """), {"tfid": target_fid, "dpa": dpa_str})

                                    parr_info = db.execute(text("SELECT nombre FROM catastro.ciudades WHERE codigo_dpa = :dpa"), {"dpa": dpa_str}).fetchone()
                                    nom_p = parr_info[0] if parr_info else ("Catarama" if dpa_str == "120650" else "Ricaurte" if dpa_str == "120651" else "Pijullo" if dpa_str == "120652" else "")

                                    db.execute(text(f"""
                                        UPDATE catastro.elementos_adicionales ea
                                        SET propiedades = ea.propiedades || jsonb_build_object(
                                            'nombre', :nom,
                                            'parroquia', :nom,
                                            'codigo_dpa', :dpa,
                                            'canton', 'Urdaneta',
                                            'codigo_canton', '1206',
                                            'tipo_limite', 'Límite Parroquial'
                                        )
                                        WHERE ea.capa_id = :cid AND ea.id = (
                                            SELECT id FROM catastro.elementos_adicionales WHERE capa_id = :cid ORDER BY id ASC OFFSET :off LIMIT 1
                                        )
                                    """), {"cid": capa_id, "nom": nom_p, "dpa": dpa_str, "off": poly_idx})
                        except Exception as e_assign:
                            logging.warning(f"Error asignando polígono {idx_str} a {dpa_code}: {e_assign}")

                # 2. Límite Cantonal
                if import_type == "limite_cantonal":
                    if not limite_assignments:
                        db.execute(text(f"""
                            UPDATE catastro.cantones 
                            SET geom = sub.mgeom
                            FROM (
                                SELECT ST_Multi(ST_Union(ST_Force2D(ST_SetSRID(geom, 32717)))) as mgeom
                                FROM {tabla_completa}
                            ) sub
                            WHERE catastro.cantones.codigo_dpa = '1206' OR UPPER(catastro.cantones.nombre) = 'URDANETA'
                        """))
                    db.execute(text("""
                        UPDATE catastro.elementos_adicionales
                        SET propiedades = propiedades || jsonb_build_object(
                            'nombre', COALESCE(propiedades->>'nombre', 'Urdaneta'),
                            'tipo_limite', 'Límite Cantonal',
                            'canton', 'Urdaneta',
                            'codigo_dpa', '1206',
                            'provincia', 'Los Ríos',
                            'codigo_provincia', '12'
                        )
                        WHERE capa_id = :cid
                    """), {"cid": capa_id})

                # 3. Límite Parroquial
                elif import_type == "limite_parroquial":
                    db.execute(text("""
                        UPDATE catastro.elementos_adicionales
                        SET propiedades = propiedades || jsonb_build_object(
                            'nombre', 'Pijullo',
                            'parroquia', 'Pijullo',
                            'codigo_dpa', '120652',
                            'canton', 'Urdaneta',
                            'codigo_canton', '1206',
                            'tipo_limite', 'Límite Parroquial'
                        )
                        WHERE capa_id = :cid AND (propiedades->>'cod_parroq' = '52' OR propiedades->>'codpar' = '52' OR propiedades->>'codigo_dpa' = '120652');

                        UPDATE catastro.elementos_adicionales
                        SET propiedades = propiedades || jsonb_build_object(
                            'nombre', 'Ricaurte',
                            'parroquia', 'Ricaurte',
                            'codigo_dpa', '120651',
                            'canton', 'Urdaneta',
                            'codigo_canton', '1206',
                            'tipo_limite', 'Límite Parroquial'
                        )
                        WHERE capa_id = :cid AND (propiedades->>'cod_parroq' = '51' OR propiedades->>'codpar' = '51' OR propiedades->>'codigo_dpa' = '120651');

                        UPDATE catastro.elementos_adicionales
                        SET propiedades = propiedades || jsonb_build_object(
                            'nombre', 'Catarama',
                            'parroquia', 'Catarama',
                            'codigo_dpa', '120650',
                            'canton', 'Urdaneta',
                            'codigo_canton', '1206',
                            'tipo_limite', 'Límite Parroquial'
                        )
                        WHERE capa_id = :cid AND (propiedades->>'cod_parroq' = '50' OR propiedades->>'codpar' = '50' OR propiedades->>'codigo_dpa' = '120650');
                    """), {"cid": capa_id})

                    if not limite_assignments:
                        cols_info = db.execute(text(f"""
                            SELECT column_name 
                            FROM information_schema.columns 
                            WHERE table_schema = 'catastro' AND table_name = :tbl
                        """), {"tbl": tabla_completa.split('.')[-1]}).fetchall()
                        col_names = [r[0] for r in cols_info if r[0] not in ['id', 'geom', 'obs', 'observacion', 'observaciones', 'descripcion', 'ordenanza']]

                        for col in col_names:
                            # Catarama (120650)
                            db.execute(text(f"""
                                UPDATE catastro.ciudades c
                                SET geom = sub.mgeom
                                FROM (
                                    SELECT ST_Multi(ST_Union(ST_Force2D(ST_SetSRID(geom, 32717)))) as mgeom
                                    FROM {tabla_completa}
                                    WHERE UPPER(CAST({col} AS TEXT)) ILIKE '%CATARAMA%' OR CAST({col} AS TEXT) IN ('120650', '50')
                                ) sub
                                WHERE c.codigo_dpa = '120650' AND sub.mgeom IS NOT NULL
                            """))
                            # Ricaurte (120651)
                            db.execute(text(f"""
                                UPDATE catastro.ciudades c
                                SET geom = sub.mgeom
                                FROM (
                                    SELECT ST_Multi(ST_Union(ST_Force2D(ST_SetSRID(geom, 32717)))) as mgeom
                                    FROM {tabla_completa}
                                    WHERE UPPER(CAST({col} AS TEXT)) ILIKE '%RICAURTE%' OR CAST({col} AS TEXT) IN ('120651', '51')
                                ) sub
                                WHERE c.codigo_dpa = '120651' AND sub.mgeom IS NOT NULL
                            """))
                            # Pijullo (120652)
                            db.execute(text(f"""
                                UPDATE catastro.ciudades c
                                SET geom = sub.mgeom
                                FROM (
                                    SELECT ST_Multi(ST_Union(ST_Force2D(ST_SetSRID(geom, 32717)))) as mgeom
                                    FROM {tabla_completa}
                                    WHERE UPPER(CAST({col} AS TEXT)) ILIKE '%PIJULLO%' OR CAST({col} AS TEXT) IN ('120652', '52')
                                ) sub
                                WHERE c.codigo_dpa = '120652' AND sub.mgeom IS NOT NULL
                            """))

                    # Enriquecer elementos_adicionales con los códigos y nombres oficiales restantes
                    db.execute(text("""
                        UPDATE catastro.elementos_adicionales ea
                        SET propiedades = ea.propiedades || jsonb_build_object(
                            'nombre', c.nombre,
                            'tipo_limite', 'Límite Parroquial',
                            'canton', 'Urdaneta',
                            'codigo_canton', '1206',
                            'parroquia', c.nombre,
                            'codigo_dpa', c.codigo_dpa
                        )
                        FROM catastro.ciudades c
                        WHERE ea.capa_id = :cid
                          AND c.codigo_dpa IN ('120650', '120651', '120652')
                          AND c.geom IS NOT NULL
                          AND (ea.propiedades->>'nombre' IS NULL OR ea.propiedades->>'nombre' = '')
                          AND (ST_Intersects(ea.geom, c.geom) OR ST_Within(ST_Centroid(ea.geom), c.geom))
                    """), {"cid": capa_id})

                # 4. Asignar nombre representativo para cualquier capa adicional que no tenga 'nombre'
                db.execute(text("""
                    UPDATE catastro.elementos_adicionales
                    SET propiedades = propiedades || jsonb_build_object(
                        'nombre', COALESCE(
                            NULLIF(TRIM(propiedades->>'nombre'), ''),
                            NULLIF(TRIM(COALESCE(propiedades->>'nombres', '') || ' ' || COALESCE(propiedades->>'apellidos', '')), ''),
                            NULLIF(TRIM(propiedades->>'parroquia'), ''),
                            NULLIF(TRIM(propiedades->>'canton'), ''),
                            NULLIF(TRIM(propiedades->>'name'), ''),
                            NULLIF(TRIM(propiedades->>'etiqueta'), ''),
                            NULLIF(TRIM(propiedades->>'dpa_despar'), ''),
                            NULLIF(TRIM(propiedades->>'dpa_descan'), ''),
                            NULLIF(TRIM(propiedades->>'codigo_catastral'), ''),
                            NULLIF(TRIM(propiedades->>'cod_cat'), ''),
                            NULLIF(TRIM(propiedades->>'codigo'), ''),
                            NULLIF(TRIM(propiedades->>'recinto'), ''),
                            'Elemento ' || id
                        )
                    )
                    WHERE capa_id = :cid AND (propiedades->>'nombre' IS NULL OR TRIM(propiedades->>'nombre') = '');
                """), {"cid": capa_id})
            except Exception as e_sync:
                logging.warning(f"Advertencia sincronizando límites topológicos: {e_sync}")
            
            db.execute(text(f"DROP TABLE {tabla_completa} CASCADE"))
            db.commit()
            return resultados
            
        # Flujo 2: Módulo Catastral Base
        expr_nombre = f'TRIM(CAST("{col_nombre}" AS VARCHAR))' if col_nombre else None
        if col_nombre and col_apellidos:
            expr_nombre = f'TRIM(COALESCE(CAST("{col_nombre}" AS VARCHAR), \'\') || \' \' || COALESCE(CAST("{col_apellidos}" AS VARCHAR), \'\'))'

        # 5. Sincronizar Posesionarios
        if col_cedula and expr_nombre:
            query_posesionarios = text(f"""
                INSERT INTO catastro.posesionario (cedula, nombre, empresa_id)
                SELECT DISTINCT 
                    TRIM(CAST("{col_cedula}" AS VARCHAR)), 
                    {expr_nombre}, 
                    :empresa_id
                FROM {tabla_completa}
                WHERE "{col_cedula}" IS NOT NULL 
                  AND TRIM(CAST("{col_cedula}" AS VARCHAR)) <> '' 
                  AND {expr_nombre} IS NOT NULL 
                  AND {expr_nombre} <> ''
                ON CONFLICT (cedula) DO UPDATE SET nombre = EXCLUDED.nombre
            """)
            res = db.execute(query_posesionarios, {"empresa_id": empresa_id})
            resultados["posesionarios_creados"] = res.rowcount
            
        # 6. Sincronizar Predios y Códigos
        query_leer = f"SELECT {col_fid} as id, geom"
        if col_cedula: query_leer += f', "{col_cedula}" as val_cedula'
        if expr_nombre: query_leer += f', {expr_nombre} as val_nombre'
        if col_codigo: query_leer += f', CASE WHEN CAST("{col_codigo}" AS VARCHAR) ILIKE \'%e+%\' THEN CAST(CAST("{col_codigo}" AS NUMERIC(30,0)) AS VARCHAR) ELSE CAST("{col_codigo}" AS VARCHAR) END as val_codigo'
        if col_fecha_adju: query_leer += f', "{col_fecha_adju}" as val_fecha_adju'
        if col_tramite: query_leer += f', "{col_tramite}" as val_tramite'
        if col_institucion: query_leer += f', "{col_institucion}" as val_institucion'
        if col_sector: query_leer += f', "{col_sector}" as val_sector'
        query_leer += f" FROM {tabla_completa}"
        
        filas = db.execute(text(query_leer)).mappings().all()
        imported_pids = []
        total_items = len(filas)
        
        for fila in filas:
            try:
                with db.begin_nested():
                    # 6.1 Asegurar Código Catastral
                    codigo_asignar = None
                    if col_codigo and 'val_codigo' in fila and fila['val_codigo'] and str(fila['val_codigo']).strip():
                        codigo_asignar = limpiar_codigo_catastral(fila['val_codigo'])
                    else:
                        codigo_asignar = f"TEMP-{uuid.uuid4().hex[:8]}"
                        
                    posesionario_id = None
                    if col_cedula and 'val_cedula' in fila and fila['val_cedula'] and str(fila['val_cedula']).strip():
                        val_ced = str(fila['val_cedula']).strip()
                        q_pos = text("SELECT id FROM catastro.posesionario WHERE cedula = :cedula")
                        pos_row = db.execute(q_pos, {"cedula": val_ced}).mappings().first()
                        if pos_row:
                            posesionario_id = pos_row['id']
                    elif col_nombre and 'val_nombre' in fila and fila['val_nombre'] and str(fila['val_nombre']).strip():
                        val_nom = str(fila['val_nombre']).strip()
                        q_find_name = text("SELECT id FROM catastro.posesionario WHERE nombre = :nom AND (:emp_id IS NULL OR empresa_id = :emp_id) AND cedula IS NULL LIMIT 1")
                        exist_row = db.execute(q_find_name, {"nom": val_nom, "emp_id": empresa_id}).mappings().first()
                        if exist_row:
                            posesionario_id = exist_row["id"]
                        else:
                            ins_pos = text("INSERT INTO catastro.posesionario (nombre, empresa_id) VALUES (:nom, :emp_id) RETURNING id")
                            posesionario_id = db.execute(ins_pos, {"nom": val_nom, "emp_id": empresa_id}).scalar()
                            
                    db.execute(text("""
                        INSERT INTO catastro.codigo_catastral (codigo, posesionario_id, empresa_id)
                        VALUES (:codigo, :pos_id, :emp_id)
                        ON CONFLICT (codigo) DO UPDATE SET posesionario_id = EXCLUDED.posesionario_id
                    """), {"codigo": codigo_asignar, "pos_id": posesionario_id, "emp_id": empresa_id})
                    
                    # 6.2 Insertar Predio
                    val_fa = str(fila.get('val_fecha_adju', '') or '').strip() or None
                    val_tr = str(fila.get('val_tramite', '') or '').strip() or None
                    val_inst = str(fila.get('val_institucion', '') or '').strip() or None
                    clean_default_sec = str(sector_default).strip().upper() if sector_default else None
                    val_sec = str(fila.get('val_sector', '') or '').strip().upper() or clean_default_sec or None

                    row_id_prov, row_id_cant = resolver_dpa_predio(codigo_asignar, default_prov, default_cant, db)
                    q_predio = text(f"""
                        INSERT INTO catastro.predio (cod_catastral, posesionario_id, empresa_id, geom, area_ha, creado_por, fecha_creacion, fecha_adjudicacion, numero_tramite, institucion, proyecto_id, id_provincia, id_canton, sector)
                        SELECT 
                            :codigo, :pos_id, :emp_id, 
                            CASE 
                                WHEN ST_GeometryType(cg) = 'ST_MultiPolygon' 
                                THEN ST_GeometryN(cg, 1)
                                ELSE cg
                            END,
                            ST_Area(cg) / 10000.0,
                            :creado_por,
                            :fecha_creacion,
                            :fecha_adjudicacion,
                            :numero_tramite,
                            :institucion,
                            :proy_id,
                            :id_prov,
                            :id_cant,
                            :sector
                        FROM (
                            SELECT ST_CollectionExtract(ST_MakeValid(ST_Force2D(ST_SetSRID(geom, 32717))), 3) as cg
                            FROM {tabla_completa} WHERE {col_fid} = :id_row
                        ) sub
                        RETURNING id
                    """)
                    res_predio = db.execute(q_predio, {
                        "codigo": codigo_asignar,
                        "pos_id": posesionario_id,
                        "emp_id": empresa_id,
                        "id_row": fila['id'],
                        "creado_por": user_id,
                        "fecha_creacion": fecha_creacion,
                        "fecha_adjudicacion": val_fa,
                        "numero_tramite": val_tr,
                        "institucion": val_inst,
                        "proy_id": resolved_proyecto_id,
                        "id_prov": row_id_prov,
                        "id_cant": row_id_cant,
                        "sector": val_sec
                    }).mappings().first()
                    
                    if res_predio:
                        predio_id = res_predio["id"]
                        imported_pids.append(predio_id)
                        resultados["predios_creados"] += 1
                        
                        # 6.3 y 6.4 Topología ordenada (P01 al norte, horario, rumbos)
                        top_res = reconstruir_topologia_predio(db, predio_id)
                        resultados["vertices_creados"] += top_res["vertices_creados"]
                        resultados["lineas_creadas"] += top_res["lineas_creadas"]
            except Exception as row_err:
                logging.error(f"Error procesando fila {fila['id']} del shapefile: {row_err}")
                continue

        # Segunda pasada: asegurar detección mutua de colindantes entre todos los predios del lote
        if len(imported_pids) > 1:
            for pid in imported_pids:
                try:
                    reconstruir_topologia_predio(db, pid)
                except Exception:
                    pass
                
        # Eliminar tabla temporal al finalizar Catastro Base
        db.execute(text(f"DROP TABLE {tabla_completa} CASCADE"))
        db.commit()
        if task_id:
            PROGRESS_STORE[task_id] = {
                "progress": 100,
                "current": total_items,
                "total": total_items,
                "status": "Importación completada exitosamente"
            }
        return resultados
    except Exception as e:
        db.rollback()
        raise e
    finally:
        try:
            if os.path.exists(temp_dir):
                shutil.rmtree(temp_dir)
        except:
            pass


def analizar_shapefile(
    file_path: str,
    empresa_id: int,
    mapping: Dict[str, str],
    renames: Dict[str, str],
    db: Session
) -> Dict[str, Any]:
    """
    Extrae el ZIP y carga a una tabla staging en PostGIS para detectar coincidencias espaciales
    (mismo polígono o solapamiento) y por código con predios existentes en catastro.predio.
    """
    import re
    import unicodedata

    SAFE_IDENT = re.compile(r"^[a-zA-Z0-9_]+$")
    temp_dir = os.path.join(os.getcwd(), "Temp", f"analysis_{uuid.uuid4().hex}")
    os.makedirs(temp_dir, exist_ok=True)

    try:
        with zipfile.ZipFile(file_path, 'r') as zip_ref:
            base_dir_abs = os.path.abspath(temp_dir)
            for member in zip_ref.namelist():
                dest_path = os.path.abspath(os.path.join(base_dir_abs, member))
                if not dest_path.startswith(base_dir_abs + os.sep) and dest_path != base_dir_abs:
                    raise ValueError(f"Extracción insegura cancelada (Zip Slip): {member}")
            zip_ref.extractall(temp_dir)

        shp_file = None
        for root, dirs, files in os.walk(temp_dir):
            for file in files:
                if file.lower().endswith(".shp"):
                    shp_file = os.path.join(root, file)
                    break
            if shp_file:
                break

        if not shp_file:
            raise ValueError("No se encontró ningún archivo .shp en el ZIP")

        base_shp = os.path.splitext(shp_file)[0]
        dbf_file = None
        for ext in [".dbf", ".DBF"]:
            if os.path.exists(base_shp + ext):
                dbf_file = base_shp + ext
                break
        if not dbf_file:
            raise ValueError("El shapefile no contiene archivo .dbf obligatorio")

        tabla_staging = f"stg_{uuid.uuid4().hex[:8]}"
        schema_raw = "catastro"
        tabla_completa = f"{schema_raw}.{tabla_staging}"

        for root, dirs, files in os.walk(temp_dir):
            found_meta = False
            for file in files:
                if file.lower() in ("predios_metadata_completa.cmeta", "predios_metadata_completa.json"):
                    meta_dest = os.path.join(os.getcwd(), "Temp", f"meta_{tabla_staging}.json")
                    os.makedirs(os.path.dirname(meta_dest), exist_ok=True)
                    shutil.copy2(os.path.join(root, file), meta_dest)
                    found_meta = True
                    break
            if found_meta:
                break

        db_url = get_db_connection_url(db)
        if not db_url:
            raise RuntimeError("No se encontró la cadena de conexión a la base de datos (DATABASE_URL_PROD / DATABASE_URL).")

        detected_encoding = "LATIN1"
        cpg_file = None
        for ext in [".cpg", ".CPG"]:
            if os.path.exists(base_shp + ext):
                cpg_file = base_shp + ext
                break
        if cpg_file:
            try:
                with open(cpg_file, 'r', errors='ignore') as f:
                    val = f.read().strip()
                    if val.upper() in ["UTF-8", "UTF8"]:
                        detected_encoding = "UTF-8"
            except Exception:
                pass

        from app.core.pg_cli import ogr_pg_dsn, ocultar
        pg_dsn, pg_env = ogr_pg_dsn(db_url)
        tiene_prj = os.path.exists(os.path.splitext(shp_file)[0] + ".prj") if str(shp_file).lower().endswith(".shp") else True
        srs_flags = ["-t_srs", "EPSG:32717"] if tiene_prj else ["-a_srs", "EPSG:32717"]
        cmd = [
            _resolve_ogr2ogr_exe(),
            "-f", "PostgreSQL",
            pg_dsn,
            shp_file,
            *srs_flags,
            "-oo", f"ENCODING={detected_encoding}",
            "-fieldTypeToString", "All",
            "-lco", f"SCHEMA={schema_raw}",
            "-nln", tabla_staging,
            "-lco", "GEOMETRY_NAME=geom",
            "-lco", "FID=ogc_fid",
            "-lco", "PRECISION=NO",
            "-unsetFieldWidth",
            "-nlt", "PROMOTE_TO_MULTI",
            "-dim", "2",
            "-overwrite"
        ]
        logging.info(f"Ejecutando ogr2ogr en staging ({schema_raw}.{tabla_staging})")
        result = subprocess.run(cmd, capture_output=True, env=pg_env, timeout=1800)
        stderr_str = ocultar(result.stderr.decode('utf-8', errors='replace') if result.stderr else "", db_url)
        stdout_str = result.stdout.decode('utf-8', errors='replace') if result.stdout else ""

        # Column resolution y verificación de existencia de tabla staging en catastro
        col_rows = db.execute(text(f"SELECT column_name FROM information_schema.columns WHERE table_schema = '{schema_raw}' AND table_name = '{tabla_staging}'")).fetchall()
        
        # Si ogr2ogr la creó en public o con comillas literales, reubicarla a catastro
        if not col_rows:
            col_rows_pub = db.execute(text(f"SELECT column_name FROM information_schema.columns WHERE table_schema = 'public' AND table_name = '{tabla_staging}'")).fetchall()
            if col_rows_pub:
                db.execute(text(f"ALTER TABLE public.{tabla_staging} SET SCHEMA {schema_raw}"))
                db.commit()
                col_rows = col_rows_pub
            else:
                col_rows_lit = db.execute(text(f'SELECT column_name FROM information_schema.columns WHERE table_name = \'{tabla_completa}\'')).fetchall()
                if col_rows_lit:
                    db.execute(text(f'ALTER TABLE "{tabla_completa}" RENAME TO "{tabla_staging}"'))
                    db.execute(text(f'ALTER TABLE "{tabla_staging}" SET SCHEMA {schema_raw}'))
                    db.commit()
                    col_rows = col_rows_lit

        if result.returncode != 0 or not col_rows:
            err_msg = stderr_str.strip() or stdout_str.strip() or f"ogr2ogr finalizó con código {result.returncode} pero la tabla {schema_raw}.{tabla_staging} no se creó en la base de datos."
            logging.error(f"Falla ogr2ogr en staging: {err_msg}")
            raise RuntimeError(f"Error cargando shapefile en staging con ogr2ogr: {err_msg}")
        existing_cols = [r[0] for r in col_rows]
        col_fid = "ogc_fid" if "ogc_fid" in existing_cols else "id"

        # Sanitizar y validar de inmediato todas las geometrías de staging (corrige auto-intersecciones de anillos OGC)
        try:
            db.execute(text(f"""
                UPDATE {tabla_completa}
                SET geom = ST_CollectionExtract(ST_MakeValid(ST_Force2D(ST_SetSRID(geom, 32717))), 3)
                WHERE geom IS NOT NULL;
            """))
            db.commit()
        except Exception as e_mv:
            db.rollback()
            logging.warning(f"Aviso sanitizando staging geom con ST_MakeValid: {e_mv}")

        def normalize_col_key(s: str) -> str:
            if not s: return ""
            n = ''.join(c for c in unicodedata.normalize('NFD', str(s)) if unicodedata.category(c) != 'Mn')
            return re.sub(r'[^a-zA-Z0-9_]', '_', n).lower().strip('_')

        col_lookup = {}
        for c in existing_cols:
            c_low = c.lower()
            c_norm = normalize_col_key(c)
            col_lookup[c_low] = c
            col_lookup[c_norm] = c
            if len(c_low) > 10: col_lookup[c_low[:10]] = c
            if len(c_norm) > 10: col_lookup[c_norm[:10]] = c

        def resolver_columna(col_name: str) -> str:
            if not col_name: return None
            c_str = str(col_name).strip()
            if c_str in existing_cols: return c_str
            c_low = c_str.lower()
            if c_low in col_lookup: return col_lookup[c_low]
            c_norm = normalize_col_key(c_str)
            if c_norm in col_lookup: return col_lookup[c_norm]
            for k, real_col in col_lookup.items():
                if k and (k in c_norm or c_norm in k): return real_col
            return None

        for old_col, new_col in list(renames.items()):
            if old_col and new_col and old_col != new_col:
                real_old = resolver_columna(old_col)
                if real_old and SAFE_IDENT.match(str(new_col)):
                    try:
                        db.execute(text(f'ALTER TABLE {tabla_completa} RENAME COLUMN "{real_old}" TO "{new_col}"'))
                        if real_old in existing_cols: existing_cols.remove(real_old)
                        existing_cols.append(new_col)
                        col_lookup[new_col.lower()] = new_col
                        for k, v in list(mapping.items()):
                            if v and (v == old_col or v == real_old): mapping[k] = new_col
                    except Exception:
                        pass

        col_cedula = resolver_columna(mapping.get("cedula"))
        col_nombre = resolver_columna(mapping.get("nombre_posesionario"))
        col_apellidos = resolver_columna(mapping.get("apellidos")) or resolver_columna("apellidos") or resolver_columna("apellido")
        if col_apellidos and (not SAFE_IDENT.match(str(col_apellidos)) or col_apellidos == col_nombre):
            col_apellidos = None
        col_codigo = resolver_columna(mapping.get("cod_catastral"))
        col_fecha_adju = resolver_columna(mapping.get("fecha_adjudicacion"))
        col_tramite = resolver_columna(mapping.get("numero_tramite"))
        col_institucion = resolver_columna(mapping.get("institucion"))
        col_sector = resolver_columna(mapping.get("sector")) or resolver_columna("sector")
        col_nom_predio = resolver_columna("NOM_PREDIO") or resolver_columna("NOMBRE_PRE") or resolver_columna("nombre_predio")
        col_txt_intern = resolver_columna("TXT_INTERN") or resolver_columna("TEXTO_INTE") or resolver_columna("texto_interno")

        # Extraer todos los registros de la tabla staging
        q_cols = [f"t.{col_fid} as id", "ROUND((ST_Area(ST_Force2D(ST_SetSRID(t.geom, 32717))) / 10000.0)::numeric, 4) as area_ha"]
        if col_codigo:
            q_cols.append(f'CASE WHEN CAST(t."{col_codigo}" AS VARCHAR) ILIKE \'%e+%\' THEN CAST(CAST(t."{col_codigo}" AS NUMERIC(30,0)) AS VARCHAR) ELSE CAST(t."{col_codigo}" AS VARCHAR) END as incoming_codigo')
        else: q_cols.append("NULL as incoming_codigo")
        if col_nombre and col_apellidos:
            q_cols.append(f'NULLIF(TRIM(COALESCE(CAST(t."{col_nombre}" AS VARCHAR), \'\') || \' \' || COALESCE(CAST(t."{col_apellidos}" AS VARCHAR), \'\')), \'\') as incoming_propietario')
        elif col_nombre: q_cols.append(f'CAST(t."{col_nombre}" AS VARCHAR) as incoming_propietario')
        else: q_cols.append("NULL as incoming_propietario")
        if col_cedula: q_cols.append(f"""CASE WHEN CAST(t."{col_cedula}" AS VARCHAR) LIKE '%%*%%' OR LOWER(CAST(t."{col_cedula}" AS VARCHAR)) IN ('nan', 'null', 'none') THEN NULL ELSE CAST(t."{col_cedula}" AS VARCHAR) END as incoming_cedula""")
        else: q_cols.append("NULL as incoming_cedula")
        if col_fecha_adju: q_cols.append(f'CAST(t."{col_fecha_adju}" AS VARCHAR) as incoming_fecha_adju')
        else: q_cols.append("NULL as incoming_fecha_adju")
        if col_tramite: q_cols.append(f'CAST(t."{col_tramite}" AS VARCHAR) as incoming_tramite')
        else: q_cols.append("NULL as incoming_tramite")
        if col_institucion: q_cols.append(f'CAST(t."{col_institucion}" AS VARCHAR) as incoming_institucion')
        else: q_cols.append("NULL as incoming_institucion")
        if col_sector: q_cols.append(f'CAST(t."{col_sector}" AS VARCHAR) as incoming_sector')
        else: q_cols.append("NULL as incoming_sector")
        if col_nom_predio: q_cols.append(f'CAST(t."{col_nom_predio}" AS VARCHAR) as incoming_nom_predio')
        else: q_cols.append("NULL as incoming_nom_predio")
        if col_txt_intern: q_cols.append(f'CAST(t."{col_txt_intern}" AS VARCHAR) as incoming_txt_intern')
        else: q_cols.append("NULL as incoming_txt_intern")

        all_features_q = text(f"SELECT {', '.join(q_cols)} FROM {tabla_completa} t WHERE t.geom IS NOT NULL ORDER BY t.{col_fid} ASC")
        all_features = [dict(r) for r in db.execute(all_features_q).mappings().all()]

        # Buscar conflictos espaciales o de código con catastro.predio
        expr_clean_codigo = f'CASE WHEN CAST(t."{col_codigo}" AS VARCHAR) ILIKE \'%e+%\' THEN CAST(CAST(t."{col_codigo}" AS NUMERIC(30,0)) AS VARCHAR) ELSE CAST(t."{col_codigo}" AS VARCHAR) END' if col_codigo else None

        q_conflictos = text(f"""
            WITH clean_staging AS (
                SELECT 
                    t.{col_fid} as fid,
                    ST_CollectionExtract(ST_MakeValid(ST_Force2D(ST_SetSRID(t.geom, 32717))), 3) as geom,
                    {expr_clean_codigo if expr_clean_codigo else 'NULL'} as clean_codigo
                FROM {tabla_completa} t
                WHERE t.geom IS NOT NULL
            ),
            clean_predios AS (
                SELECT 
                    p.id,
                    p.empresa_id,
                    p.fecha_baja,
                    p.cod_catastral,
                    p.posesionario_id,
                    p.area_ha,
                    p.fecha_adjudicacion,
                    p.numero_tramite,
                    p.institucion,
                    p.sector,
                    ST_CollectionExtract(ST_MakeValid(p.geom), 3) as geom
                FROM catastro.predio p
                WHERE (:empresa_id IS NULL OR p.empresa_id = :empresa_id)
                  AND p.fecha_baja IS NULL
                  AND p.geom IS NOT NULL
            )
            SELECT 
                t.fid as temp_id,
                p.id as existing_id,
                p.cod_catastral as existing_codigo,
                pos.nombre as existing_propietario,
                pos.cedula as existing_cedula,
                ROUND(p.area_ha::numeric, 4) as existing_area_ha,
                p.fecha_adjudicacion as existing_fecha_adju,
                p.numero_tramite as existing_tramite,
                p.institucion as existing_institucion,
                p.sector as existing_sector,
                ST_Equals(t.geom, p.geom) as exact_geom,
                ROUND((
                    ST_Area(ST_Intersection(t.geom, p.geom)) / 
                    NULLIF(GREATEST(ST_Area(t.geom), ST_Area(p.geom)), 0) * 100
                )::numeric, 1) as overlap_pct
            FROM clean_staging t
            JOIN clean_predios p ON (
                ST_Equals(t.geom, p.geom)
                OR ST_Intersects(t.geom, p.geom)
                OR ({f'TRIM(t.clean_codigo) = p.cod_catastral' if expr_clean_codigo else 'FALSE'})
            )
            LEFT JOIN catastro.posesionario pos ON p.posesionario_id = pos.id
            WHERE (
                ST_Equals(t.geom, p.geom)
                OR (
                    ST_Area(ST_Intersection(t.geom, p.geom)) / 
                    NULLIF(LEAST(ST_Area(t.geom), ST_Area(p.geom)), 0) > 0.4
                )
                OR ({f'TRIM(t.clean_codigo) = p.cod_catastral' if expr_clean_codigo else 'FALSE'})
            )
            ORDER BY t.fid ASC
        """)

        conflicts_rows = db.execute(q_conflictos, {"empresa_id": empresa_id}).mappings().all()

        features_by_id = {f['id']: f for f in all_features}
        conflict_temp_ids = set()
        conflictos = []

        for row in conflicts_rows:
            tid = row['temp_id']
            if tid in conflict_temp_ids:
                continue # Evitar duplicar si intersecta con más de uno
            conflict_temp_ids.add(tid)
            f_in = features_by_id.get(tid, {})

            overlap = float(row['overlap_pct']) if row['overlap_pct'] is not None else 0.0
            is_exact = bool(row['exact_geom']) or overlap >= 90.0

            tipo = "mismo_poligono" if is_exact else ("mismo_codigo" if (col_codigo and f_in.get('incoming_codigo') == row['existing_codigo']) else "solapamiento")

            conflictos.append({
                "temp_id": tid,
                "incoming": {
                    "codigo": limpiar_codigo_catastral(f_in.get("incoming_codigo")) or "S/C",
                    "propietario": f_in.get("incoming_propietario") or "S/D",
                    "cedula": f_in.get("incoming_cedula") or "",
                    "area_ha": float(f_in.get("area_ha") or 0.0),
                    "fecha_adjudicacion": f_in.get("incoming_fecha_adju"),
                    "numero_tramite": f_in.get("incoming_tramite"),
                    "institucion": f_in.get("incoming_institucion"),
                    "sector": f_in.get("incoming_sector"),
                    "nombre_predio": f_in.get("incoming_nom_predio"),
                    "texto_interno": f_in.get("incoming_txt_intern"),
                },
                "existing": {
                    "id": row["existing_id"],
                    "codigo": limpiar_codigo_catastral(row["existing_codigo"]) or "S/C",
                    "propietario": row["existing_propietario"] or "S/D",
                    "cedula": row["existing_cedula"] or "",
                    "area_ha": float(row["existing_area_ha"] or 0.0),
                    "fecha_adjudicacion": row["existing_fecha_adju"],
                    "numero_tramite": row["existing_tramite"],
                    "institucion": row["existing_institucion"],
                    "sector": row["existing_sector"],
                },
                "overlap_pct": overlap,
                "match_type": tipo
            })

        # Contar duplicados internos de códigos en el shapefile
        codigo_counts = {}
        for feat in all_features:
            c = limpiar_codigo_catastral(feat.get("incoming_codigo"))
            if c and c != "S/C" and not c.startswith("TEMP-"):
                codigo_counts[c] = codigo_counts.get(c, 0) + 1
        duplicados_internos = [k for k, v in codigo_counts.items() if v > 1]

        codigo_seen = {}
        nuevos = []
        for feat in all_features:
            tid = feat['id']
            if tid not in conflict_temp_ids:
                cod = limpiar_codigo_catastral(feat.get("incoming_codigo"))
                is_rep = False
                rep_idx = 1
                if cod and cod != "S/C" and not cod.startswith("TEMP-"):
                    if codigo_counts.get(cod, 0) > 1:
                        is_rep = True
                        codigo_seen[cod] = codigo_seen.get(cod, 0) + 1
                        rep_idx = codigo_seen[cod]

                nuevos.append({
                    "temp_id": tid,
                    "codigo": limpiar_codigo_catastral(feat.get("incoming_codigo")) or "S/C",
                    "propietario": feat.get("incoming_propietario") or "S/D",
                    "cedula": feat.get("incoming_cedula") or "",
                    "area_ha": float(feat.get("area_ha") or 0.0),
                    "fecha_adjudicacion": feat.get("incoming_fecha_adju"),
                    "numero_tramite": feat.get("incoming_tramite"),
                    "institucion": feat.get("incoming_institucion"),
                    "sector": feat.get("incoming_sector"),
                    "nombre_predio": feat.get("incoming_nom_predio"),
                    "texto_interno": feat.get("incoming_txt_intern"),
                    "es_codigo_repetido": is_rep,
                    "repeticion_index": rep_idx
                })

        db.commit()
        return {
            "staging_table": tabla_completa,
            "total_features": len(all_features),
            "duplicados_internos": duplicados_internos,
            "conflictos": conflictos,
            "nuevos": nuevos
        }
    except Exception as e:
        db.rollback()
        raise e
    finally:
        try:
            if os.path.exists(temp_dir):
                shutil.rmtree(temp_dir)
        except Exception:
            pass


def confirmar_importacion_shapefile(
    staging_table: str,
    empresa_id: int,
    mapping: Dict[str, str],
    conflict_actions: Dict[str, str],
    selected_new_ids: List[int],
    db: Session,
    user_id: int = None,
    fecha_creacion: str = None,
    task_id: str = None,
    proyecto_id: int = None,
    sector_default: Optional[str] = None,
    conflict_overrides: Optional[Dict[str, Dict[str, Any]]] = None
) -> Dict[str, Any]:
    """
    Aplica las decisiones del usuario:
    - 'reemplazar': actualiza predio existente en BD con la nueva geometría y atributos de staging_table.
    - 'omitir': no altera el predio existente.
    - selected_new_ids: crea nuevos predios en catastro.predio.
    """
    import re
    import unicodedata

    # Solo tablas temporales de importación: nunca tablas del sistema
    SAFE_IDENT = re.compile(r"^catastro\.stg_[0-9a-f]{8}$")
    if not SAFE_IDENT.match(staging_table or ""):
        raise ValueError("Nombre de tabla staging inválido")

    try:
        if not fecha_creacion:
            fecha_creacion = datetime.date.today().isoformat()
        resolved_proyecto_id, default_prov, default_cant = resolver_contexto_empresa_proyecto(db, empresa_id, proyecto_id)
        col_rows = db.execute(text(f"SELECT column_name FROM information_schema.columns WHERE table_name = '{staging_table.split('.')[-1]}'")).fetchall()
        existing_cols = [r[0] for r in col_rows]
        col_fid = "ogc_fid" if "ogc_fid" in existing_cols else "id"

        # Sanitizar y validar de inmediato todas las geometrías de staging (corrige auto-intersecciones de anillos OGC)
        try:
            db.execute(text(f"""
                UPDATE {staging_table}
                SET geom = ST_CollectionExtract(ST_MakeValid(ST_Force2D(ST_SetSRID(geom, 32717))), 3)
                WHERE geom IS NOT NULL;
            """))
            db.commit()
        except Exception as e_mv:
            db.rollback()
            logging.warning(f"Aviso sanitizando staging geom con ST_MakeValid: {e_mv}")

        def normalize_col_key(s: str) -> str:
            if not s: return ""
            n = ''.join(c for c in unicodedata.normalize('NFD', str(s)) if unicodedata.category(c) != 'Mn')
            return re.sub(r'[^a-zA-Z0-9_]', '_', n).lower().strip('_')

        col_lookup = {}
        for c in existing_cols:
            col_lookup[c.lower()] = c
            col_lookup[normalize_col_key(c)] = c

        def resolver_columna(col_name: str) -> str:
            if not col_name: return None
            c_str = str(col_name).strip()
            if c_str in existing_cols: return c_str
            if c_str.lower() in col_lookup: return col_lookup[c_str.lower()]
            norm = normalize_col_key(c_str)
            if norm in col_lookup: return col_lookup[norm]
            return None

        col_cedula = resolver_columna(mapping.get("cedula"))
        col_nombre = resolver_columna(mapping.get("nombre_posesionario"))
        col_apellidos = resolver_columna(mapping.get("apellidos")) or resolver_columna("apellidos") or resolver_columna("apellido")
        if col_apellidos and (not SAFE_IDENT.match(str(col_apellidos)) or col_apellidos == col_nombre):
            col_apellidos = None
        col_codigo = resolver_columna(mapping.get("cod_catastral"))
        col_fecha_adju = resolver_columna(mapping.get("fecha_adjudicacion"))
        col_tramite = resolver_columna(mapping.get("numero_tramite"))
        col_institucion = resolver_columna(mapping.get("institucion"))
        col_sector = resolver_columna(mapping.get("sector")) or resolver_columna("sector")
        col_ref_id = resolver_columna("REF_ID") or resolver_columna("ref_id")
        col_nom_predio = resolver_columna("NOM_PREDIO") or resolver_columna("NOMBRE_PRE") or resolver_columna("nombre_predio")
        col_txt_intern = resolver_columna("TXT_INTERN") or resolver_columna("TEXTO_INTE") or resolver_columna("texto_interno")

        meta_dict = {}
        meta_path = os.path.join(os.getcwd(), "Temp", f"meta_{staging_table.split('.')[-1]}.json")
        if os.path.exists(meta_path):
            try:
                with open(meta_path, "r", encoding="utf-8") as mf:
                    meta_dict = json.load(mf) or {}
            except Exception as me:
                logging.warning(f"No se pudo leer metadata extendida {meta_path}: {me}")

        # Consultar filas de staging
        q_cols = [f"{col_fid} as id", "geom", "ST_Area(ST_Force2D(ST_SetSRID(geom, 32717))) / 10000.0 as area_ha"]
        if col_codigo:
            q_cols.append(f'CASE WHEN CAST("{col_codigo}" AS VARCHAR) ILIKE \'%e+%\' THEN CAST(CAST("{col_codigo}" AS NUMERIC(30,0)) AS VARCHAR) ELSE CAST("{col_codigo}" AS VARCHAR) END as val_codigo')
        if col_nombre and col_apellidos:
            q_cols.append(f'NULLIF(TRIM(COALESCE(CAST("{col_nombre}" AS VARCHAR), \'\') || \' \' || COALESCE(CAST("{col_apellidos}" AS VARCHAR), \'\')), \'\') as val_nombre')
        elif col_nombre: q_cols.append(f'"{col_nombre}" as val_nombre')
        if col_cedula: q_cols.append(f'"{col_cedula}" as val_cedula')
        if col_fecha_adju: q_cols.append(f'"{col_fecha_adju}" as val_fecha_adju')
        if col_tramite: q_cols.append(f'"{col_tramite}" as val_tramite')
        if col_institucion: q_cols.append(f'"{col_institucion}" as val_institucion')
        if col_sector: q_cols.append(f'"{col_sector}" as val_sector')
        if col_ref_id: q_cols.append(f'"{col_ref_id}" as val_ref_id')
        if col_nom_predio: q_cols.append(f'"{col_nom_predio}" as val_nom_predio')
        if col_txt_intern: q_cols.append(f'"{col_txt_intern}" as val_txt_intern')

        staging_rows = db.execute(text(f"SELECT {', '.join(q_cols)} FROM {staging_table}")).mappings().all()
        staging_dict = {str(r["id"]): r for r in staging_rows}

        resultados = {
            "predios_reemplazados": 0,
            "predios_omitidos": 0,
            "predios_creados": 0,
            "codigos_ajustados": 0,
            "vertices_creados": 0,
            "lineas_creadas": 0,
            "advertencias": []
        }
        imported_pids = []

        # Obtener códigos catastrales activos existentes en el sistema para evitar violaciones de clave única
        active_codigos_rows = db.execute(text("SELECT cod_catastral FROM catastro.predio WHERE fecha_baja IS NULL")).fetchall()
        used_codigos = set(r[0] for r in active_codigos_rows if r[0])

        total_items = max(1, len(conflict_actions) + len(selected_new_ids))
        processed_count = 0
        if task_id:
            PROGRESS_STORE[task_id] = {
                "progress": 0,
                "current": 0,
                "total": total_items,
                "status": f"Iniciando importación de {total_items} elementos..."
            }

        # 1. Procesar conflictos
        for temp_id_str, accion in conflict_actions.items():
            processed_count += 1
            if task_id and (processed_count % 3 == 0 or processed_count == total_items):
                PROGRESS_STORE[task_id] = {
                    "progress": round((processed_count / total_items) * 100, 1),
                    "current": processed_count,
                    "total": total_items,
                    "status": f"Resolviendo conflicto {processed_count} de {total_items}..."
                }
            if str(temp_id_str) not in staging_dict:
                continue
            fila = staging_dict[str(temp_id_str)]

            if accion == "omitir":
                resultados["predios_omitidos"] += 1
                continue

            if accion == "reemplazar":
                overrides = (conflict_overrides or {}).get(str(temp_id_str), {})

                raw_incoming_cod = overrides.get("codigo") if "codigo" in overrides else fila.get("val_codigo", "")
                val_cod = limpiar_codigo_catastral(raw_incoming_cod)
                val_nom = str(overrides.get("propietario") if "propietario" in overrides else (fila.get("val_nombre", "") or "")).strip()
                val_ced = str(overrides.get("cedula") if "cedula" in overrides else (fila.get("val_cedula", "") or "")).strip()
                if '*' in val_ced or val_ced.lower() in ['nan', 'none', 'null']:
                    val_ced = ""
                val_fa = str(overrides.get("fecha_adjudicacion") if "fecha_adjudicacion" in overrides else (fila.get("val_fecha_adju", "") or "")).strip() or None
                val_tr = str(overrides.get("numero_tramite") if "numero_tramite" in overrides else (fila.get("val_tramite", "") or "")).strip() or None
                val_inst = str(overrides.get("institucion") if "institucion" in overrides else (fila.get("val_institucion", "") or "")).strip() or None
                clean_default_sec = str(sector_default).strip().upper() if sector_default else None
                val_sec = str(overrides.get("sector") if "sector" in overrides else (fila.get("val_sector", "") or "")).strip().upper() or clean_default_sec or None

                # Encontrar el predio existente que colisiona con esta fila de staging
                q_find = text(f"""
                    WITH clean_incoming AS (
                        SELECT ST_CollectionExtract(ST_MakeValid(ST_Force2D(ST_SetSRID(geom, 32717))), 3) as geom
                        FROM {staging_table}
                        WHERE {col_fid} = :tid
                    ),
                    clean_predios AS (
                        SELECT 
                            p.id, 
                            p.cod_catastral,
                            ST_CollectionExtract(ST_MakeValid(p.geom), 3) as geom
                        FROM catastro.predio p
                        WHERE (:empresa_id IS NULL OR p.empresa_id = :empresa_id)
                          AND p.fecha_baja IS NULL
                          AND p.geom IS NOT NULL
                    )
                    SELECT p.id, p.cod_catastral
                    FROM clean_predios p, clean_incoming inc
                    WHERE (
                        ST_Equals(inc.geom, p.geom)
                        OR (
                            ST_Intersects(inc.geom, p.geom)
                            AND ST_Area(ST_Intersection(inc.geom, p.geom)) / 
                                NULLIF(LEAST(ST_Area(inc.geom), ST_Area(p.geom)), 0) > 0.4
                        )
                        OR (:cod IS NOT NULL AND :cod != '' AND p.cod_catastral = :cod)
                    )
                    LIMIT 1
                """)
                target = db.execute(q_find, {"empresa_id": empresa_id, "tid": int(temp_id_str), "cod": val_cod}).mappings().first()

                if target:
                    target_id = target["id"]
                    final_cod = val_cod if (val_cod and val_cod != 'S/C' and not val_cod.startswith('TEMP-')) else target["cod_catastral"]

                    # Preservar cédula y nombre existente si el nuevo archivo no los trae
                    existing_pos_row = db.execute(text("""
                        SELECT p.posesionario_id, pos.cedula, pos.nombre 
                        FROM catastro.predio p 
                        LEFT JOIN catastro.posesionario pos ON p.posesionario_id = pos.id 
                        WHERE p.id = :pid
                    """), {"pid": target_id}).mappings().first()

                    if not val_ced and existing_pos_row and existing_pos_row["cedula"]:
                        val_ced = str(existing_pos_row["cedula"]).strip()
                    if not val_nom and existing_pos_row and existing_pos_row["nombre"]:
                        val_nom = str(existing_pos_row["nombre"]).strip()

                    # Actualizar posesionario si viene nombre o cédula
                    posesionario_id = None
                    if val_ced or val_nom:
                        if val_ced:
                            q_pos = text("SELECT id FROM catastro.posesionario WHERE cedula = :cedula")
                            pos_row = db.execute(q_pos, {"cedula": val_ced}).mappings().first()
                            if pos_row:
                                posesionario_id = pos_row["id"]
                                if val_nom:
                                    db.execute(text("UPDATE catastro.posesionario SET nombre = :nom WHERE id = :id"), {"nom": val_nom, "id": posesionario_id})
                            else:
                                ins_pos = text("INSERT INTO catastro.posesionario (cedula, nombre, empresa_id) VALUES (:ced, :nom, :emp_id) RETURNING id")
                                posesionario_id = db.execute(ins_pos, {"ced": val_ced, "nom": val_nom, "emp_id": empresa_id}).scalar()
                        elif val_nom:
                            q_find_name = text("SELECT id FROM catastro.posesionario WHERE nombre = :nom AND (:emp_id IS NULL OR empresa_id = :emp_id) AND cedula IS NULL LIMIT 1")
                            exist_row = db.execute(q_find_name, {"nom": val_nom, "emp_id": empresa_id}).mappings().first()
                            if exist_row:
                                posesionario_id = exist_row["id"]
                            else:
                                ins_pos = text("INSERT INTO catastro.posesionario (nombre, empresa_id) VALUES (:nom, :emp_id) RETURNING id")
                                posesionario_id = db.execute(ins_pos, {"nom": val_nom, "emp_id": empresa_id}).scalar()

                    # Validar empresa_id
                    clean_emp_id = empresa_id
                    if clean_emp_id:
                        chk_emp = db.execute(text("SELECT id FROM catastro.empresa WHERE id = :id"), {"id": clean_emp_id}).fetchone()
                        if not chk_emp:
                            clean_emp_id = None

                    # Evitar colisión de clave única con otro predio activo diferente al objetivo
                    if final_cod:
                        other_predio = db.execute(text("SELECT id FROM catastro.predio WHERE cod_catastral = :cod AND id != :tid AND fecha_baja IS NULL LIMIT 1"), {"cod": final_cod, "tid": target_id}).fetchone()
                        if other_predio:
                            final_cod = f"{final_cod}-DUP{target_id}"

                    # Asegurar que el código exista en catastro.codigo_catastral (para cumplir con la FK predio_cod_catastral_fkey)
                    if final_cod:
                        db.execute(text("""
                            INSERT INTO catastro.codigo_catastral (codigo, posesionario_id, empresa_id, activo)
                            VALUES (:codigo, :pos_id, :emp_id, true)
                            ON CONFLICT (codigo) DO UPDATE SET 
                                posesionario_id = COALESCE(EXCLUDED.posesionario_id, catastro.codigo_catastral.posesionario_id),
                                activo = true
                        """), {"codigo": final_cod, "pos_id": posesionario_id, "emp_id": clean_emp_id})

                    ref_key = str(fila.get("val_ref_id") or "").strip()
                    meta_item = meta_dict.get(ref_key) if ref_key else None
                    val_nom_predio = str((meta_item or {}).get("nombre_predio") or fila.get("val_nom_predio") or "").strip() or None
                    val_txt_intern = str((meta_item or {}).get("texto_interno") or fila.get("val_txt_intern") or "").strip() or None
                    txts_intern_list = (meta_item or {}).get("textos_internos") or []
                    val_txts_json = json.dumps(txts_intern_list, ensure_ascii=False)
                    linderos_meta_item = (meta_item or {}).get("linderos") or None

                    row_id_prov, row_id_cant = resolver_dpa_predio(final_cod, default_prov, default_cant, db)
                    # Preservar geometría previa en catastro.predio_historial (4D) antes de reemplazar
                    db.execute(text("""
                        INSERT INTO catastro.predio_historial (predio_id, area_ha, geom, modificado_por, observacion)
                        SELECT id, area_ha, geom, :uid, 'Geometría previa a reemplazo masivo por shapefile'
                        FROM catastro.predio
                        WHERE id = :target_id AND geom IS NOT NULL
                    """), {"uid": user_id, "target_id": target_id})

                    # Actualizar predio existente
                    q_upd = text(f"""
                        UPDATE catastro.predio
                        SET 
                            geom = (
                                SELECT CASE 
                                    WHEN ST_GeometryType(cg) = 'ST_MultiPolygon' 
                                    THEN ST_GeometryN(cg, 1)
                                    ELSE cg
                                END
                                FROM (
                                    SELECT ST_CollectionExtract(ST_MakeValid(ST_Force2D(ST_SetSRID(geom, 32717))), 3) as cg
                                    FROM {staging_table} WHERE {col_fid} = :tid
                                ) sub
                            ),
                            area_ha = (
                                SELECT ST_Area(ST_CollectionExtract(ST_MakeValid(ST_Force2D(ST_SetSRID(geom, 32717))), 3)) / 10000.0 
                                FROM {staging_table} WHERE {col_fid} = :tid
                            ),
                            cod_catastral = COALESCE(:cod, cod_catastral),
                            posesionario_id = COALESCE(:pos_id, posesionario_id),
                            fecha_adjudicacion = COALESCE(:fa, fecha_adjudicacion),
                            numero_tramite = COALESCE(:tr, numero_tramite),
                            institucion = COALESCE(:inst, institucion),
                            sector = COALESCE(:sec, sector),
                            nombre_predio = COALESCE(:nom_predio, nombre_predio),
                            texto_interno = COALESCE(:txt_intern, texto_interno),
                            textos_internos_json = CASE WHEN :has_txts THEN CAST(:txts_json AS JSONB) ELSE textos_internos_json END,
                            proyecto_id = COALESCE(proyecto_id, :proy_id),
                            id_provincia = COALESCE(id_provincia, :id_prov),
                            id_canton = COALESCE(id_canton, :id_cant),
                            modificado_por = :mod_por,
                            fecha_modificacion = NOW()
                        WHERE id = :target_id
                    """)
                    db.execute(q_upd, {
                        "tid": int(temp_id_str),
                        "cod": final_cod,
                        "pos_id": posesionario_id,
                        "fa": val_fa,
                        "tr": val_tr,
                        "inst": val_inst,
                        "sec": val_sec,
                        "nom_predio": val_nom_predio,
                        "txt_intern": val_txt_intern,
                        "has_txts": bool(txts_intern_list),
                        "txts_json": val_txts_json,
                        "mod_por": user_id,
                        "target_id": target_id,
                        "proy_id": resolved_proyecto_id,
                        "id_prov": row_id_prov,
                        "id_cant": row_id_cant
                    })

                    # Regenerar vértices y linderos ordenados conservando colindantes precalculados
                    top_res = reconstruir_topologia_predio(db, target_id, linderos_meta=linderos_meta_item)
                    resultados["vertices_creados"] += top_res["vertices_creados"]
                    resultados["lineas_creadas"] += top_res["lineas_creadas"]
                    resultados["predios_reemplazados"] += 1
                    imported_pids.append(target_id)
                    if final_cod:
                        used_codigos.add(final_cod)

        # 2. Procesar predios nuevos seleccionados
        selected_set = set(str(sid) for sid in selected_new_ids)
        for sid_str in selected_set:
            processed_count += 1
            if task_id and (processed_count % 2 == 0 or processed_count == total_items or processed_count == 1):
                PROGRESS_STORE[task_id] = {
                    "progress": round((processed_count / total_items) * 100, 1),
                    "current": processed_count,
                    "total": total_items,
                    "status": f"Importando predio {processed_count} de {total_items}..."
                }
            if sid_str not in staging_dict:
                continue
            fila = staging_dict[sid_str]

            raw_cod = limpiar_codigo_catastral(fila.get("val_codigo", ""))
            if not raw_cod or raw_cod == "S/C":
                dpa_prefix = "120650"
                if default_cant == 127: # Cantón Urdaneta
                    dpa_prefix = "120650"
                val_cod = f"{dpa_prefix}-TEMP-{uuid.uuid4().hex[:8]}"
            else:
                val_cod = raw_cod

            # Diferenciación automática si el código ya existe en el sistema o en este lote
            if val_cod in used_codigos:
                base_cod = val_cod
                suffix_num = 1
                while f"{base_cod}-{suffix_num}" in used_codigos:
                    suffix_num += 1
                val_cod = f"{base_cod}-{suffix_num}"
                resultados["codigos_ajustados"] += 1
                resultados["advertencias"].append(f"Código repetido '{base_cod}' asignado como '{val_cod}' para evitar duplicidad.")
            used_codigos.add(val_cod)

            try:
                with db.begin_nested():
                    val_nom = str(fila.get("val_nombre", "") or "").strip()
                    val_ced = str(fila.get("val_cedula", "") or "").strip()
                    if '*' in val_ced or val_ced.lower() in ['nan', 'none', 'null']:
                        val_ced = ""
                    val_fa = str(fila.get("val_fecha_adju", "") or "").strip() or None
                    val_tr = str(fila.get("val_tramite", "") or "").strip() or None
                    val_inst = str(fila.get("val_institucion", "") or "").strip() or None
                    clean_default_sec = str(sector_default).strip().upper() if sector_default else None
                    val_sec = str(fila.get("val_sector", "") or "").strip().upper() or clean_default_sec or None

                    posesionario_id = None
                    if val_ced:
                        q_pos = text("SELECT id FROM catastro.posesionario WHERE cedula = :cedula")
                        pos_row = db.execute(q_pos, {"cedula": val_ced}).mappings().first()
                        if pos_row:
                            posesionario_id = pos_row["id"]
                        else:
                            ins_pos = text("INSERT INTO catastro.posesionario (cedula, nombre, empresa_id) VALUES (:ced, :nom, :emp_id) RETURNING id")
                            posesionario_id = db.execute(ins_pos, {"ced": val_ced, "nom": val_nom or "S/D", "emp_id": empresa_id}).scalar()
                    elif val_nom:
                        q_find_name = text("SELECT id FROM catastro.posesionario WHERE nombre = :nom AND (:emp_id IS NULL OR empresa_id = :emp_id) AND cedula IS NULL LIMIT 1")
                        exist_row = db.execute(q_find_name, {"nom": val_nom, "emp_id": empresa_id}).mappings().first()
                        if exist_row:
                            posesionario_id = exist_row["id"]
                        else:
                            ins_pos = text("INSERT INTO catastro.posesionario (nombre, empresa_id) VALUES (:nom, :emp_id) RETURNING id")
                            posesionario_id = db.execute(ins_pos, {"nom": val_nom, "emp_id": empresa_id}).scalar()

                    # Validar empresa_id
                    clean_emp_id = empresa_id
                    if clean_emp_id:
                        chk_emp = db.execute(text("SELECT id FROM catastro.empresa WHERE id = :id"), {"id": clean_emp_id}).fetchone()
                        if not chk_emp:
                            clean_emp_id = None

                    # Código catastral
                    db.execute(text("""
                        INSERT INTO catastro.codigo_catastral (codigo, posesionario_id, empresa_id, activo)
                        VALUES (:codigo, :pos_id, :emp_id, true)
                        ON CONFLICT (codigo) DO UPDATE SET 
                            posesionario_id = COALESCE(EXCLUDED.posesionario_id, catastro.codigo_catastral.posesionario_id),
                            activo = true
                    """), {"codigo": val_cod, "pos_id": posesionario_id, "emp_id": clean_emp_id})

                    ref_key = str(fila.get("val_ref_id") or "").strip()
                    meta_item = meta_dict.get(ref_key) if ref_key else None
                    val_nom_predio = str((meta_item or {}).get("nombre_predio") or fila.get("val_nom_predio") or "").strip() or None
                    val_txt_intern = str((meta_item or {}).get("texto_interno") or fila.get("val_txt_intern") or "").strip() or None
                    txts_intern_list = (meta_item or {}).get("textos_internos") or []
                    val_txts_json = json.dumps(txts_intern_list, ensure_ascii=False)
                    linderos_meta_item = (meta_item or {}).get("linderos") or None

                    row_id_prov, row_id_cant = resolver_dpa_predio(val_cod, default_prov, default_cant, db)
                    # Predio
                    q_ins = text(f"""
                        INSERT INTO catastro.predio (cod_catastral, posesionario_id, empresa_id, geom, area_ha, creado_por, fecha_creacion, fecha_adjudicacion, numero_tramite, institucion, proyecto_id, id_provincia, id_canton, sector, nombre_predio, texto_interno, textos_internos_json)
                        SELECT 
                            :codigo, :pos_id, :emp_id,
                            CASE 
                                WHEN ST_GeometryType(cg) = 'ST_MultiPolygon' 
                                THEN ST_GeometryN(cg, 1)
                                ELSE cg
                            END,
                            ST_Area(cg) / 10000.0,
                            :creado_por, :fecha_creacion, :fa, :tr, :inst,
                            :proy_id, :id_prov, :id_cant, :sec,
                            :nom_predio, :txt_intern, CAST(:txts_json AS JSONB)
                        FROM (
                            SELECT ST_CollectionExtract(ST_MakeValid(ST_Force2D(ST_SetSRID(geom, 32717))), 3) as cg
                            FROM {staging_table} WHERE {col_fid} = :id_row
                        ) sub
                        RETURNING id
                    """)
                    new_predio = db.execute(q_ins, {
                        "codigo": val_cod,
                        "pos_id": posesionario_id,
                        "emp_id": clean_emp_id,
                        "id_row": int(sid_str),
                        "creado_por": user_id,
                        "fecha_creacion": fecha_creacion,
                        "fa": val_fa,
                        "tr": val_tr,
                        "inst": val_inst,
                        "sec": val_sec,
                        "proy_id": resolved_proyecto_id,
                        "id_prov": row_id_prov,
                        "id_cant": row_id_cant,
                        "nom_predio": val_nom_predio,
                        "txt_intern": val_txt_intern,
                        "txts_json": val_txts_json
                    }).mappings().first()

                    if new_predio:
                        new_id = new_predio["id"]
                        imported_pids.append(new_id)
                        resultados["predios_creados"] += 1

                        # Topología ordenada conservando colindantes precalculados
                        top_res = reconstruir_topologia_predio(db, new_id, linderos_meta=linderos_meta_item)
                        resultados["vertices_creados"] += top_res["vertices_creados"]
                        resultados["lineas_creadas"] += top_res["lineas_creadas"]
            except Exception as row_err:
                logging.error(f"Error importando fila {sid_str} con código {val_cod}: {row_err}")
                continue

        # Segunda pasada: completar solo colindantes vacíos sin sobrescribir los ya asignados
        if len(imported_pids) > 1:
            _completar_colindantes_vacios(db, imported_pids)

        # Limpiar tabla staging y metadata temporal
        db.execute(text(f"DROP TABLE IF EXISTS {staging_table} CASCADE"))
        if meta_path and os.path.exists(meta_path):
            try:
                os.remove(meta_path)
            except Exception:
                pass
        db.commit()
        if task_id:
            PROGRESS_STORE[task_id] = {
                "progress": 100,
                "current": total_items,
                "total": total_items,
                "status": "Importación completada exitosamente"
            }
        return resultados
    except Exception as e:
        db.rollback()
        raise e
