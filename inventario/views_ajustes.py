# ══════════════════════════════════════════════════════════════
# inventario/views_ajustes.py
# Ajustes de inventario · Kardex por producto · Toma de inventario físico
# ══════════════════════════════════════════════════════════════

from datetime import date
from decimal import Decimal

from django.contrib import messages
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.db.models import DecimalField, ExpressionWrapper, F, Q, Sum
from django.shortcuts import get_object_or_404, redirect, render

from core.models import AuditoriaAccion
from inventario.decorators import login_requerido, solo_admin

from . import services
from .forms import AjusteInventarioForm, NuevoConteoForm, RechazoAjusteForm
from .models import (AjusteInventario, ConteoFisico, DetalleConteo,
                     MovimientoInventario, Producto)

VALOR = ExpressionWrapper(F('cantidad') * F('costo_unitario'),
                          output_field=DecimalField(max_digits=16, decimal_places=2))


def _fecha(texto):
    try:
        return date.fromisoformat(texto) if texto else None
    except ValueError:
        return None


# ─────────────────────────────────────────────
# AJUSTES
# ─────────────────────────────────────────────

@login_requerido
def lista_ajustes(request):
    qs = AjusteInventario.objects.select_related('producto', 'solicitado_por', 'resuelto_por')
    if not request.user.es_admin():
        qs = qs.filter(solicitado_por=request.user)

    estado = request.GET.get('estado', '')
    motivo = request.GET.get('motivo', '')
    q      = request.GET.get('q', '').strip()
    desde  = _fecha(request.GET.get('desde'))
    hasta  = _fecha(request.GET.get('hasta'))
    if estado:
        qs = qs.filter(estado=estado)
    if motivo:
        qs = qs.filter(motivo=motivo)
    if q:
        qs = qs.filter(Q(numero__icontains=q) | Q(producto__nombre__icontains=q)
                       | Q(producto__codigo__icontains=q))
    if desde:
        qs = qs.filter(fecha_solicitud__date__gte=desde)
    if hasta:
        qs = qs.filter(fecha_solicitud__date__lte=hasta)

    aprobados = qs.filter(estado='aprobado')
    resumen = {
        'perdidas': aprobados.filter(sentido='salida').aggregate(t=Sum(VALOR))['t'] or Decimal('0.00'),
        'sobrantes': aprobados.filter(sentido='entrada').aggregate(t=Sum(VALOR))['t'] or Decimal('0.00'),
        'pendientes': qs.filter(estado='pendiente').count(),
    }

    if request.GET.get('export') == 'excel':
        return _exportar_ajustes(qs, resumen)

    params = request.GET.copy()
    params.pop('page', None)
    page_obj = Paginator(qs, 20).get_page(request.GET.get('page'))
    return render(request, 'inventario/lista_ajustes.html', {
        'page_obj': page_obj, 'ajustes': page_obj, 'resumen': resumen,
        'filter_params': params.urlencode(),
        'estado': estado, 'motivo': motivo, 'q': q,
        'desde': request.GET.get('desde', ''), 'hasta': request.GET.get('hasta', ''),
        'estados': AjusteInventario.ESTADO_CHOICES,
        'motivos': AjusteInventario.MOTIVO_CHOICES,
    })


def _exportar_ajustes(qs, resumen):
    from core.excel_export import ExcelExporter, nueva_respuesta_excel
    response = nueva_respuesta_excel('ajustes_inventario.xlsx')
    exp = ExcelExporter('Ajustes de Inventario', 'Inversiones Ramón')
    headers = ['N°', 'Fecha', 'Producto', 'Código', 'Motivo', 'Sentido', 'Cantidad',
               'Costo unit. Bs.', 'Valor Bs.', 'Estado', 'Solicitado por', 'Resuelto por',
               'Fecha resolución', 'Justificación']
    ws = exp.crear_hoja('Ajustes', headers=headers,
                        col_widths=[12, 16, 28, 12, 28, 10, 10, 14, 14, 14, 22, 22, 16, 50],
                        subtitulo=f'{qs.count()} ajuste(s)')
    fila = 5
    for a in qs:
        exp.escribir_fila_datos(ws, fila, [
            a.numero or '', a.fecha_solicitud.strftime('%d/%m/%Y %H:%M'),
            a.producto.nombre, a.producto.codigo or '', a.get_motivo_display(),
            '+' if a.sentido == 'entrada' else '−', a.cantidad,
            a.costo_unitario, a.valor_bs, a.get_estado_display(),
            a.solicitado_por.get_nombre_completo() if a.solicitado_por else '',
            a.resuelto_por.get_nombre_completo() if a.resuelto_por else '',
            a.fecha_resolucion.strftime('%d/%m/%Y %H:%M') if a.fecha_resolucion else '',
            a.descripcion,
        ], formato_moneda=[7, 8])
        fila += 1
    exp.escribir_fila_totales(ws, fila, [
        'Pérdidas aprobadas (Bs.)', '', '', '', '', '', '', '', resumen['perdidas'],
        '', '', '', '', ''], label_col=0)
    exp.guardar_en_response(response)
    return response


