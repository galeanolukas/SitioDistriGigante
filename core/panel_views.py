import json
import os
import tempfile
from datetime import datetime
from decimal import Decimal, InvalidOperation
from urllib.parse import urlencode

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.contrib.auth.models import User, Group
from django.core.paginator import Paginator
from django.db.models import Q, Sum, Count, Prefetch, F
from django.http import HttpResponse
from django.shortcuts import render, redirect, get_object_or_404
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_POST

from weasyprint import HTML

from .forms import PanelProductForm, MercadoPagoCuentaForm
from .importer import importar_lista_precios
from .models import (Pedido, Product, MovimientoCaja, Category, Perfil,
                     DetallePedido, MercadoPagoCuenta, ConfiguracionTienda,
                     Cliente, MainCategory, Oferta, OpcionEnvio, Feriado,
                     Repartidor, PostulanteReparto, ZonaReparto)
from . import repartos as repartos_mod


# ---------- Roles ----------

ROLES_PANEL = {'mostrador', 'deposito', 'caja', 'admin', 'vendedor'}

ROL_LABELS = {
    'admin': 'Administrador',
    'mostrador': 'Mostrador',
    'deposito': 'Depósito',
    'caja': 'Caja',
    'vendedor': 'Vendedor',
    'cliente': 'Cliente',
}


def get_rol(user):
    """Rol operativo del usuario para el panel.
    Prioridad: superuser > perfil.tipo_usuario > staff sin perfil."""
    if not user.is_authenticated:
        return None
    if user.is_superuser:
        return 'admin'
    perfil = getattr(user, 'perfil', None)
    rol = getattr(perfil, 'tipo_usuario', None)
    if rol:
        return rol
    return 'admin' if user.is_staff else None


def puede(rol, *permitidos):
    return rol == 'admin' or rol in permitidos


def panel_access(view):
    """Decorador: solo usuarios con rol operativo acceden al panel"""
    @login_required
    def wrap(request, *args, **kwargs):
        rol = get_rol(request.user)
        if rol not in ROLES_PANEL:
            messages.error(request, "No tenés acceso al panel de gestión.")
            return redirect('index')
        request.rol = rol
        return view(request, *args, **kwargs)
    return wrap


# ---------- Transiciones de pedido ----------

# accion -> (estado_origen permitidos, estado_destino, roles permitidos)
ACCIONES = {
    'aprobar':    (('pendiente',),               'aprobado',   ('mostrador',)),
    'preparar':   (('aprobado',),                'preparando', ('deposito',)),
    'despachar':  (('aprobado', 'preparando'),   'despachado', ('deposito',)),
    'entregar':   (('aprobado', 'preparando', 'despachado'), 'entregado', ('deposito', 'caja')),
    'cancelar':   (('pendiente', 'aprobado'),    'cancelado',  ('mostrador',)),
    'pagar':      (None,                         None,         ('caja',)),  # solo marca pagado
    'despagar':   (None,                         None,         ('caja',)),  # revierte pagado
}


@panel_access
@require_POST
def pedido_accion(request, pedido_id):
    """Ejecuta una transición de estado o marca de pago sobre un pedido"""
    pedido = get_object_or_404(Pedido, id=pedido_id)
    accion = request.POST.get('accion')
    origen = request.POST.get('next') or request.META.get('HTTP_REFERER') or 'panel'

    if accion not in ACCIONES:
        messages.error(request, "Acción no válida.")
        return redirect(origen)

    estados_origen, destino, roles = ACCIONES[accion]
    if not puede(request.rol, *roles):
        messages.error(request, f"Tu rol ({ROL_LABELS.get(request.rol)}) no puede hacer eso.")
        return redirect(origen)

    if accion == 'pagar':
        pedido.pagado = True
        pedido.fecha_pago = timezone.now()
        pedido.save()
        messages.success(request, f"Pedido #{pedido.id} marcado como pagado.")
        return redirect(origen)
    if accion == 'despagar':
        pedido.pagado = False
        pedido.fecha_pago = None
        pedido.save()
        messages.warning(request, f"Pedido #{pedido.id} — se quitó la marca de pagado.")
        return redirect(origen)

    if pedido.estado not in estados_origen:
        messages.warning(request,
            f"El pedido #{pedido.id} está '{pedido.get_estado_display()}', no se puede {accion}.")
        return redirect(origen)

    pedido.estado = destino
    if destino == 'entregado':
        pedido.fecha_entrega = timezone.now()
    pedido.save()
    messages.success(request,
        f"Pedido #{pedido.id} → {pedido.get_estado_display()}. "
        f"Avisá al cliente por WhatsApp si hace falta.")
    return redirect(origen)


# ---------- Vistas por rol ----------

@panel_access
def home(request):
    if request.rol == 'vendedor':
        return redirect('panel_clientes')
    if request.method == 'POST' and _solo_admin(request):
        cfg = ConfiguracionTienda.get()
        accion = request.POST.get('accion', '')
        tema = request.POST.get('tema')
        if tema in dict(ConfiguracionTienda.TEMA_CHOICES):
            cfg.tema = tema
            cfg.save(update_fields=['tema'])
            messages.success(request, f"Tema '{cfg.get_tema_display()}' activado.")
        elif accion == 'pedidos_pausa':
            cfg.pedidos_pausados = 'pedidos_pausados' in request.POST
            fecha = request.POST.get('pedidos_reapertura', '').strip()
            try:
                cfg.pedidos_reapertura = (
                    datetime.strptime(fecha, '%Y-%m-%d').date()
                    if fecha else None)
            except ValueError:
                pass
            cfg.pedidos_pausa_mensaje = request.POST.get(
                'pedidos_pausa_mensaje', '').strip()[:200]
            cfg.save(update_fields=['pedidos_pausados', 'pedidos_reapertura',
                                    'pedidos_pausa_mensaje'])
            if cfg.pedidos_pausados:
                messages.success(request, "Pedidos PAUSADOS — el sitio no toma pedidos nuevos.")
            else:
                messages.success(request, "Pedidos reanudados — el sitio vuelve a tomar pedidos.")
        elif accion == 'estado':
            estado = request.POST.get('forzar_estado')
            if estado in ('auto', 'abierto', 'cerrado'):
                cfg.forzar_estado = estado
                cfg.save(update_fields=['forzar_estado'])
                messages.success(request,
                    f"Estado del local: {cfg.get_forzar_estado_display()}.")
        elif accion == 'horarios':
            tiempos = {}
            error_hora = None
            for campo in ('horario_desde', 'horario_hasta',
                          'horario2_desde', 'horario2_hasta'):
                valor = request.POST.get(campo, '').strip()
                if not valor:
                    tiempos[campo] = None
                    continue
                try:
                    tiempos[campo] = datetime.strptime(valor, '%H:%M').time()
                except ValueError:
                    error_hora = f"'{valor}' no es una hora válida."
            if not error_hora:
                d1, h1 = tiempos['horario_desde'], tiempos['horario_hasta']
                d2, h2 = tiempos['horario2_desde'], tiempos['horario2_hasta']
                if d1 and h1 and h1 <= d1:
                    error_hora = (f"El cierre ({h1:%H:%M}) debe ser posterior a la "
                                  f"apertura ({d1:%H:%M}). Ojo: formato 24h — el "
                                  "mediodía es 12:00, medianoche es 00:00.")
                elif (d2 is None) != (h2 is None):
                    error_hora = "El 2° turno necesita ambas horas (o ninguna)."
                elif d2 and h2 and h2 <= d2:
                    error_hora = "En el 2° turno el cierre debe ser posterior a la apertura."
            if error_hora:
                messages.error(request, error_hora)
            else:
                cfg.horario_texto = request.POST.get('horario_texto', '').strip()
                cfg.dias_abiertos = ','.join(request.POST.getlist('dias'))
                for campo, t in tiempos.items():
                    if campo.startswith('horario2') or t is not None:
                        setattr(cfg, campo, t)
                cfg.save()
                messages.success(request, "Horarios de atención actualizados.")
        elif accion == 'feriado_add':
            fecha_txt = request.POST.get('fecha', '').strip()
            motivo = request.POST.get('motivo', '').strip()
            try:
                fecha = datetime.strptime(fecha_txt, '%Y-%m-%d').date()
            except ValueError:
                fecha = None
            if not fecha or not motivo:
                messages.error(request, "Fecha y motivo son obligatorios.")
            else:
                feriado, creado = Feriado.objects.update_or_create(
                    fecha=fecha,
                    defaults={'motivo': motivo,
                              'anual': bool(request.POST.get('anual'))})
                estado = 'agregado' if creado else 'actualizado'
                messages.success(request,
                    f"Día sin atención {estado}: {fecha:%d/%m/%Y} — {motivo}.")
        elif accion == 'feriado_del':
            Feriado.objects.filter(
                id=_post_int(request, 'feriado_id')).delete()
            messages.success(request, "Día sin atención eliminado.")
        return redirect('panel')
    hoy = timezone.now().date()
    pedidos_hoy = Pedido.objects.filter(fecha_pedido__date=hoy).exclude(estado='cancelado')
    cfg = ConfiguracionTienda.get()

    context = {
        'cfg': cfg,
        'cfg_tema': cfg.tema,
        'temas': ConfiguracionTienda.TEMA_CHOICES,
        'dias_set': cfg._dias_set(),
        'local_abierto': cfg.local_esta_abierto(),
        'rol': request.rol,
        'rol_label': ROL_LABELS.get(request.rol, request.rol),
        'pendientes': Pedido.objects.filter(estado='pendiente').count(),
        'a_preparar': Pedido.objects.filter(estado__in=['aprobado', 'preparando']).count(),
        'pedidos_hoy': pedidos_hoy.count(),
        'vendido_hoy': (pedidos_hoy.aggregate(t=Sum('total_precio'))['t'] or 0),
        'sin_pagar': pedidos_hoy.filter(pagado=False).count(),
        'feriados': Feriado.objects.filter(
            Q(fecha__gte=hoy) | Q(anual=True))[:12],
        'motivo_cierre_hoy': cfg.motivo_cierre(),
    }
    return render(request, 'panel/home.html', context)


