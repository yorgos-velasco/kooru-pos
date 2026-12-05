"""Reglas de negocio de Kooru.

Cada escritura corre dentro de tx() (todo o nada) y encola en cola_sincronizacion
un evento de negocio. Los eventos usan UUIDs, porque los IDs locales no son
válidos fuera de esta caja. Los movimientos de inventario van dentro del evento
padre (venta, pedido, merma) y no se encolan por separado.
"""
import json
import math
import uuid as _uuid
from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal

from .database import tx
from .seguridad import hash_pin, verificar_pin

METODOS_PAGO = ("EFECTIVO", "TARJETA", "TRANSFERENCIA", "CREDITO")
TIPOS_CAJA = {
    "RETIRO_TERMINAL": "SALIDA",
    "RETIRO_EFECTIVO": "SALIDA",
    "INGRESO_GENERAL": "ENTRADA",
    "INGRESO_DEPOSITO": "ENTRADA",
}
EPS = 1e-9
CAMPOS_PRODUCTO = {
    "codigo_barras", "clave_interna", "nombre", "departamento_id", "proveedor_id",
    "precio_compra", "precio_venta", "precio_mayoreo", "maneja_lote",
    "stock_minimo", "unidad_medida", "activo",
}
FK_PRODUCTO = {"departamento_id": "departamentos",
               "proveedor_id": "proveedores"}


class KooruError(Exception):
    def __init__(self, status: int, msg: str):
        super().__init__(msg)
        self.status = status
        self.msg = msg


# ---------- utilidades ----------