@login_requerido
def crear_ajuste(request):
    initial = {}
    pid = request.GET.get('producto')
    if pid and pid.isdigit():
        initial['producto'] = int(pid)

    if request.method == 'POST':
        form = AjusteInventarioForm(request.POST)
        if form.is_valid():
            ajuste = form.save(commit=False)
            ajuste.solicitado_por = request.user
            ajuste.costo_unitario = ajuste.producto.precio_compra
            ajuste.save()
            AuditoriaAccion.registrar(
                usuario=request.user, accion='crear_ajuste',
                descripcion=(f'{ajuste.numero}: {ajuste.get_motivo_display()} — '
                             f'{ajuste.producto.nombre} ({ajuste.delta:+d}) — {ajuste.descripcion[:120]}'),
                request=request, objeto_tipo='AjusteInventario', objeto_id=ajuste.pk,
            )
            if request.user.es_admin():
                # El administrador registra y autoriza en un solo paso (queda auditado)
                try:
                    ajuste.aprobar(request.user)
                except ValidationError as exc:
                    messages.error(request, ' '.join(exc.messages))
                else:
                    AuditoriaAccion.registrar(
                        usuario=request.user, accion='aprobar_ajuste',
                        descripcion=(f'{ajuste.numero} aplicado: {ajuste.producto.nombre} '
                                     f'{ajuste.stock_anterior} → {ajuste.stock_nuevo}'),
                        request=request, objeto_tipo='AjusteInventario', objeto_id=ajuste.pk,
                    )
                    messages.success(
                        request,
                        f'Ajuste {ajuste.numero} aplicado: "{ajuste.producto.nombre}" '
                        f'{ajuste.stock_anterior} → {ajuste.stock_nuevo}.')
            else:
                messages.info(request, f'Ajuste {ajuste.numero} enviado al administrador para su aprobación. '
                                       f'El stock no cambia hasta que lo apruebe.')
            return redirect('inventario:detalle_ajuste', pk=ajuste.pk)
    else:
        form = AjusteInventarioForm(initial=initial)

    reglas = {k: v[1] for k, v in AjusteInventario.MOTIVOS.items()}
    return render(request, 'inventario/form_ajuste.html', {'form': form, 'reglas_motivo': reglas})


@login_requerido
def detalle_ajuste(request, pk):
    ajuste = get_object_or_404(
        AjusteInventario.objects.select_related('producto', 'solicitado_por', 'resuelto_por', 'conteo'), pk=pk)
    if not request.user.es_admin() and ajuste.solicitado_por_id != request.user.pk:
        messages.error(request, 'No tiene permiso para ver ese ajuste.')
        return redirect('inventario:lista_ajustes')
    return render(request, 'inventario/detalle_ajuste.html', {
        'ajuste': ajuste, 'rechazo_form': RechazoAjusteForm(),
    })


@solo_admin
def aprobar_ajuste(request, pk):
    ajuste = get_object_or_404(AjusteInventario, pk=pk)
    if request.method == 'POST':
        try:
            ajuste.aprobar(request.user)
        except ValidationError as exc:
            messages.error(request, ' '.join(exc.messages))
        else:
            AuditoriaAccion.registrar(
                usuario=request.user, accion='aprobar_ajuste',
                descripcion=(f'{ajuste.numero} aprobado: {ajuste.producto.nombre} '
                             f'{ajuste.stock_anterior} → {ajuste.stock_nuevo}'),
                request=request, objeto_tipo='AjusteInventario', objeto_id=ajuste.pk,
            )
            messages.success(request, f'Ajuste {ajuste.numero} aprobado. Stock de '
                                      f'"{ajuste.producto.nombre}": {ajuste.stock_anterior} → {ajuste.stock_nuevo}.')
    return redirect('inventario:detalle_ajuste', pk=pk)


