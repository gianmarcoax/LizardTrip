import csv
import json
import secrets
from datetime import date, timedelta
import requests

from django.db import transaction
from django.db.models import Avg, Count, Max, Min
from django.shortcuts import render, redirect
from django.contrib.auth import authenticate, login, logout # Importa la función logout
from django.contrib.auth.decorators import login_required
from django.http import HttpResponse, JsonResponse
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods, require_GET
from django.conf import settings
from .models import Ruta, Paradero, Bus, UbicacionBus, Horario, PasoParadero
from .utils.analisis_tiempos import (
    calcular_analisis_horarios,
    calcular_cumplimiento_itinerario,
    obtener_disponibilidad_servicio,
    registrar_paso_paradero_si_aplica,
)
from .utils.distribucion import (
    BLOQUES_SERVICIO,
    _obtener_geometria_cacheada,
    calcular_distribucion_flota,
    contar_vueltas_por_bus,
    obtener_estado_bloques,
)
from geopy.distance import geodesic

def paradero_info(request, paradero_id):
    """
    Dado un paradero, encuentra el bus más cercano que aún no lo ha pasado,
    considerando el orden y la orientación.
    """
    try:
        paradero = Paradero.objects.get(id=paradero_id)
        ubicaciones = UbicacionBus.objects.select_related('bus', 'bus__ruta_actual').order_by('-timestamp')
        
        buses_validos = []

        for ubicacion in ubicaciones:
            bus = ubicacion.bus

            if not bus.ruta_actual:
                continue

            if bus.ruta_actual != paradero.ruta:
                continue  # El bus está en otra ruta

            # Obtener el paradero más cercano al bus en esta ruta y orientación
            paraderos_misma_ruta = Paradero.objects.filter(
                ruta=paradero.ruta,
                orientacion=paradero.orientacion
            ).order_by('orden')

            # Solo considerar buses que aún no hayan pasado el paradero
            for p in paraderos_misma_ruta:
                distancia = geodesic(
                    (float(ubicacion.latitud), float(ubicacion.longitud)),
                    (float(p.latitud), float(p.longitud))
                ).meters

                if p.orden >= paradero.orden:
                    buses_validos.append((bus, distancia))
                    break

        if not buses_validos:
            return JsonResponse({'success': False, 'message': 'No hay buses cercanos aún no pasaron este paradero.'})

        bus_cercano, distancia_metros = sorted(buses_validos, key=lambda x: x[1])[0]
        velocidad_aprox_mpm = 417  # metros por minuto
        tiempo_estimado = round(distancia_metros / velocidad_aprox_mpm)

        return JsonResponse({
            'success': True,
            'bus': {
                'id': bus_cercano.id,
                'nombre': bus_cercano.nombre
            },
            'distancia_metros': round(distancia_metros),
            'tiempo_minutos': tiempo_estimado
        })

    except Paradero.DoesNotExist:
        return JsonResponse({'success': False, 'message': 'Paradero no encontrado'})

# --- Funciones Auxiliares para OSRM ---

def decode_polyline(polyline_str):
    """Decodifica una cadena de polilínea codificada en una lista de coordenadas [lat, lng]."""
    index, lat, lng = 0, 0, 0
    coordinates = []
    
    while index < len(polyline_str):
        b, shift, result = 0, 0, 0
        while True:
            b = ord(polyline_str[index]) - 63
            index += 1
            result |= (b & 0x1f) << shift
            shift += 5
            if b < 0x20:
                break
        dlat = ~(result >> 1) if result & 1 else (result >> 1)
        lat += dlat

        b, shift, result = 0, 0, 0
        while True:
            b = ord(polyline_str[index]) - 63
            index += 1
            result |= (b & 0x1f) << shift
            shift += 5
            if b < 0x20:
                break
        dlng = ~(result >> 1) if result & 1 else (result >> 1)
        lng += dlng

        coordinates.append((lat / 1e5, lng / 1e5))
    return coordinates

# --- Vistas de la Aplicación ---

def home(request):
    """Renderiza la página principal con información de rutas y horarios."""
    rutas = Ruta.objects.filter(activa=True)
    horarios = Horario.objects.filter(activo=True)
    context = {
        'rutas': rutas,
        'horarios': horarios,
        'Maps_API_KEY': getattr(settings, 'MAPS_API_KEY', ''),
    }
    return render(request, 'tracker/home.html', context)

def login_view(request):
    """Maneja el inicio de sesión para el personal (conductores)."""
    if request.method == 'POST':
        username = request.POST['username']
        password = request.POST['password']
        user = authenticate(request, username=username, password=password)
        if user is not None:
            login(request, user)
            return redirect('staff_dashboard')
    return render(request, 'tracker/login.html')

@login_required
def staff_dashboard(request):
    """
    Muestra el panel de control para el personal (conductores).
    Al acceder, borra las ubicaciones anteriores del bus asignado al conductor.
    """
    try:
        bus = Bus.objects.get(conductor=request.user)
        # Borra todas las entradas de UbicacionBus asociadas a este bus
        UbicacionBus.objects.filter(bus=bus).delete()
        print(f"Ubicaciones anteriores borradas para el Bus {bus.nombre}.")
        return render(request, 'tracker/staff_dashboard.html', {'bus': bus})
    except Bus.DoesNotExist:
        return redirect('home')

