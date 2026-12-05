import hashlib
import hmac
import os

ITERACIONES = 200_000


def hash_pin(pin: str) -> str:
    sal = os.urandom(16)
    h = hashlib.pbkdf2_hmac("sha256", pin.encode(), sal, ITERACIONES)
    return f"{sal.hex()}${h.hex()}"


def verificar_pin(pin: str, guardado) -> bool:
    if not guardado:
        return False
    sal_hex, h_hex = guardado.split("$")
    h = hashlib.pbkdf2_hmac("sha256", pin.encode(), bytes.fromhex(sal_hex), ITERACIONES)
    return hmac.compare_digest(h.hex(), h_hex)