from django.db.models import Count, Prefetch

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
        if config and config.suplai_sync_activo:
            from .suplai import quizas_sincronizar
            quizas_sincronizar()
    except Exception:
        config = None

    try:
        rubros = rubros_nav()
    except Exception:
        rubros = []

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
    }