def money(x) -> float:
    return float(Decimal(str(x)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def qty(x) -> float:
    return round(float(x), 3)


def ahora() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def nuevo_uuid() -> str:
    return str(_uuid.uuid4())


def encolar(conn, tabla, registro_uuid, accion, payload):
    conn.execute(
        "INSERT INTO cola_sincronizacion (tabla_afectada, registro_uuid, accion, datos_json) "
        "VALUES (?, ?, ?, ?)",
        (tabla, registro_uuid, accion, json.dumps(
            payload, ensure_ascii=False, default=str)),
    )


def _fila(conn, sql, params, msg_404):
    fila = conn.execute(sql, params).fetchone()
    if fila is None:
        raise KooruError(404, msg_404)
    return fila


def _uuid_de(conn, tabla, id_):
    if id_ is None:
        return None
    fila = conn.execute(
        f"SELECT uuid FROM {tabla} WHERE id = ?", (id_,)).fetchone()
    return fila["uuid"] if fila else None


def _usuario(conn, usuario_id) -> str:
    """Valida al usuario activo y devuelve su UUID (atribución de cada operación)."""
    fila = _fila(conn, "SELECT uuid FROM usuarios WHERE id = ? AND activo = 1",
                 (usuario_id,), "Usuario no válido o inactivo")
    return fila["uuid"]


def _insertar(conn, tabla, datos: dict, payload: dict | None = None):
    """Inserta una fila, genera UUID y encola el evento INSERT. Devuelve (id, uuid)."""
    datos = {**datos, "uuid": nuevo_uuid()}
    cols = ", ".join(datos)
    marcas = ", ".join("?" for _ in datos)
    cur = conn.execute(
        f"INSERT INTO {tabla} ({cols}) VALUES ({marcas})", tuple(datos.values()))
    cuerpo = payload if payload is not None else datos
    encolar(conn, tabla, datos["uuid"], "INSERT",
            {"uuid": datos["uuid"], **cuerpo})
    return cur.lastrowid, datos["uuid"]


def _refs_a_uuid(conn, datos: dict, mapa: dict) -> dict:
    """Reemplaza FKs locales por UUIDs para el payload de sincronización."""
    out = dict(datos)
    for col, tabla in mapa.items():
        if col in out:
            id_ = out.pop(col)
            out[col.replace("_id", "_uuid")] = _uuid_de(conn, tabla, id_)
    return out


def _movimiento(conn, producto_id, lote_id, tipo, cantidad, referencia, usuario_id, fecha) -> str:
    mov_uuid = nuevo_uuid()
    conn.execute(
        "INSERT INTO movimientos_inventario (uuid, producto_id, lote_id, tipo, cantidad, "
        "referencia, usuario_id, fecha_movimiento) VALUES (?,?,?,?,?,?,?,?)",
        (mov_uuid, producto_id, lote_id, tipo,
         cantidad, referencia, usuario_id, fecha),
    )
    return mov_uuid


# ---------- catálogo ----------

def crear_usuario(conn, nombre: str, pin_hash: str) -> dict:
    nombre = nombre.strip()
    if not nombre:
        raise KooruError(400, "El nombre es obligatorio")
    with tx(conn):
        # El hash del PIN se guarda localmente, pero NUNCA se sincroniza a la nube
        id_, uid = _insertar(conn, "usuarios", {"nombre": nombre, "pin_hash": pin_hash},
                             payload={"nombre": nombre})
    return {"id": id_, "uuid": uid, "nombre": nombre}


def fijar_pin(conn, usuario_id: int, pin_hash: str) -> dict:
    with tx(conn):
        _usuario(conn, usuario_id)
        conn.execute("UPDATE usuarios SET pin_hash = ? WHERE id = ?",
                     (pin_hash, usuario_id))
    return {"id": usuario_id, "pin_configurado": True}


def crear_departamento(conn, nombre: str) -> dict:
    nombre = nombre.strip()
    if not nombre:
        raise KooruError(400, "El nombre es obligatorio")
    with tx(conn):
        id_, uid = _insertar(conn, "departamentos", {"nombre": nombre})
    return {"id": id_, "uuid": uid, "nombre": nombre}


def crear_proveedor(conn, datos: dict) -> dict:
    with tx(conn):
        id_, uid = _insertar(conn, "proveedores", datos)
    return {"id": id_, "uuid": uid, **datos}


def crear_producto(conn, datos: dict) -> dict:
    datos = dict(datos)
    for k in ("codigo_barras", "clave_interna"):
        if datos.get(k) is not None and not str(datos[k]).strip():
            datos[k] = None
    if datos.get("codigo_barras") is None and datos.get("clave_interna") is None:
        raise KooruError(400, "Se requiere código de barras o clave interna")
    datos["maneja_lote"] = int(datos.get("maneja_lote", True))
    # el stock entra por recepción de pedidos o ajustes
    datos["stock_actual"] = 0.0
    datos["fecha_actualizacion"] = ahora()
    with tx(conn):
        payload = _refs_a_uuid(conn, datos, FK_PRODUCTO)
        id_, uid = _insertar(conn, "productos", datos, payload)
    return {"id": id_, "uuid": uid, **datos}


def actualizar_producto(conn, producto_id: int, cambios: dict) -> dict:
    cambios = {k: v for k, v in cambios.items() if k in CAMPOS_PRODUCTO}
    if not cambios:
        raise KooruError(400, "No hay campos válidos para actualizar")
    if "maneja_lote" in cambios:
        cambios["maneja_lote"] = int(cambios["maneja_lote"])
    cambios["fecha_actualizacion"] = ahora()
    with tx(conn):
        prod = _fila(conn, "SELECT uuid FROM productos WHERE id = ?", (producto_id,),
                     "Producto no encontrado")
        sets = ", ".join(f"{k} = ?" for k in cambios)
        conn.execute(
            f"UPDATE productos SET {sets} WHERE id = ?", (*cambios.values(), producto_id))
        payload = _refs_a_uuid(conn, cambios, FK_PRODUCTO)
        encolar(conn, "productos", prod["uuid"], "UPDATE", {
                "uuid": prod["uuid"], **payload})
    return dict(conn.execute("SELECT * FROM productos WHERE id = ?", (producto_id,)).fetchone())


def buscar_producto(conn, codigo: str):
    """Búsqueda exacta por código de barras o clave interna (usada por el POS)."""
    codigo = codigo.strip()
    fila = conn.execute(
        "SELECT * FROM productos WHERE (codigo_barras = ? OR clave_interna = ?) AND activo = 1",
        (codigo, codigo),
    ).fetchone()
    if fila is None:
        raise KooruError(404, f"Producto '{codigo}' no encontrado o inactivo")
    return fila


def buscar_productos(conn, q: str = "", incluir_inactivos: bool = False, limite: int = 50):
    q = q.strip()
    sql = """SELECT p.*, d.nombre AS departamento FROM productos p
             LEFT JOIN departamentos d ON d.id = p.departamento_id
             WHERE (p.nombre LIKE ? OR p.codigo_barras = ? OR p.clave_interna = ?)"""
    if not incluir_inactivos:
        sql += " AND p.activo = 1"
    sql += " ORDER BY p.nombre LIMIT ?"
    return [dict(r) for r in conn.execute(sql, (f"%{q}%", q, q, limite))]


# ---------- inventario ----------

def _asignar_lotes(conn, producto, cantidad: float, consumo_lote: dict):
    """PEPS/FEFO: consume primero el lote que caduca antes.

    Devuelve [(lote_id, lote_uuid, cantidad_tomada), ...]. Para productos sin
    lotes devuelve una sola entrada con lote None.
    """
    if not producto["maneja_lote"]:
        return [(None, None, cantidad)]
    lotes = conn.execute(
        """SELECT id, uuid, stock_actual FROM lotes_inventario
           WHERE producto_id = ? AND stock_actual > ?
           ORDER BY fecha_caducidad ASC, fecha_ingreso ASC, id ASC""",
        (producto["id"], EPS),
    ).fetchall()
    asignacion, restante = [], cantidad
    for lote in lotes:
        disponible = qty(lote["stock_actual"] -
                         consumo_lote.get(lote["id"], 0.0))
        if disponible <= EPS:
            continue
        tomar = qty(min(disponible, restante))
        asignacion.append((lote["id"], lote["uuid"], tomar))
        restante = qty(restante - tomar)
        if restante <= EPS:
            break
    if restante > EPS:
        raise KooruError(
            409, f"Stock insuficiente en lotes de '{producto['nombre']}'")
    return asignacion


def registrar_merma(conn, producto_id: int, cantidad: float, usuario_id: int, motivo: str) -> dict:
    """Baja de mercancía (caducidad, daño, robo). Consume lotes en orden PEPS."""
    motivo = motivo.strip()
    if cantidad <= 0 or not motivo:
        raise KooruError(400, "Cantidad y motivo son obligatorios")
    cantidad = qty(cantidad)
    with tx(conn):
        usuario_uuid = _usuario(conn, usuario_id)
        prod = _fila(conn, "SELECT * FROM productos WHERE id = ?", (producto_id,),
                     "Producto no encontrado")
        if prod["stock_actual"] < cantidad - EPS:
            raise KooruError(
                409, f"Stock insuficiente (disponible: {prod['stock_actual']})")
        fecha = ahora()
        for lote_id, lote_uuid, tomar in _asignar_lotes(conn, prod, cantidad, {}):
            if lote_id is not None:
                conn.execute("UPDATE lotes_inventario SET stock_actual = stock_actual - ? WHERE id = ?",
                             (tomar, lote_id))
            mov_uuid = _movimiento(
                conn, prod["id"], lote_id, "MERMA", -tomar, motivo, usuario_id, fecha)
            encolar(conn, "movimientos_inventario", mov_uuid, "INSERT", {
                "uuid": mov_uuid, "producto_uuid": prod["uuid"], "lote_uuid": lote_uuid,
                "tipo": "MERMA", "cantidad": -tomar, "motivo": motivo,
                "usuario_uuid": usuario_uuid, "fecha_movimiento": fecha,
            })
        conn.execute("UPDATE productos SET stock_actual = stock_actual - ?, fecha_actualizacion = ? "
                     "WHERE id = ?", (cantidad, fecha, prod["id"]))
    return {"producto_id": producto_id, "cantidad": cantidad}


def lotes_por_caducar(conn, dias: int = 30):
    return [dict(r) for r in conn.execute(
        """SELECT l.id, l.numero_lote, l.fecha_caducidad, l.stock_actual, p.nombre, p.codigo_barras
           FROM lotes_inventario l JOIN productos p ON p.id = l.producto_id
           WHERE l.stock_actual > ? AND l.fecha_caducidad <= date('now', 'localtime', ?)
           ORDER BY l.fecha_caducidad""",
        (EPS, f"+{dias} days"),
    )]


# ---------- ventas ----------

# ---------- promociones y precios ----------

TIPOS_PROMO = {
    "NXM": "Lleva N, paga M (ej. 2x1, 3x2)",
    "DESC_PCT": "Descuento en % sobre un producto",
    "MAYOREO": "Precio especial al comprar N o más piezas",
    "SEGUNDO_PCT": "Segunda pieza con descuento (ej. 2da al 50%)",
    "CARRITO_PCT": "Descuento en la venta si el total supera un monto",
}


def _aplicar_promo(pr, precio: float, cant: float):
    """Devuelve el subtotal con la promoción de producto, o None si no aplica."""
    t = pr["tipo"]
    n = pr["cant_compra"] or 0
    pct = (pr["porcentaje"] or 0) / 100.0
    if t == "NXM" and n > 0:
        pagadas = (cant // n) * (pr["cant_pago"] or 0) + (cant % n)
        return precio * pagadas
    if t == "DESC_PCT":
        return precio * cant * (1 - pct)
    if t == "MAYOREO" and n > 0 and cant >= n:
        return (pr["precio"] or precio) * cant
    if t == "SEGUNDO_PCT":
        pares = int(cant // 2)
        return precio * (cant - pares * pct)
    return None


def calcular_venta(conn, items: list) -> dict:
    """Calcula precios y promociones sin escribir nada. Lo usan el carrito y el cobro."""
    lineas = []
    for it in items:
        prod = buscar_producto(conn, it["codigo"])
        cant = qty(it["cantidad"])
        precio = money(prod["precio_venta"])
        mejor, nombre = money(precio * cant), None
        promos = conn.execute(
            "SELECT * FROM promociones WHERE activa = 1 AND producto_id = ? AND tipo <> 'CARRITO_PCT' "
            "AND (fecha_inicio IS NULL OR fecha_inicio <= date('now', 'localtime')) "
            "AND (fecha_fin IS NULL OR fecha_fin >= date('now', 'localtime'))",
            (prod["id"],)).fetchall()
        for pr in promos:
            sub = _aplicar_promo(pr, precio, cant)
            if sub is not None and money(sub) < mejor:
                mejor, nombre = money(sub), pr["nombre"]
        lineas.append({"prod": prod, "codigo": it["codigo"], "nombre": prod["nombre"],
                       "cantidad": cant, "precio": precio, "subtotal": mejor, "promocion": nombre})
    subtotal = money(sum(l["subtotal"] for l in lineas))
    descuento, promo_carrito = 0.0, None
    for pr in conn.execute("SELECT * FROM promociones WHERE activa = 1 AND tipo = 'CARRITO_PCT' "
                           "AND (fecha_inicio IS NULL OR fecha_inicio <= date('now', 'localtime')) "
                           "AND (fecha_fin IS NULL OR fecha_fin >= date('now', 'localtime')) "
                           "ORDER BY porcentaje DESC"):
        if subtotal + EPS >= (pr["monto_minimo"] or 0):
            descuento = money(subtotal * (pr["porcentaje"] or 0) / 100.0)
            promo_carrito = pr["nombre"]
            break
    return {"lineas": lineas, "subtotal": subtotal, "descuento": descuento,
            "promocion_carrito": promo_carrito, "total": money(subtotal - descuento)}


def crear_venta(conn, usuario_id: int, items: list, pagos: list, cliente_id=None) -> dict:
    if not items:
        raise KooruError(400, "La venta no tiene productos")
    if not pagos:
        raise KooruError(400, "Falta registrar el pago")

    importes = {m: 0.0 for m in METODOS_PAGO}
    for p in pagos:
        importes[p["metodo"]] += float(p["monto"])
    importes = {m: money(v) for m, v in importes.items()}
    pagado = money(sum(importes.values()))
    efectivo, credito = importes["EFECTIVO"], importes["CREDITO"]

    with tx(conn):
        usuario_uuid = _usuario(conn, usuario_id)
        calc = calcular_venta(conn, items)

        lineas, consumo_prod, consumo_lote = [], {}, {}
        for L in calc["lineas"]:
            prod, cant = L["prod"], L["cantidad"]
            usado = consumo_prod.get(prod["id"], 0.0)
            if prod["stock_actual"] - usado < cant - EPS:
                disponible = qty(prod["stock_actual"] - usado)
                raise KooruError(409, f"Stock insuficiente de '{prod['nombre']}' "
                                      f"(disponible: {disponible})")
            consumo_prod[prod["id"]] = qty(usado + cant)
            S = L["subtotal"]
            restante_S = S
            asign = _asignar_lotes(conn, prod, cant, consumo_lote)
            for idx, (lote_id, lote_uuid, tomar) in enumerate(asign):
                if lote_id is not None:
                    consumo_lote[lote_id] = qty(consumo_lote.get(lote_id, 0.0) + tomar)
                if idx == len(asign) - 1:
                    sub = money(restante_S)
                else:
                    sub = money(S * tomar / cant)
                    restante_S = money(restante_S - sub)
                lineas.append({
                    "producto_id": prod["id"], "producto_uuid": prod["uuid"],
                    "lote_id": lote_id, "lote_uuid": lote_uuid, "cantidad": tomar,
                    "precio": money(S / cant), "costo": money(prod["precio_compra"]),
                    "subtotal": sub, "promocion": L["promocion"],
                })

        total, descuento, promo_carrito = calc["total"], calc["descuento"], calc["promocion_carrito"]
        if pagado + EPS < total:
            raise KooruError(400, f"Pago insuficiente: faltan {money(total - pagado)}")
        cambio = money(pagado - total)
        if cambio > efectivo + EPS:
            raise KooruError(400, "El cambio sólo puede entregarse en efectivo")
        if credito > EPS and cambio > EPS:
            raise KooruError(400, "No se da cambio en una venta con pago a crédito")

        cliente = None
        if cliente_id is not None:
            cliente = _fila(conn, "SELECT * FROM clientes_credito WHERE id = ? AND activo = 1",
                            (cliente_id,), "Cliente no encontrado")
        nuevo_saldo = None
        if credito > EPS:
            if cliente is None:
                raise KooruError(400, "El pago a crédito requiere un cliente")
            nuevo_saldo = money(cliente["saldo_actual"] + credito)
            if nuevo_saldo > cliente["limite_credito"] + EPS:
                disponible = money(cliente["limite_credito"] - cliente["saldo_actual"])
                raise KooruError(409, f"Excede el límite de crédito (disponible: {disponible})")

        venta_uuid, fecha = nuevo_uuid(), ahora()
        cur = conn.execute(
            "INSERT INTO ventas (uuid, usuario_id, cliente_id, total, pago_recibido, "
            "cambio_entregado, fecha_venta, descuento, promocion) VALUES (?,?,?,?,?,?,?,?,?)",
            (venta_uuid, usuario_id, cliente_id, total, pagado, cambio, fecha, descuento, promo_carrito))
        venta_id = cur.lastrowid

        for l in lineas:
            conn.execute(
                "INSERT INTO detalle_ventas (venta_id, producto_id, lote_id, cantidad, "
                "precio_unitario, costo_unitario, subtotal, promocion) VALUES (?,?,?,?,?,?,?,?)",
                (venta_id, l["producto_id"], l["lote_id"], l["cantidad"],
                 l["precio"], l["costo"], l["subtotal"], l["promocion"]))
            if l["lote_id"] is not None:
                conn.execute("UPDATE lotes_inventario SET stock_actual = stock_actual - ? WHERE id = ?",
                             (l["cantidad"], l["lote_id"]))
            _movimiento(conn, l["producto_id"], l["lote_id"], "VENTA", -l["cantidad"],
                        f"venta {venta_uuid}", usuario_id, fecha)
        for prod_id, cant in consumo_prod.items():
            conn.execute("UPDATE productos SET stock_actual = stock_actual - ?, ultima_venta = ? "
                         "WHERE id = ?", (cant, fecha, prod_id))

        pagos_guardados = []
        for metodo in METODOS_PAGO:
            if importes[metodo] > EPS:
                conn.execute("INSERT INTO detalle_pagos_venta (venta_id, metodo_pago, monto_pagado) "
                             "VALUES (?,?,?)", (venta_id, metodo, importes[metodo]))
                pagos_guardados.append({"metodo": metodo, "monto": importes[metodo]})

        if credito > EPS:
            conn.execute("UPDATE clientes_credito SET saldo_actual = ? WHERE id = ?",
                         (nuevo_saldo, cliente["id"]))
            _movimiento_credito(conn, cliente, "CARGO", credito,
                                f"Compra a crédito (venta {venta_uuid[:8]})",
                                usuario_id, venta_id, venta_uuid)
            encolar(conn, "clientes_credito", cliente["uuid"], "UPDATE",
                    {"uuid": cliente["uuid"], "saldo_actual": nuevo_saldo})

        encolar(conn, "ventas", venta_uuid, "INSERT", {
            "uuid": venta_uuid, "usuario_uuid": usuario_uuid,
            "cliente_uuid": cliente["uuid"] if cliente else None,
            "total": total, "pago_recibido": pagado, "cambio_entregado": cambio,
            "estado": "COMPLETADA", "fecha_venta": fecha,
            "descuento": descuento, "promocion": promo_carrito,
            "pagos": pagos_guardados,
            "detalles": [{
                "producto_uuid": l["producto_uuid"], "lote_uuid": l["lote_uuid"],
                "cantidad": l["cantidad"], "precio_unitario": l["precio"],
                "costo_unitario": l["costo"], "subtotal": l["subtotal"],
                "promocion": l["promocion"],
            } for l in lineas],
        })

    return {"id": venta_id, "uuid": venta_uuid, "total": total, "descuento": descuento,
            "promocion": promo_carrito, "pago_recibido": pagado, "cambio": cambio,
            "fecha_venta": fecha, "lineas": len(lineas)}


def cancelar_venta(conn, venta_id: int, usuario_id: int) -> dict:
    """Reversa stock, lotes y cargos a crédito.

    La devolución de efectivo NO es automática: el cajero la registra aparte
    como RETIRO_EFECTIVO, para que quede trazable en caja.
    """
    with tx(conn):
        usuario_uuid = _usuario(conn, usuario_id)
        v = _fila(conn, "SELECT * FROM ventas WHERE id = ?",
                  (venta_id,), "Venta no encontrada")
        if v["estado"] == "CANCELADA":
            raise KooruError(409, "La venta ya está cancelada")
        fecha = ahora()

        detalles = conn.execute(
            "SELECT d.*, p.uuid AS producto_uuid FROM detalle_ventas d "
            "JOIN productos p ON p.id = d.producto_id WHERE d.venta_id = ?", (
                venta_id,)
        ).fetchall()
        for d in detalles:
            conn.execute("UPDATE productos SET stock_actual = stock_actual + ? WHERE id = ?",
                         (d["cantidad"], d["producto_id"]))
            if d["lote_id"] is not None:
                conn.execute("UPDATE lotes_inventario SET stock_actual = stock_actual + ? WHERE id = ?",
                             (d["cantidad"], d["lote_id"]))
            _movimiento(conn, d["producto_id"], d["lote_id"], "CANCELACION", d["cantidad"],
                        f"cancelación venta {v['uuid']}", usuario_id, fecha)

        credito = conn.execute(
            "SELECT COALESCE(SUM(monto), 0) AS c FROM transacciones_credito "
            "WHERE venta_id = ? AND tipo = 'CARGO'", (venta_id,)
        ).fetchone()["c"]
        if credito > EPS:
            cli = _fila(conn, "SELECT * FROM clientes_credito WHERE id = ?", (v["cliente_id"],),
                        "Cliente no encontrado")
            nuevo = money(max(0.0, cli["saldo_actual"] - credito))
            conn.execute(
                "UPDATE clientes_credito SET saldo_actual = ? WHERE id = ?", (nuevo, cli["id"]))
            _movimiento_credito(conn, cli, "REVERSA", credito,
                                f"Cancelación de venta {v['uuid'][:8]}", usuario_id, venta_id, v["uuid"])
            encolar(conn, "clientes_credito", cli["uuid"], "UPDATE",
                    {"uuid": cli["uuid"], "saldo_actual": nuevo})

        conn.execute(
            "UPDATE ventas SET estado = 'CANCELADA' WHERE id = ?", (venta_id,))
        encolar(conn, "ventas", v["uuid"], "UPDATE", {
            "uuid": v["uuid"], "estado": "CANCELADA",
            "cancelada_por_uuid": usuario_uuid, "fecha_cancelacion": fecha,
        })
    return {"id": venta_id, "estado": "CANCELADA", "credito_revertido": money(credito)}


# ---------- créditos (fiados) ----------

def _movimiento_credito(conn, cliente, tipo, monto, descripcion, usuario_id, venta_id=None,
                        venta_uuid=None):
    fecha = ahora()
    monto = money(monto)
    _insertar(
        conn, "transacciones_credito",
        {"cliente_id": cliente["id"], "venta_id": venta_id, "tipo": tipo, "monto": monto,
         "descripcion": descripcion, "usuario_id": usuario_id, "fecha_transaccion": fecha},
        payload={"cliente_uuid": cliente["uuid"], "venta_uuid": venta_uuid,
                 "usuario_uuid": _uuid_de(conn, "usuarios", usuario_id), "tipo": tipo,
                 "monto": monto, "descripcion": descripcion, "fecha_transaccion": fecha},
    )


def crear_cliente(conn, nombre: str, telefono=None, direccion=None, limite_credito=500.0) -> dict:
    """Registro exprés: sólo el nombre es obligatorio."""
    nombre = nombre.strip()
    if not nombre:
        raise KooruError(400, "El nombre es obligatorio")
    datos = {"nombre": nombre, "telefono": telefono, "direccion": direccion,
             "limite_credito": money(limite_credito), "saldo_actual": 0.0}
    with tx(conn):
        id_, uid = _insertar(conn, "clientes_credito", datos)
    return {"id": id_, "uuid": uid, **datos}


def registrar_abono(conn, cliente_id: int, monto: float, usuario_id: int) -> dict:
    monto = money(monto)
    if monto <= 0:
        raise KooruError(400, "El monto debe ser mayor a cero")
    with tx(conn):
        _usuario(conn, usuario_id)
        cli = _fila(conn, "SELECT * FROM clientes_credito WHERE id = ?", (cliente_id,),
                    "Cliente no encontrado")
        if monto > cli["saldo_actual"] + EPS:
            raise KooruError(
                400, f"El abono ({monto}) supera el saldo ({cli['saldo_actual']})")
        nuevo = money(cli["saldo_actual"] - monto)
        conn.execute(
            "UPDATE clientes_credito SET saldo_actual = ? WHERE id = ?", (nuevo, cliente_id))
        _movimiento_credito(conn, cli, "ABONO", monto,
                            "Abono a cuenta", usuario_id)
        encolar(conn, "clientes_credito", cli["uuid"], "UPDATE",
                {"uuid": cli["uuid"], "saldo_actual": nuevo})
    return {"cliente_id": cliente_id, "saldo_actual": nuevo}


def estado_cuenta(conn, cliente_id: int, limite: int = 50) -> dict:
    cli = _fila(conn, "SELECT * FROM clientes_credito WHERE id = ?", (cliente_id,),
                "Cliente no encontrado")
    movs = conn.execute(
        "SELECT tipo, monto, descripcion, venta_id, fecha_transaccion FROM transacciones_credito "
        "WHERE cliente_id = ? ORDER BY id DESC LIMIT ?", (cliente_id, limite),
    ).fetchall()
    return {
        "cliente": dict(cli),
        "disponible": money(cli["limite_credito"] - cli["saldo_actual"]),
        "movimientos": [dict(m) for m in movs],
    }


# ---------- caja ----------

def registrar_movimiento_caja(conn, usuario_id: int, tipo: str, monto: float, descripcion: str) -> dict:
    if tipo not in TIPOS_CAJA:
        raise KooruError(400, f"Tipo de movimiento inválido: {tipo}")
    descripcion = descripcion.strip()
    if monto <= 0 or not descripcion:
        raise KooruError(400, "Monto y descripción son obligatorios")
    monto, flujo, fecha = money(monto), TIPOS_CAJA[tipo], ahora()
    with tx(conn):
        usuario_uuid = _usuario(conn, usuario_id)
        id_, uid = _insertar(
            conn, "movimientos_caja",
            {"usuario_id": usuario_id, "tipo_movimiento": tipo, "flujo": flujo, "monto": monto,
             "descripcion": descripcion, "fecha_movimiento": fecha},
            payload={"usuario_uuid": usuario_uuid, "tipo_movimiento": tipo, "flujo": flujo,
                     "monto": monto, "descripcion": descripcion, "fecha_movimiento": fecha},
        )
    return {"id": id_, "uuid": uid, "tipo": tipo, "flujo": flujo, "monto": monto}


def resumen_caja(conn, desde: str, hasta: str) -> dict:
    rango = (desde, hasta)
    cobrado = conn.execute(
        """SELECT COALESCE(SUM(p.monto_pagado), 0) AS c FROM detalle_pagos_venta p
           JOIN ventas v ON v.id = p.venta_id
           WHERE p.metodo_pago = 'EFECTIVO' AND v.estado = 'COMPLETADA'
             AND date(v.fecha_venta) BETWEEN ? AND ?""", rango).fetchone()["c"]
    cambios = conn.execute(
        """SELECT COALESCE(SUM(cambio_entregado), 0) AS c FROM ventas
           WHERE estado = 'COMPLETADA' AND date(fecha_venta) BETWEEN ? AND ?""", rango
    ).fetchone()["c"]
    movs = conn.execute(
        """SELECT flujo, tipo_movimiento, COUNT(*) AS operaciones, COALESCE(SUM(monto), 0) AS total
           FROM movimientos_caja WHERE date(fecha_movimiento) BETWEEN ? AND ?
           GROUP BY flujo, tipo_movimiento""", rango).fetchall()
    entradas = sum(m["total"] for m in movs if m["flujo"] == "ENTRADA")
    salidas = sum(m["total"] for m in movs if m["flujo"] == "SALIDA")
    ventas_efectivo = money(cobrado - cambios)
    return {
        "ventas_efectivo_neto": ventas_efectivo,
        "entradas": money(entradas),
        "salidas": money(salidas),
        "efectivo_esperado": money(ventas_efectivo + entradas - salidas),
        "detalle": [dict(m) for m in movs],
    }


# ---------- proveedores y pedidos ----------

def sugerir_pedido(conn, proveedor_id: int, dias_cobertura: int = 14, ventana_dias: int = 30) -> dict:
    """Sugiere reposición de productos del proveedor con stock en mínimo o menos.

    Cantidad = demanda diaria (ventas de la ventana) × días de cobertura + stock mínimo − stock actual.
    """
    _fila(conn, "SELECT id FROM proveedores WHERE id = ?",
          (proveedor_id,), "Proveedor no encontrado")
    filas = conn.execute(
        """SELECT p.id, p.nombre, p.codigo_barras, p.clave_interna, p.stock_actual,
                  p.stock_minimo, p.precio_compra,
                  COALESCE((SELECT SUM(d.cantidad) FROM detalle_ventas d
                            JOIN ventas v ON v.id = d.venta_id
                            WHERE d.producto_id = p.id AND v.estado = 'COMPLETADA'
                              AND v.fecha_venta >= datetime('now', 'localtime', ?)), 0) AS vendido
           FROM productos p
           WHERE p.proveedor_id = ? AND p.activo = 1 AND p.stock_actual <= p.stock_minimo""",
        (f"-{ventana_dias} days", proveedor_id),
    ).fetchall()
    items = []
    for f in filas:
        demanda_diaria = f["vendido"] / ventana_dias
        objetivo = demanda_diaria * dias_cobertura + f["stock_minimo"]
        sugerida = max(1, math.ceil(objetivo - f["stock_actual"] - EPS))
        items.append({
            "producto_id": f["id"], "nombre": f["nombre"],
            "codigo": f["codigo_barras"] or f["clave_interna"],
            "stock_actual": f["stock_actual"], "stock_minimo": f["stock_minimo"],
            "vendido_periodo": qty(f["vendido"]), "cantidad_sugerida": sugerida,
            "precio_compra": money(f["precio_compra"]),
            "costo_estimado": money(sugerida * f["precio_compra"]),
        })
    items.sort(key=lambda i: (-i["vendido_periodo"], i["stock_actual"]))
    return {"proveedor_id": proveedor_id, "ventana_dias": ventana_dias,
            "dias_cobertura": dias_cobertura, "items": items,
            "costo_estimado": money(sum(i["costo_estimado"] for i in items))}


def crear_pedido(conn, proveedor_id: int, items: list, estado: str = "PENDIENTE") -> dict:
    if not items:
        raise KooruError(400, "El pedido no tiene productos")
    with tx(conn):
        prov = _fila(conn, "SELECT uuid FROM proveedores WHERE id = ?", (proveedor_id,),
                     "Proveedor no encontrado")
        ped_uuid = nuevo_uuid()
        cur = conn.execute(
            "INSERT INTO pedidos_proveedor (uuid, proveedor_id, estado, costo_estimado) "
            "VALUES (?,?,?,0)", (ped_uuid, proveedor_id, estado))
        pedido_id, costo, lineas = cur.lastrowid, 0.0, []
        for it in items:
            p = _fila(conn, "SELECT id, uuid, precio_compra FROM productos WHERE id = ? AND activo = 1",
                      (it["producto_id"],), f"Producto {it['producto_id']} no existe o está inactivo")
            pedida = qty(it["cantidad_pedida"])
            sugerida = qty(it.get("cantidad_sugerida") or pedida)
            pc = money(p["precio_compra"])
            costo = money(costo + pc * pedida)
            det_id = conn.execute(
                "INSERT INTO detalle_pedidos (pedido_id, producto_id, cantidad_sugerida, cantidad_pedida, "
                "precio_compra_referencia) VALUES (?,?,?,?,?)",
                (pedido_id, p["id"], sugerida, pedida, pc)).lastrowid
            lineas.append({"detalle_id": det_id, "producto_id": p["id"], "cantidad_pedida": pedida,
                           "producto_uuid": p["uuid"], "cantidad_sugerida": sugerida,
                           "precio_compra_referencia": pc})
        conn.execute(
            "UPDATE pedidos_proveedor SET costo_estimado = ? WHERE id = ?", (costo, pedido_id))
        encolar(conn, "pedidos_proveedor", ped_uuid, "INSERT", {
            "uuid": ped_uuid, "proveedor_uuid": prov["uuid"], "estado": estado,
            "costo_estimado": costo,
            "detalles": [{k: v for k, v in l.items() if k not in ("detalle_id", "producto_id")}
                         for l in lineas],
        })
    return {"id": pedido_id, "uuid": ped_uuid, "estado": estado,
            "costo_estimado": costo, "detalles": lineas}


def recibir_pedido(conn, pedido_id, usuario_id, recepciones, costo_pagado=None, quitar=()):
    """Recibe mercancía de un pedido.

    - Cada recepción puede traer su costo unitario real; si viene, se actualiza el costo de compra del producto.
    - costo_pagado: lo que realmente se pagó por el pedido. Si no se indica, se calcula.
    - quitar: líneas que no llegaron; se eliminan del pedido.
    """
    with tx(conn):
        usuario_uuid = _usuario(conn, usuario_id)
        ped = _fila(conn, "SELECT * FROM pedidos_proveedor WHERE id = ?", (pedido_id,),
                    "Pedido no encontrado")
        if ped["estado"] in ("RECIBIDO", "CANCELADO"):
            raise KooruError(409, f"El pedido ya está {ped['estado']}")
        fecha = ahora()
        eventos, subtotal = [], 0.0
        for r in recepciones:
            det = _fila(conn,
                        """SELECT d.id, d.producto_id, d.precio_compra_referencia,
                                  p.uuid AS producto_uuid, p.nombre, p.maneja_lote
                           FROM detalle_pedidos d JOIN productos p ON p.id = d.producto_id
                           WHERE d.id = ? AND d.pedido_id = ?""",
                        (r["detalle_id"], pedido_id), "Línea de pedido no válida")
            cant = qty(r["cantidad_recibida"])
            if cant <= 0:
                raise KooruError(
                    400, "La cantidad recibida debe ser mayor a cero")
            hay_costo_real = r.get("costo_unitario") is not None
            costo = money(r["costo_unitario"]) if hay_costo_real else money(
                det["precio_compra_referencia"])
            subtotal = money(subtotal + cant * costo)

            lote_id = lote_uuid = numero = caduca = None
            if det["maneja_lote"]:
                if not r.get("numero_lote") or not r.get("fecha_caducidad"):
                    raise KooruError(
                        400, f"'{det['nombre']}' requiere número de lote y fecha de caducidad")
                numero, caduca = r["numero_lote"].strip(), str(
                    r["fecha_caducidad"])
                lote_id, lote_uuid = _lote_entrada(conn, det["producto_id"], det["producto_uuid"],
                                                   numero, caduca, cant, fecha)
            if hay_costo_real:
                conn.execute(
                    "UPDATE productos SET precio_compra = ? WHERE id = ?", (costo, det["producto_id"]))
                encolar(conn, "productos", det["producto_uuid"], "UPDATE",
                        {"uuid": det["producto_uuid"], "precio_compra": costo, "fecha_actualizacion": fecha})
            conn.execute("UPDATE productos SET stock_actual = stock_actual + ?, fecha_actualizacion = ? WHERE id = ?",
                         (cant, fecha, det["producto_id"]))
            conn.execute("UPDATE detalle_pedidos SET cantidad_recibida = cantidad_recibida + ?, "
                         "precio_compra_referencia = ? WHERE id = ?", (cant, costo, det["id"]))
            _movimiento(conn, det["producto_id"], lote_id, "COMPRA", cant,
                        f"pedido {ped['uuid']}", usuario_id, fecha)
            eventos.append({"producto_uuid": det["producto_uuid"], "lote_uuid": lote_uuid,
                            "numero_lote": numero, "fecha_caducidad": caduca,
                            "cantidad_recibida": cant, "costo_unitario": costo})

        if not eventos:
            raise KooruError(400, "Debes recibir al menos un producto")

        for det_id in quitar:
            det = _fila(conn, "SELECT id, cantidad_recibida FROM detalle_pedidos WHERE id = ? AND pedido_id = ?",
                        (det_id, pedido_id), "Línea de pedido no válida")
            if det["cantidad_recibida"] > 0:
                raise KooruError(
                    409, "No se puede quitar una línea que ya fue recibida")
            conn.execute("DELETE FROM detalle_pedidos WHERE id = ?", (det_id,))

        total = money(costo_pagado) if costo_pagado is not None else subtotal
        conn.execute("UPDATE pedidos_proveedor SET estado = 'RECIBIDO', fecha_recepcion = ?, "
                     "costo_pagado = ?, costo_estimado = ? WHERE id = ?", (fecha, total, total, pedido_id))
        encolar(conn, "pedidos_proveedor", ped["uuid"], "UPDATE", {
            "uuid": ped["uuid"], "estado": "RECIBIDO", "fecha_recepcion": fecha,
            "costo_estimado": total, "costo_pagado": total,
            "recibido_por_uuid": usuario_uuid, "recepciones": eventos,
        })
    return {"id": pedido_id, "estado": "RECIBIDO", "lineas_recibidas": len(eventos),
            "costo_pagado": total, "subtotal_calculado": subtotal}

# ---------- reportes ----------


def dashboard(conn, desde: str, hasta: str) -> dict:
    rango = (desde, hasta)
    filtro = "v.estado = 'COMPLETADA' AND date(v.fecha_venta) BETWEEN ? AND ?"
    tot = conn.execute(
        f"SELECT COUNT(*) AS tickets, COALESCE(SUM(v.total), 0) AS ventas FROM ventas v WHERE {filtro}",
        rango).fetchone()
    costo = conn.execute(
        f"""SELECT COALESCE(SUM(d.cantidad * d.costo_unitario), 0) AS costo FROM detalle_ventas d
            JOIN ventas v ON v.id = d.venta_id WHERE {filtro}""", rango).fetchone()["costo"]
    por_dia = conn.execute(
        f"""SELECT date(v.fecha_venta) AS dia, COUNT(*) AS tickets, SUM(v.total) AS ventas
            FROM ventas v WHERE {filtro} GROUP BY dia ORDER BY dia""", rango).fetchall()
    top = conn.execute(
        f"""SELECT p.nombre, SUM(d.cantidad) AS unidades, SUM(d.subtotal) AS importe,
                   SUM(d.subtotal - d.cantidad * d.costo_unitario) AS ganancia
            FROM detalle_ventas d JOIN ventas v ON v.id = d.venta_id
            JOIN productos p ON p.id = d.producto_id
            WHERE {filtro} GROUP BY p.id ORDER BY unidades DESC LIMIT 10""", rango).fetchall()
    inversion = conn.execute(
        """SELECT COALESCE(SUM(dp.cantidad_recibida * dp.precio_compra_referencia), 0) AS inv
           FROM detalle_pedidos dp JOIN pedidos_proveedor pp ON pp.id = dp.pedido_id
           WHERE pp.estado = 'RECIBIDO' AND date(pp.fecha_recepcion) BETWEEN ? AND ?""",
        rango).fetchone()["inv"]
    ventas, costo = money(tot["ventas"]), money(costo)
    ganancia = money(ventas - costo)
    return {
        "tickets": tot["tickets"], "ventas": ventas, "costo_ventas": costo,
        "ganancia_bruta": ganancia,
        "margen_pct": round(ganancia / ventas * 100, 2) if ventas else 0.0,
        "inversion_compras": money(inversion),
        "por_dia": [dict(r) for r in por_dia],
        "top_productos": [dict(r) for r in top],
    }


# ---------- sincronización ----------

def estado_cola(conn) -> dict:
    fila = conn.execute(
        "SELECT SUM(estado != 'ENVIADO') AS pendientes, "
        "SUM(estado = 'ERROR') AS con_error FROM cola_sincronizacion").fetchone()
    return {"pendientes": fila["pendientes"] or 0, "con_error": fila["con_error"] or 0}


def procesar_cola(conn, enviar, lote: int = 50) -> dict:
    """Envía eventos en orden de creación. Se detiene al primer fallo para no romper la causalidad.

    `enviar(registro)` debe ser idempotente por `uuid` (si el envío se hizo pero no se marcó,
    se reenviará).
    """
    filas = conn.execute(
        "SELECT * FROM cola_sincronizacion WHERE estado IN ('PENDIENTE', 'ERROR') "
        "ORDER BY id LIMIT ?", (lote,)).fetchall()
    enviados = 0
    for f in filas:
        try:
            enviar({"id": f["id"], "tabla": f["tabla_afectada"], "accion": f["accion"],
                    "uuid": f["registro_uuid"], "datos": json.loads(f["datos_json"])})
        except Exception as exc:  # noqa: BLE001 - cualquier fallo de red o nube
            conn.execute("UPDATE cola_sincronizacion SET estado = 'ERROR', intentos = intentos + 1, "
                         "ultimo_error = ? WHERE id = ?", (str(exc)[:500], f["id"]))
            return {"enviados": enviados, "error": str(exc)}
        conn.execute("UPDATE cola_sincronizacion SET estado = 'ENVIADO', fecha_envio = ? WHERE id = ?",
                     (ahora(), f["id"]))
        enviados += 1
    return {"enviados": enviados, "error": None}


def _lote_entrada(conn, producto_id, producto_uuid, numero, caduca, cant, fecha):
    """Crea el lote o suma stock si ya existe (mismo número y misma caducidad)."""
    existente = conn.execute(
        "SELECT id, uuid, fecha_caducidad FROM lotes_inventario WHERE producto_id = ? AND numero_lote = ?",
        (producto_id, numero)).fetchone()
    if existente:
        if existente["fecha_caducidad"] != caduca:
            raise KooruError(
                409, f"El lote {numero} ya existe con otra fecha de caducidad")
        conn.execute("UPDATE lotes_inventario SET stock_actual = stock_actual + ? WHERE id = ?",
                     (cant, existente["id"]))
        return existente["id"], existente["uuid"]
    return _insertar(
        conn, "lotes_inventario",
        {"producto_id": producto_id, "numero_lote": numero, "fecha_caducidad": caduca,
         "stock_actual": cant, "fecha_ingreso": fecha},
        payload={"producto_uuid": producto_uuid, "numero_lote": numero, "fecha_caducidad": caduca,
                 "stock_actual": cant, "fecha_ingreso": fecha},
    )


def entrada_directa(conn, producto_id, cantidad, usuario_id, costo_unitario=None,
                    numero_lote=None, fecha_caducidad=None):
    """Entrada de mercancía sin pedido (compra de mostrador, ajuste de inventario)."""
    cantidad = qty(cantidad)
    if cantidad <= 0:
        raise KooruError(400, "La cantidad debe ser mayor a cero")
    with tx(conn):
        usuario_uuid = _usuario(conn, usuario_id)
        prod = _fila(conn, "SELECT * FROM productos WHERE id = ? AND activo = 1", (producto_id,),
                     "Producto no encontrado o inactivo")
        fecha = ahora()
        lote_id = lote_uuid = None
        if prod["maneja_lote"]:
            if not numero_lote or not fecha_caducidad:
                raise KooruError(
                    400, f"'{prod['nombre']}' requiere número de lote y fecha de caducidad")
            lote_id, lote_uuid = _lote_entrada(conn, prod["id"], prod["uuid"], numero_lote.strip(),
                                               str(fecha_caducidad), cantidad, fecha)
        conn.execute("UPDATE productos SET stock_actual = stock_actual + ?, fecha_actualizacion = ? WHERE id = ?",
                     (cantidad, fecha, prod["id"]))
        if costo_unitario is not None:
            costo = money(costo_unitario)
            conn.execute(
                "UPDATE productos SET precio_compra = ? WHERE id = ?", (costo, prod["id"]))
            encolar(conn, "productos", prod["uuid"], "UPDATE",
                    {"uuid": prod["uuid"], "precio_compra": costo, "fecha_actualizacion": fecha})
        mov = _movimiento(conn, prod["id"], lote_id, "COMPRA",
                          cantidad, "entrada directa", usuario_id, fecha)
        encolar(conn, "movimientos_inventario", mov, "INSERT", {
            "uuid": mov, "producto_uuid": prod["uuid"], "lote_uuid": lote_uuid,
            "tipo": "COMPRA", "cantidad": cantidad, "motivo": "entrada directa",
            "usuario_uuid": usuario_uuid, "fecha_movimiento": fecha,
        })
    return {"producto_id": producto_id, "cantidad": cantidad}


def cancelar_pedido(conn, pedido_id, usuario_id):
    with tx(conn):
        usuario_uuid = _usuario(conn, usuario_id)
        ped = _fila(conn, "SELECT * FROM pedidos_proveedor WHERE id = ?",
                    (pedido_id,), "Pedido no encontrado")
        if ped["estado"] not in ("SUGERIDO", "PENDIENTE"):
            raise KooruError(
                409, f"No se puede cancelar un pedido {ped['estado']}")
        conn.execute(
            "UPDATE pedidos_proveedor SET estado = 'CANCELADO' WHERE id = ?", (pedido_id,))
        encolar(conn, "pedidos_proveedor", ped["uuid"], "UPDATE",
                {"uuid": ped["uuid"], "estado": "CANCELADO", "cancelado_por_uuid": usuario_uuid})
    return {"id": pedido_id, "estado": "CANCELADO"}


# ---------- dinero electrónico, productos por distribuidor, detalle de ventas ----------

COMISION_TERMINAL_ELECTRONICO = 50.0


def saldo_electronico(conn) -> float:
    """Saldo acumulado de dinero electrónico: +50 por cada retiro con terminal, -monto por cada depósito."""
    f = conn.execute(
        """SELECT
             COALESCE(SUM(CASE WHEN tipo_movimiento = 'RETIRO_TERMINAL' THEN 1 ELSE 0 END), 0) AS terminales,
             COALESCE(SUM(CASE WHEN tipo_movimiento = 'INGRESO_DEPOSITO' THEN monto ELSE 0 END), 0) AS depositos
           FROM movimientos_caja""").fetchone()
    return money(f["terminales"] * COMISION_TERMINAL_ELECTRONICO - f["depositos"])


def movimientos_caja(conn, fecha: str) -> list:
    return [dict(r) for r in conn.execute(
        """SELECT id, fecha_movimiento, tipo_movimiento, flujo, monto, descripcion
           FROM movimientos_caja WHERE date(fecha_movimiento) = ?
           ORDER BY fecha_movimiento ASC, id ASC""", (fecha,))]


def detalle_venta(conn, venta_id: int) -> dict:
    v = _fila(conn, """SELECT v.id, v.fecha_venta, v.total, v.pago_recibido, v.cambio_entregado, v.estado,
                              u.nombre AS cajero, c.nombre AS cliente
                       FROM ventas v
                       JOIN usuarios u ON u.id = v.usuario_id
                       LEFT JOIN clientes_credito c ON c.id = v.cliente_id
                       WHERE v.id = ?""", (venta_id,), "Venta no encontrada")
    lineas = conn.execute(
        """SELECT p.nombre, d.cantidad, d.precio_unitario, d.subtotal
           FROM detalle_ventas d JOIN productos p ON p.id = d.producto_id
           WHERE d.venta_id = ? ORDER BY d.id""", (venta_id,)).fetchall()
    pagos = conn.execute(
        "SELECT metodo_pago, monto_pagado FROM detalle_pagos_venta WHERE venta_id = ?",
        (venta_id,)).fetchall()
    return {**dict(v), "lineas": [dict(x) for x in lineas], "pagos": [dict(x) for x in pagos]}


def productos_de_proveedor(conn, proveedor_id: int) -> list:
    return [dict(r) for r in conn.execute(
        """SELECT id, nombre, codigo_barras, clave_interna, precio_compra, maneja_lote
           FROM productos WHERE proveedor_id = ? AND activo = 1 ORDER BY nombre""", (proveedor_id,))]


def eliminar_producto(conn, producto_id: int) -> dict:
    """Elimina por completo sólo si el producto nunca tuvo ventas, compras, lotes ni movimientos."""
    with tx(conn):
        p = _fila(conn, "SELECT uuid, nombre FROM productos WHERE id = ?", (producto_id,),
                  "Producto no encontrado")
        usos = conn.execute(
            """SELECT
                 (SELECT COUNT(*) FROM detalle_ventas WHERE producto_id = ?) +
                 (SELECT COUNT(*) FROM detalle_pedidos WHERE producto_id = ?) +
                 (SELECT COUNT(*) FROM movimientos_inventario WHERE producto_id = ?) +
                 (SELECT COUNT(*) FROM lotes_inventario WHERE producto_id = ?) AS n""",
            (producto_id, producto_id, producto_id, producto_id)).fetchone()["n"]
        if usos > 0:
            raise KooruError(409, f"'{p['nombre']}' tiene historial de ventas, compras o movimientos. "
                                  "Déjalo desactivado en lugar de eliminarlo.")
        conn.execute("DELETE FROM productos WHERE id = ?", (producto_id,))
        encolar(conn, "productos", p["uuid"], "DELETE", {"uuid": p["uuid"]})
    return {"id": producto_id, "eliminado": True}


# ---------- promociones (CRUD) ----------

def crear_promocion(conn, d: dict) -> dict:
    tipo = d.get("tipo")
    nombre = (d.get("nombre") or "").strip()
    if tipo not in TIPOS_PROMO:
        raise KooruError(400, "Tipo de promoción no válido")
    if not nombre:
        raise KooruError(400, "El nombre de la promoción es obligatorio")
    producto_id = d.get("producto_id")
    if tipo != "CARRITO_PCT":
        if not producto_id:
            raise KooruError(400, "Elige el producto de la promoción")
        _fila(conn, "SELECT id FROM productos WHERE id = ?", (producto_id,), "Producto no encontrado")
    cc, cp = d.get("cant_compra"), d.get("cant_pago")
    pct, precio, minimo = d.get("porcentaje"), d.get("precio"), d.get("monto_minimo")
    if tipo == "NXM" and not (cc and cp and cc >= 2 and 1 <= cp < cc):
        raise KooruError(400, "Para NxM indica cuántas lleva (≥2) y cuántas paga (menor que lleva)")
    if tipo in ("DESC_PCT", "SEGUNDO_PCT", "CARRITO_PCT") and not (pct and 0 < pct <= 100):
        raise KooruError(400, "El porcentaje debe estar entre 1 y 100")
    if tipo == "MAYOREO" and not (cc and cc >= 2 and precio and precio > 0):
        raise KooruError(400, "Para mayoreo indica la cantidad mínima (≥2) y el precio especial")
    if tipo == "CARRITO_PCT" and not (minimo and minimo > 0):
        raise KooruError(400, "Indica el monto mínimo de compra")
    fi, ff = d.get("fecha_inicio") or None, d.get("fecha_fin") or None
    if fi and ff and fi > ff:
        raise KooruError(400, "La fecha de fin no puede ser anterior a la de inicio")
    with tx(conn):
        uid = nuevo_uuid()
        cur = conn.execute(
            "INSERT INTO promociones (uuid, nombre, tipo, producto_id, cant_compra, cant_pago, "
            "porcentaje, precio, monto_minimo, fecha_inicio, fecha_fin) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (uid, nombre, tipo, None if tipo == "CARRITO_PCT" else producto_id,
             cc if tipo in ("NXM", "MAYOREO") else None,
             cp if tipo == "NXM" else None,
             pct if tipo in ("DESC_PCT", "SEGUNDO_PCT", "CARRITO_PCT") else None,
             precio if tipo == "MAYOREO" else None,
             minimo if tipo == "CARRITO_PCT" else None, fi, ff))
    return {"id": cur.lastrowid, "uuid": uid, "nombre": nombre, "tipo": tipo}


def listar_promociones(conn) -> list:
    return [dict(r) for r in conn.execute(
        """SELECT pr.*, p.nombre AS producto FROM promociones pr
           LEFT JOIN productos p ON p.id = pr.producto_id ORDER BY pr.activa DESC, pr.nombre""")]


def cambiar_promocion(conn, promo_id: int, activa: bool) -> dict:
    with tx(conn):
        _fila(conn, "SELECT id FROM promociones WHERE id = ?", (promo_id,), "Promoción no encontrada")
        conn.execute("UPDATE promociones SET activa = ? WHERE id = ?", (int(bool(activa)), promo_id))
    return {"id": promo_id, "activa": bool(activa)}


def eliminar_promocion(conn, promo_id: int) -> dict:
    with tx(conn):
        _fila(conn, "SELECT id FROM promociones WHERE id = ?", (promo_id,), "Promoción no encontrada")
        conn.execute("DELETE FROM promociones WHERE id = ?", (promo_id,))
    return {"id": promo_id, "eliminada": True}


# ---------- usuarios: roles y PIN de administrador ----------

ROLES = ("ADMIN", "CAJERO")


def verificar_admin(conn, nombre: str, pin: str):
    f = conn.execute(
        "SELECT id, nombre, rol, pin_hash FROM usuarios WHERE nombre = ? COLLATE NOCASE AND activo = 1",
        ((nombre or "").strip(),)).fetchone()
    if f is None or f["rol"] != "ADMIN" or not verificar_pin(pin, f["pin_hash"]):
        raise KooruError(401, "Administrador o PIN incorrectos")
    return f


def cambiar_pin_admin(conn, admin_nombre: str, admin_pin: str, usuario_nombre: str, nuevo_pin: str) -> dict:
    verificar_admin(conn, admin_nombre, admin_pin)
    with tx(conn):
        u = conn.execute("SELECT id, nombre FROM usuarios WHERE nombre = ? COLLATE NOCASE AND activo = 1",
                         ((usuario_nombre or "").strip(),)).fetchone()
        if u is None:
            raise KooruError(404, "Usuario no encontrado")
        conn.execute("UPDATE usuarios SET pin_hash = ? WHERE id = ?", (hash_pin(nuevo_pin), u["id"]))
    return {"usuario": u["nombre"], "pin_cambiado": True}


def cambiar_rol(conn, usuario_id: int, rol: str) -> dict:
    if rol not in ROLES:
        raise KooruError(400, "Rol no válido")
    with tx(conn):
        _fila(conn, "SELECT id FROM usuarios WHERE id = ?", (usuario_id,), "Usuario no encontrado")
        if rol == "CAJERO":
            admins = conn.execute("SELECT COUNT(*) AS n FROM usuarios WHERE rol = 'ADMIN' AND activo = 1").fetchone()["n"]
            actual = conn.execute("SELECT rol FROM usuarios WHERE id = ?", (usuario_id,)).fetchone()["rol"]
            if actual == "ADMIN" and admins <= 1:
                raise KooruError(409, "Debe quedar al menos un administrador")
        conn.execute("UPDATE usuarios SET rol = ? WHERE id = ?", (rol, usuario_id))
    return {"id": usuario_id, "rol": rol}


# ---------- clientes: edición ----------

def actualizar_cliente(conn, cliente_id: int, cambios: dict) -> dict:
    permitidos = {"nombre", "telefono", "direccion", "limite_credito", "activo"}
    cambios = {k: v for k, v in cambios.items() if k in permitidos}
    if "nombre" in cambios and not str(cambios["nombre"] or "").strip():
        raise KooruError(400, "El nombre es obligatorio")
    if "limite_credito" in cambios:
        cambios["limite_credito"] = money(cambios["limite_credito"])
    if "activo" in cambios:
        cambios["activo"] = int(bool(cambios["activo"]))
    if not cambios:
        raise KooruError(400, "No hay campos válidos para actualizar")
    with tx(conn):
        cli = _fila(conn, "SELECT uuid FROM clientes_credito WHERE id = ?", (cliente_id,), "Cliente no encontrado")
        sets = ", ".join(f"{k} = ?" for k in cambios)
        conn.execute(f"UPDATE clientes_credito SET {sets} WHERE id = ?", (*cambios.values(), cliente_id))
        encolar(conn, "clientes_credito", cli["uuid"], "UPDATE", {"uuid": cli["uuid"], **cambios})
    return dict(conn.execute("SELECT * FROM clientes_credito WHERE id = ?", (cliente_id,)).fetchone())


# ---------- historial de pedidos y gráficas ----------

def historial_pedidos(conn, limite: int = 100) -> list:
    rows = conn.execute(
        """SELECT pp.id, pp.estado, pp.costo_estimado, pp.costo_pagado, pp.fecha_creacion,
                  pp.fecha_recepcion, pr.nombre_empresa AS proveedor
           FROM pedidos_proveedor pp JOIN proveedores pr ON pr.id = pp.proveedor_id
           ORDER BY pp.id DESC LIMIT ?""", (limite,)).fetchall()
    salida = []
    for r in rows:
        d = dict(r)
        d["detalles"] = [dict(x) for x in conn.execute(
            """SELECT p.nombre, d.cantidad_pedida, d.cantidad_recibida, d.precio_compra_referencia
               FROM detalle_pedidos d JOIN productos p ON p.id = d.producto_id
               WHERE d.pedido_id = ? ORDER BY d.id""", (r["id"],))]
        salida.append(d)
    return salida


def graficos(conn, desde: str, hasta: str) -> dict:
    rango = (desde, hasta)
    filtro = "v.estado = 'COMPLETADA' AND date(v.fecha_venta) BETWEEN ? AND ?"
    por_dia = [dict(r) for r in conn.execute(
        f"""SELECT date(v.fecha_venta) AS dia, COUNT(*) AS tickets, COALESCE(SUM(v.total), 0) AS ventas
            FROM ventas v WHERE {filtro} GROUP BY dia ORDER BY dia""", rango)]
    por_pago = [dict(r) for r in conn.execute(
        f"""SELECT p.metodo_pago AS metodo, COALESCE(SUM(p.monto_pagado), 0) AS monto
            FROM detalle_pagos_venta p JOIN ventas v ON v.id = p.venta_id WHERE {filtro}
            GROUP BY metodo ORDER BY monto DESC""", rango)]
    por_depto = [dict(r) for r in conn.execute(
        f"""SELECT COALESCE(d.nombre, 'Sin departamento') AS departamento, COALESCE(SUM(dv.subtotal), 0) AS ventas
            FROM detalle_ventas dv JOIN ventas v ON v.id = dv.venta_id
            JOIN productos p ON p.id = dv.producto_id
            LEFT JOIN departamentos d ON d.id = p.departamento_id
            WHERE {filtro} GROUP BY departamento ORDER BY ventas DESC""", rango)]
    top = [dict(r) for r in conn.execute(
        f"""SELECT p.nombre, SUM(dv.cantidad) AS unidades FROM detalle_ventas dv
            JOIN ventas v ON v.id = dv.venta_id JOIN productos p ON p.id = dv.producto_id
            WHERE {filtro} GROUP BY p.id ORDER BY unidades DESC LIMIT 8""", rango)]
    return {"por_dia": por_dia, "por_pago": por_pago, "por_departamento": por_depto, "top": top}
