"""Sincronización Kooru -> PostgreSQL (Neon).

1. Cada evento se guarda una vez en eventos_sync (bitácora fiel).
2. En la misma transacción se proyecta a tablas tipadas nube_*.
Si el evento ya estaba en la bitácora no se proyecta de nuevo: reenviar es seguro.
"""
import os

import psycopg
from psycopg.types.json import Jsonb

# tabla_nube: (clave primaria, columnas que se proyectan)
T = {
    "nube_usuarios": (["uuid"], ["uuid", "nombre"]),
    "nube_departamentos": (["uuid"], ["uuid", "nombre"]),
    "nube_proveedores": (["uuid"], ["uuid", "nombre_empresa", "nombre_contacto", "telefono",
                                    "dias_visita", "observaciones"]),
    "nube_productos": (["uuid"], ["uuid", "codigo_barras", "clave_interna", "nombre",
                                  "departamento_uuid", "proveedor_uuid", "precio_compra",
                                  "precio_venta", "precio_mayoreo", "maneja_lote",
                                  "stock_minimo", "unidad_medida", "activo",
                                  "fecha_actualizacion"]),
    "nube_clientes": (["uuid"], ["uuid", "nombre", "telefono", "direccion",
                                 "limite_credito", "saldo_actual"]),
    "nube_transacciones_credito": (["uuid"], ["uuid", "cliente_uuid", "venta_uuid",
                                              "usuario_uuid", "tipo", "monto", "descripcion",
                                              "fecha_transaccion"]),
    "nube_ventas": (["uuid"], ["uuid", "usuario_uuid", "cliente_uuid", "total", "pago_recibido",
                               "cambio_entregado", "estado", "fecha_venta",
                               "cancelada_por_uuid", "fecha_cancelacion"]),
    "nube_venta_detalles": (["venta_uuid", "linea"], ["venta_uuid", "linea", "producto_uuid",
                                                      "lote_uuid", "cantidad", "precio_unitario",
                                                      "costo_unitario", "subtotal"]),
    "nube_venta_pagos": (["venta_uuid", "metodo"], ["venta_uuid", "metodo", "monto"]),
    "nube_pedidos": (["uuid"], ["uuid", "proveedor_uuid", "estado", "costo_estimado",
                                "fecha_recepcion", "recibido_por_uuid"]),
    "nube_pedido_detalles": (["pedido_uuid", "producto_uuid"],
                             ["pedido_uuid", "producto_uuid", "cantidad_sugerida",
                              "cantidad_pedida", "precio_compra_referencia"]),
    "nube_recepciones": (["pedido_uuid", "linea"], ["pedido_uuid", "linea", "producto_uuid",
                                                    "lote_uuid", "numero_lote",
                                                    "fecha_caducidad", "cantidad_recibida"]),
    "nube_caja": (["uuid"], ["uuid", "usuario_uuid", "tipo_movimiento", "flujo", "monto",
                             "descripcion", "fecha_movimiento"]),
    "nube_movimientos_inventario": (["uuid"], ["uuid", "producto_uuid", "lote_uuid", "tipo",
                                               "cantidad", "motivo", "usuario_uuid",
                                               "fecha_movimiento"]),
}

NUMERICOS = {
    "precio_compra", "precio_venta", "precio_mayoreo", "stock_minimo", "limite_credito",
    "saldo_actual", "total", "pago_recibido", "cambio_entregado", "costo_estimado", "monto",
    "cantidad", "precio_unitario", "costo_unitario", "subtotal", "cantidad_sugerida",
    "cantidad_pedida", "precio_compra_referencia", "cantidad_recibida",
}
BOOLEANOS = {"activo", "maneja_lote"}
ENTEROS = {"linea"}

MAPA_SIMPLE = {
    "usuarios": "nube_usuarios",
    "departamentos": "nube_departamentos",
    "proveedores": "nube_proveedores",
    "productos": "nube_productos",
    "clientes_credito": "nube_clientes",
    "transacciones_credito": "nube_transacciones_credito",
    "movimientos_caja": "nube_caja",
    "movimientos_inventario": "nube_movimientos_inventario",
}

CREAR_LOG = """
CREATE TABLE IF NOT EXISTS eventos_sync (
    caja_id       TEXT NOT NULL,
    evento_id     BIGINT NOT NULL,
    tabla         TEXT NOT NULL,
    accion        TEXT NOT NULL,
    registro_uuid TEXT NOT NULL,
    datos         JSONB NOT NULL,
    recibido_en   TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (caja_id, evento_id)
)
"""

