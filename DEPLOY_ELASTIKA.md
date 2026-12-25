# Despliegue de LizardTrip en GitHub y VPS Elastika.pe (Docker + PostgreSQL)

Guía paso a paso para subir el proyecto a **GitHub** y desplegarlo aislado en **Docker** dentro de tu VPS de **elastika.pe**, sin afectar tus otros proyectos activos.

---

## Arquitectura del stack Docker

- **`lizardtrip_web`** — Django 4.2 + Gunicorn (2 workers × 4 threads) + WhiteNoise (archivos estáticos).
  - Expuesto **únicamente** en `127.0.0.1:8010` (configurable con `APP_PORT` en `.env`) para conectarse detrás de tu Nginx / Caddy / Traefik existente.
- **`lizardtrip_db`** — PostgreSQL 16 Alpine con volumen persistente `lizardtrip_pgdata`.
- Red aislada **`lizardtrip_net`** (no choca con redes ni contenedores de tus otros proyectos).

---

## Paso 1 · Exportar tus datos locales (opcional, recomendado)

Si quieres llevar a PostgreSQL tus rutas, paraderos, segmentos, buses, usuarios, tokens y horarios actuales desde `db.sqlite3`:

```powershell
cd D:\Apps-gianmarcoax\2026_LizardTrip\LizardTrip\una_transport
New-Item -ItemType Directory -Path ..\fixtures -Force | Out-Null
.\venv\Scripts\python.exe manage.py dumpdata --natural-foreign --natural-primary --exclude contenttypes --exclude auth.permission --exclude sessions --exclude admin.logentry --indent 2 -o ..\fixtures\local_dump.json
```

*(El archivo `fixtures/local_dump.json` está en `.gitignore` porque contiene hashes de usuarios y tokens; súbelo por `scp` solo si lo necesitas en el VPS).*

---

## Paso 2 · Subir el proyecto a GitHub

Desde la carpeta del repositorio (`LizardTrip/`):

```powershell
cd D:\Apps-gianmarcoax\2026_LizardTrip\LizardTrip

# Verifica qué se subirá (asegúrate de NO incluir .env ni db.sqlite3)
git status

# Si db.sqlite3 estaba rastreado en commits anteriores, quítalo del índice (no borra tu archivo local)
git rm --cached una_transport/db.sqlite3

# Agrega cambios y haz commit
git add .
git commit -m "Preparar despliegue Docker + PostgreSQL para Elastika VPS"

# Sube a tu repositorio en GitHub
git push origin main
```

> **Si aún no cambiaste el remoto:**
> `git remote -v` para comprobarlo; para cambiarlo usa `git remote set-url origin https://github.com/TU_USUARIO/LizardTrip.git`.

> **Recomendación de seguridad:** si tu repo de GitHub es público, regenera los `api_token` en producción desde `/admin/` y restringe tu `MAPS_API_KEY` por dominio en Google Cloud Console.

---

## Paso 3 · Clonar y levantar en el VPS de Elastika.pe

Conéctate por SSH a tu VPS:

```bash
# 1. Crear carpeta para el proyecto (aislada de tus otras apps)
cd /opt  # o la carpeta donde guardes tus proyectos Docker
git clone https://github.com/TU_USUARIO/LizardTrip.git
cd LizardTrip

# 2. Verificar que el puerto 8010 esté libre (si está ocupado, cambia APP_PORT en .env)
ss -tlnp | grep 8010 || echo "Puerto 8010 libre"

# 3. Crear archivo .env desde la plantilla
cp .env.example .env
nano .env
```

Dentro de `.env` completa al menos:
- `DJANGO_SECRET_KEY`: genera una con:
  ```bash
  python3 -c "import secrets; print(secrets.token_urlsafe(50))"
  ```
- `DJANGO_ALLOWED_HOSTS=lizardtrip.tudominio.com,localhost,127.0.0.1`
- `DJANGO_CORS_ALLOWED_ORIGINS=https://lizardtrip.tudominio.com`
- `DJANGO_CSRF_TRUSTED_ORIGINS=https://lizardtrip.tudominio.com`
- `MAPS_API_KEY=TU_CLAVE_GOOGLE_MAPS`
- `POSTGRES_PASSWORD=UNA_CONTRASENA_FUERTE`

Levanta los contenedores:

```bash
docker compose up -d --build
docker compose ps
docker compose logs -f web
```

Cuando veas `[entrypoint] Aplicando migraciones...`, `collectstatic` y `Listening at: http://0.0.0.0:8000`, ya está corriendo.

Comprueba localmente dentro del VPS:

```bash
curl http://127.0.0.1:8010/api/disponibilidad/
```

---

## Paso 4 · Cargar datos o crear superusuario en PostgreSQL

**Opción A — Cargar tus datos exportados desde SQLite (Paso 1):**
Primero copia `local_dump.json` desde tu PC al VPS:
```powershell
scp D:\Apps-gianmarcoax\2026_LizardTrip\LizardTrip\fixtures\local_dump.json usuario@IP_VPS:/opt/LizardTrip/fixtures/
```
Y en el VPS:
```bash
docker compose cp fixtures/local_dump.json web:/tmp/local_dump.json
docker compose exec web python manage.py loaddata /tmp/local_dump.json
docker compose exec web rm /tmp/local_dump.json
```

**Opción B — Empezar limpio:**
```bash
docker compose exec web python manage.py createsuperuser
```

---

## Paso 5 · Conectar tu reverse proxy existente y activar HTTPS

- **Si usas Nginx:** adapta [`deploy/nginx-lizardtrip.conf.example`](deploy/nginx-lizardtrip.conf.example) a tu dominio y ejecuta `sudo certbot --nginx -d lizardtrip.tudominio.com`.
- **Si usas Caddy:** añade el bloque de [`deploy/Caddyfile-lizardtrip.example`](deploy/Caddyfile-lizardtrip.example) y recarga Caddy.
- **Si usas Traefik / Nginx Proxy Manager:** apunta el dominio al puerto `8010` del host (o une `lizardtrip_web` a la red externa de tu proxy).

> **Tip importante para ESP32 + SIM800L (2G):** los módulos 2G suelen fallar con certificados TLS modernos. En tu Nginx propio puedes mantener `/api/gps/` accesible vía HTTP (protegido con `X-Device-Token`) si usas SIM800L, o usar **HTTPS completo** si usas **Wi-Fi (ESP32)** o **4G LTE (A7670SA / SIM7600)**.

---

## Paso 6 · Cómo actualizar después de nuevos cambios

```bash
cd /opt/LizardTrip
git pull origin main
docker compose up -d --build
```

Las migraciones y `collectstatic` se ejecutan solos al iniciar el contenedor (`entrypoint.sh`), y tus datos en PostgreSQL quedan intactos en el volumen `lizardtrip_pgdata`.

---

## Paso 7 · Respaldos rápidos de PostgreSQL

```bash
docker compose exec -T db pg_dump -U lizardtrip lizardtrip > backup_$(date +%F).sql
```

---

## Apuntar tu ESP32 y simulador al VPS

Una vez activo tu dominio:
- En [`esp32_bus_tracker.ino`](../esp32_bus_tracker/esp32_bus_tracker.ino): cambia `SERVER_BASE_URL` a `"https://lizardtrip.tudominio.com"` (o `"http://..."` si dejas `/api/gps/` abierto en HTTP para SIM800L).
- En `simulador_buses.py`: cambia la URL superior a `https://lizardtrip.tudominio.com` y pulsa **Cargar rutas**.
