import os
import tempfile

os.environ["KOORU_DB"] = os.path.join(tempfile.mkdtemp(), "test_promos.db")
os.environ["KOORU_PG_URL"] = ""
os.environ["KOORU_SYNC_SEGUNDOS"] = "0"

from fastapi.testclient import TestClient  # noqa: E402

from app import services as svc  # noqa: E402
from app.main import app  # noqa: E402
from app.seguridad import hash_pin  # noqa: E402


def test_promos_roles_y_login_por_nombre():
    with TestClient(app) as c:
        admin = svc.crear_usuario(app.state.db, "Maria", hash_pin("1111"))["id"]
        svc.cambiar_rol(app.state.db, admin, "ADMIN")
        caja = svc.crear_usuario(app.state.db, "Pedro", hash_pin("2222"))["id"]

        # Login por nombre, sin ver lista de usuarios
        r = c.post("/login", json={"nombre": "maria", "pin": "1111"})
        assert r.status_code == 200 and r.json()["usuario"]["rol"] == "ADMIN"
        H = {"X-Sesion": r.json()["token"]}
        assert c.post("/login", json={"nombre": "maria", "pin": "0000"}).status_code == 401

        # Sin sesión no se listan usuarios
        assert c.get("/usuarios").status_code == 401

        # Crear un cajero (admin) y verificar que un cajero no puede crear usuarios
        assert c.post("/usuarios", headers=H, json={"nombre": "Luz", "pin": "3333"}).status_code == 201
        tok_caja = c.post("/login", json={"nombre": "Pedro", "pin": "2222"}).json()["token"]
        assert c.post("/usuarios", headers={"X-Sesion": tok_caja},
                      json={"nombre": "X", "pin": "9999"}).status_code == 403

        # Cambio de PIN por administrador (sin sesión previa del usuario)
        assert c.post("/admin/cambiar-pin", json={"admin_nombre": "Pedro", "admin_pin": "2222",
                                                  "usuario_nombre": "Luz", "nuevo_pin": "4444"}).status_code == 401
        assert c.post("/admin/cambiar-pin", json={"admin_nombre": "Maria", "admin_pin": "1111",
                                                  "usuario_nombre": "Luz", "nuevo_pin": "4444"}).status_code == 200
        assert c.post("/login", json={"nombre": "Luz", "pin": "4444"}).status_code == 200

        # Promoción 2x1 y precio con descuento de carrito
        pid = c.post("/proveedores", headers=H, json={"nombre_empresa": "Dist P"}).json()["id"]
        prod = c.post("/productos", headers=H, json={"clave_interna": "P2X1", "nombre": "Yogurt",
                                                     "proveedor_id": pid, "precio_compra": 5,
                                                     "precio_venta": 10, "maneja_lote": False}).json()["id"]
        c.post("/inventario/entrada", headers=H, json={"producto_id": prod, "cantidad": 20})
        assert c.post("/promociones", headers=H, json={"nombre": "2x1 yogurt", "tipo": "NXM",
                      "producto_id": prod, "cant_compra": 2, "cant_pago": 1}).status_code == 201

        calc = c.post("/ventas/calcular", headers=H,
                      json={"items": [{"codigo": "P2X1", "cantidad": 3}]}).json()
        assert calc["total"] == 20 and calc["lineas"][0]["promocion"] == "2x1 yogurt"

        v = c.post("/ventas", headers=H, json={"items": [{"codigo": "P2X1", "cantidad": 3}],
                                               "pagos": [{"metodo": "EFECTIVO", "monto": 20}]})
        assert v.status_code == 201, v.text
        assert v.json()["total"] == 20

        # Descuento de carrito: 10% si la venta llega a 50
        assert c.post("/promociones", headers=H, json={"nombre": "10% en compras de 50", "tipo": "CARRITO_PCT",
                      "porcentaje": 10, "monto_minimo": 50}).status_code == 201
        calc = c.post("/ventas/calcular", headers=H,
                      json={"items": [{"codigo": "P2X1", "cantidad": 6}]}).json()
        assert calc["subtotal"] == 30 and calc["descuento"] == 0  # 6 piezas en 2x1 = 3 pagadas = $30
        calc = c.post("/ventas/calcular", headers=H,
                      json={"items": [{"codigo": "P2X1", "cantidad": 10}]}).json()
        assert calc["subtotal"] == 50 and calc["descuento"] == 5 and calc["total"] == 45

        # Promoción desactivada no aplica
        pr = c.get("/promociones", headers=H).json()
        pid_promo = [p for p in pr if p["nombre"] == "2x1 yogurt"][0]["id"]
        assert c.patch(f"/promociones/{pid_promo}", headers=H, json={"activa": False}).status_code == 200
        calc = c.post("/ventas/calcular", headers=H,
                      json={"items": [{"codigo": "P2X1", "cantidad": 2}]}).json()
        assert calc["subtotal"] == 20

        # Historial de pedidos y gráficas responden
        assert c.get("/pedidos-historial", headers=H).status_code == 200
        g = c.get("/reportes/graficos", headers=H).json()
        assert set(g) == {"por_dia", "por_pago", "por_departamento", "top"}
