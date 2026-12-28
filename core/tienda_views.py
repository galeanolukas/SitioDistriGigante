import json
from decimal import Decimal

from django.contrib import messages
from django.contrib.auth.models import User
from django.core.paginator import Paginator
from django.db import transaction, models
from django.db.models import Q
from django.http import JsonResponse
from django.shortcuts import render, redirect, get_object_or_404
from django.utils import timezone
from django.views.decorators.csrf import ensure_csrf_cookie
from django.views.decorators.http import require_POST

from .models import (Product, Category, Oferta, CarruselImages, Pedido,
                     DetallePedido, OpcionEnvio, Cliente, ConfiguracionTienda,
                     MercadoPagoCuenta, ZonaReparto)
from .context_processors import subs_visibles
from . import tienda_cart
from .whatsapp import wa_url, mensaje_pedido
from .utils import MPCheckOut
from .views import obtener_orden_configurado


PRODUCTOS_POR_PAGINA = 24


def _guardar_ref_vendedor(request):
    """Captura ?ref=<username> para atribuir la venta a un vendedor"""
    ref = request.GET.get('ref')
    if ref:
        request.session['vendedor_ref'] = ref


def _vendedor_de_sesion(request):
    ref = request.session.get('vendedor_ref')
    if not ref:
        return None
    return User.objects.filter(username=ref).first()


def _pedido_es_mio(request, pedido):
    """Un pedido guest solo lo puede ver quien lo creó (misma sesión) o staff"""
    if request.user.is_authenticated and (
            request.user.is_staff or pedido.user_id == request.user.id
            or pedido.vendedor_id == request.user.id):
        return True
    return pedido.id in request.session.get('pedidos_tienda', [])


@ensure_csrf_cookie
def tienda(request, tp=None, es_rubro=False):
    """Catálogo principal: buscador, categorías, ofertas y flyers.
    tp + es_rubro=True filtra por categoría principal; tp solo filtra
    por subcategoría."""
    _guardar_ref_vendedor(request)
    Oferta.desactivar_ofertas_expiradas()

    q = request.GET.get('q', '').strip()
    orden = obtener_orden_configurado()
    # Agrupa el catálogo por categoría y subcategoría
    orden_jerarquico = ('categoria__main__nombre', 'categoria__orden',
                        'categoria__nombre', orden)

    rubro_activo = None
    if q:
        products = Product.objects.filter(
            Q(nombre__icontains=q) | Q(marca__icontains=q), activo=True,
            stock__gt=0,
        ).order_by(orden)
    elif tp == 'ofertas':
        products = Product.objects.filter(en_oferta__activa=True, activo=True,
                                          stock__gt=0).order_by(orden)
    elif es_rubro:
        products = Product.objects.filter(
            categoria__main__nombre=tp, activo=True, stock__gt=0).order_by(*orden_jerarquico)
        rubro_activo = tp
    elif tp:
        products = Product.objects.filter(categoria__nombre=tp, activo=True,
                                          stock__gt=0).order_by(orden)
        cat = Category.objects.filter(nombre=tp).select_related('main').first()
        if cat and cat.main_id:
            rubro_activo = cat.main.nombre
    else:
        products = Product.objects.filter(activo=True, stock__gt=0).order_by(*orden_jerarquico)

    paginator = Paginator(products.select_related('en_oferta', 'categoria'),
                          PRODUCTOS_POR_PAGINA)
    page_obj = paginator.get_page(request.GET.get('page'))

    subs_activas = (subs_visibles().filter(main__nombre=rubro_activo)
                    if rubro_activo else [])

    context = {
        'products': page_obj,
        'ofertas': (Oferta.objects.filter(activa=True, producto__stock__gt=0)
                    .select_related('producto')[:12]),
        'flyers': CarruselImages.objects.all(),
        'destacados': Product.objects.filter(destacado=True, stock__gt=0, activo=True)[:8],
        'mas_consultados': (Product.objects.filter(contador_clicks__gt=0, stock__gt=0)
                            .order_by('-contador_clicks')[:8]),
        'tp': tp,
        'es_rubro': es_rubro,
        'rubro_activo': rubro_activo,
        'subs_activas': subs_activas,
        'q': q,
    }
    return render(request, 'tienda/catalogo.html', context)


