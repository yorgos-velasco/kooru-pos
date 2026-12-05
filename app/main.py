"""API REST de Kooru. Corre local en 127.0.0.1.

Las operaciones se atribuyen al usuario de la sesión (login con PIN),
no a un campo del cuerpo de la petición.
"""
import asyncio
import os
import secrets
import sqlite3
import time
from contextlib import asynccontextmanager
from datetime import date
from typing import List, Literal, Optional

from fastapi import Body, Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from .config import cargar_env

cargar_env()  # debe ejecutarse antes de leer KOORU_DB y KOORU_SYNC_SEGUNDOS

from . import services as s  # noqa: E402
from .database import connect, init_db  # noqa: E402
from .seguridad import hash_pin, verificar_pin  # noqa: E402

INTERVALO_SYNC = int(os.environ.get("KOORU_SYNC_SEGUNDOS", "30"))
DURACION_SESION = 12 * 3600
SESIONES: dict = {}  # token -> (usuario_id, vence)


def _uid_de_sesion(token: Optional[str]) -> Optional[int]:
    dato = SESIONES.get(token or "")
    if not dato:
        return None
    uid, vence = dato
    if vence < time.time():
        SESIONES.pop(token, None)
        return None
    return uid


def usuario_actual(x_sesion: Optional[str] = Header(default=None)) -> int:
    uid = _uid_de_sesion(x_sesion)
    if uid is None:
        raise HTTPException(401, "Sesión no válida o expirada. Inicia sesión con tu PIN.")
    return uid


async def _sync_periodica(db):
    while True:
        await asyncio.sleep(INTERVALO_SYNC)
        s.procesar_cola(db, _enviar_nube)


@asynccontextmanager
async def lifespan(app: FastAPI):
    app.state.db = connect()
    init_db(app.state.db)
    tarea = None
    if INTERVALO_SYNC > 0:
        tarea = asyncio.create_task(_sync_periodica(app.state.db))
    yield
    if tarea:
        tarea.cancel()
    app.state.db.close()


app = FastAPI(title="Kooru API", version="0.3.0", lifespan=lifespan)


def get_db(request: Request) -> sqlite3.Connection:
    return request.app.state.db


DB = Depends(get_db)
HOY = lambda: date.today().isoformat()  # noqa: E731


# ---------- manejo de errores ----------

@app.exception_handler(s.KooruError)
async def _error_negocio(_, exc: s.KooruError):
    return JSONResponse({"detail": exc.msg}, status_code=exc.status)


@app.exception_handler(sqlite3.IntegrityError)
async def _error_integridad(_, exc: sqlite3.IntegrityError):
    return JSONResponse({"detail": "Dato duplicado o referencia inválida", "motivo": str(exc)},
                        status_code=409)


# ---------- modelos de entrada ----------

PIN = r"^\d{4,8}$"


class NombreIn(BaseModel):
    nombre: str = Field(min_length=1, max_length=120)


class NuevoUsuarioIn(BaseModel):
    nombre: str = Field(min_length=1, max_length=80)
    pin: str = Field(pattern=PIN)


class PinIn(BaseModel):
    pin: str = Field(pattern=PIN)


class LoginIn(BaseModel):
    usuario_id: int
    pin: str = Field(pattern=PIN)


class ProveedorIn(BaseModel):
    nombre_empresa: str = Field(min_length=1)
    nombre_contacto: Optional[str] = None
    telefono: Optional[str] = None
    dias_visita: Optional[str] = None
    observaciones: Optional[str] = None


class ProductoIn(BaseModel):
    codigo_barras: Optional[str] = None
    clave_interna: Optional[str] = None
    nombre: str = Field(min_length=1)
    departamento_id: Optional[int] = None
    proveedor_id: Optional[int] = None
    precio_compra: float = Field(ge=0)
    precio_venta: float = Field(ge=0)
    precio_mayoreo: Optional[float] = Field(default=None, ge=0)
    maneja_lote: bool = True
    stock_minimo: float = Field(default=5, ge=0)
    unidad_medida: str = "PZA"


class ClienteIn(BaseModel):
    nombre: str = Field(min_length=1)
    telefono: Optional[str] = None
    direccion: Optional[str] = None
    limite_credito: float = Field(default=500, ge=0)


class AbonoIn(BaseModel):
    monto: float = Field(gt=0)


class ItemVentaIn(BaseModel):
    codigo: str = Field(min_length=1)
    cantidad: float = Field(gt=0)


