"""Hoja de ruta para repartidores (moto envío).

Ordena las paradas de un repartidor: intenta con IA (OpenRouter, la
misma key del importer de listas), cae a nearest-neighbor por GPS y
finalmente al orden de carga. Arma la URL de Google Maps con todas
las paradas y el mensaje de WhatsApp para el repartidor.
"""
import json
import math
import re
import urllib.request
from urllib.parse import quote

from decouple import config

from .ai_excel import _llamar_openrouter


def _coords(txt):
    """'lat,lng' -> (float, float) o None."""
    if not txt:
        return None
    try:
        lat, lng = (float(p.strip()) for p in txt.split(',')[:2])
        return (lat, lng)
    except (ValueError, AttributeError):
        return None


def _dist_km(a, b):
    """Distancia aproximada en km entre dos (lat, lng)."""
    r = 6371
    dlat = math.radians(b[0] - a[0])
    dlng = math.radians(b[1] - a[1])
    h = (math.sin(dlat / 2) ** 2 +
         math.cos(math.radians(a[0])) * math.cos(math.radians(b[0])) *
         math.sin(dlng / 2) ** 2)
    return 2 * r * math.asin(math.sqrt(h))


def _geocodificar(direccion, localidad=''):
    """Dirección textual -> (lat, lng) vía Nominatim (OpenStreetMap).
    Requiere una dirección concreta: sin ella devuelve el centroide de la
    ciudad/provincia y produce cotizaciones absurdas."""
    if not direccion or len(direccion.strip()) < 4:
        return None
    q = ', '.join(p for p in (direccion, localidad, 'Formosa', 'Argentina') if p)
    url = ('https://nominatim.openstreetmap.org/search?format=json&limit=1'
           '&countrycodes=ar&q=' + quote(q))
    try:
        req = urllib.request.Request(
            url, headers={'User-Agent': 'SitioDistriGigante/1.0'})
        data = json.loads(urllib.request.urlopen(req, timeout=4).read())
        if data:
            return (float(data[0]['lat']), float(data[0]['lon']))
    except Exception:
        return None
    return None


def deposito_coords():
    """(lat, lng) del depósito: primer retiro con ubicación GPS cargada."""
    from .models import OpcionEnvio
    op = (OpcionEnvio.objects.filter(tipo='retiro', activo=True)
          .exclude(retiro_ubicacion='').first())
    return _coords(op.retiro_ubicacion) if op else None


def cotizar_moto(opcion, direccion='', localidad='', ubicacion='',
                 origen=None):
    """Cotiza el envío en moto: base + $/km × distancia depósito→cliente.
    Devuelve {'costo', 'km'} o None si no se pudo calcular."""
    if not opcion or not opcion.costo_km:
        return None
    if origen is None:
        origen = deposito_coords()
    destino = _coords(ubicacion) or _geocodificar(direccion, localidad)
    if not origen or not destino:
        return None
    km = _dist_km(origen, destino) * 1.35  # factor callejero aprox.
    if km > 60:  # fuera del radio razonable del servicio de moto
        return None
    costo = float(opcion.costo) + km * float(opcion.costo_km)
    return {'costo': int(math.ceil(costo / 100) * 100), 'km': round(km, 1)}


def _orden_vecino(paradas, origen):
    """Nearest-neighbor desde el origen usando coords (o las que haya)."""
    restantes = list(range(len(paradas)))
    orden = []
    pos = origen
    while restantes:
        def key(i):
            c = paradas[i].get('coords')
            if pos and c:
                return _dist_km(pos, c)
            return float('inf')
        nxt = min(restantes, key=key)
        restantes.remove(nxt)
        orden.append(nxt)
        if paradas[nxt].get('coords'):
            pos = paradas[nxt]['coords']
    return orden


