"""
Pre-descarga masiva en 4 consultas SQL hacia AWS RDS de los 1,270 detalles espaciales
requeridos para generar los PDFs planimétricos a máxima velocidad sin latencia HTTP/RDS.
"""

import json
import os
import sys
import time

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
BACKEND_DIR = os.path.dirname(SCRIPT_DIR)
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)
os.chdir(BACKEND_DIR)

from sqlalchemy import text
from app.core.database import engine_prod

UNIFIED_DIR = (
    r"C:\LNCZ\proyecto-catastro-2026\Shapes_carga\SHAPE_URDANETA_DOS"
    r"\transformar\SALIDA_UNIFICADA"
)
MANIFEST_PATH = os.path.join(UNIFIED_DIR, "predios_subidos_rds.json")
CACHE_OUT = os.path.join(UNIFIED_DIR, "_detalles_cache_1270.json")


def reordenar_desde_noroeste(vertices_rows, linderos_rows):
    """Replica exacta de _reordenar_vertices_y_linderos_desde_izquierda en gis.py."""
    if not vertices_rows or len(vertices_rows) < 3:
        return vertices_rows, linderos_rows
    verts = [dict(v) for v in vertices_rows]
    lins = [dict(l) for l in linderos_rows]
    n = len(verts)

    signed_area = 0.0
    for i in range(n):
        x1, y1 = float(verts[i].get("coord_x") or 0), float(verts[i].get("coord_y") or 0)
        x2, y2 = float(verts[(i + 1) % n].get("coord_x") or 0), float(verts[(i + 1) % n].get("coord_y") or 0)
        signed_area += x1 * y2 - x2 * y1
    is_clockwise = (signed_area * 0.5) < 0

    xs = [float(v.get("coord_x") or 0) for v in verts]
    ys = [float(v.get("coord_y") or 0) for v in verts]
    min_x, max_x = min(xs), max(xs)
    min_y, max_y = min(ys), max(ys)
    dx = (max_x - min_x) or 1.0
    dy = (max_y - min_y) or 1.0

    leftmost_idx = 0
    best_nw = -float("inf")
    for i in range(n):
        nw_score = ((ys[i] - min_y) / dy) - ((xs[i] - min_x) / dx)
        if nw_score > best_nw:
            best_nw = nw_score
            leftmost_idx = i

    ordered_verts, ordered_lins = [], []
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

    prefix = "V" if (ordered_verts[0].get("codigo") or "").startswith("V") else "P"
    for i, v in enumerate(ordered_verts):
        v["codigo"] = f"{prefix}{str(i + 1).zfill(2)}"
    for i in range(len(ordered_lins)):
        c1 = ordered_verts[i]["codigo"]
        c2 = ordered_verts[(i + 1) % n]["codigo"]
        ordered_lins[i]["tramo"] = f"{c1} - {c2}"
    return ordered_verts, ordered_lins


