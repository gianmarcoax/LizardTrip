"""
Distribución en tiempo real entre buses, contador de vueltas por turno,
distancia real de la ruta, perfil de velocidad con zonas lentas (centro /
semáforos) y programación automática para 3, 4 o 5 buses.
"""

import math
import time as py_time
from collections import defaultdict
from datetime import datetime, time, timedelta

import requests
from django.utils import timezone
from geopy.distance import geodesic

# Bloques oficiales de servicio indicados para la UNA Puno
BLOQUES_SERVICIO = [
    {
        'clave': 'manana',
        'nombre': 'Salidas por la mañana',
        'short': 'Mañana',
        'inicio': time(6, 30),
        'fin': time(8, 0),
        'inicio_str': '06:30',
        'fin_str': '08:00',
        'duracion_min': 90,
        'intervalo_objetivo_min': 9.0,
        'buses_objetivo': 5,
    },
    {
        'clave': 'mediodia',
        'nombre': 'Salidas por el mediodía',
        'short': 'Mediodía',
        'inicio': time(11, 45),
        'fin': time(14, 0),
        'inicio_str': '11:45',
        'fin_str': '14:00',
        'duracion_min': 135,
        'intervalo_objetivo_min': 10.0,
        'buses_objetivo': 5,
    },
    {
        'clave': 'noche',
        'nombre': 'Salidas por la noche',
        'short': 'Noche',
        'inicio': time(18, 0),
        'fin': time(20, 0),
        'inicio_str': '18:00',
        'fin_str': '20:00',
        'duracion_min': 120,
        'intervalo_objetivo_min': 10.0,
        'buses_objetivo': 5,
    },
]

# Paraderos en zonas céntricas / con semáforos (velocidad reducida simulada)
ZONAS_LENTAS_KEYWORDS = (
    'av. sol - av. floral',
    'ovalo ramón castilla',
    'ovalo ramon castilla',
    'dante nava',
    'jr. tacna - av. el puerto',
)

VELOCIDAD_NORMAL_KMH = 24.0
VELOCIDAD_CENTRO_KMH = 13.0
DEMORA_SEMAFORO_S = 35.0
DEMORA_PARADA_S = 18.0
FACTOR_VIAL_RESPALDO = 1.25  # Ajuste calle real si OSRM no responde

MARGEN_TOLERANCIA_PCT = 0.20  # ±20 % de margen sobre la separación ideal
MARGEN_MINIMO_M = 120.0
VELOCIDAD_REFERENCIA_KMH = 18.0

# Cache en memoria para evitar consultar OSRM en cada polling de 3 s
_ROUTE_CACHE = {}
_CACHE_TTL_S = 600


def _es_zona_lenta(nombre_paradero: str) -> bool:
    low = (nombre_paradero or '').lower()
    return any(kw in low for kw in ZONAS_LENTAS_KEYWORDS)


def _decode_polyline(polyline_str):
    index, lat, lng = 0, 0, 0
    coords = []
    while index < len(polyline_str):
        b, shift, result = 0, 0, 0
        while True:
            b = ord(polyline_str[index]) - 63
            index += 1
            result |= (b & 0x1f) << shift
            shift += 5
            if b < 0x20:
                break
        lat += ~(result >> 1) if result & 1 else (result >> 1)
        b, shift, result = 0, 0, 0
        while True:
            b = ord(polyline_str[index]) - 63
            index += 1
            result |= (b & 0x1f) << shift
            shift += 5
            if b < 0x20:
                break
        lng += ~(result >> 1) if result & 1 else (result >> 1)
        coords.append((lat / 1e5, lng / 1e5))
    return coords


def _longitud_camino_m(puntos):
    if len(puntos) < 2:
        return 0.0
    total = 0.0
    for i in range(1, len(puntos)):
        total += geodesic(puntos[i - 1], puntos[i]).meters
    return total


