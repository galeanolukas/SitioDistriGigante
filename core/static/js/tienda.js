(function () {
    'use strict';

    function getCsrf() {
        var m = document.cookie.match(/csrftoken=([^;]+)/);
        return m ? m[1] : '';
    }

    function postCart(body) {
        return fetch('/tienda/api/carrito/', {
            method: 'POST',
            headers: {
                'Content-Type': 'application/json',
                'X-CSRFToken': getCsrf(),
            },
            body: JSON.stringify(body),
        }).then(function (r) { return r.json(); });
    }

    function updateBadges(count) {
        document.querySelectorAll('[data-cart-count]').forEach(function (el) {
            el.textContent = count;
            el.hidden = count <= 0;
        });
        document.querySelectorAll('[data-cart-count-inline]').forEach(function (el) {
            el.textContent = count;
        });
    }

    function updateTotals(data) {
        document.querySelectorAll('[data-cart-total]').forEach(function (el) {
            el.textContent = '$' + Math.round(data.total).toLocaleString('es-AR');
        });
    }

    // ---------- Tope de gasto ----------
    function fmtMonto(n) { return '$' + Math.round(n).toLocaleString('es-AR'); }

    function updateTope(data) {
        var btn = document.getElementById('topeFloat');
        if (!btn) return;
        var ring = document.getElementById('topeRing');
        var icon = document.getElementById('topeIcon');
        var monto = document.getElementById('topeMonto');
        var estado = document.getElementById('topeEstado');
        var quitar = document.getElementById('topeQuitar');
        var p = data.presupuesto;
        var total = data.total || 0;

        btn.classList.remove('tope-set', 'tope-warn', 'tope-over');
        if (!p) {
            icon.hidden = false;
            monto.hidden = true;
            quitar.hidden = true;
            estado.classList.remove('tope-excedido');
            estado.textContent = 'Definí un monto máximo para controlar tu compra';
            return;
        }
        var pct = Math.min(Math.round(total / p * 100), 100);
        ring.style.setProperty('--pct', pct);
        btn.classList.add('tope-set');
        if (total >= p) btn.classList.add('tope-over');
        else if (pct >= 80) btn.classList.add('tope-warn');
        icon.hidden = true;
        monto.hidden = false;
        monto.textContent = fmtMonto(total);
        quitar.hidden = false;
        if (total > p) {
            estado.classList.add('tope-excedido');
            estado.textContent = '¡Te pasaste ' + fmtMonto(total - p) + ' del tope de ' + fmtMonto(p) + '!';
        } else {
            estado.classList.remove('tope-excedido');
            estado.textContent = 'Llevás ' + fmtMonto(total) + ' de ' + fmtMonto(p) +
                ' · te quedan ' + fmtMonto(p - total);
        }
    }

    function refresh(data) {
        updateBadges(data.count);
        updateTope(data);
    }

    var topeFloat = document.getElementById('topeFloat');
    var topePop = document.getElementById('topePop');
    if (topeFloat && topePop) {
        topeFloat.addEventListener('click', function () {
            topePop.hidden = !topePop.hidden;
            if (!topePop.hidden) document.getElementById('topeInput').focus();
        });
        document.addEventListener('click', function (e) {
            if (!topePop.hidden && !e.target.closest('.tope-wrap')) topePop.hidden = true;
        });
        var guardarTope = function (monto) {
            fetch('/tienda/api/presupuesto/', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json', 'X-CSRFToken': getCsrf() },
                body: JSON.stringify({ monto: monto }),
            }).then(function (r) { return r.json(); })
              .then(function (data) {
                  if (data.ok) {
                      updateTope(data);
                      toast(data.presupuesto ? 'Tope fijado en ' + fmtMonto(data.presupuesto) : 'Tope quitado');
                  } else {
                      toast(data.error || 'Monto inválido');
                  }
              });
        };
        document.getElementById('topeGuardar').addEventListener('click', function () {
            guardarTope(document.getElementById('topeInput').value);
        });
        document.getElementById('topeInput').addEventListener('keydown', function (e) {
            if (e.key === 'Enter') guardarTope(this.value);
        });
        document.getElementById('topeQuitar').addEventListener('click', function () {
            document.getElementById('topeInput').value = '';
            guardarTope('');
        });
    }

    function toast(msg) {
        var el = document.getElementById('cartToast');
        if (!el) return;
        el.querySelector('.toast-body').textContent = msg;
        bootstrap.Toast.getOrCreateInstance(el, { delay: 2500 }).show();
    }

    // ---------- Previsualización rápida de producto ----------
    var qvModal = null;
    var qvProductId = null;
    var qvQty = 1;

    function fmt(n) { return '$' + Math.round(n).toLocaleString('es-AR'); }

    function openQuickView(productId) {
        fetch('/tienda/api/producto/' + productId + '/')
            .then(function (r) { return r.json(); })
            .then(function (p) {
                qvProductId = p.id;
                qvQty = 1;
                document.getElementById('qvCantidad').textContent = qvQty;
                document.getElementById('qvImg').src = p.imagen;
                document.getElementById('qvImg').alt = p.nombre;
                document.getElementById('qvMarca').textContent = p.marca;
                document.getElementById('qvNombre').textContent = p.nombre;
                document.getElementById('qvPack').textContent =
                    p.pack ? 'x' + p.pack + ' unidades' : '';
                document.getElementById('qvDescripcion').innerHTML = p.descripcion;
                document.getElementById('qvDetalle').href = p.detalle_url;

                var badge = document.getElementById('qvBadge');
                var tachado = document.getElementById('qvPrecioTachado');
                if (p.oferta) {
                    badge.textContent = p.oferta.badge;
                    badge.hidden = false;
                    tachado.textContent = fmt(p.oferta.precio_anterior);
                    tachado.hidden = false;
                } else {
                    badge.hidden = true;
                    tachado.hidden = true;
                }
                var qvPrecio = document.getElementById('qvPrecio');
                qvPrecio.textContent = fmt(p.precio);
                qvPrecio.className = 'precio-final' + (p.oferta ? ' oferta' : '');

                qvModal = qvModal || new bootstrap.Modal('#quickView');
                qvModal.show();
            });
    }

    document.addEventListener('click', function (e) {
        var qv = e.target.closest('[data-quick-view]');
        if (qv) {
            e.preventDefault();
            openQuickView(qv.dataset.productId);
            return;
        }
        if (e.target.id === 'qvMas' || e.target.id === 'qvMenos') {
            qvQty = Math.max(1, qvQty + (e.target.id === 'qvMas' ? 1 : -1));
            document.getElementById('qvCantidad').textContent = qvQty;
            return;
        }
        if (e.target.closest('#qvAgregar')) {
            postCart({ action: 'add', product_id: qvProductId, cantidad: qvQty })
                .then(function (data) {
                    if (data.ok) {
                        refresh(data);
                        toast('Producto agregado al pedido');
                        if (qvModal) qvModal.hide();
                    } else if (data.error) {
                        toast(data.error);
                    }
                });
            return;
        }

        // Detalle de producto: stepper + agregar + copiar link
        if (e.target.id === 'detMas' || e.target.id === 'detMenos') {
            var detSpan = document.getElementById('detCantidad');
            var detQty = Math.max(1, parseInt(detSpan.textContent, 10) +
                                  (e.target.id === 'detMas' ? 1 : -1));
            detSpan.textContent = detQty;
            return;
        }
        var detBtn = e.target.closest('#detAgregar');
        if (detBtn) {
            var cant = parseInt(document.getElementById('detCantidad').textContent, 10);
            postCart({ action: 'add', product_id: detBtn.dataset.productId, cantidad: cant })
                .then(function (data) {
                    if (data.ok) {
                        refresh(data);
                        toast('Producto agregado al pedido');
                    } else if (data.error) {
                        toast(data.error);
                    }
                });
            return;
        }
        var copyBtn = e.target.closest('#copiarLink');
        if (copyBtn) {
            var url = copyBtn.dataset.url;
            (navigator.clipboard
                ? navigator.clipboard.writeText(url)
                : Promise.reject()).then(function () {
                    copyBtn.innerHTML = '<i class="bi bi-check2"></i> Copiado';
                }).catch(function () {
                    window.prompt('Copiá el link:', url);
                });
            return;
        }

        var btn = e.target.closest('[data-add-cart]');
        if (btn) {
            e.preventDefault();
            postCart({ action: 'add', product_id: btn.dataset.productId, cantidad: 1 })
                .then(function (data) {
                    if (data.ok) {
                        refresh(data);
                        toast('Producto agregado al pedido');
                        btn.classList.add('added');
                        setTimeout(function () { btn.classList.remove('added'); }, 1200);
                    } else if (data.error) {
                        toast(data.error);
                    }
                });
            return;
        }

        // Steppers de cantidad en la página de carrito
        var qty = e.target.closest('[data-qty]');
        if (qty) {
            var item = qty.closest('[data-cart-item]');
            var span = item.querySelector('[data-item-qty]');
            var nueva = parseInt(span.textContent, 10) + parseInt(qty.dataset.qty, 10);
            postCart({ action: 'set', product_id: qty.dataset.productId, cantidad: nueva })
                .then(function (data) {
                    if (!data.ok) {
                        if (data.error) toast(data.error);
                        return;
                    }
                    refresh(data);
                    updateTotals(data);
                    if (data.item_cantidad <= 0) {
                        item.remove();
                    } else {
                        span.textContent = data.item_cantidad;
                        item.querySelector('[data-item-subtotal]').textContent =
                            '$' + Math.round(data.item_subtotal).toLocaleString('es-AR');
                    }
                });
            return;
        }

        // Eliminar ítem
        var rm = e.target.closest('[data-remove-item]');
        if (rm) {
            var row = rm.closest('[data-cart-item]');
            postCart({ action: 'set', product_id: rm.dataset.productId, cantidad: 0 })
                .then(function (data) {
                    if (data.ok) {
                        row.remove();
                        refresh(data);
                        updateTotals(data);
                        if (data.count === 0) location.reload();
                    }
                });
        }
    });

    // Auto-scroll de la barra de categorías: loop infinito que pausa
    // al pasar el mouse o al arrastrar (touch/puntero)
    var catsBar = document.querySelector('.cats-scroll');
    var reducedMotion = window.matchMedia('(prefers-reduced-motion: reduce)').matches;
    if (catsBar && !reducedMotion && catsBar.scrollWidth > catsBar.clientWidth) {
        var origChips = catsBar.children.length;
        catsBar.innerHTML += catsBar.innerHTML;
        // punto donde arranca la copia clonada = largo exacto de una vuelta
        var resetPoint = catsBar.children[origChips].offsetLeft
                       - catsBar.children[0].offsetLeft;

        var paused = false;
        ['mouseenter', 'touchstart', 'pointerdown'].forEach(function (ev) {
            catsBar.addEventListener(ev, function () { paused = true; }, { passive: true });
        });
        ['mouseleave', 'touchend', 'touchcancel', 'pointerup'].forEach(function (ev) {
            catsBar.addEventListener(ev, function () { paused = false; }, { passive: true });
        });

        (function autoScroll() {
            if (!paused) {
                catsBar.scrollLeft += 0.5;
                if (catsBar.scrollLeft >= resetPoint) {
                    catsBar.scrollLeft -= resetPoint;
                }
            }
            requestAnimationFrame(autoScroll);
        })();
    }
})();