def _orden_ia(paradas, origen_txt):
    """Pide a la IA que ordene las paradas. Devuelve lista de índices o None."""
    if len(paradas) < 2:
        return None
    paradas_txt = [
        {'i': i, 'cliente': p['cliente'], 'direccion': p['direccion'],
         'latlng': p['direccion_gps'] or None}
        for i, p in enumerate(paradas)]
    prompt = (
        'Sos un optimizador de rutas de reparto en moto en la ciudad de '
        'Formosa, Argentina. Ordená estas paradas para recorrer la menor '
        'distancia posible, saliendo y volviendo al depósito.\n\n'
        f'Depósito (origen): {origen_txt}\n\n'
        f'Paradas: {json.dumps(paradas_txt, ensure_ascii=False)}\n\n'
        'Respondé SOLO un JSON válido con el formato {"orden": [i1, i2, ...]} '
        'usando los índices "i" de cada parada. Sin texto extra.')
    try:
        texto = _llamar_openrouter(prompt)
        data = json.loads(re.search(r'\{.*\}', texto, re.S).group(0))
        orden = [i for i in data['orden'] if isinstance(i, int)
                 and 0 <= i < len(paradas)]
        if len(orden) == len(paradas) and len(set(orden)) == len(paradas):
            return orden
    except Exception:
        return None
    return None


def ordenar_paradas(paradas, origen_coords=None, origen_txt=''):
    """Devuelve los índices de paradas en orden de recorrido.
    Prioridad: IA (OpenRouter) > nearest-neighbor GPS > orden de carga."""
    if len(paradas) < 2:
        return list(range(len(paradas)))
    try:
        if config('OPENROUTER_API_KEY', default=''):
            orden = _orden_ia(paradas, origen_txt or 'depósito')
            if orden:
                return orden
    except Exception:
        pass
    if origen_coords or any(p.get('coords') for p in paradas):
        return _orden_vecino(paradas, origen_coords)
    return list(range(len(paradas)))


def maps_url_ruta(paradas, origen_coords=None, origen_txt=''):
    """URL de Google Maps con la ruta completa (hasta ~10 waypoints)."""
    def punto(p):
        if p.get('coords'):
            return f"{p['coords'][0]},{p['coords'][1]}"
        return p['direccion']

    origen = (f"{origen_coords[0]},{origen_coords[1]}" if origen_coords
              else (origen_txt or (punto(paradas[0]) if paradas else '')))
    if len(paradas) == 1:
        destino = punto(paradas[0])
        waypoints = ''
    else:
        destino = origen
        waypoints = '|'.join(quote(punto(p)) for p in paradas[:-1])
    url = ('https://www.google.com/maps/dir/?api=1'
           f'&origin={quote(origen)}&destination={quote(destino)}')
    if waypoints:
        url += f'&waypoints={waypoints}'
    return url


def mensaje_ruta(repartidor, fecha, paradas, origen_txt, url_ruta):
    """Texto de la hoja de ruta para enviar al repartidor por WhatsApp."""
    lineas = [
        f"*Hoja de ruta — {fecha:%d/%m/%Y}*",
        f"Repartidor: {repartidor.nombre} ({repartidor.porcentaje}%)",
        f"Salida: {origen_txt or 'depósito'}",
        "",
        "*Paradas:*",
    ]
    total_cobrar = 0
    for n, p in enumerate(paradas, 1):
        cobro = 'ya pagado' if p['pagado'] else f"cobrar ${p['cobrar']:,.0f}".replace(',', '.')
        lineas.append(
            f"{n}. {p['cliente']} — Pedido #{p['pedido_id']} ({cobro})\n"
            f"   {p['direccion']}")
        if p.get('maps_url'):
            lineas.append(f"   mapa: {p['maps_url']}")
        total_cobrar += 0 if p['pagado'] else p['cobrar']
    lineas += [
        "",
        f"*Total a cobrar: ${total_cobrar:,.0f}*".replace(',', '.'),
        f"*Tu ganancia ({repartidor.porcentaje}%): "
        f"${sum(p['comision'] for p in paradas):,.0f}*".replace(',', '.'),
        "",
        f"Ruta completa en Maps: {url_ruta}",
    ]
    return "\n".join(lineas)