# NUEVA VISTA: Maneja el cierre de sesión y borra las ubicaciones del bus
def driver_logout_view(request):
    """
    Vista personalizada para cerrar la sesión del conductor.
    Al cerrar sesión, borra todas las ubicaciones del bus asociado
    para que ya no aparezca en el mapa público.
    """
    if request.user.is_authenticated:
        try:
            bus = Bus.objects.get(conductor=request.user)
            # Borrar todas las ubicaciones del bus al cerrar sesión
            UbicacionBus.objects.filter(bus=bus).delete()
            print(f"Ubicaciones del Bus {bus.nombre} borradas al cerrar sesión.")
        except Bus.DoesNotExist:
            print(f"Usuario {request.user.username} no tiene un bus asignado al cerrar sesión.")
        
        logout(request) # Cierra la sesión de Django
    return redirect('home') # Redirige a la página principal después de cerrar sesión

def get_bus_locations(request):
    """API para obtener las últimas ubicaciones de los buses activos y recientes."""
    from django.utils import timezone
    from datetime import timedelta
    # Limpiar ubicaciones antiguas (más de 5 minutos)
    UbicacionBus.limpiar_ubicaciones_antiguas(minutos=5)
    locations = []
    hace_5_min = timezone.now() - timedelta(minutes=5)
    for bus in Bus.objects.filter(activo=True):
        # Solo mostrar buses que han actualizado en los últimos 5 minutos
        if not bus.ultima_actualizacion or bus.ultima_actualizacion < hace_5_min:
            continue
        try:
            ultima_ubicacion = UbicacionBus.objects.filter(bus=bus, activo=True).order_by('-timestamp').first()
            if ultima_ubicacion:
                locations.append({
                    'bus_id': bus.id,
                    'nombre': bus.nombre,
                    'lat': float(ultima_ubicacion.latitud),
                    'lng': float(ultima_ubicacion.longitud),
                    'ruta': bus.ruta_actual.nombre if bus.ruta_actual else 'Sin ruta'
                })
        except Exception as e:
            print(f"Error al obtener ubicación para bus {bus.nombre}: {e}")
            pass 
    return JsonResponse({'locations': locations})

def get_rutas(request):
    """
    API para obtener las rutas y sus paraderos, incluyendo la polilínea detallada
    que sigue las calles usando OSRM y segmentos personalizados.
    """
    from .models import SegmentoPersonalizado
    
    rutas_data = []
    for ruta in Ruta.objects.filter(activa=True):
        # Obtener paraderos agrupados por orientación
        paraderos_ida = list(Paradero.objects.filter(ruta=ruta, orientacion='ida').order_by('orden'))
        paraderos_vuelta = list(Paradero.objects.filter(ruta=ruta, orientacion='vuelta').order_by('orden'))
        
        # Procesar ruta de ida
        ruta_ida = procesar_ruta_con_segmentos(ruta, paraderos_ida, 'ida')
        
        # Procesar ruta de vuelta
        ruta_vuelta = procesar_ruta_con_segmentos(ruta, paraderos_vuelta, 'vuelta')
        
        # Combinar ambas orientaciones
        ruta_completa = {
            'id': ruta.id,
            'nombre': ruta.nombre,
            'color': ruta.color,
            'paraderos': ruta_ida['paraderos'] + ruta_vuelta['paraderos'],
            'ruta_polyline': ruta_ida['ruta_polyline'] + ruta_vuelta['ruta_polyline'],
            'orientaciones': {
                'ida': {
                    'paraderos': ruta_ida['paraderos'],
                    'ruta_polyline': ruta_ida['ruta_polyline']
                },
                'vuelta': {
                    'paraderos': ruta_vuelta['paraderos'],
                    'ruta_polyline': ruta_vuelta['ruta_polyline']
                }
            }
        }
        
        rutas_data.append(ruta_completa)
    
    return JsonResponse({'rutas': rutas_data})

def procesar_ruta_con_segmentos(ruta, paraderos, orientacion):
    """
    Procesa una ruta combinando OSRM con segmentos personalizados.
    """
    from .models import SegmentoPersonalizado
    
    # Obtener segmentos personalizados para esta ruta y orientación
    segmento_inicial = SegmentoPersonalizado.objects.filter(
        ruta=ruta, 
        orientacion=orientacion, 
        tipo_segmento='inicio',
        activo=True
    ).first()
    
    segmento_final = SegmentoPersonalizado.objects.filter(
        ruta=ruta, 
        orientacion=orientacion, 
        tipo_segmento='final',
        activo=True
    ).first()
    
    # Obtener coordenadas de OSRM
    osrm_coords = []
    if len(paraderos) > 1:
        paraderos_coords = [f"{p.longitud},{p.latitud}" for p in paraderos]
        osrm_url = "http://router.project-osrm.org/route/v1/driving/" + ";".join(paraderos_coords)
        osrm_url += "?overview=full&geometries=polyline" 

        try:
            response = requests.get(osrm_url, timeout=10)
            response.raise_for_status() 
            osrm_data = response.json()

            if osrm_data and osrm_data.get('routes'):
                encoded_polyline = osrm_data['routes'][0]['geometry']
                osrm_coords = decode_polyline(encoded_polyline)
            else:
                print(f"No se pudo obtener ruta de OSRM para {ruta.nombre} ({orientacion}): {osrm_data.get('code', 'N/A')} - {osrm_data.get('message', 'No message')}")
        except requests.exceptions.RequestException as e:
            print(f"Error al conectar con OSRM para la ruta {ruta.nombre} ({orientacion}): {e}")
        except Exception as e:
            print(f"Error inesperado al procesar datos de OSRM para {ruta.nombre} ({orientacion}): {e}")
    
    # Combinar segmentos: inicial + OSRM + final
    ruta_completa = []
    
    # Agregar segmento inicial si existe
    if segmento_inicial:
        ruta_completa.extend(segmento_inicial.get_coordenadas_list())
    
    # Agregar coordenadas de OSRM
    ruta_completa.extend(osrm_coords)
    
    # Agregar segmento final si existe
    if segmento_final:
        ruta_completa.extend(segmento_final.get_coordenadas_list())
    
    # Formatear paraderos
    formatted_paraderos = []
    for p in paraderos:
        formatted_paraderos.append({
            'id': p.id,
            'nombre': p.nombre,
            'lat': float(p.latitud),
            'lng': float(p.longitud),
            'orientacion': p.orientacion,
            'orden': p.orden
        })
    
    return {
        'paraderos': formatted_paraderos,
        'ruta_polyline': ruta_completa
    }
