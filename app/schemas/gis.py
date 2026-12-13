from pydantic import BaseModel
from typing import List, Optional, Any

# --- Modelos Relacionales Geográficos (WKT / Atributos) ---

class PosesionarioBase(BaseModel):
    cedula: Optional[str] = None
    nombre: str

class Posesionario(PosesionarioBase):
    id: int

    class Config:
        from_attributes = True

class CodigoCatastralBase(BaseModel):
    codigo: str
    activo: Optional[bool] = True
    posesionario_id: Optional[int] = None

class CodigoCatastral(CodigoCatastralBase):
    fecha_creacion: Optional[Any] = None
    cedula_posesionario: Optional[str] = None
    nombre_posesionario: Optional[str] = None
    empresa_nombre: Optional[str] = None
    predio_id: Optional[int] = None
    area_ha: Optional[float] = None
    empresa_id: Optional[int] = None
    proyecto_id: Optional[int] = None
    sector: Optional[str] = None
    parroquia: Optional[str] = None
    nombre_predio: Optional[str] = None
    texto_interno: Optional[str] = None
    textos_internos_json: Optional[Any] = None

    class Config:
        from_attributes = True

class VerticeBase(BaseModel):
    codigo: str

class Vertice(VerticeBase):
    id: int
    predio_id: int
    cod_catastral: Optional[str] = None
    coord_x: float
    coord_y: float
    geom_wkt: str  # Representación en texto: "POINT(x y)"

    class Config:
        from_attributes = True

class LinderoBase(BaseModel):
    longitud: float
    rumbo: Optional[str] = None
    colindante: Optional[str] = None
    tramo: Optional[str] = None

class Lindero(LinderoBase):
    id: int
    predio_id: int
    cod_catastral: Optional[str] = None
    geom_wkt: str  # Representación en texto: "LINESTRING(x1 y1, x2 y2)"

    class Config:
        from_attributes = True

class PredioBase(BaseModel):
    cod_catastral: Optional[str] = None
    area_ha: float
    fecha_adjudicacion: Optional[str] = None
    numero_tramite: Optional[str] = None
    institucion: Optional[str] = None
    sector: Optional[str] = None
    parroquia: Optional[str] = None
    nombre_predio: Optional[str] = None
    texto_interno: Optional[str] = None
    textos_internos_json: Optional[Any] = None

class PredioCreate(BaseModel):
    posesionario_id: Optional[int] = None
    geom_geojson: dict  # Un diccionario GeoJSON Geometry válido, ej: {"type": "Polygon", "coordinates": [[[lng, lat], ...]]}
    cod_catastral: Optional[str] = None
    es_utm: Optional[bool] = False
    colindantes: Optional[List[str]] = None
    rumbos: Optional[List[str]] = None
    empresa_id: Optional[int] = None
    proyecto_id: Optional[int] = None
    fecha_adjudicacion: Optional[str] = None
    numero_tramite: Optional[str] = None
    institucion: Optional[str] = None
    sector: Optional[str] = None
    parroquia: Optional[str] = None
    nombre_predio: Optional[str] = None
    texto_interno: Optional[str] = None
    textos_internos_json: Optional[Any] = None
    offline_id: Optional[str] = None  # clave de idempotencia de la sincronización offline

class PredioUpdate(BaseModel):
    posesionario_id: Optional[int] = None
    geom_geojson: Optional[dict] = None
    cod_catastral: Optional[str] = None
    estado: Optional[str] = None
    es_utm: Optional[bool] = False
    colindantes: Optional[List[str]] = None
    rumbos: Optional[List[str]] = None
    empresa_id: Optional[int] = None
    proyecto_id: Optional[int] = None
    fecha_adjudicacion: Optional[str] = None
    numero_tramite: Optional[str] = None
    institucion: Optional[str] = None
    sector: Optional[str] = None
    parroquia: Optional[str] = None
    nombre_predio: Optional[str] = None
    texto_interno: Optional[str] = None
    textos_internos_json: Optional[Any] = None

class PredioAnguloUpdate(BaseModel):
    angulo_texto: float

