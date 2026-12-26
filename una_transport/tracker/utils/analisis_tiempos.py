"""
Utilidades de análisis de tiempos, disponibilidad del servicio (O2)
y detección de déficit/exceso de buses por franja horaria (O3).
"""

from collections import defaultdict
from datetime import datetime, time, timedelta

from django.db.models import Avg
from django.utils import timezone
from geopy.distance import geodesic


def registrar_paso_paradero_si_aplica(
    bus,
    lat,
    lng,
    velocidad_kmh=None,
    origen='gps',
    ts=None,
    radio_m=80.0,
    cooldown_s=180,
):
    """
    Detecta si el bus está dentro del radio (geofence) de algún paradero de su ruta
    y registra un evento PasoParadero evitando duplicados en una ventana de cooldown.
    """
    from tracker.models import Paradero, PasoParadero

    if not bus or not bus.ruta_actual_id:
        return None

    now = ts or timezone.now()
    paraderos = Paradero.objects.filter(ruta_id=bus.ruta_actual_id)

    paradero_cercano = None
    dist_min = float('inf')
    for p in paraderos:
        d = geodesic((float(lat), float(lng)), (float(p.latitud), float(p.longitud))).meters
        if d <= radio_m and d < dist_min:
            dist_min = d
            paradero_cercano = p

    if not paradero_cercano:
        return None

    # Evitar duplicados si el bus sigue detenido o pasando por el mismo paradero
    # (excluye registros históricos simulados para no bloquear capturas reales)
    dup_qs = PasoParadero.objects.filter(
        bus=bus,
        paradero=paradero_cercano,
        timestamp__gte=now - timedelta(seconds=cooldown_s),
    )
    if origen != 'sim':
        dup_qs = dup_qs.exclude(origen='sim')
    if dup_qs.exists():
        return None

    # Headway: tiempo desde el bus anterior en este mismo paradero (ventana de 2 h)
    prev_en_paradero = PasoParadero.objects.filter(
        paradero=paradero_cercano,
        timestamp__lt=now,
        timestamp__gte=now - timedelta(hours=2),
    ).order_by('-timestamp').first()
    intervalo_s = (
        (now - prev_en_paradero.timestamp).total_seconds()
        if prev_en_paradero
        else None
    )

    # Tiempo de tramo: tiempo desde el paradero anterior visitado por este mismo bus (ventana 60 min)
    prev_del_bus = PasoParadero.objects.filter(
        bus=bus,
        timestamp__lt=now,
        timestamp__gte=now - timedelta(minutes=60),
    ).exclude(paradero=paradero_cercano).order_by('-timestamp').first()
    tramo_s = (
        (now - prev_del_bus.timestamp).total_seconds()
        if prev_del_bus
        else None
    )

    return PasoParadero.objects.create(
        bus=bus,
        paradero=paradero_cercano,
        ruta=paradero_cercano.ruta,
        orientacion=paradero_cercano.orientacion,
        timestamp=now,
        intervalo_bus_anterior_s=intervalo_s,
        tiempo_desde_paradero_anterior_s=tramo_s,
        velocidad_kmh=velocidad_kmh,
        origen=origen,
    )


def _resolver_franja_objetivo(franjas, hora_int, ruta_id=None):
    """Encuentra la FranjaHorariaObjetivo aplicable a una hora entera (0-23)."""
    t = time(hora_int, 30)
    for f in franjas:
        if ruta_id is not None and f.ruta_id != ruta_id:
            continue
        if f.hora_inicio <= t < f.hora_fin:
            return f

    # Umbrales por defecto si aún no se han configurado franjas en BD
    class _DefaultFranja:
        nombre = 'Hora Punta' if hora_int in (7, 8, 12, 13, 17, 18) else 'Hora Valle'
        tipo = 'punta' if hora_int in (7, 8, 12, 13, 17, 18) else 'valle'
        buses_objetivo = 3 if tipo == 'punta' else 2
        headway_max_min = 10.0 if tipo == 'punta' else 15.0
        headway_min_min = 4.5 if tipo == 'punta' else 6.0

    return _DefaultFranja()