class PagoIn(BaseModel):
    metodo: Literal["EFECTIVO", "TARJETA", "TRANSFERENCIA", "CREDITO"]
    monto: float = Field(gt=0)


class VentaIn(BaseModel):
    cliente_id: Optional[int] = None
    items: List[ItemVentaIn] = Field(min_length=1)
    pagos: List[PagoIn] = Field(min_length=1)


class MovCajaIn(BaseModel):
    tipo: Literal["RETIRO_TERMINAL", "RETIRO_EFECTIVO", "INGRESO_GENERAL", "INGRESO_DEPOSITO"]
    monto: float = Field(gt=0)
    descripcion: str = Field(min_length=1)


class MermaIn(BaseModel):
    producto_id: int
    cantidad: float = Field(gt=0)
    motivo: str = Field(min_length=1)


class PedidoItemIn(BaseModel):
    producto_id: int
    cantidad_pedida: float = Field(gt=0)
    cantidad_sugerida: Optional[float] = None


class PedidoIn(BaseModel):
    proveedor_id: int
    estado: Literal["SUGERIDO", "PENDIENTE"] = "PENDIENTE"
    items: List[PedidoItemIn] = Field(min_length=1)


class RecepcionIn(BaseModel):
    detalle_id: int
    cantidad_recibida: float = Field(gt=0)
    costo_unitario: Optional[float] = Field(default=None, ge=0)
    numero_lote: Optional[str] = None
    fecha_caducidad: Optional[date] = None


class RecepcionesIn(BaseModel):
    recepciones: List[RecepcionIn] = Field(min_length=1)
    costo_pagado: Optional[float] = Field(default=None, ge=0)
    quitar: List[int] = []


# ---------- públicos: salud, sesión y PIN ----------

@app.get("/salud")
async def salud():
    return {"ok": True, "version": app.version}



@app.put("/usuarios/{usuario_id}/pin")
async def fijar_pin(usuario_id: int, body: PinIn,
                    x_sesion: Optional[str] = Header(default=None), db=DB):
    """Define el PIN. Si el usuario ya tiene uno, sólo puede cambiarlo él mismo con sesión activa."""
    fila = db.execute("SELECT pin_hash FROM usuarios WHERE id = ? AND activo = 1",
                      (usuario_id,)).fetchone()
    if fila is None:
        raise HTTPException(404, "Usuario no encontrado")
    if fila["pin_hash"] and _uid_de_sesion(x_sesion) != usuario_id:
        raise HTTPException(401, "Este usuario ya tiene PIN. Inicia sesión como él para cambiarlo.")
    return s.fijar_pin(db, usuario_id, hash_pin(body.pin))


@app.post("/sesion")
async def iniciar_sesion(body: LoginIn, db=DB):
    fila = db.execute("SELECT id, nombre, pin_hash FROM usuarios WHERE id = ? AND activo = 1",
                      (body.usuario_id,)).fetchone()
    if fila is None or not verificar_pin(body.pin, fila["pin_hash"]):
        raise HTTPException(401, "Usuario o PIN incorrectos")
    token = secrets.token_urlsafe(32)
    SESIONES[token] = (fila["id"], time.time() + DURACION_SESION)
    return {"token": token, "usuario": {"id": fila["id"], "nombre": fila["nombre"]}}


@app.delete("/sesion")
async def cerrar_sesion(x_sesion: Optional[str] = Header(default=None)):
    SESIONES.pop(x_sesion or "", None)
    return {"ok": True}


# ---------- usuarios, departamentos, proveedores (requieren sesión) ----------


@app.post("/departamentos", status_code=201)
async def crear_departamento(body: NombreIn, _uid=Depends(usuario_actual), db=DB):
    return s.crear_departamento(db, body.nombre)


@app.get("/departamentos")
async def listar_departamentos(_uid=Depends(usuario_actual), db=DB):
    return [dict(r) for r in db.execute("SELECT id, uuid, nombre FROM departamentos ORDER BY nombre")]


@app.post("/proveedores", status_code=201)
async def crear_proveedor(body: ProveedorIn, _uid=Depends(usuario_actual), db=DB):
    return s.crear_proveedor(db, body.model_dump())


@app.get("/proveedores")
async def listar_proveedores(_uid=Depends(usuario_actual), db=DB):
    return [dict(r) for r in db.execute("SELECT * FROM proveedores ORDER BY nombre_empresa")]


