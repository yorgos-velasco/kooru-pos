"""Reconstruye las tablas nube_* a partir de eventos_sync. Ejecutar una vez tras actualizar."""
from app.config import cargar_env

cargar_env()

from app.sync_pg import reproyectar_historial  # noqa: E402

if __name__ == "__main__":
    print(reproyectar_historial(), "eventos reproyectados")