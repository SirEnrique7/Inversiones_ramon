# ══════════════════════════════════════════════════════════════
# compras/services.py
#
# Reglas de negocio de la RECEPCIÓN DE MERCANCÍA.
#
# Una orden de compra NO tiene por qué llegar completa y de una sola vez:
#   • pueden llegar menos unidades de las pedidas (entrega parcial),
#   • parte de lo que llega puede venir dañado o inservible,
#   • el proveedor puede no entregar nunca el resto.
#
# Este módulo concentra esas reglas (separadas de las vistas para poder
# probarlas de forma aislada) y garantiza que cada operación es ATÓMICA:
# o se registra todo (recepción + stock + movimientos + cuenta por pagar)
# o no se registra nada.
# ══════════════════════════════════════════════════════════════

from decimal import Decimal

from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from core.models import TasaCambio
from core.models_bimonetario import CuentaPorPagar
from inventario.models import MovimientoInventario, Producto

from .models import Compra, DetalleCompra, DetalleRecepcion, RecepcionCompra


def _entero(valor, campo):
    """Convierte lo digitado a entero ≥ 0; vacío cuenta como 0."""
    if valor in (None, ''):
        return 0
    try:
        n = int(str(valor).strip())
    except (TypeError, ValueError):
        raise ValueError(f'{campo}: debe ser un número entero.')
    if n < 0:
        raise ValueError(f'{campo}: no puede ser negativo.')
    return n


def validar_lineas(detalles, lineas):
    """
    Valida lo digitado por el usuario contra el pendiente REAL de cada renglón.

    `lineas` = {detalle_id: {'aceptada': x, 'danada': y, 'motivo': 'texto'}}
    Devuelve (lineas_limpias, errores) donde lineas_limpias es una lista de
    tuplas (detalle, aceptada, danada, motivo) solo para renglones con movimiento.
    """
    limpias, errores = [], []
    ids_validos = {d.pk for d in detalles}

    for did in lineas:
        if did not in ids_validos:
            errores.append('Se recibió un renglón que no pertenece a esta orden.')

    for d in detalles:
        datos = lineas.get(d.pk, {})
        nombre = d.producto.nombre
        try:
            aceptada = _entero(datos.get('aceptada'), f'{nombre} (aceptadas)')
            danada = _entero(datos.get('danada'), f'{nombre} (dañadas)')
        except ValueError as exc:
            errores.append(str(exc))
            continue
        motivo = (datos.get('motivo') or '').strip()

        if aceptada == 0 and danada == 0:
            continue
        pendiente = d.pendiente
        if aceptada + danada > pendiente:
            errores.append(
                f'{nombre}: está registrando {aceptada + danada} unidades '
                f'({aceptada} buenas + {danada} dañadas) pero solo quedan {pendiente} '
                f'por recibir de las {d.cantidad_pedida} pedidas.'
            )
            continue
        if danada > 0 and len(motivo) < 3:
            errores.append(f'{nombre}: indique el motivo del daño de las {danada} unidades.')
            continue
        limpias.append((d, aceptada, danada, motivo))

    if not errores and not limpias:
        errores.append('No registró ninguna cantidad: indique unidades aceptadas o dañadas.')
    return limpias, errores


