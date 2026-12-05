"""Carga de configuración desde el archivo .env de la raíz del proyecto.

Las variables ya definidas en la terminal tienen prioridad sobre el archivo.
"""
import os
import pathlib

RAIZ = pathlib.Path(__file__).resolve().parent.parent


def cargar_env() -> None:
    ruta = RAIZ / ".env"
    if not ruta.exists():
        return
    for linea in ruta.read_text(encoding="utf-8").splitlines():
        linea = linea.strip()
        if not linea or linea.startswith("#") or "=" not in linea:
            continue
        clave, valor = linea.split("=", 1)
        os.environ.setdefault(clave.strip(), valor.strip().strip('"').strip("'"))