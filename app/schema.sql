-- Kooru · esquema v2 (SQLite, Local-First)
-- Cambios respecto al esquema original:
--   * UUID en cada entidad para sincronizar con la nube sin colisiones de IDs.
--   * usuario_id (FK) en lugar de usuario_atiende TEXT.
--   * CHECK en estados, tipos, métodos de pago y montos.
--   * costo_unitario en detalle_ventas (snapshot) para calcular ganancia real.
--   * movimientos_inventario como bitácora (kardex) de VENTA/COMPRA/MERMA/CANCELACION.
--   * Sincronización solo por cola_sincronizacion (se quitan los flags `sincronizado`).
--   * Timestamps en hora local (antes CURRENT_TIMESTAMP era UTC).

PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS usuarios (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    uuid            TEXT UNIQUE NOT NULL,
    nombre          TEXT NOT NULL,
    activo          INTEGER NOT NULL DEFAULT 1 CHECK (activo IN (0, 1)),
    fecha_creacion  DATETIME NOT NULL DEFAULT (datetime('now', 'localtime'))
);

CREATE TABLE IF NOT EXISTS departamentos (
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    uuid    TEXT UNIQUE NOT NULL,
    nombre  TEXT UNIQUE NOT NULL
);

CREATE TABLE IF NOT EXISTS proveedores (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    uuid             TEXT UNIQUE NOT NULL,
    nombre_empresa   TEXT NOT NULL,
    nombre_contacto  TEXT,
    telefono         TEXT,
    dias_visita      TEXT,
    observaciones    TEXT
);

CREATE TABLE IF NOT EXISTS productos (
    id                    INTEGER PRIMARY KEY AUTOINCREMENT,
    uuid                  TEXT UNIQUE NOT NULL,
    codigo_barras         TEXT UNIQUE,                 -- nullable: granel sin código
    clave_interna         TEXT UNIQUE,
    nombre                TEXT NOT NULL,
    departamento_id       INTEGER REFERENCES departamentos(id),
    proveedor_id          INTEGER REFERENCES proveedores(id),
    precio_compra         REAL NOT NULL CHECK (precio_compra >= 0),
    precio_venta          REAL NOT NULL CHECK (precio_venta >= 0),
    -- Si no hay costo, el margen es NULL (antes se forzaba a 100, lo cual era engañoso).
    porcentaje_ganancia   REAL GENERATED ALWAYS AS (
        CASE WHEN precio_compra > 0
             THEN ROUND((precio_venta - precio_compra) / precio_compra * 100, 2)
        END
    ) STORED,
    precio_mayoreo        REAL CHECK (precio_mayoreo IS NULL OR precio_mayoreo >= 0),
    maneja_lote           INTEGER NOT NULL DEFAULT 1 CHECK (maneja_lote IN (0, 1)),
    stock_actual          REAL NOT NULL DEFAULT 0 CHECK (stock_actual >= 0),
    stock_minimo          REAL NOT NULL DEFAULT 5 CHECK (stock_minimo >= 0),
    unidad_medida         TEXT NOT NULL DEFAULT 'PZA',
    activo                INTEGER NOT NULL DEFAULT 1 CHECK (activo IN (0, 1)),
    ultima_venta          DATETIME,                    -- NULL hasta la primera venta
    fecha_creacion        DATETIME NOT NULL DEFAULT (datetime('now', 'localtime')),
    fecha_actualizacion   DATETIME NOT NULL DEFAULT (datetime('now', 'localtime'))
);

-- Stock PEPS por lote. productos.stock_actual = suma de lotes cuando maneja_lote = 1.
CREATE TABLE IF NOT EXISTS lotes_inventario (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    uuid             TEXT UNIQUE NOT NULL,
    producto_id      INTEGER NOT NULL REFERENCES productos(id),
    numero_lote      TEXT NOT NULL,
    fecha_caducidad  DATE NOT NULL,
    stock_actual     REAL NOT NULL CHECK (stock_actual >= 0),
    fecha_ingreso    DATETIME NOT NULL DEFAULT (datetime('now', 'localtime')),
    UNIQUE (producto_id, numero_lote)
);