@ensure_csrf_cookie
def carrito(request):
    """Página de carrito del guest con resumen y opciones de envío"""
    items, total, cantidad = tienda_cart.detalle(request.session)
    context = {
        'items': items,
        'total': total,
        'cantidad': cantidad,
        'opciones_envio': OpcionEnvio.objects.filter(activo=True),
    }
    return render(request, 'tienda/carrito.html', context)


@require_POST
def api_carrito(request):
    """API del carrito de sesión: action=add|set, product_id, cantidad"""
    try:
        data = json.loads(request.body) if request.content_type == 'application/json' else request.POST
    except json.JSONDecodeError:
        data = request.POST

    product_id = data.get('product_id')
    accion = data.get('action', 'add')
    cantidad = data.get('cantidad', 1)

    product = get_object_or_404(Product, id=product_id, activo=True)
    cfg_t = ConfiguracionTienda.get()
    if cfg_t.pedidos_pausados and accion == 'add':
        return JsonResponse({
            'ok': False,
            'error': f"Pedidos pausados — {cfg_t.pedidos_pausa_texto()}",
        }, status=400)
    if product.stock <= 0:
        items, total, count = tienda_cart.detalle(request.session)
        return JsonResponse({
            'ok': False,
            'error': 'Este producto está sin stock en este momento.',
            'count': count,
            'total': float(total),
        }, status=400)
    if accion == 'set':
        tienda_cart.establecer(request.session, product_id, cantidad)
    else:
        tienda_cart.agregar(request.session, product_id, cantidad)
        Product.objects.filter(id=product_id).update(
            contador_carrito=models.F('contador_carrito') + 1)

    items, total, count = tienda_cart.detalle(request.session)
    cant_item = request.session.get(tienda_cart.CART_KEY, {}).get(str(product.id), 0)
    precio, _ = tienda_cart.precio_producto(product)

    presupuesto = tienda_cart.get_presupuesto(request.session)

    return JsonResponse({
        'ok': True,
        'count': count,
        'total': float(total),
        'item_cantidad': cant_item,
        'item_subtotal': float(precio * cant_item),
        'presupuesto': float(presupuesto) if presupuesto else None,
    })


@require_POST
def api_presupuesto(request):
    """Define o quita el tope de gasto del cliente (sesión)."""
    try:
        data = json.loads(request.body) if request.content_type == 'application/json' else request.POST
    except json.JSONDecodeError:
        data = request.POST

    monto = data.get('monto', '')
    if monto in ('', None, '0', 0):
        tienda_cart.set_presupuesto(request.session, None)
        return JsonResponse({'ok': True, 'presupuesto': None, 'total': 0})

    try:
        monto = Decimal(str(monto))
    except Exception:
        return JsonResponse({'ok': False, 'error': 'Monto inválido'}, status=400)
    if monto <= 0:
        return JsonResponse({'ok': False, 'error': 'El monto debe ser mayor a 0'}, status=400)

    tienda_cart.set_presupuesto(request.session, monto)
    _, total, _ = tienda_cart.detalle(request.session)
    return JsonResponse({'ok': True, 'presupuesto': float(monto), 'total': float(total)})