INSERTAR_LOG = """
INSERT INTO eventos_sync (caja_id, evento_id, tabla, accion, registro_uuid, datos)
VALUES (%s, %s, %s, %s, %s, %s)
ON CONFLICT (caja_id, evento_id) DO NOTHING
"""

_conn = None


def _tipo(col: str) -> str:
    if col in NUMERICOS:
        return "DOUBLE PRECISION"
    if col in BOOLEANOS:
        return "BOOLEAN"
    if col in ENTEROS:
        return "INTEGER"
    return "TEXT"


def _crear_tablas(conn) -> None:
    conn.execute(CREAR_LOG)
    for tabla, (pk, cols) in T.items():
        defs = ", ".join(f"{c} {_tipo(c)}" for c in cols)
        llave = ", ".join(pk)
        conn.execute(f"CREATE TABLE IF NOT EXISTS {tabla} ({defs}, PRIMARY KEY ({llave}))")


def _conexion():
    global _conn
    if _conn is None:
        url = os.environ.get("KOORU_PG_URL")
        if not url:
            raise RuntimeError("Sincronización en la nube no configurada")
        _conn = psycopg.connect(url, autocommit=True)
        _crear_tablas(_conn)
    return _conn


def _valor(col: str, v):
    if col in BOOLEANOS and v is not None:
        return bool(v)
    return v


def _upsert(cur, tabla: str, datos: dict) -> None:
    pk, columnas = T[tabla]
    cols = [c for c in columnas if c in datos]
    if any(p not in cols for p in pk):
        return  # sin clave completa no se puede proyectar esta fila
    vals = [_valor(c, datos[c]) for c in cols]
    no_clave = [c for c in cols if c not in pk]
    marcas = ", ".join(["%s"] * len(cols))
    llave = ", ".join(pk)
    if no_clave:
        asignaciones = ", ".join(f"{c} = EXCLUDED.{c}" for c in no_clave)
        accion = f"DO UPDATE SET {asignaciones}"
    else:
        accion = "DO NOTHING"
    cur.execute(
        f"INSERT INTO {tabla} ({', '.join(cols)}) VALUES ({marcas}) "
        f"ON CONFLICT ({llave}) {accion}",
        vals,
    )


def _proyectar(cur, ev: dict) -> None:
    tabla, uid, d = ev["tabla"], ev["uuid"], ev["datos"]
    base = {"uuid": uid, **d}

    if tabla in MAPA_SIMPLE:
        _upsert(cur, MAPA_SIMPLE[tabla], base)

    elif tabla == "ventas":
        _upsert(cur, "nube_ventas", base)
        for i, det in enumerate(d.get("detalles", []), start=1):
            _upsert(cur, "nube_venta_detalles", {"venta_uuid": uid, "linea": i, **det})
        for pago in d.get("pagos", []):
            _upsert(cur, "nube_venta_pagos", {"venta_uuid": uid, **pago})

    elif tabla == "pedidos_proveedor":
        _upsert(cur, "nube_pedidos", base)
        for det in d.get("detalles", []):
            _upsert(cur, "nube_pedido_detalles", {"pedido_uuid": uid, **det})
        for i, rec in enumerate(d.get("recepciones", []), start=1):
            _upsert(cur, "nube_recepciones", {"pedido_uuid": uid, "linea": i, **rec})
    # Otras tablas locales no tienen proyección y se ignoran (quedan en eventos_sync)


def enviar_evento(registro: dict) -> None:
    global _conn
    caja = os.environ.get("KOORU_CAJA_ID", "caja-1")
    try:
        conn = _conexion()
        with conn.transaction():
            cur = conn.cursor()
            cur.execute(INSERTAR_LOG, (caja, registro["id"], registro["tabla"], registro["accion"],
                                       registro["uuid"], Jsonb(registro["datos"])))
            if cur.rowcount == 0:
                return  # ya estaba en la bitácora: no se proyecta otra vez
            _proyectar(cur, {"tabla": registro["tabla"], "accion": registro["accion"],
                             "uuid": registro["uuid"], "datos": registro["datos"]})
    except Exception:
        if _conn is not None:
            try:
                _conn.close()
            except Exception:
                pass
        _conn = None
        raise


def reproyectar_historial() -> int:
    """Reconstruye las tablas nube_* a partir de eventos_sync (los eventos ya enviados)."""
    conn = _conexion()
    filas = conn.execute(
        "SELECT tabla, accion, registro_uuid, datos FROM eventos_sync "
        "ORDER BY caja_id, evento_id").fetchall()
    for tabla, accion, uid, datos in filas:
        with conn.transaction():
            _proyectar(conn.cursor(), {"tabla": tabla, "accion": accion,
                                       "uuid": uid, "datos": datos})
    return len(filas)