def get_paraderos(request):
    """
    Devuelve todos los paraderos con su información básica para mostrarlos en el mapa.
    """
    paraderos = Paradero.objects.all().order_by('orden')
    data = []
    for p in paraderos:
        data.append({
            'id': p.id,
            'nombre': p.nombre,
            'lat': float(p.latitud),
            'lng': float(p.longitud),
            'ruta': p.ruta.nombre,
            'orientacion': p.orientacion,
            'orden': p.orden
        })
    return JsonResponse({'paraderos': data})

@csrf_exempt 
@require_http_methods(["POST"])
@login_required
def update_location(request):
    """API para que los buses (personal) envíen sus actualizaciones de ubicación."""
    from django.utils import timezone
    try:
        data = json.loads(request.body)
        bus = Bus.objects.get(conductor=request.user)
        # Mantener historial reciente (5 min) para poder calcular velocidad y orientación
        UbicacionBus.limpiar_ubicaciones_antiguas(minutos=5)
        UbicacionBus.objects.create(
            bus=bus,
            latitud=data['lat'],
            longitud=data['lng'],
            origen='app',
            activo=True
        )
        # Actualizar la última actualización del bus
        bus.ultima_actualizacion = timezone.now()
        bus.save(update_fields=["ultima_actualizacion"])
        try:
            registrar_paso_paradero_si_aplica(bus, data['lat'], data['lng'], origen='app')
        except Exception as geo_err:
            print(f"Aviso geofence (app): {geo_err}")
        return JsonResponse({'success': True})
    except Bus.DoesNotExist:
        return JsonResponse({'success': False, 'error': 'Usuario no asignado a un bus.'}, status=403)
    except json.JSONDecodeError:
        return JsonResponse({'success': False, 'error': 'Formato JSON inválido.'}, status=400)
    except KeyError as e:
        return JsonResponse({'success': False, 'error': f'Dato faltante: {e}. Asegúrate de enviar lat y lng.'}, status=400)
    except Exception as e:
        return JsonResponse({'success': False, 'error': str(e)}, status=500)

def get_bus_eta(request):
    """
    API para obtener información de tiempo estimado de llegada de los buses.
    Incluye velocidad actual y próximo paradero.
    """
    from django.utils import timezone
    from datetime import timedelta
    
    # Limpiar ubicaciones antiguas
    UbicacionBus.limpiar_ubicaciones_antiguas(minutos=5)
    
    buses_info = []
    hace_5_min = timezone.now() - timedelta(minutes=5)
    
    for bus in Bus.objects.filter(activo=True):
        # Solo procesar buses activos recientemente
        if not bus.ultima_actualizacion or bus.ultima_actualizacion < hace_5_min:
            continue
        
        try:
            ultima_ubicacion = UbicacionBus.objects.filter(bus=bus, activo=True).order_by('-timestamp').first()
            if not ultima_ubicacion:
                continue
            
            # Calcular velocidad actual
            velocidad_mps = bus.calcular_velocidad_actual()
            velocidad_kmh = velocidad_mps * 3.6 if velocidad_mps else None
            
            # Obtener próximo paradero
            proximo_paradero = bus.obtener_proximo_paradero()
            
            # Calcular tiempo de llegada al próximo paradero
            tiempo_llegada = None
            if proximo_paradero and velocidad_mps:
                tiempo_llegada = bus.calcular_tiempo_llegada_paradero(proximo_paradero, velocidad_mps)
            
            bus_info = {
                'bus_id': bus.id,
                'nombre': bus.nombre,
                'lat': float(ultima_ubicacion.latitud),
                'lng': float(ultima_ubicacion.longitud),
                'ruta': bus.ruta_actual.nombre if bus.ruta_actual else 'Sin ruta',
                'ultima_actualizacion': bus.ultima_actualizacion.isoformat() if bus.ultima_actualizacion else None,
                'velocidad_kmh': round(velocidad_kmh, 1) if velocidad_kmh else None,
                'proximo_paradero': {
                    'id': proximo_paradero.id,
                    'nombre': proximo_paradero.nombre,
                    'lat': float(proximo_paradero.latitud),
                    'lng': float(proximo_paradero.longitud),
                    'orden': proximo_paradero.orden
                } if proximo_paradero else None,
                'tiempo_llegada_minutos': round(tiempo_llegada, 1) if tiempo_llegada else None,
                'estado': 'activo'
            }
            
            buses_info.append(bus_info)
            
        except Exception as e:
            print(f"Error al procesar bus {bus.nombre}: {e}")
            continue
    
    return JsonResponse({'buses': buses_info})