CREATE TABLE IF NOT EXISTS pedidos_proveedor (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    uuid             TEXT UNIQUE NOT NULL,
    proveedor_id     INTEGER NOT NULL REFERENCES proveedores(id),
    estado           TEXT NOT NULL DEFAULT 'SUGERIDO'
                     CHECK (estado IN ('SUGERIDO', 'PENDIENTE', 'RECIBIDO', 'CANCELADO')),
    costo_estimado   REAL NOT NULL DEFAULT 0 CHECK (costo_estimado >= 0),
    fecha_creacion   DATETIME NOT NULL DEFAULT (datetime('now', 'localtime')),
    fecha_recepcion  DATETIME
);

CREATE TABLE IF NOT EXISTS detalle_pedidos (
    id                        INTEGER PRIMARY KEY AUTOINCREMENT,
    pedido_id                 INTEGER NOT NULL REFERENCES pedidos_proveedor(id),
    producto_id               INTEGER NOT NULL REFERENCES productos(id),
    cantidad_sugerida         REAL NOT NULL CHECK (cantidad_sugerida >= 0),
    cantidad_pedida           REAL NOT NULL CHECK (cantidad_pedida > 0),
    cantidad_recibida         REAL NOT NULL DEFAULT 0 CHECK (cantidad_recibida >= 0),
    precio_compra_referencia  REAL NOT NULL CHECK (precio_compra_referencia >= 0)
);

CREATE TABLE IF NOT EXISTS clientes_credito (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    uuid             TEXT UNIQUE NOT NULL,
    nombre           TEXT NOT NULL CHECK (length(trim(nombre)) > 0),
    telefono         TEXT,
    direccion        TEXT,
    limite_credito   REAL NOT NULL DEFAULT 500 CHECK (limite_credito >= 0),
    saldo_actual     REAL NOT NULL DEFAULT 0 CHECK (saldo_actual >= 0),
    activo           INTEGER NOT NULL DEFAULT 1 CHECK (activo IN (0, 1)),
    fecha_registro   DATETIME NOT NULL DEFAULT (datetime('now', 'localtime'))
);

CREATE TABLE IF NOT EXISTS ventas (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    uuid              TEXT UNIQUE NOT NULL,
    usuario_id        INTEGER NOT NULL REFERENCES usuarios(id),
    cliente_id        INTEGER REFERENCES clientes_credito(id),
    total             REAL NOT NULL CHECK (total >= 0),
    pago_recibido     REAL NOT NULL DEFAULT 0 CHECK (pago_recibido >= 0),
    cambio_entregado  REAL NOT NULL DEFAULT 0 CHECK (cambio_entregado >= 0),
    estado            TEXT NOT NULL DEFAULT 'COMPLETADA' CHECK (estado IN ('COMPLETADA', 'CANCELADA')),
    fecha_venta       DATETIME NOT NULL DEFAULT (datetime('now', 'localtime'))
);

CREATE TABLE IF NOT EXISTS detalle_pagos_venta (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    venta_id      INTEGER NOT NULL REFERENCES ventas(id),
    metodo_pago   TEXT NOT NULL CHECK (metodo_pago IN ('EFECTIVO', 'TARJETA', 'TRANSFERENCIA', 'CREDITO')),
    monto_pagado  REAL NOT NULL CHECK (monto_pagado > 0)
);

CREATE TABLE IF NOT EXISTS detalle_ventas (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    venta_id           INTEGER NOT NULL REFERENCES ventas(id),
    producto_id        INTEGER NOT NULL REFERENCES productos(id),
    lote_id            INTEGER REFERENCES lotes_inventario(id),
    cantidad           REAL NOT NULL CHECK (cantidad > 0),
    precio_unitario    REAL NOT NULL CHECK (precio_unitario >= 0),
    costo_unitario     REAL NOT NULL CHECK (costo_unitario >= 0),   -- snapshot del costo al vender
    subtotal           REAL NOT NULL CHECK (subtotal >= 0)
);