def api_producto(request, product_id):
    """Datos del producto para la previsualización rápida (modal)"""
    product = get_object_or_404(Product, id=product_id, activo=True)
    Product.objects.filter(id=product_id).update(
        contador_clicks=models.F('contador_clicks') + 1)
    precio, oferta = tienda_cart.precio_producto(product)

    oferta_data = None
    if oferta and oferta.activa:
        tipo = oferta.tipo_oferta
        if tipo == 'descuento':
            badge = f"-{oferta.descuento}% OFF"
        elif tipo == 'multiplicidad':
            badge = oferta.get_tipo_multiplicidad_display()
        else:
            badge = "COMBO"
        oferta_data = {
            'badge': badge,
            'precio_final': float(oferta.precio_final),
            'precio_anterior': float(product.precio),
            'descripcion': str(oferta),
        }

    imagen = product.imagenurl or (product.imagen1.url if product.imagen1 else '')

    return JsonResponse({
        'id': product.id,
        'nombre': product.nombre,
        'marca': product.marca or '',
        'pack': product.unidad_x_pack or 0,
        'descripcion': product.descripcion or '',
        'imagen': imagen,
        'precio': float(precio),
        'oferta': oferta_data,
        'stock': product.stock,
        'detalle_url': f'/producto/detalle/{product.id}/',
    })