def _obtener_osrm_segmento(paraderos):
    """Consulta distancia vial y polilínea en OSRM con timeout corto."""
    if len(paraderos) < 2:
        return [], 0.0, False
    coords_str = ';'.join(f'{float(p.longitud)},{float(p.latitud)}' for p in paraderos)
    url = f'https://router.project-osrm.org/route/v1/driving/{coords_str}?overview=full&geometries=polyline'
    try:
        resp = requests.get(url, timeout=4)
        resp.raise_for_status()
        data = resp.json()
        if data.get('routes'):
            r0 = data['routes'][0]
            pts = _decode_polyline(r0['geometry'])
            dist_m = float(r0.get('distance') or _longitud_camino_m(pts))
            return pts, dist_m, True
    except Exception:
        pass
    return [], 0.0, False


def _obtener_geometria_cacheada(ruta):
    """
    Construye y cachea la polilínea completa del ciclo (Universidad -> Dante Nava -> Universidad),
    distancias reales/estimadas y el perfil de tiempos por tramo con zonas lentas.
    """
    from tracker.models import Paradero, SegmentoPersonalizado

    now_mono = py_time.monotonic()
    cached = _ROUTE_CACHE.get(ruta.id)
    if cached and (now_mono - cached['ts']) < _CACHE_TTL_S:
        return cached['data']

    ida = list(Paradero.objects.filter(ruta=ruta, orientacion='ida').order_by('orden'))
    vuelta = list(Paradero.objects.filter(ruta=ruta, orientacion='vuelta').order_by('orden'))
    segs = list(SegmentoPersonalizado.objects.filter(ruta=ruta, activo=True))

    seg_ini_ida = next((s.get_coordenadas_list() for s in segs if s.orientacion == 'ida' and s.tipo_segmento == 'inicio'), [])
    seg_fin_vuelta = next((s.get_coordenadas_list() for s in segs if s.orientacion == 'vuelta' and s.tipo_segmento == 'final'), [])

    # Intentar distancia vial exacta via OSRM
    osrm_ida, dist_osrm_ida, ok_ida = _obtener_osrm_segmento(ida)
    osrm_vuelta, dist_osrm_vuelta, ok_vuelta = _obtener_osrm_segmento(vuelta)
    uso_osrm = ok_ida and ok_vuelta

    # Polilínea ida y vuelta para el canvas y proyecciones
    poly_ida = []
    if seg_ini_ida:
        poly_ida.extend(seg_ini_ida)
    if ok_ida and osrm_ida:
        poly_ida.extend(osrm_ida)
    else:
        poly_ida.extend((float(p.latitud), float(p.longitud)) for p in ida)

    poly_vuelta = []
    if ok_vuelta and osrm_vuelta:
        poly_vuelta.extend(osrm_vuelta)
    else:
        poly_vuelta.extend((float(p.latitud), float(p.longitud)) for p in vuelta)
    if seg_fin_vuelta:
        poly_vuelta.extend(seg_fin_vuelta)

    # Distancias totales de ida y vuelta
    dist_campus_ida = _longitud_camino_m(seg_ini_ida)
    dist_campus_vuelta = _longitud_camino_m(seg_fin_vuelta)

    if ok_ida:
        dist_ida_m = dist_campus_ida + dist_osrm_ida
    else:
        dist_stops_ida = _longitud_camino_m([(float(p.latitud), float(p.longitud)) for p in ida])
        dist_ida_m = dist_campus_ida + (dist_stops_ida * FACTOR_VIAL_RESPALDO)

    if ok_vuelta:
        dist_vuelta_m = dist_osrm_vuelta + dist_campus_vuelta
    else:
        dist_stops_vuelta = _longitud_camino_m([(float(p.latitud), float(p.longitud)) for p in vuelta])
        dist_vuelta_m = (dist_stops_vuelta * FACTOR_VIAL_RESPALDO) + dist_campus_vuelta

    # Construir ciclo cerrado para proyección de buses
    puntos_ciclo = []
    for pt in poly_ida + poly_vuelta:
        lat, lng = float(pt[0]), float(pt[1])
        if not puntos_ciclo or geodesic(puntos_ciclo[-1], (lat, lng)).meters > 2.0:
            puntos_ciclo.append((lat, lng))
    if len(puntos_ciclo) >= 2 and geodesic(puntos_ciclo[-1], puntos_ciclo[0]).meters > 20.0:
        puntos_ciclo.append(puntos_ciclo[0])

    acum_ciclo = [0.0]
    for i in range(1, len(puntos_ciclo)):
        acum_ciclo.append(acum_ciclo[-1] + geodesic(puntos_ciclo[i - 1], puntos_ciclo[i]).meters)
    total_ciclo_poly_m = acum_ciclo[-1] if acum_ciclo else 0.0

    # Perfil realista de tiempos por tramo (considerando zonas lentas / semáforos)
    secuencia = ida + vuelta
    tramos = []
    factor_tramo = 1.0 if uso_osrm else FACTOR_VIAL_RESPALDO
    tiempo_ida_s = 0.0
    tiempo_vuelta_s = 0.0

    # Tramo interno inicial en Universidad
    if dist_campus_ida > 10:
        vel_campus = 18.0
        t_s = dist_campus_ida / (vel_campus * 1000.0 / 3600.0)
        tiempo_ida_s += t_s
        tramos.append({
            'desde': 'Terminal Universidad (Inicio)',
            'hasta': ida[0].nombre if ida else 'Salida',
            'orientacion': 'ida',
            'distancia_m': round(dist_campus_ida),
            'velocidad_kmh': vel_campus,
            'zona_lenta': False,
            'demora_extra_s': 0,
            'tiempo_min': round(t_s / 60.0, 2),
        })

    for i in range(len(secuencia) - 1):
        p0 = secuencia[i]
        p1 = secuencia[i + 1]
        d_recta = geodesic((float(p0.latitud), float(p0.longitud)), (float(p1.latitud), float(p1.longitud))).meters
        if d_recta < 15:
            continue
        d_est = d_recta * factor_tramo
        lento = _es_zona_lenta(p0.nombre) or _es_zona_lenta(p1.nombre)
        vel_kmh = VELOCIDAD_CENTRO_KMH if lento else VELOCIDAD_NORMAL_KMH
        demora_s = DEMORA_SEMAFORO_S if lento else DEMORA_PARADA_S
        t_s = (d_est / (vel_kmh * 1000.0 / 3600.0)) + demora_s

        if p1.orientacion == 'ida':
            tiempo_ida_s += t_s
        else:
            tiempo_vuelta_s += t_s

        tramos.append({
            'desde': p0.nombre,
            'hasta': p1.nombre,
            'orientacion': p1.orientacion,
            'distancia_m': round(d_est),
            'velocidad_kmh': vel_kmh,
            'zona_lenta': lento,
            'demora_extra_s': round(demora_s),
            'tiempo_min': round(t_s / 60.0, 2),
        })

    # Tramo interno final de ingreso a Universidad
    if dist_campus_vuelta > 10:
        vel_campus = 18.0
        t_s = dist_campus_vuelta / (vel_campus * 1000.0 / 3600.0)
        tiempo_vuelta_s += t_s
        tramos.append({
            'desde': vuelta[-1].nombre if vuelta else 'Entrada',
            'hasta': 'Terminal Universidad (Fin)',
            'orientacion': 'vuelta',
            'distancia_m': round(dist_campus_vuelta),
            'velocidad_kmh': vel_campus,
            'zona_lenta': False,
            'demora_extra_s': 0,
            'tiempo_min': round(t_s / 60.0, 2),
        })

    # Ajustar si OSRM entregó mayor distancia real
    dist_total_m = dist_ida_m + dist_vuelta_m
    suma_tramos_m = sum(t['distancia_m'] for t in tramos)
    if uso_osrm and suma_tramos_m > 0:
        escala = dist_total_m / suma_tramos_m
        tiempo_ida_s *= escala
        tiempo_vuelta_s *= escala
        for t in tramos:
            t['distancia_m'] = round(t['distancia_m'] * escala)
            t['tiempo_min'] = round(t['tiempo_min'] * escala, 2)

    tiempo_total_min = (tiempo_ida_s + tiempo_vuelta_s) / 60.0
    vel_efectiva_kmh = (
        (dist_total_m / 1000.0) / (tiempo_total_min / 60.0)
        if tiempo_total_min > 0
        else VELOCIDAD_REFERENCIA_KMH
    )

    # Escenarios operativos para 3, 4 y 5 buses
    escenarios = []
    for n_buses in (3, 4, 5):
        intervalo_salida_min = tiempo_total_min / n_buses if n_buses > 0 else 0
        separacion_ideal_m = dist_total_m / n_buses if n_buses > 0 else 0
        turnos_esc = []
        vueltas_dia_bus = 0.0
        vueltas_dia_flota = 0.0
        for b in BLOQUES_SERVICIO:
            v_bus = b['duracion_min'] / tiempo_total_min if tiempo_total_min > 0 else 0
            v_bus_enteras = max(1, math.floor(v_bus))
            v_flota = v_bus_enteras * n_buses
            vueltas_dia_bus += v_bus_enteras
            vueltas_dia_flota += v_flota
            turnos_esc.append({
                'clave': b['clave'],
                'nombre': b['short'],
                'ventana': f"{b['inicio_str']} – {b['fin_str']}",
                'duracion_min': b['duracion_min'],
                'vueltas_por_bus_est': round(v_bus, 1),
                'vueltas_por_bus_prog': v_bus_enteras,
                'vueltas_flota': v_flota,
            })
        escenarios.append({
            'buses': n_buses,
            'intervalo_salida_min': round(intervalo_salida_min, 1),
            'separacion_ideal_m': round(separacion_ideal_m),
            'turnos': turnos_esc,
            'vueltas_dia_por_bus': int(vueltas_dia_bus),
            'vueltas_dia_flota': int(vueltas_dia_flota),
        })

    paraderos_payload = [
        {
            'id': p.id,
            'nombre': p.nombre,
            'lat': float(p.latitud),
            'lng': float(p.longitud),
            'orientacion': p.orientacion,
            'orden': p.orden,
            'zona_lenta': _es_zona_lenta(p.nombre),
        }
        for p in secuencia
    ]

    result = {
        'puntos_ciclo': puntos_ciclo,
        'acum_ciclo': acum_ciclo,
        'total_ciclo_poly_m': total_ciclo_poly_m,
        'poly_ida': [[round(a, 6), round(b, 6)] for a, b in poly_ida],
        'poly_vuelta': [[round(a, 6), round(b, 6)] for a, b in poly_vuelta],
        'paraderos': paraderos_payload,
        'plan_ruta': {
            'ruta_nombre': ruta.nombre,
            'terminal': 'Universidad',
            'distancia_ida_km': round(dist_ida_m / 1000.0, 2),
            'distancia_vuelta_km': round(dist_vuelta_m / 1000.0, 2),
            'distancia_total_m': round(dist_total_m),
            'distancia_total_km': round(dist_total_m / 1000.0, 2),
            'fuente_distancia': 'osrm' if uso_osrm else 'estimacion_vial',
            'tiempo_ida_min': round(tiempo_ida_s / 60.0, 1),
            'tiempo_vuelta_regreso_min': round(tiempo_vuelta_s / 60.0, 1),
            'tiempo_vuelta_min': round(tiempo_total_min, 1),
            'velocidad_efectiva_kmh': round(vel_efectiva_kmh, 1),
            'velocidad_centro_kmh': VELOCIDAD_CENTRO_KMH,
            'velocidad_normal_kmh': VELOCIDAD_NORMAL_KMH,
            'tramos': tramos,
            'escenarios_flota': escenarios,
        },
    }
    _ROUTE_CACHE[ruta.id] = {'ts': now_mono, 'data': result}
    return result