-- Cargos (compra a crédito), abonos y reversas de una cuenta de cliente.
CREATE TABLE IF NOT EXISTS transacciones_credito (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    uuid               TEXT UNIQUE NOT NULL,
    cliente_id         INTEGER NOT NULL REFERENCES clientes_credito(id),
    venta_id           INTEGER REFERENCES ventas(id),
    tipo               TEXT NOT NULL CHECK (tipo IN ('CARGO', 'ABONO', 'REVERSA')),
    monto              REAL NOT NULL CHECK (monto > 0),
    descripcion        TEXT NOT NULL,
    usuario_id         INTEGER NOT NULL REFERENCES usuarios(id),
    fecha_transaccion  DATETIME NOT NULL DEFAULT (datetime('now', 'localtime'))
);

CREATE TABLE IF NOT EXISTS movimientos_caja (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    uuid              TEXT UNIQUE NOT NULL,
    usuario_id        INTEGER NOT NULL REFERENCES usuarios(id),
    tipo_movimiento   TEXT NOT NULL CHECK (tipo_movimiento IN
                      ('RETIRO_TERMINAL', 'RETIRO_EFECTIVO', 'INGRESO_GENERAL', 'INGRESO_DEPOSITO')),
    flujo             TEXT NOT NULL CHECK (flujo IN ('ENTRADA', 'SALIDA')),
    monto             REAL NOT NULL CHECK (monto > 0),
    descripcion       TEXT NOT NULL CHECK (length(trim(descripcion)) > 0),
    fecha_movimiento  DATETIME NOT NULL DEFAULT (datetime('now', 'localtime'))
);

-- Kardex: cada cambio de existencias queda registrado con su causa.
CREATE TABLE IF NOT EXISTS movimientos_inventario (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    uuid              TEXT UNIQUE NOT NULL,
    producto_id       INTEGER NOT NULL REFERENCES productos(id),
    lote_id           INTEGER REFERENCES lotes_inventario(id),
    tipo              TEXT NOT NULL CHECK (tipo IN ('VENTA', 'COMPRA', 'CANCELACION', 'MERMA', 'AJUSTE')),
    cantidad          REAL NOT NULL CHECK (cantidad <> 0),   -- negativo = salida
    referencia        TEXT,
    usuario_id        INTEGER REFERENCES usuarios(id),
    fecha_movimiento  DATETIME NOT NULL DEFAULT (datetime('now', 'localtime'))
);

-- Outbox: cada evento de negocio se escribe en la MISMA transacción que los datos.
CREATE TABLE IF NOT EXISTS cola_sincronizacion (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    tabla_afectada  TEXT NOT NULL,
    registro_uuid   TEXT NOT NULL,
    accion          TEXT NOT NULL CHECK (accion IN ('INSERT', 'UPDATE', 'DELETE')),
    datos_json      TEXT NOT NULL,
    estado          TEXT NOT NULL DEFAULT 'PENDIENTE' CHECK (estado IN ('PENDIENTE', 'ENVIADO', 'ERROR')),
    intentos        INTEGER NOT NULL DEFAULT 0,
    ultimo_error    TEXT,
    fecha_creacion  DATETIME NOT NULL DEFAULT (datetime('now', 'localtime')),
    fecha_envio     DATETIME
);

CREATE INDEX IF NOT EXISTS idx_prod_nombre        ON productos(nombre);
CREATE INDEX IF NOT EXISTS idx_prod_proveedor     ON productos(proveedor_id, activo);
CREATE INDEX IF NOT EXISTS idx_lotes_fefo         ON lotes_inventario(producto_id, fecha_caducidad);
CREATE INDEX IF NOT EXISTS idx_pedidos_estado     ON pedidos_proveedor(estado);
CREATE INDEX IF NOT EXISTS idx_clientes_nombre    ON clientes_credito(nombre);
CREATE INDEX IF NOT EXISTS idx_trans_cliente      ON transacciones_credito(cliente_id);
CREATE INDEX IF NOT EXISTS idx_caja_fecha         ON movimientos_caja(fecha_movimiento);
CREATE INDEX IF NOT EXISTS idx_ventas_fecha       ON ventas(fecha_venta);
CREATE INDEX IF NOT EXISTS idx_detalle_ventas_prod ON detalle_ventas(producto_id);
CREATE INDEX IF NOT EXISTS idx_pagos_venta        ON detalle_pagos_venta(venta_id);
CREATE INDEX IF NOT EXISTS idx_cola_estado        ON cola_sincronizacion(estado, id);

PRAGMA user_version = 2;
