from django.urls import path
from tracker import views # Importa tus vistas desde la app tracker

urlpatterns = [
    path('', views.home, name='home'),
    path('login/', views.login_view, name='login'),
    path('staff/', views.staff_dashboard, name='staff_dashboard'),
    path('analisis/', views.analisis_dashboard, name='analisis_dashboard'),
    path('api/bus-locations/', views.get_bus_locations, name='bus_locations_api'),
    path('api/rutas/', views.get_rutas, name='rutas_api'),
    path('api/update-location/', views.update_location, name='update_location_api'),
    # NUEVA RUTA: Para el cierre de sesión personalizado
    path('logout/', views.driver_logout_view, name='logout'), 
    path('api/paraderos/', views.get_paraderos, name='api_paraderos'),
    path('api/paradero-info/<int:paradero_id>/', views.paradero_info, name='api_paradero_info'),
    path('api/bus-eta/', views.get_bus_eta, name='api_bus_eta'),
    path('api/paradero-eta/<int:paradero_id>/', views.get_paradero_eta, name='api_paradero_eta'),
    path('api/buses-next-stop/', views.get_buses_with_next_stop, name='api_buses_next_stop'),
    path('api/buses-next-stop-mejorado/', views.get_buses_with_next_stop_mejorado, name='api_buses_next_stop_mejorado'),
    # Endpoints O2 (disponibilidad), O3 (análisis de tiempos) y distribución de conductores
    path('distribucion/', views.distribucion_panel, name='distribucion_panel'),
    path('api/disponibilidad/', views.api_disponibilidad, name='api_disponibilidad'),
    path('api/bus-distribucion/', views.api_bus_distribucion, name='api_bus_distribucion'),
    path('api/analisis-tiempos/', views.api_analisis_tiempos, name='api_analisis_tiempos'),
    # Endpoints para rastreadores físicos ESP32 + GPS (autenticación por X-Device-Token)
    path('api/gps/update/', views.gps_update_location, name='api_gps_update'),
    path('api/gps/batch/', views.gps_batch_update, name='api_gps_batch'),
    path('api/gps/metrics/', views.gps_metrics, name='api_gps_metrics'),
]