def get_paradero_eta(request, paradero_id):
    """
    API para obtener información de tiempo de llegada de buses a un paradero específico.
    """
    try:
        paradero = Paradero.objects.get(id=paradero_id)
        
        # Obtener buses que van hacia este paradero
        buses_hacia_paradero = []
        
        for bus in Bus.objects.filter(activo=True, ruta_actual=paradero.ruta):
            if not bus.esta_activo():
                continue
            
            # Calcular tiempo de llegada a este paradero específico
            tiempo_llegada = bus.calcular_tiempo_llegada_paradero(paradero)
            
            if tiempo_llegada is not None and tiempo_llegada > 0:
                ultima_ubicacion = UbicacionBus.objects.filter(bus=bus, activo=True).order_by('-timestamp').first()
                
                buses_hacia_paradero.append({
                    'bus_id': bus.id,
                    'nombre': bus.nombre,
                    'tiempo_llegada_minutos': round(tiempo_llegada, 1),
                    'distancia_metros': round(tiempo_llegada * 60 * 5.56),  # Aproximación
                    'ultima_ubicacion': {
                        'lat': float(ultima_ubicacion.latitud),
                        'lng': float(ultima_ubicacion.longitud)
                    } if ultima_ubicacion else None
                })
        
        # Ordenar por tiempo de llegada
        buses_hacia_paradero.sort(key=lambda x: x['tiempo_llegada_minutos'])
        
        return JsonResponse({
            'paradero': {
                'id': paradero.id,
                'nombre': paradero.nombre,
                'lat': float(paradero.latitud),
                'lng': float(paradero.longitud),
                'ruta': paradero.ruta.nombre,
                'orientacion': paradero.orientacion
            },
            'buses_proximos': buses_hacia_paradero[:3],  # Solo los 3 más próximos
            'total_buses': len(buses_hacia_paradero)
        })
        
    except Paradero.DoesNotExist:
        return JsonResponse({'error': 'Paradero no encontrado'}, status=404)
    except Exception as e:
        return JsonResponse({'error': str(e)}, status=500)

@require_GET
def get_buses_with_next_stop(request):
    """
    API que devuelve todos los buses activos con su próximo paradero REAL (más cercano), orientación y ETA.
    """
    from django.utils import timezone
    buses_info = []
    for bus in Bus.objects.filter(activo=True):
        if not bus.esta_activo():
            continue
        # CAMBIO: Usar el próximo paradero más cercano, no el secuencial
        proximo_paradero = bus.obtener_proximo_paradero()
        orientacion = bus.determinar_orientacion_bus()
        # Ícono de orientación
        icono = '⬆️' if orientacion == 'ida' else '⬇️' if orientacion == 'vuelta' else ''
        buses_info.append({
            'bus_id': bus.id,
            'nombre': bus.nombre,
            'ruta': bus.ruta_actual.nombre if bus.ruta_actual else None,
            'orientacion': orientacion,
            'orientacion_icono': icono,
            'proximo_paradero': {
                'id': proximo_paradero.id,
                'nombre': proximo_paradero.nombre,
                'orden': proximo_paradero.orden
            } if proximo_paradero else None,
            'eta_minutos': bus.calcular_tiempo_llegada_paradero(proximo_paradero) if proximo_paradero else None
        })
    return JsonResponse({'buses': buses_info})

@require_GET
def get_buses_with_next_stop_mejorado(request):
    """
    API mejorada que devuelve buses con próximo paradero usando lógica inteligente
    """
    from django.utils import timezone
    buses_info = []
    for bus in Bus.objects.filter(activo=True):
        if not bus.esta_activo():
            continue
        try:
            proximo_paradero = bus.obtener_proximo_paradero_inteligente()
            siguientes_paraderos = bus.obtener_siguientes_paraderos(3)
            ultima_ubicacion = UbicacionBus.objects.filter(bus=bus, activo=True).order_by('-timestamp').first()
            velocidad_kmh = bus.calcular_velocidad_actual() * 3.6 if bus.calcular_velocidad_actual() else None
            orientacion = bus.determinar_orientacion_bus()
            icono = '⬆️' if orientacion == 'ida' else '⬇️' if orientacion == 'vuelta' else '🔄'
            buses_info.append({
                'bus_id': bus.id,
                'nombre': bus.nombre,
                'ruta': bus.ruta_actual.nombre if bus.ruta_actual else None,
                'orientacion': orientacion,
                'orientacion_icono': icono,
                'ubicacion': {
                    'lat': float(ultima_ubicacion.latitud),
                    'lng': float(ultima_ubicacion.longitud),
                    'timestamp': ultima_ubicacion.timestamp.isoformat()
                } if ultima_ubicacion else None,
                'velocidad_kmh': velocidad_kmh,
                'proximo_paradero': {
                    'id': proximo_paradero.id,
                    'nombre': proximo_paradero.nombre,
                    'lat': float(proximo_paradero.latitud),
                    'lng': float(proximo_paradero.longitud),
                    'orden': proximo_paradero.orden
                } if proximo_paradero else None,
                'siguientes_paraderos': [
                    {
                        'id': p.id,
                        'nombre': p.nombre,
                        'orden': p.orden
                    } for p in siguientes_paraderos
                ] if siguientes_paraderos else [],
                'eta_minutos': bus.calcular_tiempo_llegada_paradero(proximo_paradero) if proximo_paradero else None
            })
        except Exception as e:
            print(f"Error al procesar bus {bus.nombre}: {e}")
            continue
    return JsonResponse({'buses': buses_info, 'total': len(buses_info), 'timestamp': timezone.now().isoformat()})


