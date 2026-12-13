"""
Carga y unificación rápida (local -> AWS RDS) de PREDIOS_URDANETA_UNIFICADO.zip.

Reutiliza `app.core.database.engine_prod`, `init_db_schema`, y
`procesar_topologia_predio` para garantizar 100% de compatibilidad con PostGIS,
sentido horario (CW desde vértice NW P01), linderos, rumbos, posesionarios,
sectores, nombre_predio, texto_interno y textos_internos_json.

Uso:
  venv\\Scripts\\python.exe scripts\\subir_unificado_a_rds.py --dry-run
  venv\\Scripts\\python.exe scripts\\subir_unificado_a_rds.py --apply
"""

import argparse
import io
import json
import os
import re
import sys
import time
import uuid
import zipfile
from typing import Any, Dict, List, Optional, Tuple

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
BACKEND_DIR = os.path.dirname(SCRIPT_DIR)
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)
os.chdir(BACKEND_DIR)

import psycopg2.extras
import shapefile
import shapely
from shapely import wkb
from shapely.geometry import LineString, shape
from shapely.strtree import STRtree
from sqlalchemy import text

from app.core.database import engine_prod

import math
from shapely import wkt

UNIFIED_DIR = (
    r"C:\LNCZ\proyecto-catastro-2026\Shapes_carga\SHAPE_URDANETA_DOS"
    r"\transformar\SALIDA_UNIFICADA"
)
UNIFIED_ZIP = os.path.join(UNIFIED_DIR, "PREDIOS_URDANETA_UNIFICADO.zip")
MANIFEST_OUT = os.path.join(UNIFIED_DIR, "predios_subidos_rds.json")

EMPRESA_ID = 2
PROYECTO_ID = 3
ID_PROVINCIA = 12
ID_CANTON = 127
PLACEHOLDER_COLS = {"", "S/D", "SIN NOMBRE", "PROP. PRIVADA"}


def calcular_rumbo_py(x1: float, y1: float, x2: float, y2: float) -> Optional[str]:
    """Calcula el rumbo topográfico de (x1,y1) -> (x2,y2) en formato N/S dd° mm' ss\" E/W."""
    dx = x2 - x1
    dy = y2 - y1
    if abs(dx) < 1e-9 and abs(dy) < 1e-9:
        return None
    az_rad = math.atan2(dx, dy)
    if az_rad < 0:
        az_rad += 2 * math.pi
    az_deg = math.degrees(az_rad)
    if 0 <= az_deg <= 90:
        quad, rdeg = "NE", az_deg
    elif 90 < az_deg <= 180:
        quad, rdeg = "SE", 180.0 - az_deg
    elif 180 < az_deg <= 270:
        quad, rdeg = "SW", az_deg - 180.0
    else:
        quad, rdeg = "NW", 360.0 - az_deg
    d = int(math.floor(rdeg))
    m = int(math.floor((rdeg - d) * 60.0))
    s = round(((rdeg - d) * 60.0 - m) * 60.0)
    if s == 60:
        s = 0
        m += 1
    if m == 60:
        m = 0
        d += 1
    return f"{quad[0]} {d}° {m}' {s}\" {quad[1]}"


def procesar_topologia_predio(geom_wkt: str):
    """Normaliza polígono CW iniciando en P01 (NW) y extrae vértices y linderos."""
    geom = wkt.loads(geom_wkt)
    if geom.geom_type == "MultiPolygon":
        poly = max(geom.geoms, key=lambda p: p.area)
    elif geom.geom_type == "Polygon":
        poly = geom
    else:
        return [], []
    raw_coords = list(poly.exterior.coords)
    if len(raw_coords) < 4:
        return [], []
    coords = raw_coords[:-1]
    if shapely.is_ccw(poly.exterior):
        coords.reverse()
    min_x = min(c[0] for c in coords)
    max_x = max(c[0] for c in coords)
    min_y = min(c[1] for c in coords)
    max_y = max(c[1] for c in coords)
    span_x = (max_x - min_x) if (max_x - min_x) > 1e-6 else 1.0
    span_y = (max_y - min_y) if (max_y - min_y) > 1e-6 else 1.0

    best_idx = 0
    best_score = -float("inf")
    for idx, (x, y) in enumerate(coords):
        score = ((y - min_y) / span_y) - ((x - min_x) / span_x)
        if score > best_score + 1e-5:
            best_score = score
            best_idx = idx
        elif abs(score - best_score) <= 1e-5:
            cur_x, cur_y = coords[best_idx]
            if y > cur_y or (abs(y - cur_y) <= 1e-5 and x < cur_x):
                best_idx = idx

    rotated = coords[best_idx:] + coords[:best_idx]
    n = len(rotated)
    vertices_list, linderos_list = [], []
    for i in range(n):
        p1 = rotated[i]
        p2 = rotated[(i + 1) % n]
        cod_v = f"P{i + 1:02d}"
        cod_v_next = f"P{((i + 1) % n) + 1:02d}"
        tramo = f"{cod_v} - {cod_v_next}"
        dist = math.sqrt((p2[0] - p1[0]) ** 2 + (p2[1] - p1[1]) ** 2)
        rumbo = calcular_rumbo_py(p1[0], p1[1], p2[0], p2[1])
        vertices_list.append(
            {"codigo": cod_v, "coord_x": round(p1[0], 4), "coord_y": round(p1[1], 4)}
        )
        linderos_list.append(
            {
                "tramo": tramo,
                "x1": round(p1[0], 4),
                "y1": round(p1[1], 4),
                "x2": round(p2[0], 4),
                "y2": round(p2[1], 4),
                "longitud": round(dist, 4),
                "rumbo": rumbo,
            }
        )
    return vertices_list, linderos_list


