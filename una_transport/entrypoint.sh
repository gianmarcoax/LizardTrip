#!/bin/sh
set -e

if [ -n "$POSTGRES_DB" ]; then
  echo "[entrypoint] Esperando a PostgreSQL en ${POSTGRES_HOST:-db}:${POSTGRES_PORT:-5432}..."
  python - <<'PY'
import os, socket, time

host = os.environ.get("POSTGRES_HOST", "db")
port = int(os.environ.get("POSTGRES_PORT", "5432"))
for attempt in range(30):
    try:
        with socket.create_connection((host, port), timeout=2):
            print("[entrypoint] PostgreSQL disponible.")
            break
    except OSError:
        time.sleep(1)
else:
    raise SystemExit("[entrypoint] ERROR: PostgreSQL no respondió a tiempo.")
PY
fi

echo "[entrypoint] Aplicando migraciones..."
python manage.py migrate --noinput

echo "[entrypoint] Recolectando archivos estáticos..."
python manage.py collectstatic --noinput

exec "$@"