# --- API para Rastreadores Físicos ESP32 + GPS (autenticación por token) ---

def _extract_device_token(request):
    """Obtiene el token desde X-Device-Token o Authorization: Bearer <token>."""
    token = request.headers.get('X-Device-Token', '').strip()
    if token:
        return token
    auth = request.headers.get('Authorization', '').strip()
    if auth.lower().startswith('bearer '):
        return auth[7:].strip()
    return ''


def _authenticate_device_request(request):
    token = _extract_device_token(request)
    if not token:
        return None, JsonResponse(
            {'success': False, 'error': 'Falta el header X-Device-Token.'},
            status=401,
        )
    bus = Bus.objects.filter(api_token=token, activo=True).first()
    if not bus or not bus.api_token or not secrets.compare_digest(bus.api_token, token):
        return None, JsonResponse(
            {'success': False, 'error': 'Token de dispositivo inválido o bus inactivo.'},
            status=401,
        )
    return bus, None


def _parse_gps_point(data):
    """Valida y normaliza un punto GPS recibido desde el ESP32."""
    if not isinstance(data, dict):
        return None, 'El punto debe ser un objeto JSON.'
    try:
        lat = float(data['lat'])
        lng = float(data['lng'])
    except (KeyError, TypeError, ValueError):
        return None, 'Campos lat y lng requeridos y numéricos.'

    if not (-90.0 <= lat <= 90.0 and -180.0 <= lng <= 180.0):
        return None, 'Coordenadas fuera de rango válido.'
    if abs(lat) < 1e-6 and abs(lng) < 1e-6:
        return None, 'Coordenadas inválidas (0, 0) - sin fix GPS.'

    speed_kmh = data.get('speed_kmh')
    if speed_kmh is not None:
        try:
            speed_kmh = float(speed_kmh)
            if not (0.0 <= speed_kmh <= 150.0):
                speed_kmh = None
        except (TypeError, ValueError):
            speed_kmh = None

    heading = data.get('heading')
    if heading is not None:
        try:
            heading = float(heading) % 360.0
        except (TypeError, ValueError):
            heading = None

    satellites = data.get('satellites')
    if satellites is not None:
        try:
            satellites = int(satellites)
            if not (0 <= satellites <= 60):
                satellites = None
        except (TypeError, ValueError):
            satellites = None

    return {
        'lat': lat,
        'lng': lng,
        'speed_kmh': speed_kmh,
        'heading': heading,
        'satellites': satellites,
    }, None


@csrf_exempt
@require_http_methods(["POST"])
def gps_update_location(request):
    """
    Endpoint para rastreadores físicos ESP32 + GPS.
    Autenticación: header X-Device-Token: <bus.api_token>
    Body JSON: {"lat": -15.83, "lng": -70.02, "speed_kmh": 25.0, "heading": 180, "satellites": 8}
    """
    bus, error_resp = _authenticate_device_request(request)
    if error_resp:
        return error_resp

    try:
        data = json.loads(request.body)
    except json.JSONDecodeError:
        return JsonResponse({'success': False, 'error': 'JSON inválido.'}, status=400)

    point, err = _parse_gps_point(data)
    if err:
        return JsonResponse({'success': False, 'error': err}, status=400)

    UbicacionBus.limpiar_ubicaciones_antiguas(minutos=5)

    ubicacion = UbicacionBus.objects.create(
        bus=bus,
        latitud=point['lat'],
        longitud=point['lng'],
        velocidad_kmh=point['speed_kmh'],
        rumbo=point['heading'],
        satelites=point['satellites'],
        origen='gps',
        activo=True,
    )

    now = timezone.now()
    bus.ultima_actualizacion = now
    update_fields = ['ultima_actualizacion']
    if point['satellites'] is not None:
        bus.ultimo_satelites = point['satellites']
        update_fields.append('ultimo_satelites')
    device_id = data.get('device_id')
    if device_id and not bus.device_id:
        bus.device_id = str(device_id)[:64]
        update_fields.append('device_id')
    bus.save(update_fields=update_fields)

    try:
        registrar_paso_paradero_si_aplica(
            bus,
            point['lat'],
            point['lng'],
            velocidad_kmh=point['speed_kmh'],
            origen='gps',
            ts=now,
        )
    except Exception as geo_err:
        print(f"Aviso geofence (gps): {geo_err}")

    return JsonResponse({
        'success': True,
        'bus_id': bus.id,
        'bus': bus.nombre,
        'location_id': ubicacion.id,
        'server_time': now.isoformat(),
    })