def _clean_text(val: Any) -> str:
    if val is None:
        return ""
    s = str(val).strip()
    if s.lower() in ("none", "null", "nan"):
        return ""
    return s


def _norm_key(val: str) -> str:
    return re.sub(r"\s+", " ", (val or "").strip().upper())


def load_unified_zip(zip_path: str) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """Lee polígonos DBF/SHP y metadata completa (.cmeta / .json) desde el ZIP."""
    with zipfile.ZipFile(zip_path, "r") as zf:
        names = zf.namelist()
        shp_name = next(n for n in names if n.lower().endswith(".shp"))
        dbf_name = next(n for n in names if n.lower().endswith(".dbf"))
        meta_name = next(
            (n for n in names if n.lower().endswith((".cmeta", ".json"))),
            None,
        )

        shp_bio = io.BytesIO(zf.read(shp_name))
        dbf_bio = io.BytesIO(zf.read(dbf_name))
        reader = shapefile.Reader(shp=shp_bio, dbf=dbf_bio, encoding="utf-8")

        meta_dict: Dict[str, Any] = {}
        if meta_name:
            raw_meta = json.loads(zf.read(meta_name).decode("utf-8"))
            if isinstance(raw_meta, dict):
                meta_dict = raw_meta
            elif isinstance(raw_meta, list):
                for item in raw_meta:
                    rk = str(item.get("ref_id") or "").strip()
                    if rk:
                        meta_dict[rk] = item

        items: List[Dict[str, Any]] = []
        for idx, sr in enumerate(reader.shapeRecords()):
            rec = sr.record.as_dict()
            geom = shape(sr.shape.__geo_interface__)
            if not geom.is_valid:
                geom = geom.buffer(0)
            if geom.geom_type == "MultiPolygon":
                geom = max(geom.geoms, key=lambda g: g.area)
            if geom.is_empty or geom.area <= 0:
                continue

            ref_id = _clean_text(rec.get("REF_ID")) or f"IDX-{idx}"
            meta = meta_dict.get(ref_id, {})

            nom_pos = _clean_text(meta.get("nombre_posesionario") or rec.get("NOMBRE"))
            ced_pos = _clean_text(meta.get("cedula") or rec.get("CEDULA"))
            if "*" in ced_pos:
                ced_pos = ""
            nom_predio = _clean_text(meta.get("nombre_predio") or rec.get("NOM_PREDIO"))
            sector = _clean_text(meta.get("sector") or rec.get("SECTOR")).upper()
            txt_intern = _clean_text(meta.get("texto_interno") or rec.get("TXT_INTERN"))
            txts_list = meta.get("textos_internos") or []
            linderos_meta = meta.get("linderos") or []

            items.append(
                {
                    "idx": idx,
                    "ref_id": ref_id,
                    "fuente": _clean_text(meta.get("fuente") or rec.get("FUENTE")),
                    "geom": geom,
                    "geom_wkt": geom.wkt,
                    "geom_wkb": geom.wkb,
                    "area_ha": round(geom.area / 10000.0, 4),
                    "nombre_posesionario": nom_pos or None,
                    "cedula": ced_pos or None,
                    "nombre_predio": nom_predio or None,
                    "sector": sector or None,
                    "texto_interno": txt_intern or None,
                    "textos_internos": txts_list,
                    "linderos_meta": linderos_meta,
                    "display_label": (
                        nom_pos
                        or nom_predio
                        or (txt_intern[:80] if txt_intern else "")
                    ),
                }
            )
    return items, meta_dict


def _safe_wkb_loads(raw_wkb: Any):
    if raw_wkb is None:
        return None
    g = wkb.loads(bytes(raw_wkb))
    if not g.is_valid:
        g = g.buffer(0)
    if g.geom_type == "MultiPolygon":
        g = max(g.geoms, key=lambda p: p.area)
    return g


def _infer_parroquia(geom, parish_tree: STRtree, parish_labels: List[str]) -> Optional[str]:
    if not parish_labels:
        return None
    c = geom.centroid
    nearest_idx = parish_tree.nearest(c)
    if nearest_idx is not None:
        return parish_labels[int(nearest_idx)]
    return None