@panel_access
def mostrador(request):
    if not puede(request.rol, 'mostrador'):
        messages.error(request, "Esta sección es para Mostrador.")
        return redirect('panel')

    hoy = timezone.now().date()
    context = {
        'rol': request.rol,
        'nuevos': (Pedido.objects.filter(estado='pendiente')
                   .select_related('cliente', 'opcion_envio')
                   .prefetch_related('detalles_pedido__producto')
                   .order_by('fecha_pedido')),
        'gestionados': (Pedido.objects.filter(fecha_pedido__date=hoy)
                        .exclude(estado='pendiente')
                        .select_related('cliente').order_by('-fecha_pedido')[:20]),
    }
    return render(request, 'panel/mostrador.html', context)


@panel_access
def deposito(request):
    if not puede(request.rol, 'deposito'):
        messages.error(request, "Esta sección es para Depósito.")
        return redirect('panel')

    q = request.GET.get('q', '').strip()
    productos = None
    if q:
        productos = Product.objects.filter(
            Q(nombre__icontains=q) | Q(marca__icontains=q)
        ).order_by('stock')[:20]

    context = {
        'rol': request.rol,
        'a_preparar': (Pedido.objects.filter(estado__in=['aprobado', 'preparando'])
                       .select_related('cliente', 'opcion_envio')
                       .prefetch_related('detalles_pedido__producto')
                       .order_by('estado', 'fecha_pedido')),
        'despachados': (Pedido.objects.filter(estado__in=['despachado', 'entregado'],
                                              fecha_pedido__date=timezone.now().date())
                        .select_related('cliente').order_by('-fecha_pedido')[:15]),
        'q': q,
        'productos': productos,
        'sin_stock': Product.objects.filter(stock=0).order_by('nombre')[:15],
    }
    return render(request, 'panel/deposito.html', context)


@panel_access
@require_POST
def stock_update(request):
    """Actualización rápida de stock desde Depósito"""
    if not puede(request.rol, 'deposito'):
        messages.error(request, "Solo Depósito puede modificar stock.")
        return redirect('panel')

    product = get_object_or_404(Product, id=request.POST.get('product_id'))
    try:
        product.stock = max(0, int(request.POST.get('stock', 0)))
        product.save()
        messages.success(request, f"Stock de {product.nombre}: {product.stock}")
    except (ValueError, TypeError):
        messages.error(request, "Cantidad inválida.")

    return redirect(request.META.get('HTTP_REFERER') or 'panel_deposito')


@panel_access
def caja(request):
    if not puede(request.rol, 'caja'):
        messages.error(request, "Esta sección es para Caja.")
        return redirect('panel')

    hoy = timezone.localdate()

    if request.method == 'POST':
        tipo = request.POST.get('tipo')
        try:
            monto = int(request.POST.get('monto', 0))
        except (ValueError, TypeError):
            monto = 0
        descripcion = request.POST.get('descripcion', '').strip()
        if tipo in ('ingreso', 'egreso', 'retiro') and monto > 0 and descripcion:
            mov = MovimientoCaja.objects.create(
                tipo=tipo, monto=monto, descripcion=descripcion, user=request.user)
            fecha_txt = request.POST.get('fecha_mov', '').strip()
            if fecha_txt:
                try:
                    f = datetime.strptime(fecha_txt, '%Y-%m-%d')
                    if f.date() <= hoy:
                        mov.fecha = timezone.make_aware(
                            f.replace(hour=23, minute=59))
                        mov.save()
                except ValueError:
                    pass
            messages.success(request, "Movimiento registrado.")
        else:
            messages.error(request, "Completá tipo, monto y descripción.")
        return redirect('panel_caja')

    activos = list(Pedido.objects.exclude(estado='cancelado').select_related('cliente'))
    pedidos_hoy = [p for p in activos
                   if timezone.localdate(p.fecha_pedido) == hoy
                   or (p.fecha_pago and timezone.localdate(p.fecha_pago) == hoy)
                   or (p.fecha_entrega and timezone.localdate(p.fecha_entrega) == hoy)]
    for p in pedidos_hoy:
        p.nuevo_hoy = timezone.localdate(p.fecha_pedido) == hoy
        p.cobrado_hoy = bool(p.fecha_pago and timezone.localdate(p.fecha_pago) == hoy)
        p.entregado_hoy = bool(p.fecha_entrega and timezone.localdate(p.fecha_entrega) == hoy)

    total = lambda p: p.total_precio + (p.costo_envio or 0)
    movimientos = MovimientoCaja.objects.select_related('user')
    movs = {t: movimientos.filter(tipo=t).aggregate(t=Sum('monto'))['t'] or 0
            for t in ('ingreso', 'egreso', 'retiro')}
    cobrado_total = sum(total(p) for p in activos if p.pagado)

    context = {
        'rol': request.rol,
        'hoy': hoy,
        'vendido_total': sum(total(p) for p in activos),
        'cobrado_total': cobrado_total,
        'por_cobrar': sum(total(p) for p in activos if not p.pagado),
        'vendido_hoy': sum(total(p) for p in pedidos_hoy if p.nuevo_hoy),
        'cobrado_hoy': sum(total(p) for p in pedidos_hoy if p.cobrado_hoy),
        'movs': movs,
        'caja_neta': cobrado_total + movs['ingreso'] - movs['egreso'] - movs['retiro'],
        'movimientos': movimientos.order_by('-fecha')[:30],
        'pedidos': sorted(pedidos_hoy, key=lambda p: p.fecha_pedido, reverse=True),
        'pendientes': sorted((p for p in activos if not p.pagado),
                             key=lambda p: p.fecha_pedido),
    }
    return render(request, 'panel/caja.html', context)