def _clasificar_bloque_por_hora(t_local: time):
    for b in BLOQUES_SERVICIO:
        # Tolerancia amplia al final para capturar retornos de vueltas iniciadas al cierre del turno
        if b['clave'] == 'manana' and time(6, 0) <= t_local < time(10, 0):
            return 'manana'
        if b['clave'] == 'mediodia' and time(11, 15) <= t_local < time(15, 30):
            return 'mediodia'
        if b['clave'] == 'noche' and time(17, 30) <= t_local < time(22, 0):
            return 'noche'
    return None


def contar_vueltas_por_bus(fecha_inicio=None, fecha_fin=None, ruta_id=None, origen=None):
    """
    Cuenta vueltas completadas por cada bus usando PasoParadero: cada retorno
    a la terminal de ingreso de la Universidad (`Entrada Bus Universidad`)
    separado al menos 12 min del anterior contabiliza 1 vuelta completa.
    (Si una ruta no tiene paradero de entrada, usa paraderos `Universidad`.)
    """
    from tracker.models import PasoParadero

    qs = PasoParadero.objects.select_related('bus', 'paradero').order_by('bus_id', 'timestamp')
    if ruta_id:
        qs = qs.filter(ruta_id=ruta_id)
    if origen:
        qs = qs.filter(origen=origen)
    if fecha_inicio:
        tz = timezone.get_current_timezone()
        qs = qs.filter(timestamp__gte=timezone.make_aware(datetime.combine(fecha_inicio, time.min), tz))
    if fecha_fin:
        tz = timezone.get_current_timezone()
        qs = qs.filter(timestamp__lte=timezone.make_aware(datetime.combine(fecha_fin, time.max), tz))

    eventos = list(qs)
    tiene_entrada = any('entrada bus universidad' in (ev.paradero.nombre or '').lower() for ev in eventos)

    stats = defaultdict(lambda: {
        'bus_id': 0,
        'nombre': '',
        'manana': 0,
        'mediodia': 0,
        'noche': 0,
        'total': 0,
        'dias': set(),
    })
    last_terminal_ts = {}

    for ev in eventos:
        pname = (ev.paradero.nombre or '').lower()
        if tiene_entrada:
            es_terminal = 'entrada bus universidad' in pname
        else:
            es_terminal = ('entrada bus universidad' in pname) or ('salida bus universidad' in pname) or (pname.strip().startswith('universidad'))
        if not es_terminal:
            continue

        prev = last_terminal_ts.get(ev.bus_id)
        if prev is not None and (ev.timestamp - prev).total_seconds() < 720:
            continue
        last_terminal_ts[ev.bus_id] = ev.timestamp

        local_dt = timezone.localtime(ev.timestamp)
        bloque = _clasificar_bloque_por_hora(local_dt.time())
        st = stats[ev.bus_id]
        st['bus_id'] = ev.bus_id
        st['nombre'] = ev.bus.nombre
        st['total'] += 1
        st['dias'].add(local_dt.date())
        if bloque in ('manana', 'mediodia', 'noche'):
            st[bloque] += 1

    resultado = []
    for st in stats.values():
        n_dias = max(1, len(st['dias']))
        resultado.append({
            'bus_id': st['bus_id'],
            'nombre': st['nombre'],
            'manana': st['manana'],
            'mediodia': st['mediodia'],
            'noche': st['noche'],
            'total': st['total'],
            'dias': len(st['dias']),
            'prom_dia': round(st['total'] / n_dias, 1),
        })
    resultado.sort(key=lambda x: x['total'], reverse=True)
    return resultado