def _clasificar_franja(buses_prom, headway_prom_min, objetivo):
    """
    Clasifica una franja horaria en: deficit | optimo | exceso | sin_datos
    y genera una recomendación operativa clara.
    """
    if buses_prom is None and headway_prom_min is None:
        return 'sin_datos', 'Sin registros en esta franja horaria.'

    headway_ok = headway_prom_min is not None
    diff_buses = (buses_prom - objetivo.buses_objetivo) if buses_prom is not None else 0.0

    if (headway_ok and headway_prom_min > objetivo.headway_max_min) or (
        buses_prom is not None and buses_prom + 0.35 < objetivo.buses_objetivo
    ):
        faltan = max(1, round(objetivo.buses_objetivo - (buses_prom or 0)))
        if headway_ok and headway_prom_min > objetivo.headway_max_min:
            return (
                'deficit',
                f'Déficit de frecuencia ({headway_prom_min:.1f} min > {objetivo.headway_max_min:.0f} min). '
                f'Se recomienda asignar +{faltan} bus(es).',
            )
        return (
            'deficit',
            f'Déficit de unidades ({buses_prom:.1f} < {objetivo.buses_objetivo}). '
            f'Se recomienda asignar +{faltan} bus(es).',
        )

    if (headway_ok and headway_prom_min < objetivo.headway_min_min) or (
        buses_prom is not None and buses_prom - 0.5 > objetivo.buses_objetivo
    ):
        sobran = max(1, round((buses_prom or 0) - objetivo.buses_objetivo))
        if headway_ok and headway_prom_min < objetivo.headway_min_min:
            return (
                'exceso',
                f'Exceso / acumulación ({headway_prom_min:.1f} min < {objetivo.headway_min_min:.0f} min). '
                f'Evaluar reasignar {sobran} bus(es) a hora punta.',
            )
        return (
            'exceso',
            f'Exceso de unidades ({buses_prom:.1f} > {objetivo.buses_objetivo}). '
            f'Evaluar reasignar {sobran} bus(es) a hora punta.',
        )

    return 'optimo', 'Frecuencia equilibrada dentro del rango objetivo.'