@transaction.atomic
def procesar_recepcion(compra_id, usuario, *, fecha_recepcion, referencia_documento,
                       modalidad_pago, fecha_vencimiento, observacion, lineas):
    """
    Registra UNA entrega del proveedor.

    Efectos (todos o ninguno):
      1. Crea RecepcionCompra + DetalleRecepcion (inmutables).
      2. Suma al stock SOLO las unidades aceptadas (las dañadas no entran).
      3. Deja un movimiento de kardex por producto con stock anterior/resultante.
      4. Acumula cantidad_recibida / cantidad_danada en cada renglón de la orden.
      5. Recalcula total_recibido (lo realmente adeudado al proveedor).
      6. Estado: 'recibida' si no queda nada pendiente, 'parcial' si llegó algo
         pero falta, o sigue 'aprobada' si lo único que llegó vino dañado.
      7. Crédito: crea o AMPLÍA la cuenta por pagar por el valor aceptado.

    Lanza ValidationError con la lista de problemas si algo no cumple.
    """
    # Lock de la orden: serializa recepciones simultáneas de la misma compra
    compra = Compra.objects.select_for_update().get(pk=compra_id)
    if compra.estado not in ('aprobada', 'parcial'):
        raise ValidationError('Esta orden ya no admite recepciones (estado actual: '
                              f'{compra.get_estado_display()}).')

    detalles = list(compra.detalles.select_related('producto').order_by('pk'))
    limpias, errores = validar_lineas(detalles, lineas)

    primera = compra.modalidad_pago is None
    if primera:
        if modalidad_pago not in ('contado', 'credito'):
            errores.append('Indique la modalidad de pago acordada con el proveedor.')
        if modalidad_pago == 'credito' and not fecha_vencimiento:
            errores.append('Indique la fecha límite de pago para una compra a crédito.')
    else:
        # La modalidad se pactó en la primera entrega y no cambia después.
        modalidad_pago = compra.modalidad_pago
        fecha_vencimiento = compra.fecha_vencimiento
    if not (referencia_documento or '').strip():
        errores.append('La referencia del documento (guía/factura) es obligatoria para auditoría.')
    if errores:
        raise ValidationError(errores)

    # ── Valor aceptado de ESTA entrega ───────────────────────
    valor_aceptado = sum(
        (Decimal(acept) * d.precio_unitario for d, acept, _dan, _mot in limpias),
        Decimal('0.00'),
    ).quantize(Decimal('0.01'))

    numero = compra.recepciones.count() + 1
    recepcion = RecepcionCompra.objects.create(
        compra=compra, numero=numero,
        fecha_recepcion=fecha_recepcion or timezone.now(),
        referencia_documento=referencia_documento.strip(),
        recibida_por=usuario, observacion=(observacion or '').strip(),
        valor_aceptado_bs=valor_aceptado,
    )

    for d, aceptada, danada, motivo in limpias:
        DetalleRecepcion.objects.create(
            recepcion=recepcion, detalle_compra=d,
            cantidad_aceptada=aceptada, cantidad_danada=danada,
            motivo_dano=motivo if danada else '',
        )
        # Acumulados del renglón (update directo: sin señales ni recálculos extra)
        DetalleCompra.objects.filter(pk=d.pk).update(
            cantidad_recibida=d.cantidad_recibida + aceptada,
            cantidad_danada=d.cantidad_danada + danada,
        )
        if aceptada > 0:
            prod = Producto.objects.select_for_update().get(pk=d.producto_id)
            anterior = prod.stock_actual
            prod.stock_actual = anterior + aceptada
            prod.save(update_fields=['stock_actual'])
            detalle_txt = f'Recepción {recepcion.codigo} — {compra.proveedor.nombre}'
            if danada:
                detalle_txt += f' ({danada} dañadas no ingresadas)'
            MovimientoInventario.objects.create(
                producto=prod, tipo='entrada', cantidad=aceptada,
                motivo=detalle_txt[:200], usuario=usuario,
                stock_anterior=anterior, stock_resultante=prod.stock_actual,
                referencia=recepcion.codigo, costo_unitario=d.precio_unitario,
            )

    # ── Estado y totales de la orden ─────────────────────────
    detalles_ahora = list(compra.detalles.all())          # relee acumulados
    pendientes = sum(x.pendiente for x in detalles_ahora)
    recibidas = sum(x.cantidad_recibida for x in detalles_ahora)
    compra.recalcular_total_recibido()

    if pendientes == 0:
        compra.estado = 'recibida'
    elif recibidas > 0:
        compra.estado = 'parcial'
    # si solo llegó mercancía dañada, la orden sigue 'aprobada'

    compra.fecha_recepcion = recepcion.fecha_recepcion
    if primera:
        compra.modalidad_pago = modalidad_pago
        compra.fecha_vencimiento = fecha_vencimiento if modalidad_pago == 'credito' else None
        compra.pagado = (modalidad_pago == 'contado')
    if compra.referencia_documento != recepcion.referencia_documento:
        compra.referencia_documento = recepcion.referencia_documento
    compra.save()

    # ── Cuenta por pagar: solo por lo ACEPTADO ───────────────
    if modalidad_pago == 'credito' and valor_aceptado > 0:
        tasa_obj = TasaCambio.tasa_vigente()
        tasa = tasa_obj.tasa_bs_usd if tasa_obj else None
        cpp = CuentaPorPagar.objects.select_for_update().filter(compra=compra).first()
        if cpp is None:
            cpp = CuentaPorPagar(
                proveedor=compra.proveedor, compra=compra,
                saldo_restante=valor_aceptado,
                fecha_vencimiento=compra.fecha_vencimiento,
                registrada_por=usuario,
            )
            cpp.fijar_conversion(valor_aceptado, tasa)
            cpp.save()
        else:
            cpp.agregar_cargo(valor_aceptado, tasa)

    return recepcion


@transaction.atomic
def cerrar_con_faltante(compra_id, usuario, motivo):
    """
    El proveedor no entregará el resto. La orden se da por recibida con lo que
    llegó; lo que faltó queda documentado (nada se paga por lo no recibido
    porque la cuenta por pagar ya se generó solo por lo aceptado).
    """
    compra = Compra.objects.select_for_update().get(pk=compra_id)
    if compra.estado != 'parcial':
        raise ValidationError('Solo se puede cerrar con faltante una orden recibida parcialmente.')
    if len((motivo or '').strip()) < 10:
        raise ValidationError('Explique por qué se cierra con faltante (mínimo 10 caracteres).')
    compra.estado = 'recibida'
    compra.cerrada_con_faltante = True
    compra.motivo_cierre = motivo.strip()
    compra.fecha_cierre = timezone.now()
    compra.cerrada_por = usuario
    compra.save()
    return compra


@transaction.atomic
def anular_orden_aprobada(compra_id, usuario, motivo):
    """El proveedor no entregó NADA utilizable: se anula la orden aprobada."""
    compra = Compra.objects.select_for_update().get(pk=compra_id)
    if compra.estado != 'aprobada':
        raise ValidationError('Solo se puede anular una orden aprobada sin mercancía recibida.')
    if len((motivo or '').strip()) < 10:
        raise ValidationError('Explique el motivo de la anulación (mínimo 10 caracteres).')
    compra.estado = 'cancelada'
    compra.motivo_cierre = motivo.strip()
    compra.fecha_cierre = timezone.now()
    compra.cerrada_por = usuario
    compra.save()
    return compra
