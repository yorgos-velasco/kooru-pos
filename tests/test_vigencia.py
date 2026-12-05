import os
import tempfile

os.environ["KOORU_DB"] = os.path.join(tempfile.mkdtemp(), "test_vigencia.db")
os.environ["KOORU_PG_URL"] = ""
os.environ["KOORU_SYNC_SEGUNDOS"] = "0"

from fastapi.testclient import TestClient  # noqa: E402

from app import services as svc  # noqa: E402
from app.main import app  # noqa: E402
from app.seguridad import hash_pin  # noqa: E402


def test_promocion_respeta_fechas_de_vigencia():
    with TestClient(app) as c:
        uid = svc.crear_usuario(app.state.db, "Vigencia Admin", hash_pin("9753"))["id"]
        svc.cambiar_rol(app.state.db, uid, "ADMIN")
        H = {"X-Sesion": c.post("/login", json={"nombre": "Vigencia Admin", "pin": "9753"}).json()["token"]}
        prod = c.post("/productos", headers=H, json={"clave_interna": "VIGJUGO1", "nombre": "Jugo",
                      "precio_compra": 5, "precio_venta": 10, "maneja_lote": False}).json()["id"]
        c.post("/inventario/entrada", headers=H, json={"producto_id": prod, "cantidad": 50})

        # Promoción que empieza mañana: no se aplica hoy
        r = c.post("/promociones", headers=H, json={"nombre": "Futura", "tipo": "NXM", "producto_id": prod,
                   "cant_compra": 2, "cant_pago": 1, "fecha_inicio": "2099-01-01", "fecha_fin": "2099-12-31"})
        assert r.status_code == 201
        calc = c.post("/ventas/calcular", headers=H, json={"items": [{"codigo": "VIGJUGO1", "cantidad": 2}]}).json()
        assert calc["subtotal"] == 20

        # Rango inválido
        r = c.post("/promociones", headers=H, json={"nombre": "Mal", "tipo": "NXM", "producto_id": prod,
                   "cant_compra": 2, "cant_pago": 1, "fecha_inicio": "2099-12-31", "fecha_fin": "2099-01-01"})
        assert r.status_code == 400

        # Promoción vigente desde ayer hasta el próximo año: sí se aplica
        c.post("/promociones", headers=H, json={"nombre": "Vigente", "tipo": "NXM", "producto_id": prod,
               "cant_compra": 2, "cant_pago": 1, "fecha_inicio": "2000-01-01", "fecha_fin": "2099-12-31"})
        calc = c.post("/ventas/calcular", headers=H, json={"items": [{"codigo": "VIGJUGO1", "cantidad": 2}]}).json()
        assert calc["subtotal"] == 10 and calc["lineas"][0]["promocion"] == "Vigente"