def checkout(request):
    """Checkout rápido: nombre + teléfono + dirección, sin cuenta"""
    items, total, cantidad = tienda_cart.detalle(request.session)
    if not items:
        messages.info(request, "Tu carrito está vacío.")
        return redirect('tienda_carrito')

    cfg = ConfiguracionTienda.get()
    if cfg.pedidos_pausados:
        messages.warning(request,
            f"Pedidos pausados temporalmente — {cfg.pedidos_pausa_texto()}")
        return redirect('tienda_carrito')
    opciones_envio = OpcionEnvio.objects.filter(activo=True)
    transf_disponible = bool(
        cfg.transferencia_activo and cfg.transferencia_alias)
    mp_disponible = cfg.mp_habilitado and MercadoPagoCuenta.objects.filter(activa=True).exists()
    datos = request.session.get('checkout_data', {})

    if request.method == 'POST':
        nombre = request.POST.get('nombre', '').strip()
        telefono = request.POST.get('telefono', '').strip()
        dni = request.POST.get('dni', '').strip()
        direccion = request.POST.get('direccion', '').strip()
        localidad = request.POST.get('localidad', '').strip()
        observaciones = request.POST.get('observaciones', '').strip()
        opcion_envio_id = request.POST.get('opcion_envio')
        metodo_pago = request.POST.get('metodo_pago', 'acordado')

        datos = {'nombre': nombre, 'telefono': telefono, 'dni': dni,
                 'direccion': direccion, 'localidad': localidad}
        request.session['checkout_data'] = datos

        errores = []
        if not nombre:
            errores.append("Ingresá tu nombre.")
        if not Cliente.normalizar_telefono(telefono):
            errores.append("Ingresá un teléfono válido.")
        if not direccion:
            errores.append("Ingresá tu dirección (calle y número).")
        if not opcion_envio_id:
            errores.append("Elegí una opción de envío o retiro.")
        if metodo_pago == 'mercadopago' and not mp_disponible:
            metodo_pago = 'acordado'
        if metodo_pago == 'transferencia' and not transf_disponible:
            metodo_pago = 'acordado'
        if metodo_pago not in ('acordado', 'mercadopago', 'transferencia'):
            metodo_pago = 'acordado'

        opcion_envio = OpcionEnvio.objects.filter(id=opcion_envio_id, activo=True).first()
        if opcion_envio_id and not opcion_envio:
            errores.append("La opción de envío no es válida.")
        es_retiro = opcion_envio and opcion_envio.tipo == 'retiro'
        if opcion_envio and not es_retiro and metodo_pago == 'acordado':
            # Los envíos a domicilio exigen pago previo: online (MP) o transferencia
            metodo_pago = ('mercadopago' if mp_disponible else
                           'transferencia' if transf_disponible else 'acordado')
        if cfg.compra_minima and total < cfg.compra_minima and not es_retiro:
            falta = '${:,.0f}'.format(cfg.compra_minima - total).replace(',', '.')
            minimo = '${:,.0f}'.format(cfg.compra_minima).replace(',', '.')
            errores.append(
                f"La compra mínima para envío es {minimo} — te faltan {falta} "
                "en productos, o elegí retiro en el local.")
        if errores:
            for e in errores:
                messages.error(request, e)
        else:
            with transaction.atomic():
                cliente = Cliente.obtener_o_crear(telefono, {
                    'nombre': nombre, 'dni': dni, 'direccion': direccion,
                    'localidad': localidad,
                    'ubicacion': request.POST.get('ubicacion', '').strip(),
                })
                cliente.ultima_compra = timezone.now()
                if not cliente.vendedor_id:
                    cliente.vendedor = _vendedor_de_sesion(request)
                cliente.save()

                costo_envio = opcion_envio.costo
                if opcion_envio.tipo == 'moto' and opcion_envio.costo_km:
                    from .repartos import cotizar_moto
                    quote = cotizar_moto(
                        opcion_envio, direccion=direccion,
                        localidad=localidad,
                        ubicacion=request.POST.get('ubicacion', '').strip())
                    if quote:
                        costo_envio = quote['costo']

                pedido = Pedido.objects.create(
                    user=request.user if request.user.is_authenticated else None,
                    cliente=cliente,
                    vendedor=cliente.vendedor,
                    opcion_envio=opcion_envio,
                    costo_envio=costo_envio,
                    metodo_pago=metodo_pago,
                    observaciones=observaciones,
                )
                for item in items:
                    DetallePedido.objects.create(
                        pedido=pedido,
                        producto=item['product'],
                        cantidad=item['cantidad'],
                        subtotal=item['subtotal'],
                    )
                pedido.actualizar_pedido()

                viejo_id = request.session.pop('reemplaza_pedido', None)
                if viejo_id:
                    viejo = Pedido.objects.filter(
                        id=viejo_id,
                        estado__in=('pendiente', 'aprobado'),
                        pagado=False).first()
                    if viejo and Cliente.normalizar_telefono(
                            viejo.contacto_telefono) == \
                            Cliente.normalizar_telefono(pedido.contacto_telefono):
                        viejo.estado = 'cancelado'
                        viejo.save(update_fields=['estado'])
                        messages.success(request,
                            f"El pedido #{viejo.id} anterior se anuló — "
                            f"quedó reemplazado por el #{pedido.id}.")

            request.session.setdefault('pedidos_tienda', []).append(pedido.id)
            tienda_cart.limpiar(request.session)
            return redirect('pedido_confirmado', pedido_id=pedido.id)

    context = {
        'items': items,
        'total': total,
        'cantidad': cantidad,
        'opciones_envio': opciones_envio,
        'mp_disponible': mp_disponible,
        'transf_disponible': transf_disponible,
        'datos': datos,
        'compra_minima': cfg.compra_minima,
        'falta_minimo': max(cfg.compra_minima - total, 0),
    }
    return render(request, 'tienda/checkout.html', context)


def pedido_confirmado(request, pedido_id):
    """Pantalla de confirmación con link de WhatsApp y opción de pago MP"""
    pedido = get_object_or_404(Pedido, id=pedido_id)
    tel_link = Cliente.normalizar_telefono(request.GET.get('tel', '').strip())
    tel_ok = bool(tel_link) and tel_link == Cliente.normalizar_telefono(pedido.contacto_telefono)
    if not _pedido_es_mio(request, pedido) and not tel_ok:
        messages.error(request, "No tenés acceso a ese pedido.")
        return redirect('index')

    cfg = ConfiguracionTienda.get()
    total = pedido.total_precio + (pedido.costo_envio or 0)
    context = {
        'pedido': pedido,
        'wa_pedido_url': wa_url(cfg.whatsapp_numero, mensaje_pedido(pedido)),
        'wa_pago_url': wa_url(cfg.whatsapp_numero,
            f'Hola, pagué el pedido #{pedido.id} por MercadoPago. Total: ${total:.0f}. Te paso el comprobante.'),
        'mp_disponible': (pedido.metodo_pago == 'mercadopago' and not pedido.pagado),
        'transf_disponible': (pedido.metodo_pago == 'transferencia'
                            and not pedido.pagado
                            and cfg.transferencia_alias),
        'transf_total': total,
        'wa_transf_url': wa_url(cfg.whatsapp_numero,
            f'Hola, ya transferí el pedido #{pedido.id} por ${total:.0f}. '
            'Te paso el comprobante.'),
    }
    return render(request, 'tienda/confirmado.html', context)