def _proyectar_en_ciclo(lat, lng, puntos, acum):
    if len(puntos) < 2:
        return 0.0, 0.0
    best_s = 0.0
    best_err = float('inf')
    for i in range(len(puntos) - 1):
        p0 = puntos[i]
        p1 = puntos[i + 1]
        dlat = p1[0] - p0[0]
        dlng = p1[1] - p0[1]
        denom = dlat * dlat + dlng * dlng
        if denom > 0:
            t = max(0.0, min(1.0, ((lat - p0[0]) * dlat + (lng - p0[1]) * dlng) / denom))
        else:
            t = 0.0
        proj = (p0[0] + t * dlat, p0[1] + t * dlng)
        err = geodesic((lat, lng), proj).meters
        if err < best_err:
            best_err = err
            best_s = acum[i] + t * (acum[i + 1] - acum[i])
    return best_s, best_err


def _serializar_bloque(b):
    if not b:
        return None
    return {
        'clave': b['clave'],
        'nombre': b['nombre'],
        'short': b['short'],
        'inicio': b['inicio_str'],
        'fin': b['fin_str'],
        'duracion_min': b['duracion_min'],
        'intervalo_objetivo_min': b['intervalo_objetivo_min'],
        'buses_objetivo': b['buses_objetivo'],
    }


