from django.contrib import admin
from .models import (
    Bus,
    FranjaHorariaObjetivo,
    Horario,
    Paradero,
    PasoParadero,
    Ruta,
    SegmentoPersonalizado,
    UbicacionBus,
)

# Registra tus modelos aquí
admin.site.register(Ruta)
admin.site.register(Paradero)


@admin.register(Horario)
class HorarioAdmin(admin.ModelAdmin):
    list_display = ['ruta', 'hora_salida', 'tipo', 'activo']
    list_filter = ['ruta', 'tipo', 'activo']
    ordering = ['ruta', 'hora_salida']


@admin.register(FranjaHorariaObjetivo)
class FranjaHorariaObjetivoAdmin(admin.ModelAdmin):
    list_display = ['ruta', 'nombre', 'hora_inicio', 'hora_fin', 'tipo', 'buses_objetivo', 'headway_min_min', 'headway_max_min', 'activa']
    list_filter = ['ruta', 'tipo', 'activa']
    ordering = ['ruta', 'hora_inicio']


@admin.register(PasoParadero)
class PasoParaderoAdmin(admin.ModelAdmin):
    list_display = ['bus', 'paradero', 'orientacion', 'timestamp', 'intervalo_bus_anterior_s', 'tiempo_desde_paradero_anterior_s', 'origen']
    list_filter = ['ruta', 'orientacion', 'origen', 'bus']
    ordering = ['-timestamp']


@admin.register(Bus)
class BusAdmin(admin.ModelAdmin):
    list_display = ['nombre', 'conductor', 'ruta_actual', 'device_id', 'ultimo_satelites', 'activo', 'ultima_actualizacion']
    list_filter = ['activo', 'ruta_actual']
    search_fields = ['nombre', 'device_id', 'conductor__username']
    actions = ['generar_tokens_gps']

    @admin.action(description="Generar / regenerar token GPS (ESP32)")
    def generar_tokens_gps(self, request, queryset):
        for bus in queryset:
            bus.generar_api_token()
        self.message_user(request, f"Se generaron tokens GPS para {queryset.count()} bus(es).")


@admin.register(UbicacionBus)
class UbicacionBusAdmin(admin.ModelAdmin):
    list_display = ['bus', 'latitud', 'longitud', 'velocidad_kmh', 'rumbo', 'satelites', 'origen', 'timestamp', 'activo']
    list_filter = ['bus', 'origen', 'activo']
    ordering = ['-timestamp']


@admin.register(SegmentoPersonalizado)
class SegmentoPersonalizadoAdmin(admin.ModelAdmin):
    list_display = ['ruta', 'orientacion', 'tipo_segmento', 'activo']
    list_filter = ['ruta', 'orientacion', 'tipo_segmento', 'activo']
    search_fields = ['ruta__nombre']
    ordering = ['ruta', 'orientacion', 'tipo_segmento']