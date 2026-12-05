"""Conexión SQLite de Kooru (modo Local-First)."""
import os
import pathlib
import sqlite3
from contextlib import contextmanager

_HERE = pathlib.Path(__file__).resolve().parent
SCHEMA_PATH = _HERE / "schema.sql"
DEFAULT_DB = pathlib.Path(
    os.environ.get("KOORU_DB", pathlib.Path.home() / ".kooru" / "kooru.db")
)


def connect(path=None) -> sqlite3.Connection:
    path = pathlib.Path(path or DEFAULT_DB)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA synchronous = NORMAL")
    return conn


def init_db(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA_PATH.read_text(encoding="utf-8"))
    _agregar_columna(conn, "usuarios", "rol", "TEXT NOT NULL DEFAULT 'CAJERO'")
    _agregar_columna(conn, "ventas", "descuento", "REAL NOT NULL DEFAULT 0")
    _agregar_columna(conn, "ventas", "promocion", "TEXT")
    _agregar_columna(conn, "detalle_ventas", "promocion", "TEXT")
    conn.execute(
        "UPDATE usuarios SET rol = 'ADMIN' WHERE id = (SELECT MIN(id) FROM usuarios) "
        "AND NOT EXISTS (SELECT 1 FROM usuarios WHERE rol = 'ADMIN')")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS promociones ("
        " id INTEGER PRIMARY KEY AUTOINCREMENT,"
        " uuid TEXT UNIQUE NOT NULL,"
        " nombre TEXT NOT NULL,"
        " tipo TEXT NOT NULL,"
        " producto_id INTEGER REFERENCES productos(id),"
        " cant_compra REAL,"
        " cant_pago REAL,"
        " porcentaje REAL,"
        " precio REAL,"
        " monto_minimo REAL,"
        " activa INTEGER NOT NULL DEFAULT 1,"
        " fecha_creacion DATETIME NOT NULL DEFAULT (datetime('now', 'localtime')))")
    _agregar_columna(conn, "promociones", "fecha_inicio", "TEXT")
    _agregar_columna(conn, "promociones", "fecha_fin", "TEXT")


def _agregar_columna(conn, tabla: str, columna: str, definicion: str) -> None:
    existentes = {fila["name"] for fila in conn.execute(f"PRAGMA table_info({tabla})")}
    if columna not in existentes:
        conn.execute(f"ALTER TABLE {tabla} ADD COLUMN {columna} {definicion}")
    columnas_usuarios = {fila["name"]
                         for fila in conn.execute("PRAGMA table_info(usuarios)")}
    if "pin_hash" not in columnas_usuarios:
        conn.execute("ALTER TABLE usuarios ADD COLUMN pin_hash TEXT")
    columnas_pedidos = {fila["name"] for fila in conn.execute(
        "PRAGMA table_info(pedidos_proveedor)")}
    if "costo_pagado" not in columnas_pedidos:
        conn.execute(
            "ALTER TABLE pedidos_proveedor ADD COLUMN costo_pagado REAL")
    conn.execute("CREATE TABLE IF NOT EXISTS configuracion (clave TEXT PRIMARY KEY, valor TEXT NOT NULL)")


@contextmanager
def tx(conn: sqlite3.Connection):
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    else:
        conn.execute("COMMIT")