def pedido_pago_mp(request, pedido_id):
    """Genera el botón de MercadoPago para un pedido guest"""
    pedido = get_object_or_404(Pedido, id=pedido_id)
    tel_link = Cliente.normalizar_telefono(request.GET.get('tel', '').strip())
    tel_ok = bool(tel_link) and tel_link == Cliente.normalizar_telefono(pedido.contacto_telefono)
    if not _pedido_es_mio(request, pedido) and not tel_ok:
        messages.error(request, "No tenés acceso a ese pedido.")
        return redirect('index')
    if pedido.pagado:
        messages.info(request, "Este pedido ya fue pagado.")
        return redirect('pedido_confirmado', pedido_id=pedido.id)

    cuenta_mp = MercadoPagoCuenta.objects.filter(activa=True).first()
    if not cuenta_mp:
        messages.error(request,
            "El pago online está deshabilitado por el momento — "
            "consultanos por WhatsApp para coordinar.")
        return redirect('pedido_confirmado', pedido_id=pedido.id)
    try:
        mp_checkout = MPCheckOut(cuenta_mp)
        total_con_envio = float(pedido.total_precio) + float(pedido.costo_envio or 0)
        mp_checkout.config(
            titulo=f"PEDIDO N°:{pedido.id} - {pedido.contacto_nombre}",
            monto=total_con_envio,
            unidad=1,
            ID="service",
            external_reference=f"pedido-{pedido.id}",
        )
        webhook_url = request.build_absolute_uri('/webhook/mercadopago/')
        tel_suffix = f'?tel={tel_link}' if tel_ok else ''
        mp_checkout.respuestas_urls(
            exito=request.build_absolute_uri(f'/pago-exitoso/{pedido.id}/') + tel_suffix,
            fallo=request.build_absolute_uri(f'/pago-fallido/{pedido.id}/') + tel_suffix,
            pendiente=request.build_absolute_uri(f'/pago-pendiente/{pedido.id}/') + tel_suffix,
            notification_url=webhook_url,
        )
        boton_mp = mp_checkout.boton(label='PAGAR PEDIDO')
        if boton_mp.startswith('Error:'):
            raise Exception(boton_mp)
    except Exception as e:
        messages.error(request, f"Error al generar el pago: {e}")
        return redirect('pedido_confirmado', pedido_id=pedido.id)

    return render(request, 'tienda/pago_mp.html', {
        'pedido': pedido, 'boton_mp': boton_mp,
    })


def mis_pedidos(request):
    """Consulta de pedidos por número de teléfono (identidad del cliente)"""
    pedidos, cliente, telefono = None, None, request.GET.get('telefono', '').strip()

    if telefono:
        tel = Cliente.normalizar_telefono(telefono)
        cliente = Cliente.objects.filter(telefono=tel).first()
        if cliente:
            pedidos = list(cliente.pedidos
                           .select_related('opcion_envio')
                           .prefetch_related('detalles_pedido__producto')
                           .order_by('-fecha_pedido'))
            pasos_map = {'pendiente': 1, 'aprobado': 2, 'procesando': 3,
                         'preparando': 3, 'despachado': 4, 'entregado': 5}
            for p in pedidos:
                p.paso = 0 if p.estado == 'cancelado' else pasos_map.get(p.estado, 1)
                if p.metodo_pago == 'transferencia' and not p.pagado:
                    tot = p.total_precio + (p.costo_envio or 0)
                    p.wa_transf_url = wa_url(cfg.whatsapp_numero,
                        f'Hola, ya transferí el pedido #{p.id} por '
                        f'${tot:.0f}. Te paso el comprobante.')
        else:
            messages.info(request, "No encontramos pedidos para ese teléfono.")

    cfg = ConfiguracionTienda.get()
    context = {
        'pedidos': pedidos,
        'cliente': cliente,
        'telefono': telefono,
        'wa_consulta_numero': cfg.whatsapp_numero,
    }
    return render(request, 'tienda/mis_pedidos.html', context)