def main():
    t0 = time.time()
    with open(MANIFEST_PATH, "r", encoding="utf-8") as f:
        manifest = json.load(f)
    nuevos = manifest.get("nuevos") or []
    pids = [int(x["predio_id"]) for x in nuevos]
    print(f"[*] Pre-descargando {len(pids)} predios desde AWS RDS...")

    with engine_prod.connect() as conn:
        predios = conn.execute(
            text(
                """
                SELECT
                    p.id, p.cod_catastral, p.area_ha, p.posesionario_id,
                    po.nombre AS nombre_posesionario, po.cedula,
                    p.angulo_texto, p.codigo_carta, p.nombre_carta, p.cuadricula_carta,
                    p.sector, p.parroquia, p.nombre_predio, p.texto_interno, p.textos_internos_json,
                    ST_AsText(ST_Transform(p.geom, 4326)) AS geom_wkt
                FROM catastro.predio p
                LEFT JOIN catastro.posesionario po ON p.posesionario_id = po.id
                WHERE p.id = ANY(:pids)
                """
            ),
            {"pids": pids},
        ).mappings().all()

        vertices = conn.execute(
            text(
                """
                SELECT id, predio_id, cod_catastral, codigo, coord_x, coord_y,
                       ST_AsText(ST_Transform(geom, 4326)) AS geom_wkt
                FROM catastro.vertice
                WHERE predio_id = ANY(:pids)
                ORDER BY predio_id, codigo
                """
            ),
            {"pids": pids},
        ).mappings().all()

        linderos = conn.execute(
            text(
                """
                SELECT id, predio_id, cod_catastral, longitud, rumbo, colindante, tramo,
                       ST_AsText(ST_Transform(geom, 4326)) AS geom_wkt
                FROM catastro.linea_lindero
                WHERE predio_id = ANY(:pids)
                ORDER BY predio_id, id
                """
            ),
            {"pids": pids},
        ).mappings().all()

        # Autodetección de carta topográfica en lote
        cartas_rows = conn.execute(
            text(
                """
                SELECT DISTINCT ON (p.id)
                    p.id AS predio_id, c.nombre_archivo, ct.codigo, ct.nombre, ct.cuadricula
                FROM catastro.predio p
                JOIN catastro.capas_cad_cartas c ON ST_DWithin(c.geom, p.geom, 10000)
                LEFT JOIN catastro.cartas_topograficas ct ON ct.nombre_archivo = c.nombre_archivo
                WHERE p.id = ANY(:pids)
                ORDER BY p.id, c.geom <-> p.geom
                """
            ),
            {"pids": pids},
        ).mappings().all()

    verts_by_pid = {}
    for v in vertices:
        verts_by_pid.setdefault(v["predio_id"], []).append(dict(v))

    lins_by_pid = {}
    for l in linderos:
        lins_by_pid.setdefault(l["predio_id"], []).append(dict(l))

    carta_by_pid = {c["predio_id"]: dict(c) for c in cartas_rows}

    cache = {}
    for pr in predios:
        pid = pr["id"]
        cod = pr["cod_catastral"]
        v_raw = verts_by_pid.get(pid, [])
        l_raw = lins_by_pid.get(pid, [])
        v_ord, l_ord = reordenar_desde_noroeste(v_raw, l_raw)

        cod_carta = pr["codigo_carta"]
        nom_carta = pr["nombre_carta"]
        cuad_carta = pr["cuadricula_carta"]
        if not nom_carta and pid in carta_by_pid:
            cr = carta_by_pid[pid]
            cod_carta = cr["codigo"] or cr["cuadricula"] or "NIV-D3"
            nom_carta = cr["nombre"] or cr["nombre_archivo"].replace(".dxf", "").upper()
            cuad_carta = cr["cuadricula"] or cod_carta

        txts = pr["textos_internos_json"]
        if isinstance(txts, str):
            try:
                txts = json.loads(txts)
            except Exception:
                txts = []

        cache[cod] = {
            "predio": {
                "id": pid,
                "cod_catastral": cod,
                "area_ha": float(pr["area_ha"]) if pr["area_ha"] is not None else 0.0,
                "posesionario_id": pr["posesionario_id"],
                "nombre_posesionario": pr["nombre_posesionario"],
                "cedula": pr["cedula"],
                "angulo_texto": float(pr["angulo_texto"]) if pr["angulo_texto"] is not None else 0.0,
                "codigo_carta": cod_carta,
                "nombre_carta": nom_carta,
                "cuadricula_carta": cuad_carta,
                "sector": pr["sector"],
                "parroquia": pr["parroquia"],
                "nombre_predio": pr["nombre_predio"],
                "texto_interno": pr["texto_interno"],
                "textos_internos_json": txts or [],
                "geom_wkt": pr["geom_wkt"],
            },
            "vertices": [
                {
                    "id": v["id"],
                    "predio_id": v["predio_id"],
                    "cod_catastral": v["cod_catastral"],
                    "codigo": v["codigo"],
                    "coord_x": float(v["coord_x"]),
                    "coord_y": float(v["coord_y"]),
                    "geom_wkt": v["geom_wkt"],
                }
                for v in v_ord
            ],
            "linderos": [
                {
                    "id": l["id"],
                    "predio_id": l["predio_id"],
                    "cod_catastral": l["cod_catastral"],
                    "longitud": float(l["longitud"]),
                    "rumbo": l["rumbo"],
                    "colindante": l["colindante"],
                    "tramo": l["tramo"],
                    "geom_wkt": l["geom_wkt"],
                }
                for l in l_ord
            ],
        }

    with open(CACHE_OUT, "w", encoding="utf-8") as f:
        json.dump(cache, f, ensure_ascii=False)

    size_mb = os.path.getsize(CACHE_OUT) / (1024 * 1024)
    print(f"[OK] {len(cache)} detalles guardados en {CACHE_OUT} ({size_mb:.2f} MB) en {time.time() - t0:.2f}s")


if __name__ == "__main__":
    main()