@panel_access
def caja_reporte(request):
    """Reporte PDF de caja: totales, cobros, pendientes y movimientos."""
    if not puede(request.rol, 'caja'):
        messages.error(request, "Esta sección es para Caja.")
        return redirect('panel')

    hoy = timezone.localdate()
    total = lambda p: p.total_precio + (p.costo_envio or 0)
    activos = list(Pedido.objects.exclude(estado='cancelado').select_related('cliente'))
    movimientos = list(MovimientoCaja.objects.select_related('user').order_by('-fecha')[:60])
    movs = {t: MovimientoCaja.objects.filter(tipo=t).aggregate(t=Sum('monto'))['t'] or 0
            for t in ('ingreso', 'egreso', 'retiro')}
    cobrado_total = sum(total(p) for p in activos if p.pagado)
    cobrado_hoy = sum(total(p) for p in activos
                      if p.fecha_pago and timezone.localdate(p.fecha_pago) == hoy)
    pagados = sorted((p for p in activos if p.pagado),
                     key=lambda p: p.fecha_pago or p.fecha_pedido, reverse=True)
    pendientes = sorted((p for p in activos if not p.pagado),
                        key=lambda p: p.fecha_pedido)

    def m(v):
        return '${:,.0f}'.format(v).replace(',', '.')

    filas_pag = ''.join(
        f"<tr><td>#{p.id}</td><td>{p.contacto_nombre}</td>"
        f"<td>{timezone.localtime(p.fecha_pago).strftime('%d/%m/%Y %H:%M') if p.fecha_pago else '—'}</td>"
        f"<td>{p.get_metodo_pago_display()}</td><td class='num'>{m(total(p))}</td></tr>"
        for p in pagados)
    filas_pend = ''.join(
        f"<tr><td>#{p.id}</td><td>{p.contacto_nombre}</td>"
        f"<td>{timezone.localtime(p.fecha_pedido).strftime('%d/%m/%Y')}</td>"
        f"<td>{p.get_estado_display()}</td><td class='num'>{m(total(p))}</td></tr>"
        for p in pendientes)
    filas_mov = ''.join(
        f"<tr><td>{timezone.localtime(mv.fecha).strftime('%d/%m/%Y %H:%M')}</td>"
        f"<td class='{mv.tipo}'>{mv.get_tipo_display()}</td><td>{mv.descripcion}</td>"
        f"<td>{mv.user.username if mv.user else '—'}</td><td class='num'>{m(mv.monto)}</td></tr>"
        for mv in movimientos)

    html = f"""<!DOCTYPE html><html><head><meta charset="utf-8"><style>
    @page {{ size: A4; margin: 18mm; }}
    body {{ font-family: Helvetica, Arial, sans-serif; color: #222; font-size: 12px; }}
    h1 {{ color: #c8102e; margin: 0; font-size: 22px; }}
    h2 {{ color: #00407a; font-size: 14px; margin: 22px 0 6px; border-bottom: 2px solid #00407a; padding-bottom: 4px; }}
    .sub {{ color: #666; margin-top: 2px; }}
    .resumen td {{ padding: 4px 14px 4px 0; font-size: 13px; }}
    table.lista {{ width: 100%; border-collapse: collapse; margin-top: 6px; }}
    table.lista th {{ background: #00407a; color: #fff; padding: 6px 8px; text-align: left; font-size: 11px; }}
    table.lista td {{ padding: 5px 8px; border-bottom: 1px solid #ddd; }}
    .num {{ text-align: right; font-weight: bold; }}
    .ingreso {{ color: #1a7f37; }} .egreso {{ color: #b42318; }} .retiro {{ color: #b45309; }}
    .tot {{ font-weight: bold; background: #f0f0f0; }}
    .footer {{ margin-top: 24px; font-size: 10px; color: #888; text-align: center; }}
    </style></head><body>
    <h1>Reporte de Caja — Distribuidora GIGANTE</h1>
    <p class="sub">Generado: {timezone.localtime().strftime('%d/%m/%Y %H:%M')}</p>
    <h2>Resumen general</h2>
    <table class="resumen"><tr>
        <td>Vendido total: <strong>{m(sum(total(p) for p in activos))}</strong></td>
        <td>Cobrado total: <strong>{m(cobrado_total)}</strong></td>
        <td>Por cobrar: <strong>{m(sum(total(p) for p in activos if not p.pagado))}</strong></td>
        <td>Caja neta: <strong>{m(cobrado_total + movs['ingreso'] - movs['egreso'] - movs['retiro'])}</strong></td>
    </tr><tr>
        <td>Hoy vendido: <strong>{m(sum(total(p) for p in activos if timezone.localdate(p.fecha_pedido) == hoy))}</strong></td>
        <td>Hoy cobrado: <strong>{m(cobrado_hoy)}</strong></td>
        <td>Movimientos: <strong>+{m(movs['ingreso'])} / -{m(movs['egreso'])} / retiros {m(movs['retiro'])}</strong></td>
        <td></td>
    </tr></table>
    <h2>Pedidos cobrados ({len(pagados)})</h2>
    <table class="lista"><tr><th>#</th><th>Cliente</th><th>Fecha pago</th><th>Método</th><th>Total</th></tr>
    {filas_pag or '<tr><td colspan="5">Sin pedidos cobrados.</td></tr>'}
    <tr class="tot"><td colspan="4">Total cobrado</td><td class="num">{m(cobrado_total)}</td></tr></table>
    <h2>Pendientes de cobro ({len(pendientes)})</h2>
    <table class="lista"><tr><th>#</th><th>Cliente</th><th>Fecha pedido</th><th>Estado</th><th>Total</th></tr>
    {filas_pend or '<tr><td colspan="5">Todo cobrado.</td></tr>'}
    <tr class="tot"><td colspan="4">Total por cobrar</td><td class="num">{m(sum(total(p) for p in activos if not p.pagado))}</td></tr></table>
    <h2>Movimientos de caja (últimos {len(movimientos)})</h2>
    <table class="lista"><tr><th>Fecha</th><th>Tipo</th><th>Descripción</th><th>Usuario</th><th>Monto</th></tr>
    {filas_mov or '<tr><td colspan="5">Sin movimientos.</td></tr>'}</table>
    <div class="footer">Distribuidora GIGANTE — reporte generado automáticamente</div>
    </body></html>"""

    try:
        pdf = HTML(string=html).write_pdf()
    except Exception:
        return HttpResponse(html, content_type='text/html')
    resp = HttpResponse(pdf, content_type='application/pdf')
    resp['Content-Disposition'] = f'attachment; filename="caja_{hoy.strftime("%Y%m%d")}.pdf"'
    return resp


@panel_access
@require_POST
def pedido_item_editar(request, detalle_id):
    """Cambia la cantidad de un ítem del pedido (Mostrador/Depósito/Admin,
    pedido editable). El subtotal se recalcula con el precio unitario."""
    if not puede(request.rol, 'mostrador', 'deposito'):
        messages.error(request, "Solo Mostrador, Depósito o Admin pueden editar pedidos.")
        return redirect('panel')
    detalle = get_object_or_404(DetallePedido, id=detalle_id)
    pedido = detalle.pedido
    if not pedido.editable:
        messages.error(request,
            f"El pedido #{pedido.id} está '{pedido.get_estado_display()}', "
            "ya no se pueden editar productos.")
        return redirect(request.META.get('HTTP_REFERER') or 'panel_pedidos')
    try:
        cant = max(1, int(request.POST.get('cantidad') or 0))
    except (TypeError, ValueError):
        messages.error(request, "Cantidad inválida.")
        return redirect(request.META.get('HTTP_REFERER') or 'panel_pedidos')

    unit = (detalle.subtotal / detalle.cantidad
            if detalle.cantidad else detalle.producto.precio)
    detalle.cantidad = cant
    detalle.subtotal = unit * cant
    detalle.save()
    pedido.actualizar_pedido()
    messages.success(request,
        f"Pedido #{pedido.id}: '{detalle.producto.nombre}' ×{cant}. "
        f"Nuevo total: ${pedido.total_precio:,.0f}".replace(',', '.'))
    return redirect(request.META.get('HTTP_REFERER') or 'panel_pedidos')


@panel_access
@require_POST
def pedido_item_borrar(request, detalle_id):
    """Quita un producto del pedido (Mostrador/Depósito/Admin, pedido editable).
    Si queda sin productos, el pedido se cancela."""
    if not puede(request.rol, 'mostrador', 'deposito'):
        messages.error(request, "Solo Mostrador o Admin pueden editar pedidos.")
        return redirect('panel')
    detalle = get_object_or_404(DetallePedido, id=detalle_id)
    pedido = detalle.pedido
    if not pedido.editable:
        messages.error(request,
            f"El pedido #{pedido.id} está '{pedido.get_estado_display()}', "
            "ya no se pueden quitar productos.")
        return redirect(request.META.get('HTTP_REFERER') or 'panel_pedidos')

    nombre = detalle.producto.nombre
    detalle.delete()
    if not pedido.detalles_pedido.exists():
        pedido.estado = 'cancelado'
        pedido.save()
        messages.warning(request,
            f"Pedido #{pedido.id} quedó sin productos → cancelado.")
    else:
        pedido.actualizar_pedido()
        messages.success(request,
            f"Se quitó '{nombre}' del pedido #{pedido.id}. "
            f"Nuevo total: ${pedido.total_precio:,.0f}".replace(',', '.'))
    return redirect(request.META.get('HTTP_REFERER') or 'panel_pedidos')


@panel_access
@require_POST
def pedido_item_agregar(request, pedido_id):
    """Agrega un producto al pedido (Mostrador/Depósito/Admin, pedido
    editable). Acepta el número de artículo o el nombre."""
    origen = request.META.get('HTTP_REFERER') or 'panel_pedidos'
    if not puede(request.rol, 'mostrador', 'deposito'):
        messages.error(request, "Solo Mostrador, Depósito o Admin pueden editar pedidos.")
        return redirect('panel')
    pedido = get_object_or_404(Pedido, id=pedido_id)
    if not pedido.editable:
        messages.error(request,
            f"El pedido #{pedido.id} está '{pedido.get_estado_display()}', "
            "ya no se pueden agregar productos.")
        return redirect(origen)

    clave = request.POST.get('producto', '').strip()
    try:
        cant = max(1, int(request.POST.get('cantidad') or 1))
    except (TypeError, ValueError):
        cant = 1
    if '—' in clave:  # formato del datalist: "numero — nombre"
        clave = clave.split('—', 1)[0].strip()

    prod = (Product.objects.filter(numero__iexact=clave).first()
            or Product.objects.filter(nombre__iexact=clave).first()
            or Product.objects.filter(nombre__icontains=clave).first())
    if not prod:
        messages.error(request, f"No encontré el producto '{clave}'.")
        return redirect(origen)

    det = pedido.detalles_pedido.filter(producto=prod).first()
    if det:
        unit = det.subtotal / det.cantidad if det.cantidad else prod.precio
        det.cantidad += cant
        det.subtotal = unit * det.cantidad
        det.save()
        msg = f"sumó ×{cant} a '{prod.nombre}'"
    else:
        DetallePedido.objects.create(
            pedido=pedido, producto=prod, cantidad=cant,
            subtotal=prod.precio * cant)
        msg = f"agregó '{prod.nombre}' ×{cant}"
    pedido.actualizar_pedido()
    messages.success(request,
        f"Pedido #{pedido.id}: se {msg}. "
        f"Nuevo total: ${pedido.total_precio:,.0f}".replace(',', '.'))
    return redirect(origen)


@panel_access
@require_POST
def pedido_cliente_dni(request, pedido_id):
    """Guarda el DNI/documento del cliente desde la tarjeta del pedido."""
    if not puede(request.rol, 'mostrador'):
        messages.error(request, "Solo Mostrador o Admin pueden editar el cliente.")
        return redirect('panel')
    pedido = get_object_or_404(Pedido, id=pedido_id)
    cliente = pedido.cliente
    if cliente is None:
        tel = Cliente.normalizar_telefono(pedido.contacto_telefono)
        if not tel:
            messages.error(request,
                f"El pedido #{pedido.id} no tiene teléfono para identificar "
                "al cliente.")
            return redirect(request.META.get('HTTP_REFERER') or 'panel_mostrador')
        cliente = Cliente.obtener_o_crear(
            tel, {'nombre': pedido.contacto_nombre})
        pedido.cliente = cliente
        pedido.save(update_fields=['cliente'])
    cliente.dni = request.POST.get('dni', '').strip()
    cliente.save(update_fields=['dni'])
    messages.success(request,
        f"DNI de '{cliente.nombre}' guardado.")
    return redirect(request.META.get('HTTP_REFERER') or 'panel_mostrador')