def _tel_coincide_pedido(request, pedido):
    """El teléfono enviado coincide con el del pedido (identidad cliente)."""
    tel = Cliente.normalizar_telefono(
        request.POST.get('telefono') or request.GET.get('telefono', ''))
    return bool(tel) and tel == Cliente.normalizar_telefono(
        pedido.contacto_telefono)


def _volver_mis_pedidos(tel):
    from django.urls import reverse
    return redirect(f"{reverse('mis_pedidos')}?telefono={tel}")


@require_POST
def pedido_anular(request, pedido_id):
    """El cliente anula su pedido desde mis-pedidos.
    Solo pendiente/aprobado y sin pagar (los pagos se gestionan a mano)."""
    pedido = get_object_or_404(Pedido, id=pedido_id)
    tel = request.POST.get('telefono', '').strip()
    if not _tel_coincide_pedido(request, pedido):
        messages.error(request, "No pudimos verificar tu teléfono.")
        return redirect('mis_pedidos')
    if pedido.pagado or pedido.estado not in ('pendiente', 'aprobado'):
        messages.error(request,
            f"El pedido #{pedido.id} no se puede anular desde acá "
            f"({'pagado' if pedido.pagado else pedido.get_estado_display()}) — "
            "consultanos por WhatsApp.")
        return _volver_mis_pedidos(tel)
    pedido.estado = 'cancelado'
    pedido.save(update_fields=['estado'])
    messages.success(request, f"Pedido #{pedido.id} anulado.")
    return _volver_mis_pedidos(tel)


@require_POST
def pedido_editar_carrito(request, pedido_id):
    """Carga los ítems del pedido en el carrito para corregirlo.
    Al confirmar el nuevo pedido, el anterior se anula solo."""
    pedido = get_object_or_404(Pedido, id=pedido_id)
    tel = request.POST.get('telefono', '').strip()
    if not _tel_coincide_pedido(request, pedido):
        messages.error(request, "No pudimos verificar tu teléfono.")
        return redirect('mis_pedidos')
    if pedido.pagado or pedido.estado not in ('pendiente', 'aprobado'):
        messages.error(request,
            f"El pedido #{pedido.id} ya no se puede editar "
            f"({'pagado' if pedido.pagado else pedido.get_estado_display()}) — "
            "consultanos por WhatsApp.")
        return _volver_mis_pedidos(tel)
    tienda_cart.limpiar(request.session)
    for det in pedido.detalles_pedido.all():
        tienda_cart.agregar(request.session, det.producto_id, det.cantidad)
    request.session['reemplaza_pedido'] = pedido.id
    c = pedido.cliente
    request.session['checkout_data'] = {
        'nombre': (c.nombre if c else pedido.contacto_nombre) or '',
        'telefono': pedido.contacto_telefono or tel,
        'dni': c.dni if c else '',
        'direccion': c.direccion if c else '',
        'localidad': c.localidad if c else '',
    }
    messages.info(request,
        f"Cargamos el pedido #{pedido.id} en tu carrito — ajustá lo que "
        "necesites y confirmá de nuevo. Al confirmar, el pedido anterior "
        "se anula solo.")
    return redirect('tienda_carrito')