@csrf_exempt
@require_http_methods(["POST"])
def gps_batch_update(request):
    """
    Endpoint para vaciar el buffer offline del ESP32 cuando recupera conexión.
    Body JSON: {"points": [{"lat": ..., "lng": ..., "speed_kmh": ..., "heading": ..., "satellites": ...}, ...]}
    """
    bus, error_resp = _authenticate_device_request(request)
    if error_resp:
        return error_resp

    try:
        data = json.loads(request.body)
    except json.JSONDecodeError:
        return JsonResponse({'success': False, 'error': 'JSON inválido.'}, status=400)

    raw_points = data.get('points')
    if not isinstance(raw_points, list) or len(raw_points) == 0:
        return JsonResponse({'success': False, 'error': 'Se requiere una lista no vacía en "points".'}, status=400)
    if len(raw_points) > 200:
        return JsonResponse({'success': False, 'error': 'Máximo 200 puntos por lote.'}, status=400)

    valid_objs = []
    rejected = 0
    last_satellites = None

    for item in raw_points:
        point, err = _parse_gps_point(item)
        if err:
            rejected += 1
            continue
        last_satellites = point['satellites'] if point['satellites'] is not None else last_satellites
        valid_objs.append(
            UbicacionBus(
                bus=bus,
                latitud=point['lat'],
                longitud=point['lng'],
                velocidad_kmh=point['speed_kmh'],
                rumbo=point['heading'],
                satelites=point['satellites'],
                origen='gps',
                activo=True,
            )
        )

    if not valid_objs:
        return JsonResponse({'success': False, 'accepted': 0, 'rejected': rejected, 'error': 'Ningún punto válido.'}, status=400)

    UbicacionBus.limpiar_ubicaciones_antiguas(minutos=5)
    now = timezone.now()
    with transaction.atomic():
        UbicacionBus.objects.bulk_create(valid_objs)
        bus.ultima_actualizacion = now
        update_fields = ['ultima_actualizacion']
        if last_satellites is not None:
            bus.ultimo_satelites = last_satellites
            update_fields.append('ultimo_satelites')
        bus.save(update_fields=update_fields)

    return JsonResponse({
        'success': True,
        'bus_id': bus.id,
        'bus': bus.nombre,
        'accepted': len(valid_objs),
        'rejected': rejected,
        'server_time': now.isoformat(),
    })


@require_GET
def gps_metrics(request):
    """
    Resumen de métricas para el borrador de tesis (JSON o CSV con ?format=csv).
    """
    qs = UbicacionBus.objects.select_related('bus').order_by('-timestamp')

    if request.GET.get('format') == 'csv_itinerario':
        response = HttpResponse(content_type='text/csv; charset=utf-8')
        response['Content-Disposition'] = 'attachment; filename="lizardtrip_cumplimiento_itinerario.csv"'
        writer = csv.writer(response)
        writer.writerow([
            'hora_programada', 'turno', 'espera_prog_min', 'dias_evaluados',
            'puntuales', 'retrasadas', 'adelantadas', 'sin_registro',
            'pct_puntualidad', 'pct_cobertura', 'desvio_prom_min', 'estado',
        ])
        for row in data['cumplimiento_itinerario']['tabla']:
            writer.writerow([
                row['hora_programada'],
                row['turno'],
                row['espera_prog_min'],
                row['dias_eval'],
                row['puntuales'],
                row['retrasadas'],
                row['adelantadas'],
                row['sin_registro'],
                row['pct_puntualidad'] if row['pct_puntualidad'] is not None else '',
                row['pct_cobertura'] if row['pct_cobertura'] is not None else '',
                row['desvio_prom_min'] if row['desvio_prom_min'] is not None else '',
                row['estado'],
            ])
        return response

    if request.GET.get('format') == 'csv':
        response = HttpResponse(content_type='text/csv; charset=utf-8')
        response['Content-Disposition'] = 'attachment; filename="lizardtrip_ubicaciones.csv"'
        writer = csv.writer(response)
        writer.writerow(['id', 'bus', 'origen', 'latitud', 'longitud', 'velocidad_kmh', 'rumbo', 'satelites', 'activo', 'timestamp'])
        for u in qs[:5000]:
            writer.writerow([
                u.id,
                u.bus.nombre,
                u.origen,
                u.latitud,
                u.longitud,
                u.velocidad_kmh if u.velocidad_kmh is not None else '',
                u.rumbo if u.rumbo is not None else '',
                u.satelites if u.satelites is not None else '',
                u.activo,
                u.timestamp.isoformat(),
            ])
        return response

    hace_5_min = timezone.now() - timedelta(minutes=5)
    por_origen = list(qs.values('origen').annotate(total=Count('id')))
    stats_velocidad = qs.filter(velocidad_kmh__isnull=False).aggregate(
        promedio=Avg('velocidad_kmh'),
        minima=Min('velocidad_kmh'),
        maxima=Max('velocidad_kmh'),
    )
    por_bus = []
    for bus in Bus.objects.all().order_by('id'):
        b_qs = qs.filter(bus=bus)
        ultimo = b_qs.first()
        por_bus.append({
            'bus_id': bus.id,
            'nombre': bus.nombre,
            'device_id': bus.device_id,
            'tiene_token': bool(bus.api_token),
            'activo_reciente': bool(bus.ultima_actualizacion and bus.ultima_actualizacion >= hace_5_min),
            'total_puntos': b_qs.count(),
            'puntos_gps': b_qs.filter(origen='gps').count(),
            'puntos_app': b_qs.filter(origen='app').count(),
            'satelites': bus.ultimo_satelites,
            'ultima_actualizacion': bus.ultima_actualizacion.isoformat() if bus.ultima_actualizacion else None,
            'ultima_velocidad_kmh': ultimo.velocidad_kmh if ultimo else None,
        })

    return JsonResponse({
        'total_ubicaciones': qs.count(),
        'por_origen': por_origen,
        'velocidad_kmh': {
            'promedio': round(stats_velocidad['promedio'], 2) if stats_velocidad['promedio'] is not None else None,
            'minima': round(stats_velocidad['minima'], 2) if stats_velocidad['minima'] is not None else None,
            'maxima': round(stats_velocidad['maxima'], 2) if stats_velocidad['maxima'] is not None else None,
        },
        'buses': por_bus,
        'server_time': timezone.now().isoformat(),
    })