@panel_access
def pedidos(request):
    """Listado completo de pedidos con filtros (todos los roles)"""
    estado = request.GET.get('estado', '')
    q = request.GET.get('q', '').strip()

    qs = (Pedido.objects.select_related('cliente', 'vendedor', 'opcion_envio')
          .order_by('-fecha_pedido'))
    if request.rol == 'vendedor':
        qs = qs.filter(vendedor=request.user)
    if estado:
        qs = qs.filter(estado=estado)
    if q:
        qs = qs.filter(
            Q(id__icontains=q) |
            Q(cliente__nombre__icontains=q) |
            Q(cliente__telefono__icontains=q) |
            Q(user__username__icontains=q)
        )

    context = {
        'rol': request.rol,
        'pedidos': Paginator(qs, 25).get_page(request.GET.get('page')),
        'estado': estado,
        'estados': Pedido.ESTADO_CHOICES,
        'q': q,
    }
    return render(request, 'panel/pedidos.html', context)


# ---------- Gestión de contenido (solo admin) ----------

def _solo_admin(request):
    if request.rol != 'admin':
        messages.error(request, "Esta sección es solo para administradores.")
        return False
    return True


def _asignar_rol(user, rol, es_admin=False):
    """Sincroniza perfil.tipo_usuario, grupos y flags staff/superuser."""
    try:
        perfil = user.perfil  # misma instancia que la signal post_save vuelve a guardar
    except Perfil.DoesNotExist:
        perfil = Perfil(user=user)
    perfil.tipo_usuario = 'admin' if es_admin else rol
    perfil.save()

    user.is_superuser = es_admin
    user.is_staff = es_admin or rol != 'cliente'
    user.save()

    user.groups.clear()
    if es_admin:
        grupo, _ = Group.objects.get_or_create(name='admin')
    else:
        grupo, _ = Group.objects.get_or_create(name=rol)
    user.groups.add(grupo)


@panel_access
def categorias(request):
    """Gestión de categorías (rubros) y subcategorías"""
    if not _solo_admin(request):
        return redirect('panel')

    if request.method == 'POST':
        if 'crear_rubro' in request.POST:
            nombre = request.POST.get('nombre', '').strip()
            if nombre:
                MainCategory.objects.get_or_create(nombre=nombre)
                messages.success(request, f"Categoría '{nombre}' creada.")
            else:
                messages.error(request, "Ingresá un nombre para la categoría.")
        elif 'crear_sub' in request.POST:
            nombre = request.POST.get('nombre', '').strip()
            main = MainCategory.objects.filter(
                id=_post_int(request, 'main_id')).first()
            if nombre and main:
                ultimo = Category.objects.aggregate(m=Count('id'))['m'] or 0
                Category.objects.get_or_create(
                    nombre=nombre,
                    defaults={'main': main,
                              'orden': request.POST.get('orden') or ultimo},
                )
                messages.success(request,
                    f"Subcategoría '{nombre}' creada en {main.nombre}.")
            else:
                messages.error(request,
                    "Ingresá nombre y elegí la categoría principal.")
        return redirect('panel_categorias')

    subs = (Category.objects.select_related('main')
            .annotate(total_productos=Count('categoria')))
    rubros = (MainCategory.objects.all()
              .prefetch_related(Prefetch('category_set', queryset=subs,
                                         to_attr='subs')))
    context = {
        'rol': request.rol,
        'rubros': rubros,
    }
    return render(request, 'panel/categorias.html', context)


@panel_access
@require_POST
def categoria_guardar(request, cat_id):
    if not _solo_admin(request):
        return redirect('panel')
    cat = get_object_or_404(Category, id=cat_id)
    nombre = request.POST.get('nombre', '').strip()
    if nombre:
        cat.nombre = nombre
    cat.orden = request.POST.get('orden') or 0
    cat.visible = request.POST.get('visible') == 'on'
    main = MainCategory.objects.filter(
        id=_post_int(request, 'main_id')).first()
    if main:
        cat.main = main
    cat.save()
    messages.success(request, f"Subcategoría '{cat.nombre}' actualizada.")
    return redirect('panel_categorias')


@panel_access
@require_POST
def rubro_guardar(request, rubro_id):
    if not _solo_admin(request):
        return redirect('panel')
    rubro = get_object_or_404(MainCategory, id=rubro_id)
    nombre = request.POST.get('nombre', '').strip()
    if nombre:
        rubro.nombre = nombre
    rubro.mostrar = request.POST.get('mostrar') == 'on'
    rubro.save()
    messages.success(request, f"Categoría '{rubro.nombre}' actualizada.")
    return redirect('panel_categorias')


@panel_access
@require_POST
def rubro_borrar(request, rubro_id):
    if not _solo_admin(request):
        return redirect('panel')
    rubro = get_object_or_404(MainCategory, id=rubro_id)
    if rubro.category_set.exists():
        messages.error(request,
            f"'{rubro.nombre}' tiene subcategorías. "
            "Reasignalas o borralas antes.")
    else:
        rubro.delete()
        messages.success(request, "Categoría eliminada.")
    return redirect('panel_categorias')


@panel_access
@require_POST
def categoria_borrar(request, cat_id):
    if not _solo_admin(request):
        return redirect('panel')
    cat = get_object_or_404(Category, id=cat_id)
    if cat.categoria.exists():
        messages.error(request,
            f"'{cat.nombre}' tiene productos asignados. Reasignalos antes de borrarla.")
    else:
        cat.delete()
        messages.success(request, "Categoría eliminada.")
    return redirect('panel_categorias')


@panel_access
def usuarios(request):
    """Gestión de usuarios: crear, asignar roles, activar/desactivar"""
    if not _solo_admin(request):
        return redirect('panel')

    if request.method == 'POST':
        username = request.POST.get('username', '').strip()
        password = request.POST.get('password', '').strip()
        email = request.POST.get('email', '').strip()
        nombre = request.POST.get('nombre', '').strip()
        rol = request.POST.get('rol', 'cliente')
        es_admin = request.POST.get('es_admin') == 'on'

        if not username or not password:
            messages.error(request, "Usuario y contraseña son obligatorios.")
        elif User.objects.filter(username=username).exists():
            messages.error(request, f"El usuario '{username}' ya existe.")
        elif rol not in dict(Perfil.TIPOS_USUARIO):
            messages.error(request, "Rol no válido.")
        else:
            user = User.objects.create_user(
                username=username, email=email, password=password,
                first_name=nombre)
            _asignar_rol(user, rol, es_admin)
            messages.success(request, f"Usuario '{username}' creado.")
        return redirect('panel_usuarios')

    context = {
        'rol': request.rol,
        'usuarios': User.objects.select_related('perfil')
                    .prefetch_related('groups').order_by('username'),
        'roles': Perfil.TIPOS_USUARIO,
    }
    return render(request, 'panel/usuarios.html', context)


@panel_access
@require_POST
def usuario_guardar(request, user_id):
    if not _solo_admin(request):
        return redirect('panel')
    user = get_object_or_404(User, id=user_id)

    user.email = request.POST.get('email', '').strip()
    user.first_name = request.POST.get('nombre', '').strip()
    user.is_active = request.POST.get('is_active') == 'on'
    es_admin = request.POST.get('es_admin') == 'on'
    rol = request.POST.get('rol', 'cliente')

    if user == request.user and (not user.is_active or not es_admin):
        messages.error(request, "No podés quitarte el acceso a vos mismo.")
        return redirect('panel_usuarios')

    nueva_pass = request.POST.get('password', '').strip()
    if nueva_pass:
        user.set_password(nueva_pass)

    if rol in dict(Perfil.TIPOS_USUARIO):
        _asignar_rol(user, rol, es_admin)
    else:
        user.save()

    messages.success(request, f"Usuario '{user.username}' actualizado.")
    return redirect('panel_usuarios')


# ---------- Clientes y vendedores (admin + vendedor) ----------

def _post_int(request, key):
    try:
        return int(request.POST.get(key) or 0)
    except (TypeError, ValueError):
        return 0