# ---------- productos e inventario ----------

@app.get("/productos")
async def listar_productos(q: str = "", incluir_inactivos: bool = False,
                           _uid=Depends(usuario_actual), db=DB):
    return s.buscar_productos(db, q, incluir_inactivos)


@app.post("/productos", status_code=201)
async def crear_producto(body: ProductoIn, _uid=Depends(usuario_actual), db=DB):
    return s.crear_producto(db, body.model_dump())


@app.patch("/productos/{producto_id}")
async def actualizar_producto(producto_id: int, cambios: dict = Body(...),
                              _uid=Depends(usuario_actual), db=DB):
    return s.actualizar_producto(db, producto_id, cambios)


@app.get("/productos/caducidades")
async def caducidades(dias: int = Query(30, ge=0, le=365), _uid=Depends(usuario_actual), db=DB):
    return s.lotes_por_caducar(db, dias)


@app.post("/inventario/merma", status_code=201)
async def merma(body: MermaIn, uid=Depends(usuario_actual), db=DB):
    return s.registrar_merma(db, body.producto_id, body.cantidad, uid, body.motivo)


# ---------- clientes y créditos ----------

@app.get("/clientes")
async def listar_clientes(q: str = "", _uid=Depends(usuario_actual), db=DB):
    return [dict(r) for r in db.execute(
        "SELECT id, uuid, nombre, telefono, limite_credito, saldo_actual FROM clientes_credito "
        "WHERE activo = 1 AND nombre LIKE ? ORDER BY nombre LIMIT 50", (f"%{q}%",))]


@app.post("/clientes", status_code=201)
async def crear_cliente(body: ClienteIn, _uid=Depends(usuario_actual), db=DB):
    return s.crear_cliente(db, body.nombre, body.telefono, body.direccion, body.limite_credito)


@app.get("/clientes/{cliente_id}/cuenta")
async def cuenta_cliente(cliente_id: int, _uid=Depends(usuario_actual), db=DB):
    return s.estado_cuenta(db, cliente_id)


@app.post("/clientes/{cliente_id}/abonos", status_code=201)
async def abonar(cliente_id: int, body: AbonoIn, uid=Depends(usuario_actual), db=DB):
    return s.registrar_abono(db, cliente_id, body.monto, uid)


# ---------- ventas ----------

@app.post("/ventas", status_code=201)
async def crear_venta(body: VentaIn, uid=Depends(usuario_actual), db=DB):
    return s.crear_venta(
        db, uid,
        [i.model_dump() for i in body.items],
        [p.model_dump() for p in body.pagos],
        body.cliente_id,
    )


@app.get("/ventas")
async def listar_ventas(fecha: Optional[str] = None, _uid=Depends(usuario_actual), db=DB):
    return [dict(r) for r in db.execute(
        "SELECT id, uuid, total, pago_recibido, cambio_entregado, estado, fecha_venta FROM ventas "
        "WHERE date(fecha_venta) = ? ORDER BY id DESC", (fecha or HOY(),))]


@app.post("/ventas/{venta_id}/cancelar")
async def cancelar_venta(venta_id: int, uid=Depends(usuario_actual), db=DB):
    return s.cancelar_venta(db, venta_id, uid)


# ---------- caja ----------

@app.post("/caja/movimientos", status_code=201)
async def movimiento_caja(body: MovCajaIn, uid=Depends(usuario_actual), db=DB):
    if body.tipo == "INGRESO_DEPOSITO":
        disponible = s.saldo_electronico(db)
        if body.monto > disponible + 0.001:
            raise HTTPException(400, f"El depósito ({body.monto}) supera el dinero electrónico disponible ({disponible})")
    return s.registrar_movimiento_caja(db, uid, body.tipo, body.monto, body.descripcion)


@app.get("/caja/resumen")
async def resumen_caja(desde: Optional[str] = None, hasta: Optional[str] = None,
                       _uid=Depends(usuario_actual), db=DB):
    hoy = HOY()
    r = s.resumen_caja(db, desde or hoy, hasta or desde or hoy)
    r["saldo_electronico"] = s.saldo_electronico(db)
    return r


# ---------- proveedores y pedidos ----------