@solo_admin
def rechazar_ajuste(request, pk):
    ajuste = get_object_or_404(AjusteInventario, pk=pk)
    if request.method == 'POST':
        form = RechazoAjusteForm(request.POST)
        if form.is_valid():
            try:
                ajuste.rechazar(request.user, form.cleaned_data['motivo_rechazo'])
            except ValidationError as exc:
                messages.error(request, ' '.join(exc.messages))
            else:
                AuditoriaAccion.registrar(
                    usuario=request.user, accion='rechazar_ajuste',
                    descripcion=f'{ajuste.numero} rechazado: {ajuste.motivo_rechazo}',
                    request=request, objeto_tipo='AjusteInventario', objeto_id=ajuste.pk,
                )
                messages.warning(request, f'Ajuste {ajuste.numero} rechazado. El stock no cambió.')
        else:
            for errs in form.errors.values():
                for e in errs:
                    messages.error(request, e)
    return redirect('inventario:detalle_ajuste', pk=pk)


# ─────────────────────────────────────────────
# KARDEX
# ─────────────────────────────────────────────

@login_requerido
def kardex_producto(request, pk):
    producto = get_object_or_404(Producto, pk=pk)
    qs = MovimientoInventario.objects.filter(producto=producto).select_related('usuario')

    tipo  = request.GET.get('tipo', '')
    desde = _fecha(request.GET.get('desde'))
    hasta = _fecha(request.GET.get('hasta'))
    if tipo:
        qs = qs.filter(tipo=tipo)
    if desde:
        qs = qs.filter(fecha__date__gte=desde)
    if hasta:
        qs = qs.filter(fecha__date__lte=hasta)

    # Integridad: el último saldo registrado debe coincidir con el stock actual
    ultimo = (MovimientoInventario.objects.filter(producto=producto, stock_resultante__isnull=False)
              .order_by('-fecha', '-id').first())
    integridad = None if ultimo is None else (ultimo.stock_resultante == producto.stock_actual)

    # Totales con una sola consulta agregada (el histórico 'ajuste' sin signo no se suma)
    entradas = qs.filter(tipo__in=MovimientoInventario.TIPOS_POSITIVOS).aggregate(t=Sum('cantidad'))['t'] or 0
    salidas  = qs.filter(tipo__in=('salida', 'ajuste_neg')).aggregate(t=Sum('cantidad'))['t'] or 0

    if request.GET.get('export') == 'excel':
        return _exportar_kardex(producto, qs)

    params = request.GET.copy()
    params.pop('page', None)
    page_obj = Paginator(qs, 40).get_page(request.GET.get('page'))
    return render(request, 'inventario/kardex.html', {
        'producto': producto, 'page_obj': page_obj, 'movimientos': page_obj,
        'filter_params': params.urlencode(), 'tipo': tipo,
        'desde': request.GET.get('desde', ''), 'hasta': request.GET.get('hasta', ''),
        'tipos': MovimientoInventario.TIPO_CHOICES,
        'entradas': entradas, 'salidas': salidas,
        'integridad': integridad, 'ultimo_saldo': ultimo.stock_resultante if ultimo else None,
    })


def _exportar_kardex(producto, qs):
    from core.excel_export import ExcelExporter, nueva_respuesta_excel
    response = nueva_respuesta_excel(f'kardex_{producto.codigo or producto.pk}.xlsx')
    exp = ExcelExporter(f'Kardex — {producto.nombre}', 'Inversiones Ramón')
    ws = exp.crear_hoja('Kardex', headers=['Fecha', 'Tipo', 'Referencia', 'Detalle', 'Entrada',
                                           'Salida', 'Saldo anterior', 'Saldo resultante', 'Usuario'],
                        col_widths=[18, 14, 16, 50, 10, 10, 14, 16, 22],
                        subtitulo=f'Stock actual: {producto.stock_actual}')
    fila = 5
    for m in qs:
        d = m.delta
        exp.escribir_fila_datos(ws, fila, [
            m.fecha.strftime('%d/%m/%Y %H:%M'), m.get_tipo_display(), m.referencia, m.motivo,
            m.cantidad if (d is not None and d > 0) else '',
            m.cantidad if (d is not None and d < 0) else '',
            m.stock_anterior if m.stock_anterior is not None else '',
            m.stock_resultante if m.stock_resultante is not None else '',
            m.usuario.get_nombre_completo() if m.usuario else '',
        ])
        fila += 1
    exp.guardar_en_response(response)
    return response


# ─────────────────────────────────────────────
# TOMA DE INVENTARIO FÍSICO
# ─────────────────────────────────────────────

@solo_admin
def lista_conteos(request):
    page_obj = Paginator(ConteoFisico.objects.select_related('categoria', 'creado_por'), 20) \
        .get_page(request.GET.get('page'))
    return render(request, 'inventario/lista_conteos.html', {'page_obj': page_obj, 'conteos': page_obj})