@panel_access
def clientes(request):
    """Gestión de clientes (identificados por WhatsApp/teléfono) y su
    asignación a vendedores.
    Admin: ve todos y asigna cualquier vendedor.
    Vendedor: ve su cartera, crea clientes y toma los que están sin asignar."""
    es_vendedor = request.rol == 'vendedor'
    if not puede(request.rol, 'vendedor'):
        messages.error(request, "Esta sección es para Admin y Vendedores.")
        return redirect('panel')

    if request.method == 'POST':
        if 'crear_cliente' in request.POST:
            nombre = request.POST.get('nombre', '').strip()
            telefono = Cliente.normalizar_telefono(
                request.POST.get('telefono', ''))
            if not nombre or not telefono:
                messages.error(request, "Nombre y teléfono son obligatorios.")
            else:
                cliente, creado = Cliente.objects.get_or_create(
                    telefono=telefono, defaults={'nombre': nombre})
                if not creado:
                    cliente.nombre = nombre
                cliente.dni = request.POST.get('dni', '').strip()
                cliente.direccion = request.POST.get('direccion', '').strip()
                cliente.localidad = request.POST.get('localidad', '').strip()
                tc = request.POST.get('tipo_comercio', '').strip()
                tf = request.POST.get('tipo_factura', '').strip()
                cliente.tipo_comercio = tc if tc in dict(Cliente.TIPO_COMERCIO_CHOICES) else ''
                cliente.tipo_factura = tf if tf in dict(Cliente.TIPO_FACTURA_CHOICES) else ''
                cliente.codigo_externo = request.POST.get('codigo_externo', '').strip()
                if es_vendedor and not cliente.vendedor_id:
                    cliente.vendedor = request.user
                cliente.save()
                estado = 'creado' if creado else 'actualizado'
                messages.success(request,
                    f"Cliente '{nombre}' {estado}.")

        elif 'asignar' in request.POST:
            if es_vendedor:
                messages.error(request, "No podés reasignar vendedores.")
                return redirect('panel_clientes')
            cliente = Cliente.objects.filter(
                id=_post_int(request, 'cliente_id')).first()
            vendedor = User.objects.filter(
                id=_post_int(request, 'vendedor_id'), is_active=True,
                perfil__tipo_usuario__in=['vendedor', 'admin']).first()
            if not cliente:
                messages.error(request, "Cliente no encontrado.")
            elif not vendedor:
                messages.error(request, "Seleccioná un vendedor válido.")
            else:
                cliente.vendedor = vendedor
                cliente.save()
                messages.success(request,
                    f"'{cliente.nombre}' asignado a '{vendedor.username}'.")

        elif 'desasignar' in request.POST:
            qs = Cliente.objects.filter(id=_post_int(request, 'cliente_id'))
            if es_vendedor:
                qs = qs.filter(vendedor=request.user)
            cliente = qs.first()
            if cliente:
                cliente.vendedor = None
                cliente.save()
                messages.success(request,
                    f"'{cliente.nombre}' quedó sin vendedor asignado.")
            else:
                messages.error(request, "Cliente no encontrado.")

        elif 'asignarme' in request.POST:
            cliente = Cliente.objects.filter(
                id=_post_int(request, 'cliente_id'),
                vendedor__isnull=True).first()
            if cliente:
                cliente.vendedor = request.user
                cliente.save()
                messages.success(request,
                    f"'{cliente.nombre}' quedó en tu cartera.")
            else:
                messages.error(request, "Ese cliente ya tiene vendedor.")

        return redirect('panel_clientes')

    clientes_qs = (Cliente.objects.select_related('vendedor')
                   .annotate(n_pedidos=Count('pedidos')))

    if es_vendedor:
        mis_clientes = clientes_qs.filter(vendedor=request.user)
        libres = clientes_qs.filter(vendedor__isnull=True)
    else:
        mis_clientes = clientes_qs
        libres = None

    context = {
        'rol': request.rol,
        'mis_clientes': mis_clientes,
        'libres': libres,
        'sin_asignar': clientes_qs.filter(vendedor__isnull=True).count(),
        'vendedores': (User.objects.filter(
                           is_active=True,
                           perfil__tipo_usuario__in=['vendedor', 'admin'])
                       .select_related('perfil').order_by('username')
                       if not es_vendedor else None),
        'ref_link': request.build_absolute_uri(
            f'/?ref={request.user.username}'),
        'tipos_comercio': Cliente.TIPO_COMERCIO_CHOICES,
        'tipos_factura': Cliente.TIPO_FACTURA_CHOICES,
    }
    return render(request, 'panel/clientes.html', context)


def _flyer_acomodar_orden(flyer, nuevo_orden):
    """Reubica un flyer en nuevo_orden corriendo los demas (insertar y desplazar)."""
    from .models import CarruselImages
    total = CarruselImages.objects.count()
    nuevo_orden = max(1, min(nuevo_orden, total))
    viejo = flyer.orden
    qs = CarruselImages.objects.exclude(id=flyer.id)
    if nuevo_orden < viejo:
        qs.filter(orden__gte=nuevo_orden, orden__lt=viejo).update(orden=F('orden') + 1)
    elif nuevo_orden > viejo:
        qs.filter(orden__lte=nuevo_orden, orden__gt=viejo).update(orden=F('orden') - 1)
    flyer.orden = nuevo_orden


@panel_access
def flyers(request):
    """Gestión de flyers/carteles del carrusel de la tienda"""
    if not _solo_admin(request):
        return redirect('panel')
    from .models import CarruselImages

    if request.method == 'POST':
        titulo = request.POST.get('titulo', '').strip()
        imagen = request.FILES.get('imagen')
        video = request.FILES.get('video')
        if not imagen and not video:
            messages.error(request, "Subí una imagen o un video para el flyer.")
        else:
            try:
                orden = int(request.POST.get('orden') or 0)
            except ValueError:
                orden = 0
            if orden <= 0:
                ultimo = CarruselImages.objects.order_by('-orden').first()
                orden = (ultimo.orden + 1) if ultimo else 1
            else:
                # Insertar en esa posicion: correr los que siguen
                CarruselImages.objects.filter(orden__gte=orden).update(orden=F('orden') + 1)
            CarruselImages.objects.create(
                titulo=titulo,
                imagen=imagen or 'default_image.png',
                video=video,
                texto=request.POST.get('texto', '').strip(),
                color_texto=request.POST.get('color_texto') or '#FFFFFF',
                color_fondo=request.POST.get('color_fondo') or '#000000',
                orden=orden,
                efecto=request.POST.get('efecto') or 'fade',
                posicion=request.POST.get('posicion') or 'centro',
                fondo_texto=request.POST.get('fondo_texto', '').strip()
                            if request.POST.get('usar_fondo') else '',
            )
            messages.success(request, f"Flyer '{titulo or 'sin título'}' creado.")
        return redirect('panel_flyers')

    context = {
        'rol': request.rol,
        'flyers': CarruselImages.objects.all(),
    }
    return render(request, 'panel/flyers.html', context)


@panel_access
@require_POST
def flyer_guardar(request, flyer_id):
    if not _solo_admin(request):
        return redirect('panel')
    from .models import CarruselImages
    flyer = get_object_or_404(CarruselImages, id=flyer_id)

    flyer.titulo = request.POST.get('titulo', '').strip()
    flyer.texto = request.POST.get('texto', '').strip()
    flyer.color_texto = request.POST.get('color_texto') or '#FFFFFF'
    flyer.color_fondo = request.POST.get('color_fondo') or '#000000'
    efecto = request.POST.get('efecto')
    if efecto:
        flyer.efecto = efecto
    posicion = request.POST.get('posicion')
    if posicion:
        flyer.posicion = posicion
    flyer.fondo_texto = (request.POST.get('fondo_texto', '').strip()
                         if request.POST.get('usar_fondo') else '')
    try:
        nuevo_orden = int(request.POST.get('orden') or flyer.orden)
        if nuevo_orden != flyer.orden:
            _flyer_acomodar_orden(flyer, nuevo_orden)
    except ValueError:
        pass
    if request.FILES.get('imagen'):
        flyer.imagen = request.FILES['imagen']
    if request.FILES.get('video'):
        flyer.video = request.FILES['video']
    elif request.POST.get('quitar_video'):
        flyer.video.delete(save=False)
        flyer.video = None
    flyer.save()
    messages.success(request, f"Flyer '{flyer.titulo}' actualizado.")
    return redirect('panel_flyers')


@panel_access
@require_POST
def flyer_borrar(request, flyer_id):
    if not _solo_admin(request):
        return redirect('panel')
    from .models import CarruselImages
    flyer = get_object_or_404(CarruselImages, id=flyer_id)
    orden_borrado = flyer.orden
    flyer.delete()
    CarruselImages.objects.filter(orden__gt=orden_borrado).update(orden=F('orden') - 1)
    messages.success(request, "Flyer eliminado.")
    return redirect('panel_flyers')


# ---------- Productos (solo admin) ----------

def _redirect_productos(request):
    """Vuelve al listado conservando página y búsqueda de origen."""
    url = reverse('panel_productos')
    params = {k: v for k, v in request.GET.items()
              if k in ('page', 'q') and v}
    if params:
        url += '?' + urlencode(params)
    return redirect(url)


@panel_access
def productos(request):
    """Listado de productos con búsqueda y acceso a crear/editar"""
    if not _solo_admin(request):
        return redirect('panel')

    q = request.GET.get('q', '').strip()
    cat = request.GET.get('cat', '')
    solo_destacados = request.GET.get('destacados') == '1'
    qs = (Product.objects.select_related('categoria', 'en_oferta')
          .order_by('nombre'))
    if q:
        qs = qs.filter(Q(nombre__icontains=q) | Q(marca__icontains=q)
                       | Q(numero__icontains=q))
    if cat:
        qs = qs.filter(categoria_id=cat)
    if solo_destacados:
        qs = qs.filter(destacado=True)

    context = {
        'rol': request.rol,
        'q': q,
        'cat': int(cat) if cat.isdigit() else '',
        'solo_destacados': solo_destacados,
        'categorias': Category.objects.filter(visible=True).order_by('nombre'),
        'productos': Paginator(qs, 30).get_page(request.GET.get('page')),
    }
    return render(request, 'panel/productos.html', context)