@app.get("/proveedores/{proveedor_id}/sugerencia")
async def sugerencia(proveedor_id: int, dias_cobertura: int = Query(14, ge=1, le=90),
                     ventana_dias: int = Query(30, ge=7, le=365),
                     _uid=Depends(usuario_actual), db=DB):
    return s.sugerir_pedido(db, proveedor_id, dias_cobertura, ventana_dias)


@app.get("/pedidos")
async def listar_pedidos(estado: Optional[str] = None, _uid=Depends(usuario_actual), db=DB):
    sql = ("SELECT pp.id, pp.uuid, pr.nombre_empresa AS proveedor, pp.estado, pp.costo_estimado, "
           "pp.fecha_creacion, pp.fecha_recepcion FROM pedidos_proveedor pp "
           "JOIN proveedores pr ON pr.id = pp.proveedor_id")
    params = ()
    if estado:
        sql += " WHERE pp.estado = ?"
        params = (estado,)
    return [dict(r) for r in db.execute(sql + " ORDER BY pp.id DESC", params)]


@app.post("/pedidos", status_code=201)
async def crear_pedido(body: PedidoIn, _uid=Depends(usuario_actual), db=DB):
    return s.crear_pedido(db, body.proveedor_id, [i.model_dump() for i in body.items], body.estado)


@app.post("/pedidos/{pedido_id}/recibir")
async def recibir_pedido(pedido_id: int, body: RecepcionesIn,
                         uid=Depends(usuario_actual), db=DB):
    recepciones = [r.model_dump() for r in body.recepciones]
    return s.recibir_pedido(db, pedido_id, uid, recepciones, body.costo_pagado, body.quitar)


# ---------- reportes ----------

@app.get("/reportes/dashboard")
async def reporte_dashboard(desde: Optional[str] = None, hasta: Optional[str] = None,
                            _uid=Depends(usuario_actual), db=DB):
    hoy = HOY()
    return s.dashboard(db, desde or hoy, hasta or desde or hoy)


# ---------- sincronización ----------

def _enviar_nube(registro: dict):
    from .sync_pg import enviar_evento
    enviar_evento(registro)


@app.get("/sync/estado")
async def sync_estado(_uid=Depends(usuario_actual), db=DB):
    return s.estado_cola(db)


@app.post("/sync/procesar")
async def sync_procesar(_uid=Depends(usuario_actual), db=DB):
    return s.procesar_cola(db, _enviar_nube)

import pathlib
from fastapi.responses import FileResponse


@app.get("/", include_in_schema=False)
async def pagina_principal():
    return FileResponse(pathlib.Path(__file__).resolve().parent / "static" / "index.html")






@app.get("/pedidos/{pedido_id}")
async def detalle_pedido(pedido_id: int, _uid=Depends(usuario_actual), db=DB):
    ped = db.execute(
        "SELECT pp.id, pp.estado, pp.costo_estimado, pr.nombre_empresa AS proveedor "
        "FROM pedidos_proveedor pp JOIN proveedores pr ON pr.id = pp.proveedor_id "
        "WHERE pp.id = ?", (pedido_id,)).fetchone()
    if ped is None:
        raise HTTPException(404, "Pedido no encontrado")
    detalles = db.execute(
        "SELECT d.id AS detalle_id, d.producto_id, p.nombre, p.maneja_lote, "
        "p.precio_compra AS costo_actual, d.cantidad_pedida, d.cantidad_recibida "
        "FROM detalle_pedidos d JOIN productos p ON p.id = d.producto_id "
        "WHERE d.pedido_id = ? ORDER BY d.id", (pedido_id,)).fetchall()
    return {**dict(ped), "detalles": [dict(d) for d in detalles]}


class EntradaIn(BaseModel):
    producto_id: int
    cantidad: float = Field(gt=0)
    costo_unitario: Optional[float] = Field(default=None, ge=0)
    numero_lote: Optional[str] = None
    fecha_caducidad: Optional[date] = None


@app.post("/inventario/entrada", status_code=201)
async def entrada_inventario(body: EntradaIn, uid=Depends(usuario_actual), db=DB):
    return s.entrada_directa(db, body.producto_id, body.cantidad, uid,
                             body.costo_unitario, body.numero_lote, body.fecha_caducidad)


@app.post("/pedidos/{pedido_id}/cancelar")
async def anular_pedido(pedido_id: int, uid=Depends(usuario_actual), db=DB):
    return s.cancelar_pedido(db, pedido_id, uid)