def calcular_analisis_horarios(
    fecha_inicio=None,
    fecha_fin=None,
    ruta_id=None,
    orientacion=None,
    hora_desde=6,
    hora_hasta=20,
):
    """
    Calcula el análisis de tiempos por franja horaria y por paradero (Objetivo O3).
    """
    from tracker.models import FranjaHorariaObjetivo, PasoParadero

    qs = PasoParadero.objects.select_related('bus', 'paradero', 'ruta')

    if ruta_id:
        qs = qs.filter(ruta_id=ruta_id)
    if orientacion in ('ida', 'vuelta'):
        qs = qs.filter(orientacion=orientacion)
    if fecha_inicio:
        tz = timezone.get_current_timezone()
        dt_ini = timezone.make_aware(datetime.combine(fecha_inicio, time.min), tz)
        qs = qs.filter(timestamp__gte=dt_ini)
    if fecha_fin:
        tz = timezone.get_current_timezone()
        dt_fin = timezone.make_aware(datetime.combine(fecha_fin, time.max), tz)
        qs = qs.filter(timestamp__lte=dt_fin)

    eventos = list(qs.order_by('timestamp'))
    franjas = list(FranjaHorariaObjetivo.objects.filter(activa=True).order_by('hora_inicio'))

    # Agrupar por hora local (0-23)
    por_hora = defaultdict(lambda: {
        'total_pasos': 0,
        'buses_por_dia': defaultdict(set),
        'intervalos_s': [],
        'tramos_s': [],
        'velocidades': [],
    })
    por_paradero = defaultdict(lambda: {
        'nombre': '',
        'orientacion': '',
        'orden': 0,
        'ruta': '',
        'total_pasos': 0,
        'intervalos_s': [],
        'tramos_s': [],
    })
    conteo_origen = defaultdict(int)
    dias_con_datos = set()

    for ev in eventos:
        local_dt = timezone.localtime(ev.timestamp)
        h = local_dt.hour
        dia_key = local_dt.date()
        dias_con_datos.add(dia_key)
        conteo_origen[ev.origen] += 1

        hb = por_hora[h]
        hb['total_pasos'] += 1
        hb['buses_por_dia'][dia_key].add(ev.bus_id)
        if ev.intervalo_bus_anterior_s is not None and 30 <= ev.intervalo_bus_anterior_s <= 7200:
            hb['intervalos_s'].append(ev.intervalo_bus_anterior_s)
        if ev.tiempo_desde_paradero_anterior_s is not None and 15 <= ev.tiempo_desde_paradero_anterior_s <= 3600:
            hb['tramos_s'].append(ev.tiempo_desde_paradero_anterior_s)
        if ev.velocidad_kmh is not None:
            hb['velocidades'].append(ev.velocidad_kmh)

        pb = por_paradero[ev.paradero_id]
        pb['nombre'] = ev.paradero.nombre
        pb['orientacion'] = ev.paradero.orientacion
        pb['orden'] = ev.paradero.orden
        pb['ruta'] = ev.ruta.nombre
        pb['total_pasos'] += 1
        if ev.intervalo_bus_anterior_s is not None and 30 <= ev.intervalo_bus_anterior_s <= 7200:
            pb['intervalos_s'].append(ev.intervalo_bus_anterior_s)
        if ev.tiempo_desde_paradero_anterior_s is not None and 15 <= ev.tiempo_desde_paradero_anterior_s <= 3600:
            pb['tramos_s'].append(ev.tiempo_desde_paradero_anterior_s)

    franjas_resultado = []
    todos_intervalos_min = []
    conteo_estados = {'deficit': 0, 'optimo': 0, 'exceso': 0, 'sin_datos': 0}

    for h in range(hora_desde, hora_hasta):
        objetivo = _resolver_franja_objetivo(franjas, h, ruta_id=ruta_id)
        hb = por_hora.get(h)

        if hb and hb['total_pasos'] > 0:
            buses_dias = [len(s) for s in hb['buses_por_dia'].values()]
            buses_prom = round(sum(buses_dias) / len(buses_dias), 1)
            headway_prom = (
                round((sum(hb['intervalos_s']) / len(hb['intervalos_s'])) / 60.0, 2)
                if hb['intervalos_s']
                else None
            )
            tramo_prom = (
                round((sum(hb['tramos_s']) / len(hb['tramos_s'])) / 60.0, 2)
                if hb['tramos_s']
                else None
            )
            vel_prom = (
                round(sum(hb['velocidades']) / len(hb['velocidades']), 1)
                if hb['velocidades']
                else None
            )
            if headway_prom is not None:
                todos_intervalos_min.append(headway_prom)
        else:
            buses_prom = None
            headway_prom = None
            tramo_prom = None
            vel_prom = None

        estado, recomendacion = _clasificar_franja(buses_prom, headway_prom, objetivo)
        conteo_estados[estado] += 1

        franjas_resultado.append({
            'hora': h,
            'hora_label': f'{h:02d}:00 - {h + 1:02d}:00',
            'franja_nombre': objetivo.nombre,
            'franja_tipo': objetivo.tipo,
            'total_pasos': hb['total_pasos'] if hb else 0,
            'buses_unicos_prom': buses_prom,
            'buses_objetivo': objetivo.buses_objetivo,
            'diferencia_buses': (
                round(buses_prom - objetivo.buses_objetivo, 1)
                if buses_prom is not None
                else None
            ),
            'intervalo_prom_min': headway_prom,
            'headway_min_min': objetivo.headway_min_min,
            'headway_max_min': objetivo.headway_max_min,
            'tiempo_tramo_prom_min': tramo_prom,
            'velocidad_prom_kmh': vel_prom,
            'estado': estado,
            'recomendacion': recomendacion,
        })

    paraderos_resultado = []
    for pid, pb in por_paradero.items():
        paraderos_resultado.append({
            'paradero_id': pid,
            'nombre': pb['nombre'],
            'ruta': pb['ruta'],
            'orientacion': pb['orientacion'],
            'orden': pb['orden'],
            'total_pasos': pb['total_pasos'],
            'espera_prom_min': (
                round((sum(pb['intervalos_s']) / len(pb['intervalos_s'])) / 60.0, 2)
                if pb['intervalos_s']
                else None
            ),
            'tramo_prom_min': (
                round((sum(pb['tramos_s']) / len(pb['tramos_s'])) / 60.0, 2)
                if pb['tramos_s']
                else None
            ),
        })
    paraderos_resultado.sort(key=lambda x: (x['orientacion'], x['orden']))

    # Resumen operativo por bus (pasos, velocidad promedio, tramo promedio y último registro)
    buses_map = defaultdict(lambda: {
        'bus_id': 0,
        'nombre': '',
        'total_pasos': 0,
        'velocidades': [],
        'tramos_s': [],
        'ultimo_ts': None,
    })
    for ev in eventos:
        bm = buses_map[ev.bus_id]
        bm['bus_id'] = ev.bus_id
        bm['nombre'] = ev.bus.nombre
        bm['total_pasos'] += 1
        if ev.velocidad_kmh is not None:
            bm['velocidades'].append(ev.velocidad_kmh)
        if ev.tiempo_desde_paradero_anterior_s is not None and 15 <= ev.tiempo_desde_paradero_anterior_s <= 3600:
            bm['tramos_s'].append(ev.tiempo_desde_paradero_anterior_s)
        if bm['ultimo_ts'] is None or ev.timestamp > bm['ultimo_ts']:
            bm['ultimo_ts'] = ev.timestamp

    buses_resumen = []
    for bm in buses_map.values():
        buses_resumen.append({
            'bus_id': bm['bus_id'],
            'nombre': bm['nombre'],
            'total_pasos': bm['total_pasos'],
            'velocidad_prom_kmh': round(sum(bm['velocidades']) / len(bm['velocidades']), 1) if bm['velocidades'] else None,
            'tramo_prom_min': round((sum(bm['tramos_s']) / len(bm['tramos_s'])) / 60.0, 2) if bm['tramos_s'] else None,
            'ultimo_registro': timezone.localtime(bm['ultimo_ts']).strftime('%d/%m %H:%M') if bm['ultimo_ts'] else None,
        })
    buses_resumen.sort(key=lambda x: x['total_pasos'], reverse=True)

    # Porcentaje de horas con operación óptima (cumplimiento)
    horas_con_datos = sum(1 for f in franjas_resultado if f['total_pasos'] > 0)
    pct_optimo = round((conteo_estados['optimo'] / horas_con_datos) * 100.0, 1) if horas_con_datos else 0.0

    con_headway = [f for f in franjas_resultado if f['intervalo_prom_min'] is not None]
    hora_critica = max(con_headway, key=lambda x: x['intervalo_prom_min']) if con_headway else None
    hora_mejor = min(con_headway, key=lambda x: x['intervalo_prom_min']) if con_headway else None

    total_ev = len(eventos)
    pct_sim = round((conteo_origen.get('sim', 0) / total_ev) * 100.0, 1) if total_ev else 0.0
    if total_ev == 0:
        fuente_datos = 'sin_datos'
    elif conteo_origen.get('sim', 0) == total_ev:
        fuente_datos = 'simulados'
    elif conteo_origen.get('sim', 0) == 0:
        fuente_datos = 'reales'
    else:
        fuente_datos = 'mixto'

    return {
        'resumen': {
            'total_eventos': total_ev,
            'dias_analizados': len(dias_con_datos),
            'fuente_datos': fuente_datos,
            'pct_simulados': pct_sim,
            'por_origen': dict(conteo_origen),
            'horas_con_datos': horas_con_datos,
            'horas_deficit': conteo_estados['deficit'],
            'horas_optimo': conteo_estados['optimo'],
            'horas_exceso': conteo_estados['exceso'],
            'horas_sin_datos': conteo_estados['sin_datos'],
            'pct_cumplimiento': pct_optimo,
            'intervalo_global_min': (
                round(sum(todos_intervalos_min) / len(todos_intervalos_min), 2)
                if todos_intervalos_min
                else None
            ),
            'hora_critica': (
                {
                    'hora_label': hora_critica['hora_label'],
                    'intervalo_prom_min': hora_critica['intervalo_prom_min'],
                }
                if hora_critica
                else None
            ),
            'hora_mejor': (
                {
                    'hora_label': hora_mejor['hora_label'],
                    'intervalo_prom_min': hora_mejor['intervalo_prom_min'],
                }
                if hora_mejor
                else None
            ),
        },
        'franjas': franjas_resultado,
        'paraderos': paraderos_resultado,
        'buses_resumen': buses_resumen,
        'rango_fechas': {
            'inicio': fecha_inicio.isoformat() if fecha_inicio else None,
            'fin': fecha_fin.isoformat() if fecha_fin else None,
        },
    }