@panel_access
@require_POST
def producto_destacado(request, product_id):
    """Alterna el flag destacado de un producto (estrella inline en el listado)"""
    if not _solo_admin(request):
        return JsonResponse({'ok': False}, status=403)
    p = get_object_or_404(Product, id=product_id)
    p.destacado = not p.destacado
    p.save(update_fields=['destacado'])
    return JsonResponse({'ok': True, 'destacado': p.destacado})


@panel_access
def producto_form(request, product_id=None):
    """Crear o editar un producto"""
    if not _solo_admin(request):
        return redirect('panel')

    producto = (get_object_or_404(Product, id=product_id)
                if product_id else None)
    form = PanelProductForm(request.POST or None, request.FILES or None,
                            instance=producto)
    if request.method == 'POST' and form.is_valid():
        form.save()
        messages.success(request,
                         f"Producto '{form.instance.nombre}' guardado.")
        return _redirect_productos(request)

    return render(request, 'panel/producto_form.html',
                  {'rol': request.rol, 'form': form, 'producto': producto})


@panel_access
@require_POST
def producto_borrar(request, product_id):
    """Borra el producto; si tiene pedidos históricos queda con stock 0"""
    if not _solo_admin(request):
        return redirect('panel')
    producto = get_object_or_404(Product, id=product_id)

    if DetallePedido.objects.filter(producto=producto).exists():
        producto.stock = 0
        producto.save()
        messages.warning(request,
            f"'{producto.nombre}' figura en pedidos: quedó con stock 0 "
            "en vez de borrarse.")
    else:
        producto.delete()
        messages.success(request, f"Producto '{producto.nombre}' eliminado.")
    return _redirect_productos(request)


# ---------- Ofertas / Promos (solo admin) ----------

@panel_access
def ofertas(request):
    """Gestión de ofertas: listado y buscador para crear una nueva"""
    if not _solo_admin(request):
        return redirect('panel')

    Oferta.desactivar_ofertas_expiradas()

    q = request.GET.get('q', '').strip()
    candidatos = Product.objects.none()
    if q:
        candidatos = (Product.objects
                      .filter(Q(nombre__icontains=q) | Q(marca__icontains=q)
                              | Q(numero__icontains=q))
                      .filter(en_oferta__isnull=True)
                      .order_by('nombre')[:15])

    context = {
        'rol': request.rol,
        'q': q,
        'ofertas': (Oferta.objects
                    .select_related('producto', 'producto_combinar')
                    .order_by('-activa', '-fecha_creacion')),
        'candidatos': candidatos,
        'productos': Product.objects.order_by('nombre'),
        'tipos_multiplicidad': Oferta.TIPO_MULTIPLICIDAD_CHOICES,
    }
    return render(request, 'panel/ofertas.html', context)


@panel_access
def oferta_form(request, product_id):
    """Crear o editar la oferta de un producto (1 a 1)"""
    if not _solo_admin(request):
        return redirect('panel')

    producto = get_object_or_404(Product, id=product_id)
    oferta = Oferta.objects.filter(producto=producto).first()

    if request.method == 'POST':
        tipo = request.POST.get('tipo_oferta', 'descuento')
        oferta = oferta or Oferta(producto=producto)
        oferta.tipo_oferta = tipo
        oferta.descuento = 0
        oferta.precio_rebaja = 0
        oferta.monto_combinar = 0
        oferta.producto_combinar = None
        oferta.tipo_multiplicidad = None
        error = None

        try:
            oferta.duracion_dias = max(1, int(request.POST.get('duracion_dias') or 30))
            oferta.stock_oferta = max(0, int(request.POST.get('stock_oferta') or 0))
        except ValueError:
            error = "Duración y stock deben ser números válidos."

        if not error and tipo == 'descuento':
            try:
                oferta.descuento = int(request.POST.get('descuento') or 0)
            except ValueError:
                oferta.descuento = 0
            if not 1 <= oferta.descuento <= 100:
                error = "El descuento debe ser entre 1 y 100."
        elif not error and tipo == 'rebaja':
            try:
                oferta.precio_rebaja = Decimal(request.POST.get('precio_rebaja') or '0')
            except InvalidOperation:
                oferta.precio_rebaja = 0
            if not 0 < oferta.precio_rebaja < producto.precio:
                error = "El precio de rebaja debe ser mayor a 0 y menor al precio de lista."
        elif not error and tipo == 'combinar':
            oferta.producto_combinar = Product.objects.filter(
                id=request.POST.get('producto_combinar')).first()
            try:
                oferta.monto_combinar = Decimal(request.POST.get('monto_combinar') or '0')
            except InvalidOperation:
                oferta.monto_combinar = 0
            if not oferta.producto_combinar or oferta.monto_combinar <= 0:
                error = "Elegí el producto a combinar y un monto mayor a 0."
        elif not error and tipo == 'multiplicidad':
            oferta.tipo_multiplicidad = request.POST.get('tipo_multiplicidad') or None
            if not oferta.tipo_multiplicidad:
                error = "Elegí el tipo de multiplicidad."

        if error:
            messages.error(request, error)
        else:
            oferta.save()
            messages.success(request,
                             f"Oferta de '{producto.nombre}' guardada.")
            if request.GET.get('page'):
                return _redirect_productos(request)
            return redirect('panel_ofertas')

    context = {
        'rol': request.rol,
        'producto': producto,
        'oferta': oferta,
        'productos': Product.objects.exclude(id=producto.id).order_by('nombre'),
        'tipos_multiplicidad': Oferta.TIPO_MULTIPLICIDAD_CHOICES,
    }
    return render(request, 'panel/oferta_form.html', context)


@panel_access
@require_POST
def oferta_toggle(request, oferta_id):
    if not _solo_admin(request):
        return redirect('panel')
    oferta = get_object_or_404(Oferta, id=oferta_id)
    oferta.activa = not oferta.activa
    oferta.save()
    estado = "activada" if oferta.activa else "desactivada"
    messages.success(request, f"Oferta de '{oferta.producto.nombre}' {estado}.")
    return redirect('panel_ofertas')


@panel_access
@require_POST
def oferta_borrar(request, oferta_id):
    if not _solo_admin(request):
        return redirect('panel')
    oferta = get_object_or_404(Oferta, id=oferta_id)
    nombre = oferta.producto.nombre
    oferta.delete()
    messages.success(request, f"Oferta de '{nombre}' eliminada.")
    return redirect('panel_ofertas')


# ---------- Carga de lista Excel (solo admin) ----------

@panel_access
def cargar_lista(request):
    """Subir lista de precios: preview del reporte y botón para aplicar"""
    if not _solo_admin(request):
        return redirect('panel')

    cfg = ConfiguracionTienda.get()
    context = {'rol': request.rol, 'excluir': cfg.importar_excluir}
    tmp_path = request.session.get('lista_tmp')

    if request.method == 'POST':
        if 'archivo' in request.FILES:
            excluir = request.POST.get('excluir', cfg.importar_excluir)
            if excluir != cfg.importar_excluir:
                cfg.importar_excluir = excluir
                cfg.save(update_fields=['importar_excluir'])
                context['excluir'] = excluir
            ext = (os.path.splitext(request.FILES['archivo'].name)[1]
                   or '.xlsx')
            tmp_path = os.path.join(tempfile.gettempdir(),
                                    f'lista_{request.user.id}{ext}')
            with open(tmp_path, 'wb') as f:
                for chunk in request.FILES['archivo'].chunks():
                    f.write(chunk)
            try:
                context['reporte'] = importar_lista_precios(tmp_path)
                request.session['lista_tmp'] = tmp_path
            except Exception as e:
                messages.error(request, f'No se pudo leer la lista: {e}')
                request.session.pop('lista_tmp', None)
        elif request.POST.get('aplicar'):
            if tmp_path and os.path.exists(tmp_path):
                try:
                    context['reporte'] = importar_lista_precios(
                        tmp_path, aplicar=True, usuario=request.user)
                    messages.success(request, 'Lista aplicada al catálogo.')
                except Exception as e:
                    messages.error(request, f'Error al aplicar: {e}')
                os.unlink(tmp_path)
                request.session.pop('lista_tmp', None)
            else:
                messages.error(request, 'Subí la lista de nuevo.')
        elif request.POST.get('descartar'):
            if tmp_path and os.path.exists(tmp_path):
                os.unlink(tmp_path)
            request.session.pop('lista_tmp', None)
            return redirect('panel_cargar')

    return render(request, 'panel/cargar_lista.html', context)


# ---------- MercadoPago (solo admin) ----------

