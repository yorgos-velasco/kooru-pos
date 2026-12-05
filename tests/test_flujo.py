import os
import tempfile

os.environ["KOORU_DB"] = os.path.join(tempfile.mkdtemp(), "test_kooru.db")
os.environ["KOORU_PG_URL"] = ""          # las pruebas no tocan la nube
os.environ["KOORU_SYNC_SEGUNDOS"] = "0"  # sin sincronización automática

from fastapi.testclient import TestClient  # noqa: E402

from app import services as svc  # noqa: E402
from app.main import app  # noqa: E402
from app.seguridad import hash_pin  # noqa: E402


def test_flujo_completo():
    with TestClient(app) as c:
        uid = svc.crear_usuario(app.state.db, "Ana", hash_pin("1234"))["id"]

        # Sin sesión no se puede operar
        assert c.get("/productos").status_code == 401
        # PIN incorrecto
        assert c.post("/sesion", json={"usuario_id": uid, "pin": "9999"}).status_code == 401

        token = c.post("/sesion", json={"usuario_id": uid, "pin": "1234"}).json()["token"]
        H = {"X-Sesion": token}

        def P(url, **kw):
            return c.post(url, headers=H, **kw)

        def G(url, **kw):
            return c.get(url, headers=H, **kw)

        pid = P("/proveedores", json={"nombre_empresa": "Distribuidora X"}).json()["id"]
        galletas = P("/productos", json={
            "codigo_barras": "750100", "nombre": "Galletas", "proveedor_id": pid,
            "precio_compra": 10, "precio_venta": 15, "stock_minimo": 5}).json()["id"]
        refresco = P("/productos", json={
            "clave_interna": "REF01", "nombre": "Refresco", "proveedor_id": pid,
            "precio_compra": 12, "precio_venta": 18, "maneja_lote": False, "stock_minimo": 5}).json()["id"]

        ped = P("/pedidos", json={"proveedor_id": pid, "estado": "PENDIENTE", "items": [
            {"producto_id": galletas, "cantidad_pedida": 20},
            {"producto_id": refresco, "cantidad_pedida": 10}]}).json()
        det = {d["producto_id"]: d["detalle_id"] for d in ped["detalles"]}
        r = P(f"/pedidos/{ped['id']}/recibir", json={"recepciones": [
            {"detalle_id": det[galletas], "cantidad_recibida": 10,
             "numero_lote": "L1", "fecha_caducidad": "2026-12-01"},
            {"detalle_id": det[galletas], "cantidad_recibida": 10,
             "numero_lote": "L2", "fecha_caducidad": "2027-03-01"},
            {"detalle_id": det[refresco], "cantidad_recibida": 10}]})
        assert r.status_code == 200, r.text

        # Lote sin caducidad -> error
        otro = P("/pedidos", json={"proveedor_id": pid, "items": [
            {"producto_id": galletas, "cantidad_pedida": 1}]}).json()
        r = P(f"/pedidos/{otro['id']}/recibir", json={"recepciones": [
            {"detalle_id": otro["detalles"][0]["detalle_id"], "cantidad_recibida": 1}]})
        assert r.status_code == 400

        # Venta con cambio (FEFO: primero L1)
        r = P("/ventas", json={"items": [{"codigo": "750100", "cantidad": 12}],
                               "pagos": [{"metodo": "EFECTIVO", "monto": 200}]})
        assert r.status_code == 201, r.text
        venta = r.json()
        assert venta["total"] == 180 and venta["cambio"] == 20 and venta["lineas"] == 2
        assert G("/productos", params={"q": "Galletas"}).json()[0]["stock_actual"] == 8

        # Stock insuficiente -> 409 sin cambios
        r = P("/ventas", json={"items": [{"codigo": "750100", "cantidad": 9}],
                               "pagos": [{"metodo": "EFECTIVO", "monto": 500}]})
        assert r.status_code == 409
        assert G("/productos", params={"q": "Galletas"}).json()[0]["stock_actual"] == 8

        # Crédito con límite excedido -> 409
        pocos = P("/clientes", json={"nombre": "Luis", "limite_credito": 30}).json()["id"]
        r = P("/ventas", json={"cliente_id": pocos, "items": [{"codigo": "REF01", "cantidad": 2}],
                               "pagos": [{"metodo": "CREDITO", "monto": 36}]})
        assert r.status_code == 409

        # Crédito válido y cancelación
        cli = P("/clientes", json={"nombre": "Juan"}).json()["id"]
        r = P("/ventas", json={"cliente_id": cli, "items": [{"codigo": "REF01", "cantidad": 2}],
                               "pagos": [{"metodo": "CREDITO", "monto": 36}]})
        assert r.status_code == 201, r.text
        venta_credito = r.json()["id"]
        assert G(f"/clientes/{cli}/cuenta").json()["cliente"]["saldo_actual"] == 36

        r = P(f"/ventas/{venta_credito}/cancelar")
        assert r.json()["credito_revertido"] == 36
        assert G(f"/clientes/{cli}/cuenta").json()["cliente"]["saldo_actual"] == 0
        assert G("/productos", params={"q": "Refresco"}).json()[0]["stock_actual"] == 10

        # Abono mayor al saldo -> 400
        assert P(f"/clientes/{cli}/abonos", json={"monto": 5}).status_code == 400

        # Caja
        assert P("/caja/movimientos", json={"tipo": "FOO", "monto": 5,
                                            "descripcion": "x"}).status_code == 422
        r = P("/caja/movimientos", json={"tipo": "RETIRO_EFECTIVO", "monto": 20,
                                         "descripcion": "Gas"})
        assert r.status_code == 201
        resumen = G("/caja/resumen").json()
        assert resumen["salidas"] == 20
        assert resumen["ventas_efectivo_neto"] == 180
        assert resumen["efectivo_esperado"] == 160

        # Merma y sugerencia
        r = P("/inventario/merma", json={"producto_id": refresco, "cantidad": 6, "motivo": "Caducado"})
        assert r.status_code == 201, r.text
        sug = G(f"/proveedores/{pid}/sugerencia").json()
        assert [i["nombre"] for i in sug["items"]] == ["Refresco"]
        assert sug["items"][0]["cantidad_sugerida"] >= 1

        # Dashboard
        d = G("/reportes/dashboard", params={"desde": "2000-01-01", "hasta": "2100-12-31"}).json()
        assert d["ventas"] == 180
        assert d["costo_ventas"] == 12 * 10
        assert d["ganancia_bruta"] == 60

        # Sincronización sin nube configurada
        assert G("/sync/estado").json()["pendientes"] > 0
        res = P("/sync/procesar").json()
        assert res["enviados"] == 0 and "no configurada" in res["error"]

        # Cerrar sesión invalida el token
        c.delete("/sesion", headers=H)
        assert c.get("/productos", headers=H).status_code == 401