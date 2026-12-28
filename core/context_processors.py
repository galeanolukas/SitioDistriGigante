from datetime import timedelta

from django.db.models import Count, Prefetch
from django.utils import timezone

from .models import ConfiguracionTienda, MainCategory, Category
from . import tienda_cart


def subs_visibles():
    """Subcategorías visibles con al menos un producto (para el nav de la tienda)."""
    return (Category.objects.filter(visible=True)
            .annotate(n_prods=Count('categoria'))
            .filter(n_prods__gt=0)
            .order_by('orden', 'nombre'))


def rubros_nav():
    """Categorías principales con sus subcategorías visibles precargadas."""
    mains = (MainCategory.objects.filter(mostrar=True)
             .prefetch_related(Prefetch('category_set',
                                        queryset=subs_visibles(),
                                        to_attr='subs_visibles')))
    rubros = [m for m in mains if m.subs_visibles]
    rubros.sort(key=lambda m: (min(s.orden for s in m.subs_visibles), m.nombre))
    return rubros


def tienda_context(request):
    """
    Expone la configuración de la tienda y el carrito de sesión
    en todos los templates.
    """
    try:
        config = ConfiguracionTienda.get()
        if config and config.galileo_sync_activo:
            from .galileo import quizas_sincronizar
            quizas_sincronizar()
    except Exception:
        config = None

    try:
        rubros = rubros_nav()
    except Exception:
        rubros = []

    local_abierto = None
    if config:
        try:
            local_abierto = config.local_esta_abierto()
        except Exception:
            local_abierto = True

    presupuesto = None
    try:
        monto = tienda_cart.get_presupuesto(request.session)
        if monto:
            gasto = 0
            if tienda_cart.cantidad_total(request.session):
                _, gasto, _ = tienda_cart.detalle(request.session)
            pct = int(min(gasto / monto * 100, 100)) if gasto else 0
            presupuesto = {
                'monto': monto, 'gasto': gasto, 'pct': pct,
                'monto_fmt': '${:,.0f}'.format(monto).replace(',', '.'),
                'gasto_fmt': '${:,.0f}'.format(gasto).replace(',', '.'),
            }
    except Exception:
        presupuesto = None

    return {
        'tienda_cfg': config,
        'wa_numero': config.whatsapp_numero if config else '5493705262361',
        'tienda_cart_count': tienda_cart.cantidad_total(request.session),
        'rubros': rubros,
        'tope_gasto': presupuesto,
        'local_abierto': local_abierto,
        'local_prox_apertura': _prox_apertura_txt(config) if local_abierto is False else None,
        'local_motivo_cierre': (config.motivo_cierre()
                               if local_abierto is False else None),
    }


def _prox_apertura_txt(config):
    """'hoy a las 16:00', 'mañana a las 8:00', 'el lunes a las 8:00'"""
    try:
        prox = config.proxima_apertura()
        if not prox:
            return 'en el próximo horario de atención'
        ahora = timezone.localtime()
        dias = ['lunes', 'martes', 'miércoles', 'jueves',
                'viernes', 'sábado', 'domingo']
        hora = prox.strftime('%H:%M')
        if prox.date() == ahora.date():
            return f'hoy a las {hora}'
        if prox.date() == ahora.date() + timedelta(days=1):
            return f'mañana a las {hora}'
        return f'el {dias[prox.weekday()]} a las {hora}'
    except Exception:
        return 'en el próximo horario de atención'