@panel_access
def mercadopago(request):
    """Cuentas de MercadoPago y toggle de pago online en la tienda"""
    if not _solo_admin(request):
        return redirect('panel')

    if request.method == 'POST':
        cfg = ConfiguracionTienda.get()
        if request.POST.get('accion') == 'transferencia':
            cfg.transferencia_activo = 'transferencia_activo' in request.POST
            cfg.transferencia_alias = request.POST.get('transferencia_alias', '').strip()
            cfg.transferencia_cvu = request.POST.get('transferencia_cvu', '').strip()
            cfg.transferencia_titular = request.POST.get('transferencia_titular', '').strip()
            cfg.save(update_fields=['transferencia_activo', 'transferencia_alias',
                                    'transferencia_cvu', 'transferencia_titular'])
            messages.success(request, 'Datos de transferencia guardados.')
        else:
            cfg.mp_habilitado = request.POST.get('mp_habilitado') == 'on'
            cfg.save()
            messages.success(request, 'Configuración guardada.')
        return redirect('panel_mp')

    context = {
        'rol': request.rol,
        'cfg': ConfiguracionTienda.get(),
        'cuentas': MercadoPagoCuenta.objects.all(),
        'form': MercadoPagoCuentaForm(),
    }
    return render(request, 'panel/mercadopago.html', context)


# ---------- Galileo (solo admin) ----------

@panel_access
def galileo(request):
    """Configuración y control del sync de stock/precios con Galileo"""
    if not _solo_admin(request):
        return redirect('panel')

    from .galileo import sync_galileo

    cfg = ConfiguracionTienda.get()
    context = {'rol': request.rol, 'cfg': cfg}

    if request.method == 'POST':
        accion = request.POST.get('accion', 'guardar')
        if accion == 'guardar':
            cfg.galileo_sync_activo = 'galileo_sync_activo' in request.POST
            cfg.galileo_sync_precios = 'galileo_sync_precios' in request.POST
            lista = request.POST.get('galileo_lista_precio', '').strip()
            if lista:
                cfg.galileo_lista_precio = lista
            try:
                cfg.galileo_sync_intervalo = max(
                    5, int(request.POST.get('galileo_sync_intervalo') or 30))
            except ValueError:
                pass
            cfg.save()
            messages.success(request, 'Configuración guardada.')
            return redirect('panel_galileo')
        elif accion == 'preview':
            try:
                context['reporte'] = sync_galileo(
                    aplicar=False, sync_precios=cfg.galileo_sync_precios)
            except Exception as e:
                messages.error(request, f'No se pudo conectar con Galileo: {e}')
        elif accion == 'sync_ahora':
            try:
                context['reporte'] = sync_galileo(
                    aplicar=True, usuario=request.user,
                    sync_precios=cfg.galileo_sync_precios)
                messages.success(request, 'Sync aplicado.')
            except Exception as e:
                messages.error(request, f'Error al sincronizar: {e}')

    ultimo = None
    if cfg.galileo_ultimo_reporte:
        try:
            ultimo = json.loads(cfg.galileo_ultimo_reporte)
        except (json.JSONDecodeError, TypeError):
            pass

    context['ultimo'] = ultimo
    context['webhook_url'] = request.build_absolute_uri('/api/suplai/webhook/')
    try:
        from .galileo import fetch_listas_precios
        context['listas'] = fetch_listas_precios()
    except Exception:
        context['listas'] = []
    return render(request, 'panel/galileo.html', context)


@panel_access
@require_POST
def mp_cuenta(request, cuenta_id=None):
    """accion=crear (sin id) | activar | borrar (con id)"""
    if not _solo_admin(request):
        return redirect('panel')
    accion = request.POST.get('accion', 'crear')

    if accion == 'borrar' and cuenta_id:
        get_object_or_404(MercadoPagoCuenta, id=cuenta_id).delete()
        messages.success(request, 'Cuenta eliminada.')
    elif accion == 'activar' and cuenta_id:
        cuenta = get_object_or_404(MercadoPagoCuenta, id=cuenta_id)
        MercadoPagoCuenta.objects.exclude(id=cuenta_id).update(activa=False)
        cuenta.activa = True
        cuenta.save()
        messages.success(request, f"Cuenta '{cuenta.nombre}' activada.")
    elif accion == 'desactivar' and cuenta_id:
        cuenta = get_object_or_404(MercadoPagoCuenta, id=cuenta_id)
        cuenta.activa = False
        cuenta.save(update_fields=['activa'])
        messages.success(request,
            f"Cuenta '{cuenta.nombre}' desactivada — sin cuenta activa "
            "los pagos MP van a fallar hasta activar otra.")
    else:
        form = MercadoPagoCuentaForm(request.POST)
        if form.is_valid():
            cuenta = form.save(commit=False)
            if not MercadoPagoCuenta.objects.exists():
                cuenta.activa = True
            cuenta.save()
            messages.success(request, f"Cuenta '{cuenta.nombre}' agregada.")
        else:
            messages.error(request, 'Revisá los datos de la cuenta.')

    return redirect('panel_mp')


# ---------- Opciones de envío (solo admin) ----------

TIPOS_ENVIO_NUEVOS = ('retiro', 'moto', 'transporte', 'acordar')


def _envio_datos(request, op):
    """Aplica los campos del form de envío sobre la instancia"""
    op.tipo = request.POST.get('tipo', 'retiro')
    if op.tipo not in dict(OpcionEnvio.TIPO_ENVIO_CHOICES):
        op.tipo = 'retiro'
    op.nombre = request.POST.get('nombre', '').strip()
    op.descripcion = request.POST.get('descripcion', '').strip()
    op.tiempo_entrega = request.POST.get('tiempo_entrega', '').strip()
    op.cronograma = request.POST.get('cronograma', '').strip()
    op.telefono_moto = request.POST.get('telefono_moto', '').strip()
    op.retiro_direccion = request.POST.get('retiro_direccion', '').strip()
    op.retiro_ubicacion = request.POST.get('retiro_ubicacion', '').strip()
    op.activo = request.POST.get('activo') == 'on'
    try:
        op.costo = int(request.POST.get('costo') or 0)
    except (TypeError, ValueError):
        op.costo = 0
    try:
        op.costo_km = int(request.POST.get('costo_km') or 0)
    except (TypeError, ValueError):
        op.costo_km = 0
    try:
        op.max_items = max(1, int(request.POST.get('max_items') or 5))
    except (TypeError, ValueError):
        op.max_items = 5
    try:
        op.orden = int(request.POST.get('orden') or 0)
    except (TypeError, ValueError):
        op.orden = 0
    return bool(op.nombre)


@panel_access
def envios(request):
    """Gestión de las opciones de envío/retiro del checkout"""
    if not _solo_admin(request):
        return redirect('panel')

    if request.method == 'POST':
        if request.POST.get('accion') == 'compra_minima':
            cfg = ConfiguracionTienda.get()
            try:
                cfg.compra_minima = max(
                    0, int(request.POST.get('compra_minima') or 0))
            except (TypeError, ValueError):
                cfg.compra_minima = 0
            cfg.save(update_fields=['compra_minima'])
            txt = f"${cfg.compra_minima:,.0f}".replace(',', '.') \
                if cfg.compra_minima else 'sin mínimo'
            messages.success(request, f"Compra mínima: {txt}.")
            return redirect('panel_envios')
        accion_z = request.POST.get('accion')
        if accion_z in ('zona_crear', 'zona_guardar', 'zona_borrar'):
            zona_id = _post_int(request, 'zona_id')
            if accion_z == 'zona_borrar':
                z = get_object_or_404(ZonaReparto, id=zona_id)
                z.delete()
                messages.success(request, f"Zona '{z.nombre}' eliminada.")
                return redirect('panel_envios')
            zona = (get_object_or_404(ZonaReparto, id=zona_id)
                    if accion_z == 'zona_guardar' else ZonaReparto())
            zona.nombre = request.POST.get('nombre', '').strip()
            zona.barrios = request.POST.get('barrios', '').strip()
            zona.dias = request.POST.get('dias', '').strip()
            zona.dias_semana = request.POST.get('dias_semana', '').strip()
            zona.orden = _post_int(request, 'orden') or 0
            zona.activo = bool(request.POST.get('activo'))
            if zona.nombre and zona.barrios and zona.dias:
                zona.save()
                verbo = 'actualizada' if accion_z == 'zona_guardar' else 'creada'
                messages.success(request, f"Zona '{zona.nombre}' {verbo}.")
            else:
                messages.error(request, "Zona: nombre, barrios y días son obligatorios.")
            return redirect('panel_envios')
        op = _envio_datos(request, OpcionEnvio())
        if op.nombre:
            op.save()
            messages.success(request, f"Opción '{op.nombre}' creada.")
        else:
            messages.error(request, "Ingresá un nombre para la opción.")
        return redirect('panel_envios')

    context = {
        'rol': request.rol,
        'opciones': OpcionEnvio.objects.all(),
        'tipos': OpcionEnvio.TIPO_ENVIO_CHOICES[:4],
        'zonas': ZonaReparto.objects.all(),
        'cfg': ConfiguracionTienda.get(),
    }
    return render(request, 'panel/envios.html', context)


@panel_access
@require_POST
def envio_guardar(request, envio_id):
    if not _solo_admin(request):
        return redirect('panel')
    op = get_object_or_404(OpcionEnvio, id=envio_id)
    if _envio_datos(request, op):
        op.save()
        messages.success(request, f"Opción '{op.nombre}' actualizada.")
    else:
        messages.error(request, "El nombre no puede quedar vacío.")
    return redirect('panel_envios')


@panel_access
@require_POST
def envio_borrar(request, envio_id):
    if not _solo_admin(request):
        return redirect('panel')
    op = get_object_or_404(OpcionEnvio, id=envio_id)
    op.delete()
    messages.success(request, f"Opción '{op.nombre}' eliminada.")
    return redirect('panel_envios')


