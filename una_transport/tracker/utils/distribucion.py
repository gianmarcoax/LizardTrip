"""
Cálculo de distribución en tiempo real entre buses (separación ideal, margen,
bus de adelante y horario objetivo) para el panel de cada conductor y la vista
de gestión de flota en LizardTrip.
"""

from datetime import datetime, time, timedelta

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
        'intervalo_objetivo_min': 10.0,
        'buses_objetivo': 5,
    },
]

MARGEN_TOLERANCIA_PCT = 0.20  # ±20 % de margen sobre la separación ideal
MARGEN_MINIMO_M = 120.0
VELOCIDAD_REFERENCIA_KMH = 22.0


def _construir_ciclo_ruta(ruta):
    """
    Construye una polilínea cerrada (ida + vuelta) a partir de los paraderos
    ordenados de la ruta y calcula las distancias acumuladas en metros.
    """
    from tracker.models import Paradero

    ida = list(Paradero.objects.filter(ruta=ruta, orientacion='ida').order_by('orden'))
    vuelta = list(Paradero.objects.filter(ruta=ruta, orientacion='vuelta').order_by('orden'))
    secuencia = ida + vuelta
    if len(secuencia) < 2:
        return [], [], 0.0

    puntos = [(float(p.latitud), float(p.longitud)) for p in secuencia]
    # Cerrar el ciclo hacia el primer paradero
    if geodesic(puntos[-1], puntos[0]).meters > 20.0:
        puntos.append(puntos[0])

    acum = [0.0]
    for i in range(1, len(puntos)):
        acum.append(acum[-1] + geodesic(puntos[i - 1], puntos[i]).meters)
    return puntos, acum, acum[-1]


def _proyectar_en_ciclo(lat, lng, puntos, acum):
    """
    Proyecta una coordenada (lat, lng) sobre el segmento más cercano del ciclo
    y devuelve (distancia_desde_inicio_m, distancia_perpendicular_m).
    """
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
            t = ((lat - p0[0]) * dlat + (lng - p0[1]) * dlng) / denom
            t = max(0.0, min(1.0, t))
        else:
            t = 0.0
        proj = (p0[0] + t * dlat, p0[1] + t * dlng)
        err = geodesic((lat, lng), proj).meters
        if err < best_err:
            best_err = err
            seg_len = acum[i + 1] - acum[i]
            best_s = acum[i] + t * seg_len

    return best_s, best_err


