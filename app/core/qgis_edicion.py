"""
Edición de predios desde QGIS Desktop con las mismas reglas que el geoportal.

Cuentas PostgreSQL (ver app/core/pg_roles.py):
  - qgis_lectura : ver datos de SU empresa (permiso qgis_sync).
  - qgis_editor  : además crear / editar / eliminar predios (permiso qgis_editar).

Las reglas viven en la base de datos, así se cumplen aunque se edite fuera de la API:
  - Row Level Security: cada cuenta QGIS solo ve y modifica filas de su empresa
    (el Superadministrador ve todo). La app se conecta como dueña de las tablas,
    por lo que RLS no le afecta.
  - Triggers en catastro.predio (solo actúan en sesiones QGIS):
      * INSERT: empresa, creador, estado, fecha y área los pone el servidor;
                valida la geometría; registra el código catastral.
      * UPDATE: protege empresa/estado/fechas; guarda historial si cambia la
                geometría; recalcula área; no permite editar predios dados de baja.
      * DELETE: se convierte en BAJA LÓGICA (estado Inactivo, fecha_baja) con historial.
  - Cola catastro.qgis_cola: el backend regenera vértices y linderos y escribe la
    bitácora de auditoría (procesar_cola, hilo en segundo plano).
"""
import logging
import threading
import time

from sqlalchemy import text

logger = logging.getLogger(__name__)

GRUPO_LECTURA = "qgis_lectura"
GRUPO_EDITOR = "qgis_editor"

# Tablas visibles desde QGIS. Las de "empresa" llevan RLS por empresa_id.
TABLAS_EMPRESA = ["predio", "vertice", "linea_lindero", "texto"]
TABLAS_GLOBALES = ["provincias", "cantones", "ciudades", "capas_cad_cartas",
                   "cartas_topograficas", "ortofotos_catalogo"]

