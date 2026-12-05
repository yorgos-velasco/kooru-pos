# Kooru Backend — Punto de Venta e Inventario

API y servicios backend desarrollados en **Python** para **Kooru**, una solución de punto de venta (POS) y gestión de inventario pensada para operar de forma confiable en comercios minoristas con soporte de sincronización y pruebas automatizadas.

## Arquitectura y Módulos Principales
* **`app/main.py`**: Punto de entrada de la aplicación y exposición de rutas/endpoints del servicio.
* **`app/config.py`**: Configuración del entorno y variables cargadas desde `.env` (sin exponer credenciales en el repositorio).
* **`app/database.py` y `app/schema.sql`**: Gestión de conexión y definición del esquema de base de datos relacional.
* **`app/services.py`**: Lógica de negocio (operaciones de inventario, ventas, promociones, vigencias y reglas del sistema).
* **`app/seguridad.py`**: Controles y utilidades de seguridad de la aplicación.
* **`app/sync_pg.py` y `reproyectar.py`**: Procesos de sincronización/reproyección de datos para mantener consistencia entre entornos.
* **`app/static/`**: Recursos estáticos e interfaz web ligera (`index.html`, `chart.umd.min.js`).
* **`tests/`**: Suite de pruebas automatizadas (`test_flujo.py`, `test_nuevo.py`, `test_promos.py`, `test_vigencia.py`).

## Stack Tecnológico
* **Lenguaje:** Python
* **Base de Datos:** SQL (`schema.sql`, sincronización con PostgreSQL en `sync_pg.py`)
* **Pruebas:** `pytest`
* **Control de Versiones:** Git & GitHub

## Puesta en Marcha Local