# --- Vistas y APIs O2 (Disponibilidad del servicio) y O3 (Análisis de tiempos) ---

@require_GET
def api_disponibilidad(request):
    """API en vivo de disponibilidad del servicio, buses activos y horarios (O2)."""
    return JsonResponse(obtener_disponibilidad_servicio())


@require_GET
def api_bus_distribucion(request):
    """
    API de distribución en tiempo real entre buses (bus de adelante, distancia
    actual, separación ideal ± margen, instrucción y horario objetivo).
    """
    bus_raw = request.GET.get('bus_id')
    ruta_raw = request.GET.get('ruta_id')
    bus_id = int(bus_raw) if bus_raw and bus_raw.isdigit() else None
    ruta_id = int(ruta_raw) if ruta_raw and ruta_raw.isdigit() else None

    if bus_id is None and request.user.is_authenticated:
        own_bus = Bus.objects.filter(conductor=request.user).first()
        if own_bus:
            bus_id = own_bus.id

    data = calcular_distribucion_flota(ruta_id=ruta_id, bus_id=bus_id)
    return JsonResponse(data)


def distribucion_panel(request):
    """Panel independiente de distribución de flota y vista por conductor."""
    buses = Bus.objects.select_related('conductor', 'ruta_actual').filter(activo=True).order_by('id')
    rutas = Ruta.objects.filter(activa=True).order_by('id')
    return render(request, 'tracker/distribucion.html', {
        'buses': buses,
        'rutas': rutas,
        'bloques_estado': obtener_estado_bloques(),
    })


def _parse_iso_date(value):
    if not value:
        return None
    try:
        return date.fromisoformat(value.strip())
    except ValueError:
        return None


def analisis_dashboard(request):
    """Panel web de análisis de tiempos: déficit, óptimo y exceso por hora (O3)."""
    rutas = Ruta.objects.filter(activa=True).order_by('id')
    hoy = timezone.localdate()
    fecha_inicio_def = hoy - timedelta(days=6)
    context = {
        'rutas': rutas,
        'fecha_inicio_default': fecha_inicio_def.isoformat(),
        'fecha_fin_default': hoy.isoformat(),
    }
    return render(request, 'tracker/analisis.html', context)


