from urllib.parse import quote


def limpiar_numero(numero):
    """Deja solo dígitos; wa.me requiere formato internacional sin +.
    Si es un celular argentino de 10 dígitos (sin código país), agrega '549'."""
    num = ''.join(c for c in (numero or '') if c.isdigit())
    if len(num) == 10 and not num.startswith('54'):
        num = '549' + num
    return num


def wa_url(numero, texto=''):
    """Genera un link https://wa.me/<num>?text=<texto>"""
    num = limpiar_numero(numero)
    return f"https://wa.me/{num}?text={quote(texto)}"


def mensaje_pedido(pedido):
    """Texto del pedido para enviar al negocio por WhatsApp"""
    lineas = [
        f"*Nuevo pedido #{pedido.id}*",
        f"Cliente: {pedido.contacto_nombre}",
    ]
    if pedido.cliente and pedido.cliente.dni:
        lineas.append(f"DNI: {pedido.cliente.dni}")
    if pedido.contacto_telefono:
        lineas.append(f"Tel: {pedido.contacto_telefono}")
    lineas += ["", "*Productos:*"]
    for det in pedido.detalles_pedido.select_related('producto'):
        cod = f"[{det.producto.numero}] " if det.producto.numero else ''
        lineas.append(
            f"• {det.cantidad}x {cod}{det.producto.nombre} — ${det.subtotal:,.0f}"
            .replace(',', '.'))
    if pedido.costo_envio:
        aprox = ' (aprox.)' if (pedido.opcion_envio
                                and pedido.opcion_envio.tipo == 'moto') else ''
        lineas.append(
            f"• Envío{aprox} — ${pedido.costo_envio:,.0f}".replace(',', '.'))
    lineas += [
        "",
        f"*Total: ${(pedido.total_precio + (pedido.costo_envio or 0)):,.0f}*".replace(',', '.'),
    ]
    if pedido.opcion_envio:
        lineas.append(f"Envío: {pedido.opcion_envio.nombre}")
    if pedido.cliente and pedido.cliente.direccion:
        dir_txt = pedido.cliente.direccion
        if pedido.cliente.localidad:
            dir_txt += f", {pedido.cliente.localidad}"
        lineas.append(f"Dirección: {dir_txt}")
    if pedido.observaciones:
        lineas.append(f"Obs: {pedido.observaciones}")
    return "\n".join(lineas)


def mensaje_estado(pedido):
    """Texto para notificar al cliente el estado de su pedido.
    Si el local está cerrado avisa cuándo retoma (horario) o que lo
    avisarán (cierre forzado, ej. feriado)."""
    estado = pedido.get_estado_display()
    cierre = ''
    cfg = None
    try:
        from .models import ConfiguracionTienda
        cfg = ConfiguracionTienda.get()
        if not cfg.local_esta_abierto():
            if cfg.forzar_estado == 'cerrado':
                cierre = (' *El local está cerrado en este momento* — '
                          'te avisamos apenas retomemos la atención.')
            else:
                from .context_processors import _prox_apertura_txt
                motivo = cfg.motivo_cierre()
                motivo_txt = f' ({motivo})' if motivo else ''
                cierre = (' *El local está cerrado en este momento'
                          f'{motivo_txt}* — retomamos {_prox_apertura_txt(cfg)}.')
    except Exception:
        cierre = ''
    from .models import Cliente
    tel = Cliente.normalizar_telefono(pedido.contacto_telefono)
    seguimiento = (f"\nSeguí tu pedido ingresando tu número en: "
                   f"https://www.distribuidoragigante.com/mis-pedidos/?telefono={tel}") if tel else ''
    retiro = ''
    op = pedido.opcion_envio
    if op and op.tipo == 'retiro' and op.retiro_direccion:
        retiro = f"\nRetirás en: {op.retiro_direccion}"
        if op.retiro_maps_url:
            retiro += f" — {op.retiro_maps_url}"
    aviso_min = ''
    if (op and op.tipo == 'retiro' and cfg and cfg.compra_minima
            and pedido.total_precio < cfg.compra_minima):
        min_txt = '${:,.0f}'.format(cfg.compra_minima).replace(',', '.')
        aviso_min = (f" *Importante:* tu pedido no llega al mínimo para envío a "
                     f"domicilio ({min_txt}) — quedó como *retiro en el local*. "
                     "Si no pasás a retirarlo, será descartado.")
    pago = ''
    if pedido.metodo_pago == 'mercadopago' and not pedido.pagado and tel:
        pago = (f"\nPagalo online con MercadoPago: "
                f"https://www.distribuidoragigante.com/tienda/pedido/{pedido.id}/pago/?tel={tel}")
    elif pedido.metodo_pago == 'transferencia' and not pedido.pagado \
            and cfg and cfg.transferencia_alias:
        cvu = f' (CVU {cfg.transferencia_cvu})' if cfg.transferencia_cvu else ''
        pago = (f"\nPagá por transferencia al alias *{cfg.transferencia_alias}*{cvu} "
                "y avisanos con el comprobante.")
    total_txt = '${:,.0f}'.format(
        pedido.total_precio + (pedido.costo_envio or 0)).replace(',', '.')
    envio_txt = ''
    if pedido.costo_envio:
        envio_txt = ' (incluye envío ${:,.0f}{})'.format(
            pedido.costo_envio,
            ' aprox.' if op and op.tipo == 'moto' else '').replace(',', '.')
    return (f"Hola {pedido.contacto_nombre}, te escribimos de Distribuidora Gigante. "
            f"Tu pedido #{pedido.id} está en estado: *{estado}*. "
            f"Total: {total_txt}{envio_txt}."
            f"{aviso_min}{cierre}{retiro}{pago}{seguimiento}")