@app.get("/proveedores/{proveedor_id}/productos")
async def productos_proveedor(proveedor_id: int, _uid=Depends(usuario_actual), db=DB):
    return s.productos_de_proveedor(db, proveedor_id)


@app.get("/ventas/{venta_id}/detalle")
async def ver_venta(venta_id: int, _uid=Depends(usuario_actual), db=DB):
    return s.detalle_venta(db, venta_id)


@app.get("/caja/movimientos")
async def listar_movimientos_caja(fecha: Optional[str] = None, _uid=Depends(usuario_actual), db=DB):
    return s.movimientos_caja(db, fecha or HOY())


@app.delete("/productos/{producto_id}")
async def eliminar_producto(producto_id: int, _uid=Depends(usuario_actual), db=DB):
    return s.eliminar_producto(db, producto_id)


# ---------- configuración del negocio y tickets ----------

CONFIG_DEFAULTS = {
    "nombre_negocio": "Mi negocio",
    "direccion": "",
    "telefono": "",
    "identificador_fiscal": "",
    "leyenda_pie": "¡Gracias por su compra!",
    "ancho_ticket": "80",
    "imprimir_automatico": "1",
    "mostrar_cajero": "1",
}


class ConfigIn(BaseModel):
    valores: dict


@app.get("/configuracion")
async def leer_configuracion(_uid=Depends(usuario_actual), db=DB):
    filas = {r["clave"]: r["valor"] for r in db.execute("SELECT clave, valor FROM configuracion")}
    return {**CONFIG_DEFAULTS, **filas}


@app.put("/configuracion")
async def guardar_configuracion(body: ConfigIn, _uid=Depends(usuario_actual), db=DB):
    permitidas = {k: str(v) for k, v in body.valores.items() if k in CONFIG_DEFAULTS}
    if "ancho_ticket" in permitidas and permitidas["ancho_ticket"] not in ("58", "80"):
        raise HTTPException(400, "El ancho del ticket debe ser 58 u 80 mm")
    for clave, valor in permitidas.items():
        db.execute(
            "INSERT INTO configuracion (clave, valor) VALUES (?, ?) "
            "ON CONFLICT(clave) DO UPDATE SET valor = excluded.valor",
            (clave, valor))
    return await leer_configuracion(_uid, db)


# ---------- sesión por nombre, roles y administrador ----------

class LoginNombreIn(BaseModel):
    nombre: str = Field(min_length=1)
    pin: str = Field(pattern=PIN)


class UsuarioNuevoIn(BaseModel):
    nombre: str = Field(min_length=1, max_length=80)
    pin: str = Field(pattern=PIN)
    rol: Literal["ADMIN", "CAJERO"] = "CAJERO"


class RolIn(BaseModel):
    rol: Literal["ADMIN", "CAJERO"]


class AdminPinIn(BaseModel):
    admin_nombre: str = Field(min_length=1)
    admin_pin: str = Field(pattern=PIN)
    usuario_nombre: str = Field(min_length=1)
    nuevo_pin: str = Field(pattern=PIN)


class PromoIn(BaseModel):
    nombre: str = Field(min_length=1)
    tipo: Literal["NXM", "DESC_PCT", "MAYOREO", "SEGUNDO_PCT", "CARRITO_PCT"]
    producto_id: Optional[int] = None
    cant_compra: Optional[float] = None
    cant_pago: Optional[float] = None
    porcentaje: Optional[float] = None
    precio: Optional[float] = None
    monto_minimo: Optional[float] = None
    fecha_inicio: Optional[str] = None
    fecha_fin: Optional[str] = None


class ActivaIn(BaseModel):
    activa: bool


class CalcularIn(BaseModel):
    items: List[ItemVentaIn] = Field(min_length=1)


def admin_actual(uid=Depends(usuario_actual), db=DB):
    fila = db.execute("SELECT rol FROM usuarios WHERE id = ?", (uid,)).fetchone()
    if fila is None or fila["rol"] != "ADMIN":
        raise HTTPException(403, "Solo un administrador puede hacer esto")
    return uid


@app.post("/login")
async def login_por_nombre(body: LoginNombreIn, db=DB):
    fila = db.execute(
        "SELECT id, nombre, rol, pin_hash FROM usuarios WHERE nombre = ? COLLATE NOCASE AND activo = 1",
        (body.nombre.strip(),)).fetchone()
    if fila is None or not verificar_pin(body.pin, fila["pin_hash"]):
        raise HTTPException(401, "Usuario o PIN incorrectos")
    token = secrets.token_urlsafe(32)
    SESIONES[token] = (fila["id"], time.time() + DURACION_SESION)
    return {"token": token, "usuario": {"id": fila["id"], "nombre": fila["nombre"], "rol": fila["rol"]}}