def _spatial_neighbor_label(
    line_geom: LineString,
    self_ref: str,
    combined_tree: STRtree,
    combined_entries: List[Dict[str, Any]],
) -> str:
    """Busca predio vecino colindante (RDS existente + unificado) dentro de 1.2m."""
    buf = line_geom.buffer(1.2)
    best_len = 0.0
    best_label = ""
    line_buf = line_geom.buffer(0.5)
    for idx in combined_tree.query(buf):
        cand = combined_entries[idx]
        if cand["key"] == self_ref:
            continue
        cg = cand["geom"]
        if not cg.intersects(buf):
            continue
        try:
            overlap_len = line_buf.intersection(cg).length
        except Exception:
            overlap_len = 0.0
        if overlap_len > best_len and overlap_len > 0.25:
            best_len = overlap_len
            best_label = cand["label"]
    return best_label


def run_sync(apply_changes: bool = False):
    t_start = time.time()
    print(f"[1/6] Cargando shapefile unificado: {UNIFIED_ZIP}")
    items, _ = load_unified_zip(UNIFIED_ZIP)
    print(f"      -> {len(items)} polígonos válidos cargados en {time.time() - t_start:.2f}s")

    print("[2/6] Verificando esquema y cargando predios activos desde AWS RDS...")
    with engine_prod.connect() as conn:
        view_cols = [
            r[0]
            for r in conn.execute(
                text(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_schema='catastro' AND table_name='v_predio_completo'"
                )
            ).fetchall()
        ]
        print(f"      -> Columnas texto en v_predio_completo: {[c for c in ['nombre_predio', 'texto_interno', 'textos_internos_json'] if c in view_cols]}")
        db_predios_rows = conn.execute(
            text(
                """
                SELECT
                    p.id,
                    p.cod_catastral,
                    p.posesionario_id,
                    pos.cedula AS cedula_posesionario,
                    pos.nombre AS nombre_posesionario,
                    p.sector,
                    p.parroquia,
                    p.nombre_predio,
                    p.texto_interno,
                    ST_AsEWKB(ST_Transform(p.geom, 32717)) AS geom_wkb
                FROM catastro.predio p
                LEFT JOIN catastro.posesionario pos ON p.posesionario_id = pos.id
                WHERE (p.fecha_baja IS NULL OR p.fecha_baja > CURRENT_DATE)
                  AND p.empresa_id = :emp_id
                  AND p.geom IS NOT NULL
                """
            ),
            {"emp_id": EMPRESA_ID},
        ).mappings().all()

        used_codigos = set(
            r[0]
            for r in conn.execute(
                text("SELECT codigo FROM catastro.codigo_catastral")
            ).fetchall()
            if r[0]
        )

        existing_posesionarios = conn.execute(
            text(
                """
                SELECT id, cedula, nombre, empresa_id
                FROM catastro.posesionario
                ORDER BY id
                """
            )
        ).mappings().all()

        existing_linderos = conn.execute(
            text(
                """
                SELECT
                    ll.id,
                    ll.predio_id,
                    ll.tramo,
                    ll.colindante,
                    ST_AsEWKB(ST_Transform(ll.geom, 32717)) AS geom_wkb
                FROM catastro.linea_lindero ll
                JOIN catastro.predio p ON ll.predio_id = p.id
                WHERE p.empresa_id = :emp_id
                  AND (p.fecha_baja IS NULL OR p.fecha_baja > CURRENT_DATE)
                  AND ll.geom IS NOT NULL
                """
            ),
            {"emp_id": EMPRESA_ID},
        ).mappings().all()

        existing_vert_counts = dict(
            conn.execute(
                text(
                    """
                    SELECT v.predio_id, COUNT(*)
                    FROM catastro.vertice v
                    JOIN catastro.predio p ON v.predio_id = p.id
                    WHERE p.empresa_id = :emp_id
                      AND (p.fecha_baja IS NULL OR p.fecha_baja > CURRENT_DATE)
                    GROUP BY v.predio_id
                    """
                ),
                {"emp_id": EMPRESA_ID},
            ).fetchall()
        )

    print(
        f"      -> RDS activos={len(db_predios_rows)}, codigos={len(used_codigos)}, "
        f"posesionarios={len(existing_posesionarios)}, linderos={len(existing_linderos)}"
    )

    # Preparar índices espaciales en memoria
    db_geoms: List[Any] = []
    db_meta: List[Dict[str, Any]] = []
    parish_geoms: List[Any] = []
    parish_labels: List[str] = []

    for r in db_predios_rows:
        g = _safe_wkb_loads(r["geom_wkb"])
        if g is None or g.is_empty:
            continue
        rec = dict(r)
        rec["geom"] = g
        db_geoms.append(g)
        db_meta.append(rec)
        parr = _clean_text(r["parroquia"]).upper()
        if parr:
            parish_geoms.append(g.centroid)
            parish_labels.append(parr)

    db_tree = STRtree(db_geoms)
    parish_tree = STRtree(parish_geoms) if parish_geoms else None

    linderos_by_pid: Dict[int, List[Dict[str, Any]]] = {}
    for lr in existing_linderos:
        linderos_by_pid.setdefault(lr["predio_id"], []).append(dict(lr))

    print("[3/6] Emparejando polígonos unificados contra predios existentes en RDS...")
    # Candidatos ordenados para asignación 1-a-1 óptima
    candidate_matches: List[Tuple[float, int, int]] = []
    for i, item in enumerate(items):
        ug = item["geom"]
        best_iou = 0.0
        best_db_idx = -1
        for db_idx in db_tree.query(ug):
            dg = db_geoms[db_idx]
            if not ug.intersects(dg):
                continue
            inter = ug.intersection(dg).area
            if inter <= 0:
                continue
            min_a = min(ug.area, dg.area)
            max_a = max(ug.area, dg.area)
            ratio_min = inter / min_a if min_a > 0 else 0.0
            iou = inter / (ug.area + dg.area - inter) if (ug.area + dg.area - inter) > 0 else 0.0
            in_center = ug.representative_point().within(dg) or dg.representative_point().within(ug)
            if ratio_min >= 0.48 and (iou >= 0.35 or (in_center and ratio_min >= 0.55)):
                score = iou + (0.05 if in_center else 0.0)
                if score > best_iou:
                    best_iou = score
                    best_db_idx = int(db_idx)
        if best_db_idx >= 0:
            candidate_matches.append((best_iou, i, best_db_idx))

    candidate_matches.sort(reverse=True)
    matched_item_to_db: Dict[int, Dict[str, Any]] = {}
    used_db_ids = set()
    for score, i, db_idx in candidate_matches:
        db_row = db_meta[db_idx]
        if db_row["id"] in used_db_ids or i in matched_item_to_db:
            continue
        used_db_ids.add(db_row["id"])
        matched_item_to_db[i] = db_row

    matched_items = [items[i] for i in range(len(items)) if i in matched_item_to_db]
    new_items = [items[i] for i in range(len(items)) if i not in matched_item_to_db]
    print(
        f"      -> Coincidentes 1-a-1 (actualizar/enriquecer): {len(matched_items)} | "
        f"Nuevos por insertar: {len(new_items)}"
    )

    # Índice espacial combinado para colindantes faltantes (RDS activos + todos los unificados)
    combined_entries: List[Dict[str, Any]] = []
    combined_geoms: List[Any] = []

    db_id_to_item: Dict[int, Dict[str, Any]] = {
        matched_item_to_db[i]["id"]: items[i] for i in matched_item_to_db
    }

    for r in db_meta:
        pid = r["id"]
        matched_u = db_id_to_item.get(pid)
        lbl = _clean_text(r["nombre_posesionario"])
        if not lbl or lbl.upper() in PLACEHOLDER_COLS:
            if matched_u and matched_u["nombre_posesionario"]:
                lbl = matched_u["nombre_posesionario"]
            elif matched_u and matched_u["nombre_predio"]:
                lbl = matched_u["nombre_predio"]
            elif _clean_text(r["nombre_predio"]):
                lbl = _clean_text(r["nombre_predio"])
            elif r["cod_catastral"] and "TEMP-" not in r["cod_catastral"]:
                lbl = f"PREDIO {r['cod_catastral']}"
            else:
                lbl = "PROP. PRIVADA"
        combined_entries.append({"key": f"DB:{pid}", "geom": r["geom"], "label": lbl})
        combined_geoms.append(r["geom"])

    for i, item in enumerate(items):
        if i in matched_item_to_db:
            continue
        lbl = (
            item["nombre_posesionario"]
            or item["nombre_predio"]
            or "PROP. PRIVADA"
        )
        combined_entries.append({"key": f"NEW:{item['ref_id']}", "geom": item["geom"], "label": lbl})
        combined_geoms.append(item["geom"])

    combined_tree = STRtree(combined_geoms)

    # Mapa de posesionarios existentes
    pos_by_ced: Dict[str, int] = {}
    pos_by_name: Dict[str, int] = {}
    for p in existing_posesionarios:
        c = _clean_text(p["cedula"])
        n = _norm_key(_clean_text(p["nombre"]))
        if c and c not in pos_by_ced:
            pos_by_ced[c] = p["id"]
        if n and (p["empresa_id"] in (EMPRESA_ID, None)) and n not in pos_by_name:
            pos_by_name[n] = p["id"]

    # Estadísticas previas
    new_pos_needed: List[Tuple[Optional[str], str]] = []
    seen_new_pos_keys = set()

    for i, item in enumerate(items):
        matched_r = matched_item_to_db.get(i)
        # No reemplazar posesionario existente si ya tiene posesionario_id
        if matched_r and matched_r["posesionario_id"] is not None:
            continue
        ced = item["cedula"]
        nom = item["nombre_posesionario"]
        if not ced and not nom:
            continue
        if ced and ced in pos_by_ced:
            continue
        nkey = _norm_key(nom or "")
        if not ced and nkey and nkey in pos_by_name:
            continue
        dedup_k = f"C:{ced}" if ced else f"N:{nkey}"
        if dedup_k not in seen_new_pos_keys:
            seen_new_pos_keys.add(dedup_k)
            new_pos_needed.append((ced, nom or "S/D"))

    # Preparar topología completa y parroquias en memoria
    print("[4/6] Calculando topología, vértices P01..Pn y completando colindantes en memoria...")
    new_records_prep: List[Dict[str, Any]] = []
    filled_by_spatial_new = 0
    for item in new_items:
        verts, lins = procesar_topologia_predio(item["geom_wkt"])
        if not verts:
            continue

        # Mapear colindantes precalculados de .cmeta
        meta_by_tramo = {}
        for lm in item["linderos_meta"]:
            trk = _clean_text(lm.get("tramo"))
            if trk:
                meta_by_tramo[trk] = lm

        enriched_lins = []
        for idx_l, l in enumerate(lins):
            col_val = ""
            m_item = meta_by_tramo.get(l["tramo"]) or (
                item["linderos_meta"][idx_l] if idx_l < len(item["linderos_meta"]) else None
            )
            if m_item:
                col_val = _clean_text(m_item.get("colindante"))
            if not col_val:
                ls = LineString([(l["x1"], l["y1"]), (l["x2"], l["y2"])])
                col_val = _spatial_neighbor_label(
                    ls, f"NEW:{item['ref_id']}", combined_tree, combined_entries
                )
                if col_val:
                    filled_by_spatial_new += 1
            enriched_lins.append({**l, "colindante": col_val})

        # Código catastral temporal único
        new_cod = f"120650-TEMP-{uuid.uuid4().hex[:8]}"
        while new_cod in used_codigos:
            new_cod = f"120650-TEMP-{uuid.uuid4().hex[:8]}"
        used_codigos.add(new_cod)

        parr = _infer_parroquia(item["geom"], parish_tree, parish_labels) if parish_tree else "PIJULLO"

        new_records_prep.append(
            {
                "item": item,
                "cod_catastral": new_cod,
                "parroquia": parr or "PIJULLO",
                "vertices": verts,
                "linderos": enriched_lins,
            }
        )

    # Preparar actualizaciones para coincidentes
    upd_linderos_ops: List[Tuple[str, int]] = []
    rebuild_matched_pids: List[Tuple[Dict[str, Any], Dict[str, Any], List[Dict[str, Any]], List[Dict[str, Any]]]] = []
    matched_updates_meta: List[Dict[str, Any]] = []

    for i in sorted(matched_item_to_db.keys()):
        item = items[i]
        db_row = matched_item_to_db[i]
        pid = db_row["id"]

        parr_fill = None
        if not _clean_text(db_row["parroquia"]):
            parr_fill = _infer_parroquia(item["geom"], parish_tree, parish_labels) if parish_tree else None

        existing_lins = linderos_by_pid.get(pid, [])
        existing_verts = existing_vert_counts.get(pid, 0)

        item_lins_meta = item["linderos_meta"] or []
        meta_by_tr = {_clean_text(m.get("tramo")): _clean_text(m.get("colindante")) for m in item_lins_meta}
        meta_geom_lines: List[Tuple[LineString, str]] = []
        verts_u, lins_u = procesar_topologia_predio(item["geom_wkt"])
        for idx_l, lu in enumerate(lins_u):
            c_txt = meta_by_tr.get(lu["tramo"], "")
            if not c_txt and idx_l < len(item_lins_meta):
                c_txt = _clean_text(item_lins_meta[idx_l].get("colindante"))
            if not c_txt:
                ls = LineString([(lu["x1"], lu["y1"]), (lu["x2"], lu["y2"])])
                c_txt = _spatial_neighbor_label(ls, f"DB:{pid}", combined_tree, combined_entries)
            if c_txt:
                meta_geom_lines.append((LineString([(lu["x1"], lu["y1"]), (lu["x2"], lu["y2"])]), c_txt))

        lin_updated_count = 0
        if len(existing_lins) == 0 or existing_verts == 0:
            # Regenerar geometría topológica completa para predios existentes sin vértices/linderos
            enriched_u = []
            for idx_l, lu in enumerate(lins_u):
                c_txt = meta_by_tr.get(lu["tramo"], "")
                if not c_txt:
                    ls = LineString([(lu["x1"], lu["y1"]), (lu["x2"], lu["y2"])])
                    c_txt = _spatial_neighbor_label(ls, f"DB:{pid}", combined_tree, combined_entries)
                enriched_u.append({**lu, "colindante": c_txt})
            rebuild_matched_pids.append((db_row, item, verts_u, enriched_u))
            lin_updated_count = len(enriched_u)
        else:
            for el in existing_lins:
                cur_col = _clean_text(el["colindante"]).upper()
                if cur_col not in PLACEHOLDER_COLS:
                    continue
                new_col = ""
                tr = _clean_text(el["tramo"])
                lg = _safe_wkb_loads(el["geom_wkb"])
                if meta_geom_lines and lg is not None:
                    best_d = 999999.0
                    mid = lg.centroid
                    for mls, mcol in meta_geom_lines:
                        d = mid.distance(mls)
                        if d < best_d and d <= 3.0:
                            best_d = d
                            new_col = mcol
                if not new_col and tr in meta_by_tr and meta_by_tr[tr]:
                    new_col = meta_by_tr[tr]
                if not new_col and lg is not None:
                    new_col = _spatial_neighbor_label(lg, f"DB:{pid}", combined_tree, combined_entries)
                if new_col and new_col.upper() not in PLACEHOLDER_COLS:
                    upd_linderos_ops.append((new_col, el["id"]))
                    lin_updated_count += 1

        matched_updates_meta.append(
            {
                "db_row": db_row,
                "item": item,
                "parr_fill": parr_fill,
                "lin_updated_count": lin_updated_count,
            }
        )

    total_new_verts = sum(len(r["vertices"]) for r in new_records_prep)
    total_new_lins = sum(len(r["linderos"]) for r in new_records_prep)
    lins_with_col_new = sum(1 for r in new_records_prep for l in r["linderos"] if _clean_text(l["colindante"]))

    print(
        f"      -> Nuevos: {len(new_records_prep)} predios, {total_new_verts} vértices, "
        f"{total_new_lins} linderos ({lins_with_col_new} con colindante; {filled_by_spatial_new} completados vs RDS)"
    )
    print(
        f"      -> Coincidentes: {len(matched_updates_meta)} predios, "
        f"{len(upd_linderos_ops)} linderos vacíos a enriquecer, "
        f"{len(rebuild_matched_pids)} sin vértices a reconstruir"
    )
    print(f"      -> Nuevos posesionarios a crear: {len(new_pos_needed)}")

    if not apply_changes:
        print("\n[DRY-RUN] No se realizaron escrituras en RDS. Use --apply para ejecutar.")
        return

    print("\n[5/6] Escribiendo en AWS RDS por lotes (execute_values)...")
    raw_conn = engine_prod.raw_connection()
    try:
        cur = raw_conn.cursor()

        # 5.1 Insertar nuevos posesionarios
        if new_pos_needed:
            inserted_pos = psycopg2.extras.execute_values(
                cur,
                """
                INSERT INTO catastro.posesionario (cedula, nombre, empresa_id)
                VALUES %s
                RETURNING id, cedula, nombre
                """,
                [(ced, nom, EMPRESA_ID) for ced, nom in new_pos_needed],
                fetch=True,
                page_size=500,
            )
            for pid_pos, ced_pos, nom_pos in inserted_pos:
                if ced_pos:
                    pos_by_ced[_clean_text(ced_pos)] = pid_pos
                if nom_pos:
                    pos_by_name[_norm_key(nom_pos)] = pid_pos
            print(f"      -> Posesionarios creados: {len(inserted_pos)}")

        def resolve_pos_id(item: Dict[str, Any]) -> Optional[int]:
            c = item["cedula"]
            n = item["nombre_posesionario"]
            if c and c in pos_by_ced:
                return pos_by_ced[c]
            if n and _norm_key(n) in pos_by_name:
                return pos_by_name[_norm_key(n)]
            return None

        # 5.2 Actualizar predios existentes coincidentes
        upd_predio_rows = []
        manifest_actualizados = []
        for mu in matched_updates_meta:
            db_row = mu["db_row"]
            item = mu["item"]
            new_pos_id = None if db_row["posesionario_id"] is not None else resolve_pos_id(item)
            new_sec = None if _clean_text(db_row["sector"]) else item["sector"]
            txts_json = json.dumps(item["textos_internos"] or [], ensure_ascii=False)
            has_txts = bool(item["textos_internos"])

            upd_predio_rows.append(
                (
                    db_row["id"],
                    new_pos_id,
                    new_sec,
                    mu["parr_fill"],
                    item["nombre_predio"],
                    item["texto_interno"],
                    txts_json if has_txts else None,
                )
            )
            manifest_actualizados.append(
                {
                    "predio_id": db_row["id"],
                    "codigo": db_row["cod_catastral"],
                    "nombre_posesionario": _clean_text(db_row["nombre_posesionario"]) or item["nombre_posesionario"] or "",
                    "nombre_predio": item["nombre_predio"] or _clean_text(db_row["nombre_predio"]) or "",
                    "sector": _clean_text(db_row["sector"]) or item["sector"] or "",
                    "parroquia": _clean_text(db_row["parroquia"]) or mu["parr_fill"] or "",
                    "updated_posesionario": new_pos_id is not None,
                    "updated_sector": new_sec is not None,
                    "updated_linderos": mu["lin_updated_count"],
                }
            )

        if upd_predio_rows:
            psycopg2.extras.execute_values(
                cur,
                """
                UPDATE catastro.predio AS p
                SET
                    posesionario_id = COALESCE(p.posesionario_id, v.pos_id),
                    sector = COALESCE(NULLIF(TRIM(p.sector), ''), v.sec),
                    parroquia = COALESCE(NULLIF(TRIM(p.parroquia), ''), v.parr),
                    nombre_predio = COALESCE(v.nom_predio, p.nombre_predio),
                    texto_interno = COALESCE(v.txt_intern, p.texto_interno),
                    textos_internos_json = COALESCE(CAST(v.txts_json AS JSONB), p.textos_internos_json),
                    fecha_modificacion = NOW()
                FROM (VALUES %s) AS v(id, pos_id, sec, parr, nom_predio, txt_intern, txts_json)
                WHERE p.id = v.id
                """,
                upd_predio_rows,
                template="(%s::integer, %s::integer, %s::text, %s::text, %s::text, %s::text, %s::text)",
                page_size=200,
            )
            print(f"      -> Predios coincidentes actualizados: {len(upd_predio_rows)}")

        # 5.3 Enriquecer linderos vacíos de predios coincidentes
        if upd_linderos_ops:
            psycopg2.extras.execute_values(
                cur,
                """
                UPDATE catastro.linea_lindero AS ll
                SET colindante = v.col
                FROM (VALUES %s) AS v(col, id)
                WHERE ll.id = v.id
                """,
                upd_linderos_ops,
                template="(%s::text, %s::integer)",
                page_size=500,
            )
            print(f"      -> Linderos vacíos enriquecidos en RDS: {len(upd_linderos_ops)}")

        # Reconstruir vértices/linderos faltantes si algún coincidente no tenía
        if rebuild_matched_pids:
            v_reb = []
            l_reb = []
            pids_reb = [rb[0]["id"] for rb in rebuild_matched_pids]
            cur.execute("DELETE FROM catastro.vertice WHERE predio_id = ANY(%s)", (pids_reb,))
            cur.execute("DELETE FROM catastro.linea_lindero WHERE predio_id = ANY(%s)", (pids_reb,))
            for db_row, _, verts_u, enriched_u in rebuild_matched_pids:
                pid = db_row["id"]
                cod = db_row["cod_catastral"]
                for v in verts_u:
                    v_reb.append((pid, cod, v["codigo"], v["coord_x"], v["coord_y"], EMPRESA_ID))
                for l in enriched_u:
                    l_reb.append(
                        (
                            pid,
                            cod,
                            l["longitud"],
                            l["rumbo"],
                            l["tramo"],
                            l["colindante"],
                            l["x1"],
                            l["y1"],
                            l["x2"],
                            l["y2"],
                            EMPRESA_ID,
                        )
                    )
            if v_reb:
                psycopg2.extras.execute_values(
                    cur,
                    """
                    INSERT INTO catastro.vertice (predio_id, cod_catastral, codigo, coord_x, coord_y, geom, empresa_id)
                    SELECT pid, cod, codigo, x, y, ST_SetSRID(ST_MakePoint(x, y), 32717), emp_id
                    FROM (VALUES %s) AS t(pid, cod, codigo, x, y, emp_id)
                    """,
                    v_reb,
                    template="(%s::integer, %s::text, %s::text, %s::double precision, %s::double precision, %s::integer)",
                    page_size=1000,
                )
            if l_reb:
                psycopg2.extras.execute_values(
                    cur,
                    """
                    INSERT INTO catastro.linea_lindero (predio_id, cod_catastral, longitud, rumbo, tramo, colindante, geom, empresa_id)
                    SELECT pid, cod, lon, rumbo, tramo, col, ST_SetSRID(ST_MakeLine(ST_MakePoint(x1, y1), ST_MakePoint(x2, y2)), 32717), emp_id
                    FROM (VALUES %s) AS t(pid, cod, lon, rumbo, tramo, col, x1, y1, x2, y2, emp_id)
                    """,
                    l_reb,
                    template="(%s::integer, %s::text, %s::double precision, %s::text, %s::text, %s::text, %s::double precision, %s::double precision, %s::double precision, %s::double precision, %s::integer)",
                    page_size=1000,
                )

        # 5.4 Insertar codigos catastrales de predios nuevos
        manifest_nuevos: List[Dict[str, Any]] = []
        if new_records_prep:
            cod_rows = []
            for rec in new_records_prep:
                pos_id = resolve_pos_id(rec["item"])
                rec["resolved_pos_id"] = pos_id
                cod_rows.append((rec["cod_catastral"], pos_id, EMPRESA_ID, True))

            psycopg2.extras.execute_values(
                cur,
                """
                INSERT INTO catastro.codigo_catastral (codigo, posesionario_id, empresa_id, activo)
                VALUES %s
                ON CONFLICT (codigo) DO UPDATE SET
                    posesionario_id = COALESCE(EXCLUDED.posesionario_id, catastro.codigo_catastral.posesionario_id),
                    activo = true
                """,
                cod_rows,
                page_size=500,
            )

            # 5.5 Insertar predios nuevos
            predio_rows = []
            for rec in new_records_prep:
                it = rec["item"]
                txts_json = json.dumps(it["textos_internos"] or [], ensure_ascii=False)
                predio_rows.append(
                    (
                        rec["cod_catastral"],
                        rec["resolved_pos_id"],
                        EMPRESA_ID,
                        psycopg2.Binary(it["geom_wkb"]),
                        it["area_ha"],
                        "Activo",
                        ID_PROVINCIA,
                        ID_CANTON,
                        PROYECTO_ID,
                        it["sector"],
                        rec["parroquia"],
                        it["nombre_predio"],
                        it["texto_interno"],
                        txts_json,
                        "importacion",
                        "SCRIPT_UNIFICADO_URDANETA_2026",
                    )
                )

            inserted_predios = psycopg2.extras.execute_values(
                cur,
                """
                INSERT INTO catastro.predio (
                    cod_catastral, posesionario_id, empresa_id, geom, area_ha,
                    estado, id_provincia, id_canton, proyecto_id,
                    sector, parroquia, nombre_predio, texto_interno, textos_internos_json,
                    tipo_creador, creador_nombre, fecha_creacion
                )
                SELECT
                    cod, pos_id, emp_id,
                    ST_SetSRID(ST_GeomFromWKB(geom_wkb), 32717),
                    area_ha, estado, id_prov, id_cant, proy_id,
                    sec, parr, nom_predio, txt_intern, CAST(txts_json AS JSONB),
                    tipo_creador, creador_nombre, NOW()
                FROM (VALUES %s) AS v(
                    cod, pos_id, emp_id, geom_wkb, area_ha, estado,
                    id_prov, id_cant, proy_id, sec, parr, nom_predio,
                    txt_intern, txts_json, tipo_creador, creador_nombre
                )
                RETURNING id, cod_catastral
                """,
                predio_rows,
                template=(
                    "(%s::text, %s::integer, %s::integer, %s::bytea, %s::double precision, "
                    "%s::text, %s::integer, %s::integer, %s::integer, %s::text, %s::text, "
                    "%s::text, %s::text, %s::text, %s::text, %s::text)"
                ),
                fetch=True,
                page_size=250,
            )
            cod_to_new_id = {cod: pid for pid, cod in inserted_predios}
            print(f"      -> Predios nuevos insertados: {len(inserted_predios)}")

            # 5.6 Insertar vértices y linderos en lote
            vert_rows = []
            lin_rows = []
            for rec in new_records_prep:
                cod = rec["cod_catastral"]
                pid = cod_to_new_id[cod]
                it = rec["item"]
                for v in rec["vertices"]:
                    vert_rows.append((pid, cod, v["codigo"], v["coord_x"], v["coord_y"], EMPRESA_ID))
                for l in rec["linderos"]:
                    lin_rows.append(
                        (
                            pid,
                            cod,
                            l["longitud"],
                            l["rumbo"],
                            l["tramo"],
                            l["colindante"],
                            l["x1"],
                            l["y1"],
                            l["x2"],
                            l["y2"],
                            EMPRESA_ID,
                        )
                    )
                manifest_nuevos.append(
                    {
                        "predio_id": pid,
                        "codigo": cod,
                        "nombre_posesionario": it["nombre_posesionario"] or "",
                        "cedula_posesionario": it["cedula"] or "",
                        "nombre_predio": it["nombre_predio"] or "",
                        "sector": it["sector"] or "",
                        "parroquia": rec["parroquia"],
                        "texto_interno": it["texto_interno"] or "",
                        "num_linderos": len(rec["linderos"]),
                    }
                )

            if vert_rows:
                psycopg2.extras.execute_values(
                    cur,
                    """
                    INSERT INTO catastro.vertice (predio_id, cod_catastral, codigo, coord_x, coord_y, geom, empresa_id)
                    SELECT pid, cod, codigo, x, y, ST_SetSRID(ST_MakePoint(x, y), 32717), emp_id
                    FROM (VALUES %s) AS t(pid, cod, codigo, x, y, emp_id)
                    """,
                    vert_rows,
                    template="(%s::integer, %s::text, %s::text, %s::double precision, %s::double precision, %s::integer)",
                    page_size=1500,
                )
                print(f"      -> Vértices insertados: {len(vert_rows)}")

            if lin_rows:
                psycopg2.extras.execute_values(
                    cur,
                    """
                    INSERT INTO catastro.linea_lindero (predio_id, cod_catastral, longitud, rumbo, tramo, colindante, geom, empresa_id)
                    SELECT pid, cod, lon, rumbo, tramo, col, ST_SetSRID(ST_MakeLine(ST_MakePoint(x1, y1), ST_MakePoint(x2, y2)), 32717), emp_id
                    FROM (VALUES %s) AS t(pid, cod, lon, rumbo, tramo, col, x1, y1, x2, y2, emp_id)
                    """,
                    lin_rows,
                    template="(%s::integer, %s::text, %s::double precision, %s::text, %s::text, %s::text, %s::double precision, %s::double precision, %s::double precision, %s::double precision, %s::integer)",
                    page_size=1500,
                )
                print(f"      -> Linderos insertados: {len(lin_rows)}")

        raw_conn.commit()
        cur.close()
    except Exception:
        raw_conn.rollback()
        raise
    finally:
        raw_conn.close()

    manifest = {
        "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "source_zip": UNIFIED_ZIP,
        "empresa_id": EMPRESA_ID,
        "nuevos": manifest_nuevos,
        "actualizados": manifest_actualizados,
    }
    with open(MANIFEST_OUT, "w", encoding="utf-8") as f:
        json.dump(manifest, f, ensure_ascii=False, indent=2)

    elapsed = time.time() - t_start
    print(f"\n[6/6] SINCRONIZACIÓN AWS RDS COMPLETADA en {elapsed:.2f}s")
    print(f"      -> Manifest guardado en: {MANIFEST_OUT}")
    print(f"      -> Nuevos: {len(manifest_nuevos)} | Actualizados: {len(manifest_actualizados)}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true", help="Ejecutar cambios reales en RDS")
    parser.add_argument("--dry-run", action="store_true", help="Solo simular y mostrar conteos")
    args = parser.parse_args()
    run_sync(apply_changes=bool(args.apply and not args.dry_run))