_SQL_FUNCIONES = r"""
CREATE OR REPLACE FUNCTION catastro.qgis_usuario_id() RETURNS integer
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, public AS $f$
  SELECT u.id_usuario FROM seguridad.usuarios u
  WHERE lower(u.username) = session_user::text AND u.activo LIMIT 1
$f$;

CREATE OR REPLACE FUNCTION catastro.qgis_empresa_id() RETURNS integer
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, public AS $f$
  SELECT u.id_empresa FROM seguridad.usuarios u
  WHERE lower(u.username) = session_user::text AND u.activo LIMIT 1
$f$;

CREATE OR REPLACE FUNCTION catastro.qgis_es_superadmin() RETURNS boolean
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, public AS $f$
  SELECT EXISTS (
    SELECT 1 FROM seguridad.usuarios u JOIN seguridad.roles r ON r.id_rol = u.id_rol
    WHERE lower(u.username) = session_user::text AND u.activo
      AND lower(r.nombre) IN ('superadmin', 'superadministrador'))
$f$;

-- ¿La sesión actual es una cuenta QGIS? (nunca la conexión de la aplicación)
CREATE OR REPLACE FUNCTION catastro.qgis_es_sesion() RETURNS boolean
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, public AS $f$
  SELECT session_user::text <> pg_get_userbyid((SELECT relowner FROM pg_class WHERE oid = 'catastro.predio'::regclass))
     AND pg_has_role(session_user, 'qgis_lectura', 'USAGE')
$f$;

CREATE TABLE IF NOT EXISTS catastro.qgis_cola (
  id BIGSERIAL PRIMARY KEY,
  predio_id INTEGER NOT NULL,
  accion VARCHAR(10) NOT NULL,
  usuario_id INTEGER,
  username VARCHAR(100),
  detalle TEXT,
  fecha TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE OR REPLACE FUNCTION catastro.qgis_registrar_codigo(p_codigo text, p_empresa integer) RETURNS void
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public AS $f$
DECLARE v_emp integer;
BEGIN
  IF p_codigo IS NULL OR btrim(p_codigo) = '' THEN RETURN; END IF;
  SELECT empresa_id INTO v_emp FROM catastro.codigo_catastral WHERE codigo = p_codigo;
  IF NOT FOUND THEN
    INSERT INTO catastro.codigo_catastral (codigo, empresa_id, activo) VALUES (p_codigo, p_empresa, true);
  ELSIF v_emp IS NOT NULL AND p_empresa IS NOT NULL AND v_emp <> p_empresa THEN
    RAISE EXCEPTION 'El código catastral % pertenece a otra empresa.', p_codigo;
  END IF;
END
$f$;

CREATE OR REPLACE FUNCTION catastro.qgis_predio_antes() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public AS $f$
DECLARE
  v_uid integer;
  v_emp integer;
  v_super boolean;
BEGIN
  IF NOT catastro.qgis_es_sesion() THEN
    RETURN CASE WHEN TG_OP = 'DELETE' THEN OLD ELSE NEW END;
  END IF;
  -- La baja lógica (desde el trigger de DELETE) no pasa por las protecciones
  IF TG_OP = 'UPDATE' AND current_setting('catastro.qgis_baja', true) = '1' THEN
    RETURN NEW;
  END IF;

  v_uid := catastro.qgis_usuario_id();
  v_emp := catastro.qgis_empresa_id();
  v_super := catastro.qgis_es_superadmin();
  IF v_uid IS NULL THEN
    RAISE EXCEPTION 'La cuenta QGIS % no corresponde a un usuario activo del geoportal.', session_user;
  END IF;

  IF TG_OP = 'DELETE' THEN
    IF OLD.estado = 'Inactivo' OR (OLD.fecha_baja IS NOT NULL AND OLD.fecha_baja <= CURRENT_DATE) THEN
      RETURN NULL;
    END IF;
    INSERT INTO catastro.predio_historial (predio_id, area_ha, geom, modificado_por, observacion)
    VALUES (OLD.id, OLD.area_ha, OLD.geom, v_uid, 'Baja lógica desde QGIS');
    PERFORM set_config('catastro.qgis_baja', '1', true);
    UPDATE catastro.predio SET estado = 'Inactivo', fecha_baja = CURRENT_DATE,
           modificado_por = v_uid, fecha_modificacion = now()
     WHERE id = OLD.id;
    UPDATE catastro.vertice SET estado = 'Inactivo', fecha_baja = CURRENT_DATE
     WHERE predio_id = OLD.id AND (fecha_baja IS NULL OR fecha_baja > CURRENT_DATE);
    UPDATE catastro.linea_lindero SET estado = 'Inactivo', fecha_baja = CURRENT_DATE
     WHERE predio_id = OLD.id AND (fecha_baja IS NULL OR fecha_baja > CURRENT_DATE);
    PERFORM set_config('catastro.qgis_baja', '', true);
    INSERT INTO catastro.qgis_cola (predio_id, accion, usuario_id, username, detalle)
    VALUES (OLD.id, 'DELETE', v_uid, session_user, OLD.cod_catastral);
    RETURN NULL;  -- no se borra físicamente
  END IF;

  -- INSERT / UPDATE: validar geometría
  IF NEW.geom IS NULL OR ST_IsEmpty(NEW.geom) THEN
    RAISE EXCEPTION 'El predio debe tener geometría.';
  END IF;
  IF ST_SRID(NEW.geom) <> 32717 THEN
    NEW.geom := ST_Transform(NEW.geom, 32717);
  END IF;
  IF NOT ST_IsValid(NEW.geom) THEN
    RAISE EXCEPTION 'Geometría inválida: %', ST_IsValidReason(NEW.geom);
  END IF;
  NEW.area_ha := round((ST_Area(NEW.geom) / 10000.0)::numeric, 4);

  IF TG_OP = 'INSERT' THEN
    IF NOT v_super OR NEW.empresa_id IS NULL THEN
      NEW.empresa_id := v_emp;
    END IF;
    IF NEW.empresa_id IS NULL THEN
      RAISE EXCEPTION 'No se pudo determinar la empresa del predio.';
    END IF;
    NEW.estado := 'Activo';
    NEW.fecha_baja := NULL;
    NEW.fecha_creacion := CURRENT_DATE;
    NEW.predio_padre_id := NULL;
    NEW.creado_por := v_uid;
    NEW.modificado_por := NULL;
    NEW.operador_temporal_id := NULL;
    NEW.tipo_creador := 'QGIS';
    NEW.creador_nombre := left(session_user::text, 150);
  ELSE
    IF OLD.estado = 'Inactivo' OR (OLD.fecha_baja IS NOT NULL AND OLD.fecha_baja <= CURRENT_DATE) THEN
      RAISE EXCEPTION 'El predio % está dado de baja y no se puede editar.', OLD.id;
    END IF;
    NEW.empresa_id := OLD.empresa_id;
    NEW.estado := OLD.estado;
    NEW.fecha_baja := OLD.fecha_baja;
    NEW.fecha_creacion := OLD.fecha_creacion;
    NEW.predio_padre_id := OLD.predio_padre_id;
    NEW.creado_por := OLD.creado_por;
    NEW.operador_temporal_id := OLD.operador_temporal_id;
    NEW.tipo_creador := OLD.tipo_creador;
    NEW.creador_nombre := OLD.creador_nombre;
    NEW.modificado_por := v_uid;
    NEW.fecha_modificacion := now();
    IF NOT ST_Equals(NEW.geom, OLD.geom) THEN
      INSERT INTO catastro.predio_historial (predio_id, area_ha, geom, modificado_por, observacion)
      VALUES (OLD.id, OLD.area_ha, OLD.geom, v_uid, 'Edición de geometría desde QGIS');
    END IF;
  END IF;

  IF NEW.cod_catastral IS NOT NULL THEN
    NEW.cod_catastral := btrim(NEW.cod_catastral);
    PERFORM catastro.qgis_registrar_codigo(NEW.cod_catastral, NEW.empresa_id);
    IF length(NEW.cod_catastral) >= 6 THEN
      SELECT (SELECT id FROM catastro.provincias WHERE codigo_dpa = left(NEW.cod_catastral, 2) LIMIT 1),
             (SELECT id FROM catastro.cantones   WHERE codigo_dpa = left(NEW.cod_catastral, 4) LIMIT 1),
             (SELECT id FROM catastro.ciudades   WHERE codigo_dpa = left(NEW.cod_catastral, 6) LIMIT 1)
        INTO NEW.id_provincia, NEW.id_canton, NEW.id_ciudad;
    END IF;
  END IF;
  RETURN NEW;
END
$f$;

CREATE OR REPLACE FUNCTION catastro.qgis_predio_despues() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public AS $f$
BEGIN
  IF NOT catastro.qgis_es_sesion() OR current_setting('catastro.qgis_baja', true) = '1' THEN
    RETURN NULL;
  END IF;
  IF TG_OP = 'INSERT' OR NOT ST_Equals(NEW.geom, OLD.geom) OR NEW.cod_catastral IS DISTINCT FROM OLD.cod_catastral THEN
    INSERT INTO catastro.qgis_cola (predio_id, accion, usuario_id, username, detalle)
    VALUES (NEW.id, TG_OP, catastro.qgis_usuario_id(), session_user, NEW.cod_catastral);
  END IF;
  RETURN NULL;
END
$f$;

DROP TRIGGER IF EXISTS trg_qgis_predio_antes ON catastro.predio;
CREATE TRIGGER trg_qgis_predio_antes
  BEFORE INSERT OR UPDATE OR DELETE ON catastro.predio
  FOR EACH ROW EXECUTE FUNCTION catastro.qgis_predio_antes();

DROP TRIGGER IF EXISTS trg_qgis_predio_despues ON catastro.predio;
CREATE TRIGGER trg_qgis_predio_despues
  AFTER INSERT OR UPDATE ON catastro.predio
  FOR EACH ROW EXECUTE FUNCTION catastro.qgis_predio_despues();
"""

