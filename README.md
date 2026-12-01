# 🌐 Sistema Geoportal Catastral — Backend API & Motor PostGIS

![Python](https://img.shields.io/badge/Python_3.10+-3776AB?style=for-the-badge&logo=python&logoColor=white)
![FastAPI](https://img.shields.io/badge/FastAPI-009688?style=for-the-badge&logo=fastapi&logoColor=white)
![PostgreSQL](https://img.shields.io/badge/PostgreSQL_/_PostGIS-4169E1?style=for-the-badge&logo=postgresql&logoColor=white)
![SQLAlchemy](https://img.shields.io/badge/SQLAlchemy_2_&_GeoAlchemy2-D71F00?style=for-the-badge)
![AWS S3](https://img.shields.io/badge/AWS_S3_(Boto3)-232F3E?style=for-the-badge&logo=amazonwebservices&logoColor=white)
![Docker](https://img.shields.io/badge/Docker-2496ED?style=for-the-badge&logo=docker&logoColor=white)

API RESTful y motor de procesamiento geoespacial para el **Sistema Geoportal Catastral**. Gestiona operaciones geométricas complejas en **PostGIS**, validación topológica con **Shapely**, conversión de planos **CAD (DXF)** y **Shapefiles**, sincronización con **SQL Server / AWS RDS** y almacenamiento de ortofotos en **AWS S3**.

> 🔗 **Repositorio Hermano (Frontend GIS Web):** [lenekerc98/geoportal-frontend](https://github.com/lenekerc98/geoportal-frontend)

---

## ✨ Características Técnicas del Backend

- **🌍 Motor Espacial PostGIS & GeoAlchemy2:**
  - Gestión de geometrías vectoriales, validaciones topológicas con puntos de control (*savepoints*), análisis de intersecciones, desmembraciones y preservación histórica/4D de predios.
- **📐 Procesamiento de Archivos CAD (`.dxf`) y Shapefiles (`.shp`):**
  - Servicio dedicado (`cad_service.py`) basado en `ezdxf` y `shapely` para extraer entidades geométricas de planos de AutoCAD y transformarlas a GeoJSON/PostGIS.
  - Servicio de ingesta y exportación de Shapefiles (`shapefile_service.py`) con normalización de sistemas de referencia de coordenadas (CRS).
- **☁️ Gestión de Ortofotos y Almacenamiento en AWS S3 (`boto3`):**
  - Catalogación automática y distribución de imágenes aéreas/ortofotos (`ortofoto_service.py`, `catalogacion_service.py`) almacenadas en buckets de Amazon S3.
- **🔐 Seguridad Corporativa, Multi-Empresa y Auditoría:**
  - Autenticación mediante **JWT (`python-jose`)** y hashing seguro con **Bcrypt (`passlib`)**.
  - Gestión multi-tenant de empresas, proyectos catastrales, roles de usuario y bitácora completa de auditoría de cambios geométricos (`models/log.py`).
- **🔄 Interoperabilidad de Bases de Datos:**
  - Conectores híbridos para **PostgreSQL/PostGIS** (`psycopg2`) e integración con bases de datos catastrales en **SQL Server** (`sqlserver_service.py`).

---

## 🏗️ Diagrama de Arquitectura & Estructura

```mermaid
flowchart LR
    FE["geoportal-frontend (React + Leaflet)"] -->|"HTTPS + JWT"| API["FastAPI ASGI (Uvicorn)"]
    subgraph Core["Servicios & Routers"]
        API --> GIS["Router GIS & Dibujo Topológico"]
        API --> CAD["CAD / Shapefile Service (ezdxf + Shapely)"]
        API --> ORTO["Ortofoto & Catalogación Service (boto3)"]
        API --> AUTH["Auth JWT + Multi-Empresa + Auditoría"]
    end
    GIS --> PG[("PostgreSQL / PostGIS")]
    CAD --> PG
    AUTH --> PG
    API --> SQL[("SQL Server Externo")]
    ORTO --> S3[("AWS S3 Buckets")]
```

```text
app/
├── core/
│   ├── database.py               # Configuración de sesiones SQLAlchemy 2.0 y PostGIS
│   ├── security.py               # Autenticación OAuth2 / JWT y cifrado Bcrypt
│   ├── ortofoto_service.py       # Gestión de mosaicos raster y streaming desde AWS S3
│   └── catalogacion_service.py   # Indexación de recursos geoespaciales
├── models/                       # Modelos ORM (User, Dibujo/Geometría, Config, AuditLog)
├── routers/
│   ├── gis.py                    # Endpoints espaciales, topología, consultas GeoJSON y predios
│   ├── dibujo.py                 # Persistencia de polígonos, linderos y capas de dibujo
│   ├── proyectos.py              # Administración de proyectos catastrales
│   ├── empresas.py               # Gestión multi-empresa
│   ├── auth.py & users.py        # Control de acceso y usuarios
│   └── system.py                 # Diagnóstico de base de datos y sincronización
├── schemas/                      # Validación de datos y serialización GeoJSON con Pydantic v2
└── services/
    ├── cad_service.py            # Parser y conversor geoespacial de archivos AutoCAD (.dxf)
    ├── shapefile_service.py      # Procesador de archivos Shapefile (.shp/.dbf/.prj)
    └── sqlserver_service.py      # Integración con bases de datos catastrales externas
```

---

## 🛠️ Stack Tecnológico

- **Framework Web:** FastAPI + Uvicorn (ASGI)
- **ORM & Geometría:** SQLAlchemy 2.0, GeoAlchemy2, Shapely 2.0+, `ezdxf`
- **Base de Datos:** PostgreSQL + extensión PostGIS (AWS RDS compatible)
- **Cloud Storage:** AWS SDK para Python (`boto3`)
- **Seguridad & Validación:** Pydantic v2, `python-jose` (JWT), `passlib[bcrypt]`
- **Contenedorización:** Docker (`Dockerfile` incluido)

---

## 🚀 Instalación y Despliegue

### Opción A: Ejecución Local con Python
```bash
git clone https://github.com/lenekerc98/geoportal-backend.git
cd geoportal-backend

python -m venv venv
venv\Scripts\activate      # En Windows
# source venv/bin/activate # En Linux/macOS

pip install -r requirements.txt
```

Configura tu archivo `.env` en la raíz:
```env
DATABASE_URL=postgresql://usuario:password@localhost:5432/geoportal_db
SECRET_KEY=tu_clave_secreta_jwt
AWS_ACCESS_KEY_ID=tu_access_key
AWS_SECRET_ACCESS_KEY=tu_secret_key
AWS_S3_BUCKET=nombre_bucket_ortofotos
```

Inicia el servidor ASGI:
```bash
uvicorn app.main:app --reload --host 0.0.0.0 --port 8000
```
La documentación interactiva **Swagger UI** estará disponible en `http://localhost:8000/docs`.

### Opción B: Despliegue con Docker
```bash
docker build -t geoportal-backend .
docker run -d -p 8000:8000 --env-file .env geoportal-backend
```

---

## 👨‍💻 Autor

**Ing. Leneker Neil Cedeño Zambrano**  
*Ingeniero de Software — Full-Stack & GIS Developer*  
[LinkedIn](https://www.linkedin.com/in/lenekerc98/) • [GitHub](https://github.com/lenekerc98)
