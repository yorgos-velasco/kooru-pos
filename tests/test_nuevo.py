import os
import tempfile

os.environ["KOORU_DB"] = os.path.join(tempfile.mkdtemp(), "test_nuevo.db")
os.environ["KOORU_PG_URL"] = ""
os.environ["KOORU_SYNC_SEGUNDOS"] = "0"

from fastapi.testclient import TestClient  # noqa: E402

from app import services as svc  # noqa: E402
from app.main import app  # noqa: E402
from app.seguridad import hash_pin  # noqa: E402


def test_caja_electronico_configuracion_y_productos():
    with TestClient(app) as c:
        uid = svc.crear_usuario(app.state.db, "Luis", hash_pin("4321"))["id"]
        token = c.post("/sesion", json={"usuario_id": uid, "pin": "4321"}).json()["token"]
        H = {"X-Sesion": token}
        P = lambda u, **kw: c.post(u, headers=H, **kw)  # noqa: E731
        G = lambda u, **kw: c.get(u, headers=H, **kw)  # noqa: E731

        # Dinero electrónico: retiro con terminal suma 50, depósito lo resta y pasa a efectivo
        assert P("/caja/movimientos", json={"tipo": "RETIRO_TERMINAL", "monto": 200,
                                            "descripcion": "Retiro tarjeta"}).status_code == 201
        base_electronico = G("/caja/resumen").json()["saldo_electronico"]
        assert base_electronico == 50
        # Depósito mayor al electrónico disponible -> 400
        assert P("/caja/movimientos", json={"tipo": "INGRESO_DEPOSITO", "monto": 80,
                                            "descripcion": "Depósito"}).status_code == 400
        assert P("/caja/movimientos", json={"tipo": "INGRESO_DEPOSITO", "monto": 20,
                                            "descripcion": "Depósito"}).status_code == 201
        r = G("/caja/resumen").json()
        assert r["saldo_electronico"] == 30
        assert r["entradas"] == 20

        # Listado de movimientos: sólo los de esta prueba (la base puede compartirse con otras pruebas),
        # ordenados por hora y con descripción
        propios = [m for m in G("/caja/movimientos").json()
                   if m["descripcion"] in ("Retiro tarjeta", "Depósito")]
        assert [m["descripcion"] for m in propios] == ["Retiro tarjeta", "Depósito"]
        horas = [m["fecha_movimiento"] for m in propios]
        assert horas == sorted(horas)

        # Configuración: ancho inválido -> 400; válido se guarda y se lee
        assert c.put("/configuracion", headers=H, json={"valores": {"ancho_ticket": "40"}}).status_code == 400
        cfg = c.put("/configuracion", headers=H,
                    json={"valores": {"nombre_negocio": "Abarrotes Ana", "ancho_ticket": "58"}}).json()
        assert cfg["nombre_negocio"] == "Abarrotes Ana" and cfg["ancho_ticket"] == "58"

        # Productos por distribuidor, detalle de venta y eliminación
        prov = P("/proveedores", json={"nombre_empresa": "Dist A"}).json()["id"]
        prod = P("/productos", json={"clave_interna": "X1", "nombre": "Jabón", "proveedor_id": prov,
                                     "precio_compra": 5, "precio_venta": 8,
                                     "maneja_lote": False}).json()["id"]
        assert [p["nombre"] for p in G(f"/proveedores/{prov}/productos").json()] == ["Jabón"]

        P("/inventario/entrada", json={"producto_id": prod, "cantidad": 10})
        v = P("/ventas", json={"items": [{"codigo": "X1", "cantidad": 2}],
                               "pagos": [{"metodo": "EFECTIVO", "monto": 20}]}).json()
        det = G(f"/ventas/{v['id']}/detalle").json()
        assert det["lineas"][0]["nombre"] == "Jabón" and det["pagos"][0]["metodo_pago"] == "EFECTIVO"

        # Con historial no se puede eliminar
        assert c.delete(f"/productos/{prod}", headers=H).status_code == 409
        # Sin historial sí
        libre = P("/productos", json={"clave_interna": "X2", "nombre": "Cloro", "precio_compra": 3,
                                      "precio_venta": 5, "maneja_lote": False}).json()["id"]
        assert c.delete(f"/productos/{libre}", headers=H).json()["eliminado"] is True