# Condición de visibilidad por empresa (subconsultas = se evalúan una vez por consulta)
_COND_EMPRESA = "((SELECT catastro.qgis_es_superadmin()) OR empresa_id = (SELECT catastro.qgis_empresa_id()))"
_COND_VIGENTE = "(fecha_baja IS NULL OR fecha_baja > CURRENT_DATE)"


# Columnas que no existen en bases con esquema antiguo: sus asignaciones se omiten
_COLUMNAS_OPCIONALES = ["operador_temporal_id", "tipo_creador", "creador_nombre"]


def _sql_funciones_para(cur) -> str:
    cur.execute("""SELECT column_name FROM information_schema.columns
                   WHERE table_schema = 'catastro' AND table_name = 'predio'""")
    cols = {r[0] for r in cur.fetchall()}
    lineas = []
    for ln in _SQL_FUNCIONES.split("\n"):
        if any((f"NEW.{c} " in ln or f"NEW.{c}:" in ln) and c not in cols for c in _COLUMNAS_OPCIONALES):
            continue
        lineas.append(ln)
    return "\n".join(lineas)


def _existe_tabla(cur, tabla: str) -> bool:
    cur.execute("SELECT to_regclass(%s) IS NOT NULL", (f"catastro.{tabla}",))
    return bool(cur.fetchone()[0])