@panel_access
def repartos(request):
    """Repartidores de moto, asignación de envíos y hoja de ruta.
    Acceso: depósito y admin."""
    if not puede(request.rol, 'deposito'):
        messages.error(request, "Esta sección es para Depósito.")
        return redirect('panel')

    hoy = timezone.now().date()
    if request.method == 'POST':
        accion = request.POST.get('accion', '')
        if accion == 'rep_crear':
            Repartidor.objects.create(
                nombre=request.POST.get('nombre', '').strip(),
                telefono=request.POST.get('telefono', '').strip(),
                porcentaje=_post_int(request, 'porcentaje') or 7)
            messages.success(request, "Repartidor agregado.")
        elif accion == 'rep_guardar':
            rep = get_object_or_404(Repartidor, id=_post_int(request, 'rep_id'))
            rep.nombre = request.POST.get('nombre', '').strip() or rep.nombre
            rep.telefono = request.POST.get('telefono', '').strip()
            rep.porcentaje = _post_int(request, 'porcentaje') or 7
            rep.activo = bool(request.POST.get('activo'))
            rep.save()
            messages.success(request, f"Repartidor '{rep.nombre}' actualizado.")
        elif accion == 'rep_borrar':
            rep = get_object_or_404(Repartidor, id=_post_int(request, 'rep_id'))
            rep.delete()
            messages.success(request, f"Repartidor '{rep.nombre}' eliminado.")
        elif accion == 'asignar':
            pedido = get_object_or_404(Pedido, id=_post_int(request, 'pedido_id'))
            rep = get_object_or_404(Repartidor, id=_post_int(request, 'repartidor_id'))
            pedido.repartidor = rep
            pedido.reparto_fecha = hoy
            pedido.comision_reparto = (
                pedido.total_precio * rep.porcentaje / 100)
            pedido.save(update_fields=['repartidor', 'reparto_fecha',
                                       'comision_reparto'])
            messages.success(request,
                f"Pedido #{pedido.id} asignado a {rep.nombre} "
                f"(${pedido.comision_reparto:,.0f} de comisión)."
                .replace(',', '.'))
        elif accion == 'desasignar':
            pedido = get_object_or_404(Pedido, id=_post_int(request, 'pedido_id'))
            pedido.repartidor = None
            pedido.reparto_fecha = None
            pedido.comision_reparto = 0
            pedido.save(update_fields=['repartidor', 'reparto_fecha',
                                       'comision_reparto'])
            messages.success(request,
                f"Pedido #{pedido.id} desasignado del reparto.")
        elif accion == 'post_estado':
            post = get_object_or_404(PostulanteReparto,
                                     id=_post_int(request, 'post_id'))
            nuevo = request.POST.get('estado')
            if nuevo in ('contactado', 'rechazado', 'nuevo'):
                post.estado = nuevo
                post.save(update_fields=['estado'])
                messages.success(request,
                    f"Postulación de '{post.nombre}' → {nuevo}.")
        elif accion == 'post_aceptar':
            post = get_object_or_404(PostulanteReparto,
                                     id=_post_int(request, 'post_id'))
            rep = Repartidor.objects.create(
                nombre=post.nombre,
                telefono=post.telefono,
                porcentaje=_post_int(request, 'porcentaje') or 7)
            post.repartidor = rep
            post.estado = 'aceptado'
            post.save(update_fields=['repartidor', 'estado'])
            messages.success(request,
                f"'{rep.nombre}' ya es repartidor ({rep.porcentaje}% por carga).")
        elif accion == 'post_borrar':
            post = get_object_or_404(PostulanteReparto,
                                     id=_post_int(request, 'post_id'))
            post.delete()
            messages.success(request, "Postulación eliminada.")
        return redirect('panel_repartos')

    # Pedidos con moto aún sin repartidor, listos para repartir
    sin_asignar = (Pedido.objects
                   .filter(opcion_envio__tipo='moto', repartidor__isnull=True,
                           estado__in=['pendiente', 'aprobado', 'preparando'])
                   .select_related('cliente', 'opcion_envio')
                   .order_by('fecha_pedido'))

    # Rutas de hoy: pedidos asignados no entregados/cancelados
    asignados = (Pedido.objects
                 .filter(repartidor__isnull=False, reparto_fecha=hoy)
                 .exclude(estado__in=['entregado', 'cancelado'])
                 .select_related('cliente', 'repartidor', 'opcion_envio')
                 .order_by('repartidor__nombre', 'fecha_pedido'))

    por_rep = {}
    for p in asignados:
        por_rep.setdefault(p.repartidor, []).append(p)
    rutas = [{'rep': rep, 'pedidos': ps,
              'comision': sum(p.comision_reparto or 0 for p in ps)}
             for rep, ps in por_rep.items()]

    context = {
        'rol': request.rol,
        'repartidores': Repartidor.objects.all(),
        'rep_activos': Repartidor.objects.filter(activo=True),
        'sin_asignar': sin_asignar,
        'rutas': rutas,
        'hoy': hoy,
        'ruta_generada': _ruta(request),
        'postulantes': (PostulanteReparto.objects
                        .select_related('repartidor')
                        .order_by('estado', '-fecha_registro')),
        'postulantes_nuevos': PostulanteReparto.objects.filter(
            estado='nuevo').count(),
    }
    return render(request, 'panel/repartos.html', context)


def _ruta(request):
    """Arma la hoja de ruta de un repartidor si viene ?ruta=<id>."""
    rep_id = request.GET.get('ruta')
    if not rep_id:
        return None
    rep = Repartidor.objects.filter(id=rep_id, activo=True).first()
    if not rep:
        return None
    hoy = timezone.now().date()
    pedidos = list(Pedido.objects
                   .filter(repartidor=rep, reparto_fecha=hoy)
                   .exclude(estado__in=['entregado', 'cancelado'])
                   .select_related('cliente', 'opcion_envio'))
    if not pedidos:
        return None

    retiro = (OpcionEnvio.objects
              .filter(tipo='retiro', activo=True).first())
    origen_txt = retiro.retiro_direccion if retiro else ''
    origen_coords = repartos_mod._coords(retiro.retiro_ubicacion) if retiro else None

    paradas = []
    for p in pedidos:
        cl = p.cliente
        direccion = ', '.join(x for x in [
            getattr(cl, 'direccion', '') or '',
            getattr(cl, 'localidad', '') or ''] if x) or p.contacto_nombre
        coords = repartos_mod._coords(getattr(cl, 'ubicacion', ''))
        paradas.append({
            'pedido_id': p.id,
            'cliente': p.contacto_nombre,
            'direccion': direccion,
            'direccion_gps': getattr(cl, 'ubicacion', '') or '',
            'coords': coords,
            'maps_url': cl.maps_url if cl else None,
            'cobrar': float(p.total_precio) + float(p.costo_envio or 0),
            'pagado': p.pagado,
            'comision': float(p.comision_reparto or 0),
        })

    orden = repartos_mod.ordenar_paradas(paradas, origen_coords, origen_txt)
    paradas = [paradas[i] for i in orden]
    url_ruta = repartos_mod.maps_url_ruta(paradas, origen_coords, origen_txt)
    mensaje = repartos_mod.mensaje_ruta(rep, hoy, paradas, origen_txt, url_ruta)

    from .whatsapp import wa_url
    return {
        'repartidor': rep,
        'paradas': paradas,
        'url_ruta': url_ruta,
        'mensaje': mensaje,
        'wa_url': wa_url(rep.telefono, mensaje) if rep.telefono else None,
        'total_comision': sum(p['comision'] for p in paradas),
    }


@panel_access
def pedido_detalle(request, pedido_id):
    """Detalle completo de un pedido para el panel (todos los roles)."""
    pedido = get_object_or_404(
        Pedido.objects.select_related('cliente', 'vendedor', 'opcion_envio'),
        id=pedido_id)
    detalles = pedido.detalles_pedido.select_related('producto')
    puede_editar = pedido.editable and puede(request.rol, 'mostrador', 'deposito')
    return render(request, 'panel/pedido_detalle.html', {
        'rol': request.rol,
        'pedido': pedido,
        'detalles': detalles,
        'total': pedido.total_precio + (pedido.costo_envio or 0),
        'puede_editar': puede_editar,
        'productos': (Product.objects.order_by('nombre')
                      if puede_editar else []),
    })


@panel_access
def cliente_detalle(request, cliente_id):
    """Ficha del cliente con todos sus pedidos (cada uno con link a detalle)."""
    if not puede(request.rol, 'vendedor'):
        messages.error(request, "Esta sección es para Admin y Vendedores.")
        return redirect('panel')
    cliente = get_object_or_404(Cliente, id=cliente_id)
    if request.method == 'POST':
        cliente.codigo_externo = request.POST.get('codigo_externo', '').strip()
        cliente.save(update_fields=['codigo_externo'])
        messages.success(request,
            f"Código interno de '{cliente.nombre}' guardado.")
        return redirect('panel_cliente_detalle', cliente_id=cliente.id)
    pedidos = (Pedido.objects.filter(cliente=cliente)
               .select_related('opcion_envio', 'vendedor')
               .order_by('-fecha_pedido'))
    return render(request, 'panel/cliente.html', {
        'rol': request.rol,
        'cliente': cliente,
        'pedidos': pedidos,
    })