def obtener_estado_bloques(now_local=None):
    now_local = now_local or timezone.localtime(timezone.now())
    t_actual = now_local.time()
    bloque_actual = None
    proximo_bloque = None
    for b in BLOQUES_SERVICIO:
        if b['inicio'] <= t_actual <= b['fin']:
            bloque_actual = b
            break
        if proximo_bloque is None and t_actual < b['inicio']:
            proximo_bloque = b
    if proximo_bloque is None and bloque_actual is None:
        proximo_bloque = BLOQUES_SERVICIO[0]
    return {
        'hora_actual': now_local.strftime('%H:%M:%S'),
        'en_servicio': bloque_actual is not None,
        'bloque_actual': _serializar_bloque(bloque_actual) if bloque_actual else None,
        'proximo_bloque': _serializar_bloque(proximo_bloque) if proximo_bloque else None,
        'bloques': [_serializar_bloque(b) for b in BLOQUES_SERVICIO],
    }


def calcular_distribucion_flota(ruta_id=None, bus_id=None):
    """
    Calcula la distribución en vivo de todos los buses activos de la ruta,
    incluyendo geometría de polilíneas para el mapa, vueltas del día por bus
    y programación de flota para 3, 4 o 5 unidades.
    """
    from tracker.models import Bus, Ruta, UbicacionBus

    now = timezone.now()
    now_local = timezone.localtime(now)
    hoy = now_local.date()
    hace_5_min = now - timedelta(minutes=5)
    estado_bloques = obtener_estado_bloques(now_local)

    ruta = None
    if bus_id:
        bus_obj = Bus.objects.select_related('ruta_actual').filter(id=bus_id).first()
        if bus_obj and bus_obj.ruta_actual:
            ruta = bus_obj.ruta_actual
    if not ruta and ruta_id:
        ruta = Ruta.objects.filter(id=ruta_id, activa=True).first()
    if not ruta:
        ruta = Ruta.objects.filter(activa=True).order_by('id').first()

    if not ruta:
        return {
            'ruta': None,
            'longitud_ciclo_m': 0,
            'total_buses_activos': 0,
            'distancia_ideal_m': None,
            'margen_m': None,
            'rango_min_m': None,
            'rango_max_m': None,
            'tiempo_ideal_min': None,
            'poly_ida': [],
            'poly_vuelta': [],
            'paraderos': [],
            'plan_ruta': None,
            'horario': estado_bloques,
            'buses': [],
            'bus_seleccionado': None,
            'todos_los_buses': [],
            'timestamp': now.isoformat(),
        }

    geo = _obtener_geometria_cacheada(ruta)
    puntos = geo['puntos_ciclo']
    acum = geo['acum_ciclo']
    total_m = geo['total_ciclo_poly_m']
    plan_ruta = geo['plan_ruta']

    # Vueltas reales registradas hoy por bus
    vueltas_hoy_map = {
        v['bus_id']: v
        for v in contar_vueltas_por_bus(fecha_inicio=hoy, fecha_fin=hoy, ruta_id=ruta.id)
    }

    todos_qs = list(Bus.objects.select_related('conductor').filter(activo=True, ruta_actual=ruta).order_by('id'))
    todos_meta = [
        {
            'id': b.id,
            'nombre': b.nombre,
            'activo_ahora': bool(b.ultima_actualizacion and b.ultima_actualizacion >= hace_5_min),
        }
        for b in todos_qs
    ]

    activos = []
    for b in todos_qs:
        if not b.ultima_actualizacion or b.ultima_actualizacion < hace_5_min:
            continue
        ult = UbicacionBus.objects.filter(bus=b, activo=True).order_by('-timestamp').first()
        if not ult:
            continue
        lat, lng = float(ult.latitud), float(ult.longitud)
        progreso_m, desvio_m = _proyectar_en_ciclo(lat, lng, puntos, acum)
        vel_kmh = ult.velocidad_kmh if (ult.velocidad_kmh and ult.velocidad_kmh > 1.0) else None
        activos.append({
            'bus': b,
            'lat': lat,
            'lng': lng,
            'progreso_m': progreso_m,
            'desvio_m': desvio_m,
            'vel_kmh': vel_kmh,
            'origen': ult.origen,
            'hace_s': max(0, int((now - b.ultima_actualizacion).total_seconds())),
        })

    activos.sort(key=lambda x: x['progreso_m'])
    n_activos = len(activos)

    if n_activos >= 1 and total_m > 0:
        dist_ideal_m = total_m / n_activos
        margen_m = max(MARGEN_MINIMO_M, dist_ideal_m * MARGEN_TOLERANCIA_PCT)
        rango_min_m = max(0.0, dist_ideal_m - margen_m)
        rango_max_m = dist_ideal_m + margen_m
        tiempo_ideal_min = plan_ruta['tiempo_vuelta_min'] / n_activos
    else:
        dist_ideal_m = margen_m = rango_min_m = rango_max_m = tiempo_ideal_min = None

    buses_info = []
    for idx, item in enumerate(activos):
        b = item['bus']
        vel_mps = ((item['vel_kmh'] or plan_ruta['velocidad_efectiva_kmh']) * 1000.0) / 3600.0
        progreso_pct = round((item['progreso_m'] / total_m) * 100.0, 1) if total_m > 0 else 0.0
        proximo_p = b.obtener_proximo_paradero()
        v_hoy = vueltas_hoy_map.get(b.id, {'manana': 0, 'mediodia': 0, 'noche': 0, 'total': 0})

        if n_activos <= 1 or total_m <= 0:
            bus_adelante = bus_atras = None
            dist_adelante_m = dist_atras_m = tiempo_adelante_min = None
            estado = 'solitario'
            estado_label = 'Único en ruta'
            instruccion = 'Única unidad activa. Mantener ritmo regular e iniciar y cerrar turno en la Universidad.'
        else:
            adelante = activos[(idx + 1) % n_activos]
            atras = activos[(idx - 1) % n_activos]
            dist_adelante_m = (adelante['progreso_m'] - item['progreso_m']) % total_m
            dist_atras_m = (item['progreso_m'] - atras['progreso_m']) % total_m
            tiempo_adelante_min = (dist_adelante_m / vel_mps) / 60.0
            bus_adelante = adelante['bus'].nombre
            bus_atras = atras['bus'].nombre

            if dist_adelante_m < rango_min_m:
                estado = 'reducir'
                estado_label = 'Muy cerca'
                dif = round(dist_ideal_m - dist_adelante_m)
                instruccion = f'Estás {dif} m muy cerca de {bus_adelante}. Reduce velocidad o espera en el siguiente paradero.'
            elif dist_adelante_m > rango_max_m:
                estado = 'acelerar'
                estado_label = 'Muy lejos'
                dif = round(dist_adelante_m - dist_ideal_m)
                instruccion = f'Estás {dif} m muy lejos de {bus_adelante}. Avanza con fluidez para cubrir el intervalo.'
            else:
                estado = 'mantener'
                estado_label = 'Separación óptima'
                instruccion = f'Distancia correcta frente a {bus_adelante} (margen ±{round(margen_m)} m). Mantén tu ritmo.'

        buses_info.append({
            'bus_id': b.id,
            'nombre': b.nombre,
            'conductor': b.conductor.username,
            'lat': item['lat'],
            'lng': item['lng'],
            'origen': item['origen'],
            'hace_s': item['hace_s'],
            'velocidad_kmh': round(item['vel_kmh'], 1) if item['vel_kmh'] is not None else None,
            'progreso_m': round(item['progreso_m']),
            'progreso_pct': progreso_pct,
            'proximo_paradero': proximo_p.nombre if proximo_p else None,
            'bus_adelante': bus_adelante,
            'distancia_adelante_m': round(dist_adelante_m) if dist_adelante_m is not None else None,
            'tiempo_adelante_min': round(tiempo_adelante_min, 1) if tiempo_adelante_min is not None else None,
            'bus_atras': bus_atras,
            'distancia_atras_m': round(dist_atras_m) if dist_atras_m is not None else None,
            'estado': estado,
            'estado_label': estado_label,
            'instruccion': instruccion,
            'vueltas_hoy': v_hoy,
        })

    bus_sel = None
    if bus_id:
        bus_sel = next((x for x in buses_info if x['bus_id'] == int(bus_id)), None)
        if not bus_sel:
            b_off = next((b for b in todos_qs if b.id == int(bus_id)), None)
            if b_off:
                v_hoy = vueltas_hoy_map.get(b_off.id, {'manana': 0, 'mediodia': 0, 'noche': 0, 'total': 0})
                bus_sel = {
                    'bus_id': b_off.id,
                    'nombre': b_off.nombre,
                    'conductor': b_off.conductor.username,
                    'estado': 'sin_senal',
                    'estado_label': 'Sin señal reciente',
                    'instruccion': 'Enciende el equipo GPS o inicia el seguimiento. Inicio y cierre de turno: Universidad.',
                    'velocidad_kmh': None,
                    'proximo_paradero': None,
                    'bus_adelante': None,
                    'distancia_adelante_m': None,
                    'tiempo_adelante_min': None,
                    'bus_atras': None,
                    'distancia_atras_m': None,
                    'vueltas_hoy': v_hoy,
                }

    resumen_dist = {
        'optimos': sum(1 for x in buses_info if x['estado'] == 'mantener'),
        'reducir': sum(1 for x in buses_info if x['estado'] == 'reducir'),
        'acelerar': sum(1 for x in buses_info if x['estado'] == 'acelerar'),
    }

    return {
        'ruta': {'id': ruta.id, 'nombre': ruta.nombre},
        'terminal': 'Universidad',
        'longitud_ciclo_m': round(plan_ruta['distancia_total_m']),
        'total_buses_activos': n_activos,
        'distancia_ideal_m': round(dist_ideal_m) if dist_ideal_m is not None else None,
        'margen_m': round(margen_m) if margen_m is not None else None,
        'rango_min_m': round(rango_min_m) if rango_min_m is not None else None,
        'rango_max_m': round(rango_max_m) if rango_max_m is not None else None,
        'tiempo_ideal_min': round(tiempo_ideal_min, 1) if tiempo_ideal_min is not None else None,
        'resumen_distribucion': resumen_dist,
        'poly_ida': geo['poly_ida'],
        'poly_vuelta': geo['poly_vuelta'],
        'paraderos': geo['paraderos'],
        'plan_ruta': plan_ruta,
        'horario': estado_bloques,
        'buses': buses_info,
        'bus_seleccionado': bus_sel,
        'todos_los_buses': todos_meta,
        'timestamp': now.isoformat(),
    }