@require_GET
def api_analisis_tiempos(request):
    """
    API JSON/CSV del módulo de análisis de tiempos (O3).
    Parámetros: fecha_inicio (YYYY-MM-DD), fecha_fin (YYYY-MM-DD), ruta_id, orientacion, format=csv
    """
    fecha_inicio = _parse_iso_date(request.GET.get('fecha_inicio'))
    fecha_fin = _parse_iso_date(request.GET.get('fecha_fin'))
    ruta_raw = request.GET.get('ruta_id')
    ruta_id = int(ruta_raw) if ruta_raw and ruta_raw.isdigit() else None
    orientacion = request.GET.get('orientacion', '').strip().lower() or None

    data = calcular_analisis_horarios(
        fecha_inicio=fecha_inicio,
        fecha_fin=fecha_fin,
        ruta_id=ruta_id,
        orientacion=orientacion,
    )

    # Adjuntar bloques oficiales de la UNAP y resumen rápido de O1/O2 para el panel de tesis
    bloques_estado = obtener_estado_bloques()
    total_gps = UbicacionBus.objects.filter(origen='gps').count()
    total_app = UbicacionBus.objects.filter(origen='app').count()
    buses_con_token = Bus.objects.filter(api_token__isnull=False).exclude(api_token='').count()
    disponibilidad = obtener_disponibilidad_servicio()

    # Resumen por bloque horario real (Mañana, Mediodía, Noche)
    bloques_resumen = []
    for b in BLOQUES_SERVICIO:
        horas_bloque = [
            f for f in data['franjas']
            if (b['inicio'].hour <= f['hora'] < (b['fin'].hour + (1 if b['fin'].minute > 0 else 0)))
        ]
        con_datos = [f for f in horas_bloque if f['intervalo_prom_min'] is not None]
        hw_prom = (
            round(sum(f['intervalo_prom_min'] for f in con_datos) / len(con_datos), 2)
            if con_datos else None
        )
        buses_prom = (
            round(sum(f['buses_unicos_prom'] for f in con_datos if f['buses_unicos_prom'] is not None) / len(con_datos), 1)
            if con_datos else None
        )
        vel_vals = [f['velocidad_prom_kmh'] for f in con_datos if f['velocidad_prom_kmh'] is not None]
        vel_prom_b = round(sum(vel_vals) / len(vel_vals), 1) if vel_vals else None
        pasos_b = sum(f['total_pasos'] for f in horas_bloque)
        if hw_prom is not None and hw_prom > b['intervalo_objetivo_min'] * 1.15:
            estado_b = 'deficit'
            accion_b = f"Espera alta ({hw_prom} min > {b['intervalo_objetivo_min']} min). Agregar +1 bus en este turno."
        elif hw_prom is not None and hw_prom < b['intervalo_objetivo_min'] * 0.65:
            estado_b = 'exceso'
            accion_b = f"Unidades muy pegadas ({hw_prom} min). Espaciar salidas o reasignar 1 bus."
        elif any(f['estado'] == 'deficit' for f in horas_bloque if f['total_pasos'] >= 300):
            peor = max((f for f in horas_bloque if f['intervalo_prom_min'] is not None), key=lambda x: x['intervalo_prom_min'])
            estado_b = 'deficit'
            accion_b = f"Pico crítico en {peor['hora_label']} ({peor['intervalo_prom_min']} min). Reforzar esa hora."
        elif con_datos:
            estado_b = 'optimo'
            accion_b = 'Frecuencia equilibrada. Mantener programación actual.'
        else:
            estado_b = 'sin_datos'
            accion_b = 'Sin registros en el rango seleccionado.'

        bloques_resumen.append({
            'clave': b['clave'],
            'nombre': b['nombre'],
            'short': b['short'],
            'ventana': f"{b['inicio_str']} – {b['fin_str']}",
            'intervalo_objetivo_min': b['intervalo_objetivo_min'],
            'buses_objetivo': b['buses_objetivo'],
            'intervalo_prom_min': hw_prom,
            'buses_prom': buses_prom,
            'velocidad_prom_kmh': vel_prom_b,
            'total_pasos': pasos_b,
            'estado': estado_b,
            'accion': accion_b,
        })

    data['bloques_resumen'] = bloques_resumen
    ruta_ref = (
        Ruta.objects.filter(id=ruta_id, activa=True).first()
        if ruta_id
        else Ruta.objects.filter(activa=True).order_by('id').first()
    )
    data['plan_ruta'] = _obtener_geometria_cacheada(ruta_ref)['plan_ruta'] if ruta_ref else None
    tiempo_vuelta_ref = data['plan_ruta']['tiempo_vuelta_min'] if data['plan_ruta'] else 37.3
    data['cumplimiento_itinerario'] = calcular_cumplimiento_itinerario(
        fecha_inicio=fecha_inicio,
        fecha_fin=fecha_fin,
        ruta_id=ruta_id,
        tolerancia_min=3.0,
        buses_minimos=4,
        tiempo_vuelta_min=tiempo_vuelta_ref,
    )
    data['vueltas_resumen'] = contar_vueltas_por_bus(
        fecha_inicio=fecha_inicio,
        fecha_fin=fecha_fin,
        ruta_id=ruta_id,
    )
    data['estado_flota'] = {
        'total_ubicaciones_gps': total_gps,
        'total_ubicaciones_app': total_app,
        'buses_con_token': buses_con_token,
        'total_buses': Bus.objects.filter(activo=True).count(),
        'estado': disponibilidad['estado'],
        'estado_texto': disponibilidad['estado_texto'],
        'buses_activos_count': disponibilidad['buses_activos_count'],
        'total_buses_registrados': disponibilidad['total_buses_registrados'],
        'horarios_count': len(disponibilidad['horarios']),
        'en_ventana_oficial': bloques_estado['en_servicio'],
        'proximo_bloque': bloques_estado['proximo_bloque'],
        'hora_servidor': disponibilidad['hora_servidor'],
    }

    if request.GET.get('format') == 'csv_itinerario':
        response = HttpResponse(content_type='text/csv; charset=utf-8')
        response['Content-Disposition'] = 'attachment; filename="lizardtrip_cumplimiento_itinerario.csv"'
        writer = csv.writer(response)
        writer.writerow([
            'hora_programada', 'turno', 'espera_prog_min', 'dias_evaluados',
            'puntuales', 'retrasadas', 'adelantadas', 'sin_registro',
            'pct_puntualidad', 'pct_cobertura', 'desvio_prom_min', 'estado',
        ])
        for row in data['cumplimiento_itinerario']['tabla']:
            writer.writerow([
                row['hora_programada'],
                row['turno'],
                row['espera_prog_min'],
                row['dias_eval'],
                row['puntuales'],
                row['retrasadas'],
                row['adelantadas'],
                row['sin_registro'],
                row['pct_puntualidad'] if row['pct_puntualidad'] is not None else '',
                row['pct_cobertura'] if row['pct_cobertura'] is not None else '',
                row['desvio_prom_min'] if row['desvio_prom_min'] is not None else '',
                row['estado'],
            ])
        return response

    if request.GET.get('format') == 'csv':
        response = HttpResponse(content_type='text/csv; charset=utf-8')
        response['Content-Disposition'] = 'attachment; filename="lizardtrip_analisis_tiempos.csv"'
        writer = csv.writer(response)
        writer.writerow([
            'franja_horaria', 'nombre_franja', 'tipo', 'total_pasos',
            'buses_activos_prom', 'buses_objetivo', 'diferencia_buses',
            'intervalo_prom_min', 'umbral_min_min', 'umbral_max_min',
            'tiempo_tramo_prom_min', 'velocidad_prom_kmh', 'estado', 'recomendacion',
        ])
        for f in data['franjas']:
            writer.writerow([
                f['hora_label'],
                f['franja_nombre'],
                f['franja_tipo'],
                f['total_pasos'],
                f['buses_unicos_prom'] if f['buses_unicos_prom'] is not None else '',
                f['buses_objetivo'],
                f['diferencia_buses'] if f['diferencia_buses'] is not None else '',
                f['intervalo_prom_min'] if f['intervalo_prom_min'] is not None else '',
                f['headway_min_min'],
                f['headway_max_min'],
                f['tiempo_tramo_prom_min'] if f['tiempo_tramo_prom_min'] is not None else '',
                f['velocidad_prom_kmh'] if f['velocidad_prom_kmh'] is not None else '',
                f['estado'],
                f['recomendacion'],
            ])
        return response

    return JsonResponse(data)