@app.post("/admin/cambiar-pin")
async def admin_cambiar_pin(body: AdminPinIn, db=DB):
    """Cambia el PIN de cualquier usuario. Requiere el nombre y PIN de un administrador."""
    return s.cambiar_pin_admin(db, body.admin_nombre, body.admin_pin, body.usuario_nombre, body.nuevo_pin)


@app.get("/usuarios")
async def listar_usuarios(_uid=Depends(usuario_actual), db=DB):
    return [dict(r) for r in db.execute(
        "SELECT id, nombre, rol, (pin_hash IS NOT NULL) AS tiene_pin FROM usuarios "
        "WHERE activo = 1 ORDER BY nombre")]


@app.post("/usuarios", status_code=201)
async def crear_usuario_nuevo(body: UsuarioNuevoIn, _admin=Depends(admin_actual), db=DB):
    u = s.crear_usuario(db, body.nombre, hash_pin(body.pin))
    if body.rol == "ADMIN":
        s.cambiar_rol(db, u["id"], "ADMIN")
    return {**u, "rol": body.rol}


@app.patch("/usuarios/{usuario_id}/rol")
async def cambiar_rol_usuario(usuario_id: int, body: RolIn, _admin=Depends(admin_actual), db=DB):
    return s.cambiar_rol(db, usuario_id, body.rol)


@app.get("/promociones")
async def listar_promos(_uid=Depends(usuario_actual), db=DB):
    return s.listar_promociones(db)


@app.post("/promociones", status_code=201)
async def crear_promo(body: PromoIn, _uid=Depends(usuario_actual), db=DB):
    return s.crear_promocion(db, body.model_dump())


@app.patch("/promociones/{promo_id}")
async def estado_promo(promo_id: int, body: ActivaIn, _uid=Depends(usuario_actual), db=DB):
    return s.cambiar_promocion(db, promo_id, body.activa)


@app.delete("/promociones/{promo_id}")
async def borrar_promo(promo_id: int, _uid=Depends(usuario_actual), db=DB):
    return s.eliminar_promocion(db, promo_id)


@app.post("/ventas/calcular")
async def calcular(body: CalcularIn, _uid=Depends(usuario_actual), db=DB):
    """Precios y promociones del carrito, sin guardar nada."""
    r = s.calcular_venta(db, [i.model_dump() for i in body.items])
    return {
        "subtotal": r["subtotal"], "descuento": r["descuento"], "total": r["total"],
        "promocion_carrito": r["promocion_carrito"],
        "lineas": [{"codigo": l["codigo"], "nombre": l["nombre"], "cantidad": l["cantidad"],
                    "precio": l["precio"], "subtotal": l["subtotal"], "promocion": l["promocion"]}
                   for l in r["lineas"]],
    }


class ClienteEdicionIn(BaseModel):
    nombre: Optional[str] = None
    telefono: Optional[str] = None
    direccion: Optional[str] = None
    limite_credito: Optional[float] = Field(default=None, ge=0)
    activo: Optional[bool] = None


@app.patch("/clientes/{cliente_id}")
async def editar_cliente(cliente_id: int, body: ClienteEdicionIn, _uid=Depends(usuario_actual), db=DB):
    return s.actualizar_cliente(db, cliente_id, body.model_dump(exclude_unset=True))


@app.get("/pedidos-historial")
async def pedidos_historial(_uid=Depends(usuario_actual), db=DB):
    return s.historial_pedidos(db)


@app.get("/reportes/graficos")
async def reporte_graficos(desde: Optional[str] = None, hasta: Optional[str] = None,
                           _uid=Depends(usuario_actual), db=DB):
    hoy = HOY()
    return s.graficos(db, desde or hoy, hasta or desde or hoy)


@app.get("/static/chart.umd.min.js", include_in_schema=False)
async def libreria_graficas():
    """Chart.js incluido en el proyecto para que las gráficas funcionen sin internet."""
    import pathlib
    from fastapi.responses import FileResponse
    return FileResponse(pathlib.Path(__file__).resolve().parent / "static" / "chart.umd.min.js",
                        media_type="application/javascript")