def obtener_disponibilidad_servicio():
    """
    Calcula el estado en vivo de disponibilidad del servicio para el mapa público (O2).
    """
    from tracker.models import Bus, Horario, Ruta, UbicacionBus

    now = timezone.now()
    local_now = timezone.localtime(now)
    hace_5_min = now - timedelta(minutes=5)

    buses_qs = Bus.objects.select_related('ruta_actual').filter(activo=True)
    total_buses = buses_qs.count()
    buses_activos = []
    ultima_global = None

    for b in buses_qs:
        if b.ultima_actualizacion and (ultima_global is None or b.ultima_actualizacion > ultima_global):
            ultima_global = b.ultima_actualizacion
        if b.ultima_actualizacion and b.ultima_actualizacion >= hace_5_min:
            ult_u = UbicacionBus.objects.filter(bus=b, activo=True).order_by('-timestamp').first()
            buses_activos.append({
                'id': b.id,
                'nombre': b.nombre,
                'ruta': b.ruta_actual.nombre if b.ruta_actual else 'Sin ruta',
                'hace_segundos': max(0, int((now - b.ultima_actualizacion).total_seconds())),
                'velocidad_kmh': round(ult_u.velocidad_kmh, 1) if ult_u and ult_u.velocidad_kmh is not None else None,
                'origen': ult_u.origen if ult_u else None,
            })

    horarios = []
    proximo_horario = None
    hora_actual = local_now.time()
    for h in Horario.objects.select_related('ruta').filter(activo=True).order_by('hora_salida'):
        item = {
            'id': h.id,
            'ruta': h.ruta.nombre,
            'hora_salida': h.hora_salida.strftime('%H:%M'),
            'tipo': h.get_tipo_display(),
        }
        horarios.append(item)
        if proximo_horario is None and h.hora_salida >= hora_actual:
            proximo_horario = item

    en_horario_servicio = (
        (time(6, 30) <= hora_actual <= time(8, 0))
        or (time(11, 45) <= hora_actual <= time(14, 0))
        or (time(18, 0) <= hora_actual <= time(20, 0))
    )
    if buses_activos:
        estado = 'activo'
        estado_texto = f'Servicio activo ({len(buses_activos)} bus{"es" if len(buses_activos) != 1 else ""} en ruta)'
    elif en_horario_servicio:
        estado = 'espera'
        estado_texto = 'En ventana horaria (sin señal GPS ahora)'
    else:
        estado = 'fuera_horario'
        estado_texto = 'Fuera de ventana de salidas'

    # Velocidad promedio reciente si existe
    vel_rec = UbicacionBus.objects.filter(
        activo=True,
        timestamp__gte=hace_5_min,
        velocidad_kmh__isnull=False,
    ).aggregate(v=Avg('velocidad_kmh'))['v']

    rutas_activas = list(
        Ruta.objects.filter(activa=True).values('id', 'nombre', 'color', 'origen', 'destino')
    )

    return {
        'estado': estado,
        'estado_texto': estado_texto,
        'hora_servidor': local_now.strftime('%H:%M:%S'),
        'buses_activos_count': len(buses_activos),
        'total_buses_registrados': total_buses,
        'buses_activos': buses_activos,
        'velocidad_promedio_kmh': round(vel_rec, 1) if vel_rec is not None else None,
        'ultima_actualizacion_seg': (
            max(0, int((now - ultima_global).total_seconds()))
            if ultima_global
            else None
        ),
        'proximo_horario': proximo_horario,
        'horarios': horarios,
        'rutas': rutas_activas,
    }