def _sql_politicas(cur) -> list:
    s = []
    for t in TABLAS_EMPRESA:
        if not _existe_tabla(cur, t):
            continue
        s.append(f"ALTER TABLE catastro.{t} ENABLE ROW LEVEL SECURITY")
        s.append(f"DROP POLICY IF EXISTS qgis_ver ON catastro.{t}")
        cond = _COND_EMPRESA + (f" AND {_COND_VIGENTE}" if t in ("predio", "vertice", "linea_lindero") else "")
        s.append(f"CREATE POLICY qgis_ver ON catastro.{t} FOR SELECT TO {GRUPO_LECTURA} USING ({cond})")
        s.append(f"GRANT SELECT ON catastro.{t} TO {GRUPO_LECTURA}")
    # Escritura solo sobre predio (vértices y linderos los regenera el backend)
    for pol, cmd, clause in [
        ("qgis_crear", "INSERT", f"WITH CHECK ({_COND_EMPRESA})"),
        ("qgis_editar", "UPDATE", f"USING ({_COND_EMPRESA} AND {_COND_VIGENTE}) WITH CHECK ({_COND_EMPRESA})"),
        ("qgis_borrar", "DELETE", f"USING ({_COND_EMPRESA} AND {_COND_VIGENTE})"),
    ]:
        s.append(f"DROP POLICY IF EXISTS {pol} ON catastro.predio")
        s.append(f"CREATE POLICY {pol} ON catastro.predio FOR {cmd} TO {GRUPO_EDITOR} {clause}")
    s.append(f"GRANT INSERT, UPDATE, DELETE ON catastro.predio TO {GRUPO_EDITOR}")
    s.append(f"GRANT USAGE ON SEQUENCE catastro.predio_id_seq TO {GRUPO_EDITOR}")

    # Posesionarios: los de mi empresa o los ligados a predios que puedo ver
    s.append("ALTER TABLE catastro.posesionario ENABLE ROW LEVEL SECURITY")
    s.append("DROP POLICY IF EXISTS qgis_ver ON catastro.posesionario")
    s.append(f"""CREATE POLICY qgis_ver ON catastro.posesionario FOR SELECT TO {GRUPO_LECTURA}
        USING ((SELECT catastro.qgis_es_superadmin()) OR empresa_id = (SELECT catastro.qgis_empresa_id())
               OR EXISTS (SELECT 1 FROM catastro.predio p WHERE p.posesionario_id = posesionario.id))""")
    s.append(f"GRANT SELECT ON catastro.posesionario TO {GRUPO_LECTURA}")

    # Capas adicionales: propias o globales (empresa_id NULL)
    if _existe_tabla(cur, "capas_adicionales"):
        s.append("ALTER TABLE catastro.capas_adicionales ENABLE ROW LEVEL SECURITY")
        s.append("DROP POLICY IF EXISTS qgis_ver ON catastro.capas_adicionales")
        s.append(f"""CREATE POLICY qgis_ver ON catastro.capas_adicionales FOR SELECT TO {GRUPO_LECTURA}
            USING ((SELECT catastro.qgis_es_superadmin()) OR empresa_id IS NULL OR empresa_id = (SELECT catastro.qgis_empresa_id()))""")
        s.append(f"GRANT SELECT ON catastro.capas_adicionales TO {GRUPO_LECTURA}")
        if _existe_tabla(cur, "elementos_adicionales"):
            s.append("ALTER TABLE catastro.elementos_adicionales ENABLE ROW LEVEL SECURITY")
            s.append("DROP POLICY IF EXISTS qgis_ver ON catastro.elementos_adicionales")
            s.append(f"""CREATE POLICY qgis_ver ON catastro.elementos_adicionales FOR SELECT TO {GRUPO_LECTURA}
                USING (capa_id IN (SELECT id FROM catastro.capas_adicionales))""")
            s.append(f"GRANT SELECT ON catastro.elementos_adicionales TO {GRUPO_LECTURA}")

    for t in TABLAS_GLOBALES:
        if _existe_tabla(cur, t):
            s.append(f"GRANT SELECT ON catastro.{t} TO {GRUPO_LECTURA}")
    if _existe_tabla(cur, "v_predio_completo"):
        s.append("ALTER VIEW catastro.v_predio_completo SET (security_invoker = true)")
        s.append(f"GRANT SELECT ON catastro.v_predio_completo TO {GRUPO_LECTURA}")
    return s