@solo_admin
def nuevo_conteo(request):
    if request.method == 'POST':
        form = NuevoConteoForm(request.POST)
        if form.is_valid():
            try:
                conteo = services.abrir_conteo(
                    request.user, form.cleaned_data['categoria'], form.cleaned_data['observacion'])
            except ValidationError as exc:
                messages.error(request, ' '.join(exc.messages))
            else:
                AuditoriaAccion.registrar(
                    usuario=request.user, accion='conteo_fisico',
                    descripcion=f'{conteo.numero} abierto ({conteo.detalles.count()} productos)',
                    request=request, objeto_tipo='ConteoFisico', objeto_id=conteo.pk)
                messages.info(request, f'Toma de inventario {conteo.numero} abierta. Ingrese lo contado.')
                return redirect('inventario:capturar_conteo', pk=conteo.pk)
    else:
        form = NuevoConteoForm()
    return render(request, 'inventario/form_conteo.html', {'form': form})


@solo_admin
def capturar_conteo(request, pk):
    conteo = get_object_or_404(ConteoFisico, pk=pk)
    if conteo.estado != 'abierto':
        return redirect('inventario:detalle_conteo', pk=pk)

    if request.method == 'POST':
        valores = {d.pk: request.POST.get(f'fisico_{d.pk}') for d in conteo.detalles.all()}
        errores = services.guardar_capturas(conteo, valores)
        for e in errores:
            messages.error(request, e)
        if not errores and request.POST.get('accion') == 'finalizar':
            try:
                resumen = services.finalizar_conteo(conteo.pk, request.user)
            except ValidationError as exc:
                messages.error(request, ' '.join(exc.messages))
            else:
                AuditoriaAccion.registrar(
                    usuario=request.user, accion='conteo_fisico',
                    descripcion=(f'{conteo.numero} finalizado: {resumen["ajustes"]} ajuste(s); '
                                 f'faltante Bs. {resumen["valor_faltante"]}, sobrante Bs. {resumen["valor_sobrante"]}'),
                    request=request, objeto_tipo='ConteoFisico', objeto_id=conteo.pk)
                messages.success(
                    request,
                    f'Toma {conteo.numero} finalizada: {resumen["ajustes"]} diferencia(s) ajustada(s) '
                    f'de {resumen["productos"]} productos contados.')
                return redirect('inventario:detalle_conteo', pk=conteo.pk)
        elif not errores:
            messages.success(request, 'Conteo guardado. Puede continuar más tarde.')
            return redirect('inventario:capturar_conteo', pk=conteo.pk)

    detalles = list(conteo.detalles.select_related('producto', 'producto__categoria'))
    for d in detalles:
        if request.method == 'POST':
            d.valor_form = request.POST.get(f'fisico_{d.pk}', '')
        else:
            d.valor_form = '' if d.cantidad_fisica is None else d.cantidad_fisica
    contados = sum(1 for d in detalles if d.cantidad_fisica is not None)
    return render(request, 'inventario/captura_conteo.html', {
        'conteo': conteo, 'detalles': detalles,
        'contados': contados, 'total': len(detalles),
    })


@solo_admin
def detalle_conteo(request, pk):
    conteo = get_object_or_404(ConteoFisico.objects.select_related('categoria', 'creado_por', 'finalizado_por'), pk=pk)
    detalles = list(conteo.detalles.select_related('producto'))
    ajustes = {a.producto_id: a for a in conteo.ajustes.all()}
    for d in detalles:
        d.ajuste = ajustes.get(d.producto_id)
    con_dif = [d for d in detalles if d.diferencia]
    return render(request, 'inventario/detalle_conteo.html', {
        'conteo': conteo, 'detalles': detalles, 'con_diferencia': len(con_dif),
        'valor_faltante': sum((a.valor_bs for a in conteo.ajustes.all() if a.sentido == 'salida'), Decimal('0.00')),
        'valor_sobrante': sum((a.valor_bs for a in conteo.ajustes.all() if a.sentido == 'entrada'), Decimal('0.00')),
    })


@solo_admin
def anular_conteo(request, pk):
    conteo = get_object_or_404(ConteoFisico, pk=pk)
    if request.method == 'POST':
        try:
            services.anular_conteo(conteo.pk)
        except ValidationError as exc:
            messages.error(request, ' '.join(exc.messages))
        else:
            AuditoriaAccion.registrar(
                usuario=request.user, accion='conteo_fisico',
                descripcion=f'{conteo.numero} anulado', request=request,
                objeto_tipo='ConteoFisico', objeto_id=conteo.pk)
            messages.warning(request, f'Toma {conteo.numero} anulada. No se modificó ningún stock.')
    return redirect('inventario:lista_conteos')