def trabaja(request):
    """Landing pública de reclutamiento de repartidores (/trabaja/).
    Formulario con datos de seguridad: DNI, domicilio, vehículo, patente."""
    from .models import PostulanteReparto
    enviado = False
    postulante_nombre = ''
    if request.method == 'POST':
        nombre = request.POST.get('nombre', '').strip()
        dni = request.POST.get('dni', '').strip()
        telefono = request.POST.get('telefono', '').strip()
        errores = []
        if not nombre:
            errores.append("Ingresá tu nombre y apellido.")
        if not dni:
            errores.append("Ingresá tu DNI o documento.")
        if not telefono:
            errores.append("Ingresá tu WhatsApp para contactarte.")
        if not request.POST.get('acepto'):
            errores.append("Tenés que aceptar que los datos sean verificados.")

        if errores:
            for e in errores:
                messages.error(request, e)
        else:
            import re
            PostulanteReparto.objects.create(
                nombre=nombre,
                dni=re.sub(r'\D', '', dni) or dni,
                telefono=re.sub(r'\D', '', telefono) or telefono,
                direccion=request.POST.get('direccion', '').strip(),
                localidad=request.POST.get('localidad', '').strip(),
                fecha_nacimiento=request.POST.get('fecha_nacimiento') or None,
                vehiculo=request.POST.get('vehiculo', 'moto'),
                patente=request.POST.get('patente', '').strip().upper(),
                modelo_vehiculo=request.POST.get('modelo_vehiculo', '').strip(),
                horario=request.POST.get('horario') if request.POST.get('horario') in ('manana', 'tarde', 'ambos') else 'ambos',
                experiencia=request.POST.get('experiencia', '').strip(),
                foto_dni=request.FILES.get('foto_dni'),
                foto_vehiculo=request.FILES.get('foto_vehiculo'),
            )
            enviado = True
            postulante_nombre = nombre

    cfg = ConfiguracionTienda.get()
    return render(request, 'tienda/trabaja.html', {
        'enviado': enviado,
        'postulante_nombre': (postulante_nombre.split() or [''])[0],
        'cfg': cfg,
    })


@require_POST
def api_cotizar_envio(request):
    """Cotiza el costo de moto envío por distancia depósito→cliente."""
    from .repartos import cotizar_moto
    opcion = get_object_or_404(OpcionEnvio, id=request.POST.get('opcion_id'),
                               activo=True)
    quote = cotizar_moto(
        opcion,
        direccion=request.POST.get('direccion', '').strip(),
        localidad=request.POST.get('localidad', '').strip(),
        ubicacion=request.POST.get('ubicacion', '').strip())
    if quote:
        return JsonResponse({'ok': True, 'costo': quote['costo'],
                             'km': quote['km']})
    return JsonResponse({'ok': False})


def api_cliente_datos(request):
    """Datos conocidos del cliente por teléfono — autocompleta el checkout
    para que el cliente confirme (o corrija) su ficha."""
    tel = Cliente.normalizar_telefono(request.GET.get('telefono', ''))
    c = Cliente.objects.filter(telefono=tel).first() if len(tel) >= 8 else None
    if not c:
        return JsonResponse({'ok': False})
    return JsonResponse({
        'ok': True, 'nombre': c.nombre, 'dni': c.dni,
        'direccion': c.direccion, 'localidad': c.localidad,
        'ubicacion': c.ubicacion,
    })


def api_zona_reparto(request):
    """Zona de reparto (transporte propio) que cubre el barrio del cliente —
    para mostrarle en el checkout qué días le llega el pedido."""
    zona = ZonaReparto.para_localidad(request.GET.get('localidad', ''))
    if not zona:
        return JsonResponse({'ok': False})
    return JsonResponse({'ok': True, 'zona': zona.nombre, 'dias': zona.dias,
                         'proxima': zona.proxima_txt()})