def instalar(engine) -> bool:
    """Instala (idempotente) grupos, funciones, triggers y políticas. Devuelve True si todo fue bien."""
    raw = engine.raw_connection()
    try:
        cur = raw.cursor()
        # La tabla de textos se crea bajo demanda: asegurar que exista (transacción propia)
        try:
            from app.routers.textos import _TEXTO_DDL
            for stmt in _TEXTO_DDL:
                cur.execute(stmt)
            raw.commit()
        except Exception as e:
            raw.rollback()
            logger.warning("No se pudo asegurar catastro.texto: %s", e)
        # Grupos
        for g in (GRUPO_LECTURA, GRUPO_EDITOR):
            cur.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (g,))
            if cur.fetchone() is None:
                cur.execute(f"CREATE ROLE {g} NOLOGIN")
        cur.execute(f"GRANT {GRUPO_LECTURA} TO {GRUPO_EDITOR}")
        cur.execute(f"GRANT USAGE ON SCHEMA catastro TO {GRUPO_LECTURA}")
        # Quitar lecturas amplias de versiones anteriores: solo la lista blanca
        cur.execute(f"REVOKE ALL ON ALL TABLES IN SCHEMA catastro FROM {GRUPO_LECTURA}")
        cur.execute(f"ALTER DEFAULT PRIVILEGES IN SCHEMA catastro REVOKE SELECT ON TABLES FROM {GRUPO_LECTURA}")
        cur.execute(_sql_funciones_para(cur))
        for stmt in _sql_politicas(cur):
            cur.execute(stmt)
        raw.commit()
        logger.info("Edición QGIS instalada (RLS, triggers y grupos).")
        return True
    except Exception as e:
        raw.rollback()
        logger.error("No se pudo instalar la edición QGIS: %s", e)
        return False
    finally:
        raw.close()


# ---------------- Procesamiento de la cola (backend) ----------------

def procesar_cola_una_vez(session_factory, etiqueta: str = "prod") -> int:
    from app.services.shapefile_service import reconstruir_topologia_predio
    from app.core.logger import log_audit
    hechos = 0
    db = session_factory()
    try:
        if db.execute(text("SELECT to_regclass('catastro.qgis_cola') IS NOT NULL")).scalar() is not True:
            return 0
        filas = db.execute(text("""
            SELECT id, predio_id, accion, usuario_id, username, detalle FROM catastro.qgis_cola
            ORDER BY id LIMIT 50 FOR UPDATE SKIP LOCKED
        """)).mappings().all()
        for f in filas:
            try:
                with db.begin_nested():
                    if f["accion"] in ("INSERT", "UPDATE"):
                        vigente = db.execute(text("""SELECT 1 FROM catastro.predio WHERE id = :id
                            AND (fecha_baja IS NULL OR fecha_baja > CURRENT_DATE)"""), {"id": f["predio_id"]}).first()
                        if vigente:
                            reconstruir_topologia_predio(db, f["predio_id"])
                    db.execute(text("DELETE FROM catastro.qgis_cola WHERE id = :id"), {"id": f["id"]})
                hechos += 1
            except Exception as e:
                logger.error("[QGIS %s] Error procesando predio %s: %s", etiqueta, f["predio_id"], e)
                db.execute(text("UPDATE catastro.qgis_cola SET detalle = left(:d, 500) WHERE id = :id"),
                           {"d": f"ERROR: {e}", "id": f["id"]})
        db.commit()
        for f in filas:
            accion = {"INSERT": "QGIS_PREDIO_CREADO", "UPDATE": "QGIS_PREDIO_EDITADO",
                      "DELETE": "QGIS_PREDIO_BAJA"}.get(f["accion"], "QGIS_PREDIO")
            cod = f["detalle"] or f["predio_id"]
            try:
                log_audit(db, "INFO", accion, f"Predio {cod} ({f['accion']}) desde QGIS por {f['username']}", f["usuario_id"])
            except Exception:
                db.rollback()
    except Exception as e:
        db.rollback()
        logger.error("[QGIS %s] Error leyendo la cola: %s", etiqueta, e)
    finally:
        db.close()
    return hechos


def iniciar_worker(intervalo_seg: int = 20) -> None:
    """Hilo en segundo plano que procesa la cola en producción y en pruebas."""
    from app.core.database import SessionProd, SessionTest

    def _loop():
        while True:
            try:
                procesar_cola_una_vez(SessionProd, "prod")
                if SessionTest is not SessionProd:
                    procesar_cola_una_vez(SessionTest, "test")
            except Exception as e:
                logger.error("Worker QGIS: %s", e)
            time.sleep(intervalo_seg)

    hilo = threading.Thread(target=_loop, name="qgis-cola", daemon=True)
    hilo.start()