class Predio(PredioBase):
    id: int
    posesionario_id: Optional[int] = None
    nombre_posesionario: Optional[str] = None
    cedula: Optional[str] = None
    estado: Optional[str] = None
    fecha_creacion: Optional[Any] = None
    fecha_baja: Optional[Any] = None
    predio_padre_id: Optional[int] = None
    empresa_id: Optional[int] = None
    proyecto_id: Optional[int] = None
    id_provincia: Optional[int] = None
    id_canton: Optional[int] = None
    id_ciudad: Optional[int] = None
    parroquia: Optional[str] = None
    nombre_predio: Optional[str] = None
    texto_interno: Optional[str] = None
    textos_internos_json: Optional[Any] = None
    angulo_texto: Optional[float] = 0.0
    codigo_carta: Optional[str] = None
    nombre_carta: Optional[str] = None
    cuadricula_carta: Optional[str] = None
    geom_wkt: str  # Representación en texto: "POLYGON((x1 y1, ...))"

    class Config:
        from_attributes = True

class TecnicoBase(BaseModel):
    nombre: str
    cargo: Optional[str] = None
    registro_senescyt: Optional[str] = None
    empresa_id: Optional[int] = None
    activo: Optional[bool] = True

class TecnicoCreate(TecnicoBase):
    pass

class Tecnico(TecnicoBase):
    id: int
    fecha_creacion: Optional[Any] = None

    class Config:
        from_attributes = True

class PredioHistorialBase(BaseModel):
    predio_id: int
    observacion: Optional[str] = None

class PredioHistorialCreate(PredioHistorialBase):
    pass

class PredioHistorial(PredioHistorialBase):
    id: int
    area_ha: Optional[float] = None
    modificado_por: Optional[int] = None
    fecha_registro: Optional[Any] = None

    class Config:
        from_attributes = True

# Modelo para retornar la ficha catastral geoespacial completa de un predio
class PredioDetalleEspacial(BaseModel):
    predio: Predio
    vertices: List[Vertice]
    linderos: List[Lindero]


# --- Modelos Estructura GeoJSON para Frontend ---

class GeoJSONGeometry(BaseModel):
    type: str  # 'Point', 'LineString', 'Polygon'
    coordinates: Any  # Lista de coordenadas según el tipo de geometría

class GeoJSONFeature(BaseModel):
    type: str = "Feature"
    geometry: GeoJSONGeometry
    properties: dict
    id: Optional[int] = None

class GeoJSONFeatureCollection(BaseModel):
    type: str = "FeatureCollection"
    features: List[GeoJSONFeature]

class ProcesarOrtofotoRequest(BaseModel):
    ruta_archivo: str

class PredioCartaUpdate(BaseModel):
    codigo_carta: Optional[str] = None
    nombre_carta: Optional[str] = None
    cuadricula_carta: Optional[str] = None
    sector: Optional[str] = None
    parroquia: Optional[str] = None
    nombre_predio: Optional[str] = None
    texto_interno: Optional[str] = None
    textos_internos_json: Optional[Any] = None

class CartaTopograficaBase(BaseModel):
    codigo: str
    nombre: str
    cuadricula: Optional[str] = 'ZONA 17S'
    escala: Optional[str] = '1:50000'

class CartaTopograficaCreate(CartaTopograficaBase):
    pass

class CartaTopografica(CartaTopograficaBase):
    id: int
    fecha_creacion: Optional[Any] = None

    class Config:
        from_attributes = True


class CapaCadArchivo(BaseModel):
    nombre_archivo: str
    formato_origen: str = "CAD"
    total_elementos: int
    capas: List[str]
    fecha_subida: Optional[Any] = None

class CapaCadItem(BaseModel):
    id: int
    nombre_archivo: str
    capa_cad: str
    tipo_geometria: Optional[str] = None
    texto: Optional[str] = None
    color: Optional[str] = None
    propiedades: Optional[dict] = {}

    class Config:
        from_attributes = True

class LinderoUpdateItem(BaseModel):
    id: int
    colindante: Optional[str] = ""
    rumbo: Optional[str] = None

class PredioLinderosUpdate(BaseModel):
    linderos: List[LinderoUpdateItem]
