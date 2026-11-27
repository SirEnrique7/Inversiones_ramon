# ══════════════════════════════════════════════════════════════
# inventario/services.py — Toma de inventario físico (conteo)
#
# Flujo:  abrir → capturar lo contado → finalizar.
# Al finalizar, cada diferencia entre lo contado y lo que dice el sistema se
# convierte en un AjusteInventario (motivo "conteo") que se aprueba en la
# misma operación atómica. Resultado: el sistema queda igual a la realidad
# y cada corrección queda en el kardex, en la auditoría y valorizada.
# ══════════════════════════════════════════════════════════════

from decimal import Decimal

from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.utils import timezone

from .models import (AjusteInventario, ConteoFisico, DetalleConteo, Producto)


def _ya_hay_toma_abierta():
    abierto = ConteoFisico.objects.filter(estado='abierto').first()
    return ValidationError(
        f'Ya hay una toma de inventario en curso ({abierto.numero if abierto else "otra"}). '
        f'Finalícela o anúlela antes de abrir otra.')


def abrir_conteo(usuario, categoria=None, observacion=''):
    """La regla "una sola toma abierta" la garantiza la base de datos (restricción única parcial)."""
    if ConteoFisico.objects.filter(estado='abierto').exists():
        raise _ya_hay_toma_abierta()
    try:
        return _abrir_conteo(usuario, categoria, observacion)
    except IntegrityError:
        raise _ya_hay_toma_abierta()


@transaction.atomic
def _abrir_conteo(usuario, categoria, observacion):
    productos = Producto.objects.filter(activo=True)
    if categoria:
        productos = productos.filter(categoria=categoria)
    productos = list(productos.order_by('nombre'))
    if not productos:
        raise ValidationError('No hay productos activos para contar con ese filtro.')

    conteo = ConteoFisico.objects.create(
        categoria=categoria, observacion=(observacion or '').strip(), creado_por=usuario)
    DetalleConteo.objects.bulk_create([
        DetalleConteo(conteo=conteo, producto=p, stock_sistema=p.stock_actual)
        for p in productos
    ])
    return conteo


def guardar_capturas(conteo, valores):
    """
    valores = {detalle_id: 'texto'}; vacío = aún no contado.
    Devuelve lista de errores (por renglón inválido); los válidos se guardan.
    """
    errores = []
    if conteo.estado != 'abierto':
        raise ValidationError('Esta toma de inventario ya no admite cambios.')
    for det in conteo.detalles.select_related('producto'):
        crudo = valores.get(det.pk)
        if crudo is None:
            continue
        crudo = str(crudo).strip()
        if crudo == '':
            DetalleConteo.objects.filter(pk=det.pk).update(cantidad_fisica=None)
            continue
        try:
            n = int(crudo)
            if n < 0:
                raise ValueError
        except ValueError:
            errores.append(f'{det.producto.nombre}: "{crudo}" no es una cantidad válida (entero ≥ 0).')
            continue
        DetalleConteo.objects.filter(pk=det.pk).update(cantidad_fisica=n)
    return errores


@transaction.atomic
def finalizar_conteo(conteo_id, usuario):
    """
    Aplica las diferencias. Requiere que TODOS los renglones estén contados.
    La diferencia se calcula contra el stock ACTUAL (bloqueado), no contra la
    foto del momento de abrir: si hubo ventas durante el conteo, no se ajusta
    de más. Devuelve un resumen.
    """
    conteo = ConteoFisico.objects.select_for_update().get(pk=conteo_id)
    if conteo.estado != 'abierto':
        raise ValidationError('Esta toma de inventario ya fue finalizada o anulada.')

    detalles = list(conteo.detalles.select_related('producto').order_by('producto__nombre'))
    sin_contar = [d.producto.nombre for d in detalles if d.cantidad_fisica is None]
    if sin_contar:
        muestra = ', '.join(sin_contar[:5]) + ('…' if len(sin_contar) > 5 else '')
        raise ValidationError(
            f'Faltan {len(sin_contar)} producto(s) por contar: {muestra}. '
            f'Cuéntelos (o ingrese 0) antes de finalizar.')

    n_ajustes, valor_neg, valor_pos = 0, Decimal('0.00'), Decimal('0.00')
    for det in detalles:
        prod = Producto.objects.select_for_update().get(pk=det.producto_id)
        diff = det.cantidad_fisica - prod.stock_actual
        DetalleConteo.objects.filter(pk=det.pk).update(diferencia=diff)
        if diff == 0:
            continue
        ajuste = AjusteInventario(
            producto=prod, motivo='conteo',
            sentido='entrada' if diff > 0 else 'salida', cantidad=abs(diff),
            descripcion=(f'{conteo.numero}: el sistema indicaba {prod.stock_actual} y el '
                         f'conteo físico contó {det.cantidad_fisica}.'),
            costo_unitario=prod.precio_compra, solicitado_por=usuario, conteo=conteo,
        )
        ajuste.save()
        ajuste.aprobar(usuario)
        n_ajustes += 1
        if diff > 0:
            valor_pos += ajuste.valor_bs
        else:
            valor_neg += ajuste.valor_bs

    conteo.estado = 'finalizado'
    conteo.finalizado_por = usuario
    conteo.fecha_fin = timezone.now()
    conteo.save()
    return {'ajustes': n_ajustes, 'productos': len(detalles),
            'valor_faltante': valor_neg, 'valor_sobrante': valor_pos}


@transaction.atomic
def anular_conteo(conteo_id):
    conteo = ConteoFisico.objects.select_for_update().get(pk=conteo_id)
    if conteo.estado != 'abierto':
        raise ValidationError('Solo se puede anular una toma de inventario en captura.')
    conteo.estado = 'anulado'
    conteo.save()
    return conteo