def obtener_estado_bloques(now_local=None):
    """
    Devuelve el bloque horario oficial actual (o el próximo si se está fuera
    de ventana), junto con la lista completa de bloques.
    """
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

    # Próximos minutos para el bloque siguiente
    minutos_para_proximo = None
    if not bloque_actual and proximo_bloque:
        dt_now = now_local
        dt_next = dt_now.replace(
            hour=proximo_bloque['inicio'].hour,
            minute=proximo_bloque['inicio'].minute,
            second=0,
            microsecond=0,
        )
        if dt_next <= dt_now:
            dt_next += timedelta(days=1)
        minutos_para_proximo = int((dt_next - dt_now).total_seconds() // 60)

    return {
        'hora_actual': now_local.strftime('%H:%M:%S'),
        'en_servicio': bloque_actual is not None,
        'bloque_actual': _serializar_bloque(bloque_actual) if bloque_actual else None,
        'proximo_bloque': _serializar_bloque(proximo_bloque) if proximo_bloque else None,
        'minutos_para_proximo': minutos_para_proximo,
        'bloques': [_serializar_bloque(b) for b in BLOQUES_SERVICIO],
    }


def _serializar_bloque(b):
    if not b:
        return None
    return {
        'clave': b['clave'],
        'nombre': b['nombre'],
        'short': b['short'],
        'inicio': b['inicio_str'],
        'fin': b['fin_str'],
        'intervalo_objetivo_min': b['intervalo_objetivo_min'],
        'buses_objetivo': b['buses_objetivo'],
    }


def _generar_horario_conductor(bloque, indice_bus, total_buses):
    """
    Asigna una referencia de salidas para un conductor dentro del bloque activo
    o próximo (escalonadas según la cantidad total de buses).
    """
    if not bloque:
        return None
    total = max(1, total_buses)
    paso_min = max(5.0, float(bloque['intervalo_objetivo_min']))
    dt_ini = datetime.combine(timezone.localdate(), bloque['inicio'])
    dt_fin = datetime.combine(timezone.localdate(), bloque['fin'])

    salidas = []
    k = 0
    while True:
        offset_min = (indice_bus + k * total) * paso_min
        dt_salida = dt_ini + timedelta(minutes=offset_min)
        if dt_salida > dt_fin:
            break
        salidas.append(dt_salida.strftime('%H:%M'))
        k += 1
        if len(salidas) >= 6:
            break

    now_str = timezone.localtime(timezone.now()).strftime('%H:%M')
    proxima_salida = next((s for s in salidas if s >= now_str), salidas[0] if salidas else None)
    return {
        'bloque': bloque['short'],
        'ventana': f"{bloque['inicio_str']} – {bloque['fin_str']}",
        'proxima_salida': proxima_salida,
        'salidas_asignadas': salidas,
        'intervalo_min': paso_min,
    }


def calcular_distribucion_flota(ruta_id=None, bus_id=None):
    """
    Calcula la distribución en tiempo real de todos los buses activos de la ruta
    (bus de adelante, distancia, separación ideal ± margen e instrucción).
    """
    from tracker.models import Bus, Ruta, UbicacionBus

    now = timezone.now()
    now_local = timezone.localtime(now)
    hace_5_min = now - timedelta(minutes=5)

    estado_bloques = obtener_estado_bloques(now_local)
    bloque_ref = None
    if estado_bloques['bloque_actual']:
        clave_ref = estado_bloques['bloque_actual']['clave']
        bloque_ref = next(b for b in BLOQUES_SERVICIO if b['clave'] == clave_ref)
    elif estado_bloques['proximo_bloque']:
        clave_ref = estado_bloques['proximo_bloque']['clave']
        bloque_ref = next(b for b in BLOQUES_SERVICIO if b['clave'] == clave_ref)

    # Elegir ruta objetivo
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
            'horario': estado_bloques,
            'buses': [],
            'bus_seleccionado': None,
            'todos_los_buses': [],
            'timestamp': now.isoformat(),
        }

    puntos, acum, total_m = _construir_ciclo_ruta(ruta)
    todos_qs = list(Bus.objects.filter(activo=True, ruta_actual=ruta).order_by('id'))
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
        lat = float(ult.latitud)
        lng = float(ult.longitud)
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

    # Ordenar a lo largo del recorrido para encontrar el bus de adelante
    activos.sort(key=lambda x: x['progreso_m'])
    n_activos = len(activos)

    if n_activos >= 1 and total_m > 0:
        dist_ideal_m = total_m / n_activos
        margen_m = max(MARGEN_MINIMO_M, dist_ideal_m * MARGEN_TOLERANCIA_PCT)
        rango_min_m = max(0.0, dist_ideal_m - margen_m)
        rango_max_m = dist_ideal_m + margen_m
        vel_ref_mps = (VELOCIDAD_REFERENCIA_KMH * 1000.0) / 3600.0
        tiempo_ideal_min = (dist_ideal_m / vel_ref_mps) / 60.0
    else:
        dist_ideal_m = margen_m = rango_min_m = rango_max_m = tiempo_ideal_min = None

    buses_info = []
    for idx, item in enumerate(activos):
        b = item['bus']
        vel_mps = ((item['vel_kmh'] or VELOCIDAD_REFERENCIA_KMH) * 1000.0) / 3600.0
        progreso_pct = round((item['progreso_m'] / total_m) * 100.0, 1) if total_m > 0 else 0.0
        proximo_p = b.obtener_proximo_paradero()

        if n_activos <= 1 or total_m <= 0:
            bus_adelante = None
            dist_adelante_m = None
            tiempo_adelante_min = None
            bus_atras = None
            dist_atras_m = None
            estado = 'solitario'
            estado_label = 'Único en ruta'
            instruccion = 'Eres el único bus activo en la ruta. Sigue el horario programado de salida.'
            desviacion_m = 0.0
        else:
            adelante = activos[(idx + 1) % n_activos]
            atras = activos[(idx - 1) % n_activos]

            dist_adelante_m = (adelante['progreso_m'] - item['progreso_m']) % total_m
            dist_atras_m = (item['progreso_m'] - atras['progreso_m']) % total_m
            tiempo_adelante_min = (dist_adelante_m / vel_mps) / 60.0
            desviacion_m = dist_adelante_m - dist_ideal_m

            bus_adelante = adelante['bus'].nombre
            bus_atras = atras['bus'].nombre

            if dist_adelante_m < rango_min_m:
                estado = 'reducir'
                estado_label = 'Reducir / Esperar'
                exceso_cerca = round(dist_ideal_m - dist_adelante_m)
                instruccion = (
                    f'Estás {exceso_cerca} m más cerca de lo ideal respecto a {bus_adelante}. '
                    'Reduce velocidad o espera 1–2 min en el próximo paradero.'
                )
            elif dist_adelante_m > rango_max_m:
                estado = 'acelerar'
                estado_label = 'Acelerar ligeramente'
                hueco = round(dist_adelante_m - dist_ideal_m)
                instruccion = (
                    f'Estás {hueco} m más lejos de lo ideal respecto a {bus_adelante}. '
                    'Avanza con fluidez (sin exceder el límite) para cerrar el hueco.'
                )
            else:
                estado = 'mantener'
                estado_label = 'Distribución óptima'
                instruccion = (
                    f'Separación ideal respecto a {bus_adelante} (dentro del margen ±{round(margen_m)} m). '
                    'Mantén tu ritmo actual.'
                )

        horario_asignado = _generar_horario_conductor(bloque_ref, idx, n_activos)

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
            'desviacion_m': round(desviacion_m) if dist_adelante_m is not None else 0,
            'estado': estado,
            'estado_label': estado_label,
            'instruccion': instruccion,
            'horario_asignado': horario_asignado,
        })

    # Si se pidió un bus específico, destacarlo (aunque no esté transmitiendo ahora)
    bus_sel = None
    if bus_id:
        bus_sel = next((x for x in buses_info if x['bus_id'] == int(bus_id)), None)
        if not bus_sel:
            b_off = next((b for b in todos_qs if b.id == int(bus_id)), None)
            if b_off:
                idx_off = next((i for i, x in enumerate(todos_qs) if x.id == b_off.id), 0)
                bus_sel = {
                    'bus_id': b_off.id,
                    'nombre': b_off.nombre,
                    'conductor': b_off.conductor.username,
                    'estado': 'sin_senal',
                    'estado_label': 'Sin señal reciente',
                    'instruccion': 'Enciende el rastreador o inicia el seguimiento para calcular tu separación frente al bus de adelante.',
                    'velocidad_kmh': None,
                    'proximo_paradero': None,
                    'bus_adelante': None,
                    'distancia_adelante_m': None,
                    'tiempo_adelante_min': None,
                    'bus_atras': None,
                    'distancia_atras_m': None,
                    'horario_asignado': _generar_horario_conductor(bloque_ref, idx_off, max(1, len(todos_qs))),
                }

    resumen_dist = {
        'optimos': sum(1 for x in buses_info if x['estado'] == 'mantener'),
        'reducir': sum(1 for x in buses_info if x['estado'] == 'reducir'),
        'acelerar': sum(1 for x in buses_info if x['estado'] == 'acelerar'),
    }

    return {
        'ruta': {'id': ruta.id, 'nombre': ruta.nombre},
        'longitud_ciclo_m': round(total_m),
        'total_buses_activos': n_activos,
        'distancia_ideal_m': round(dist_ideal_m) if dist_ideal_m is not None else None,
        'margen_m': round(margen_m) if margen_m is not None else None,
        'rango_min_m': round(rango_min_m) if rango_min_m is not None else None,
        'rango_max_m': round(rango_max_m) if rango_max_m is not None else None,
        'tiempo_ideal_min': round(tiempo_ideal_min, 1) if tiempo_ideal_min is not None else None,
        'resumen_distribucion': resumen_dist,
        'horario': estado_bloques,
        'buses': buses_info,
        'bus_seleccionado': bus_sel,
        'todos_los_buses': todos_meta,
        'timestamp': now.isoformat(),
    }
