# ══════════════════════════════════════════════════════════════
# VIEWS — Módulo Compras (Versión Final Verificada y Certificada)
# ══════════════════════════════════════════════════════════════

import logging
logger = logging.getLogger(__name__)

from django.shortcuts import render, redirect, get_object_or_404
from django.contrib import messages
from django.utils import timezone
from django.db import transaction
from django.db.models import Q, Sum
from django.forms import modelformset_factory
from decimal import Decimal
from typing import TYPE_CHECKING

from django.db.models import F as Fexpr
from .models import Compra, DetalleCompra
from django.core.exceptions import ValidationError
from .forms  import (
    CompraForm, DetalleCompraFormSet,
    AprobarCompraForm, RecepcionForm,
    MotivoForm, MarcarPagadoForm,
)
from . import services
from core.models             import AuditoriaAccion, TasaCambio
from core.models_bimonetario import CuentaPorPagar
from core.decorators_core    import login_requerido, solo_admin
from inventario.models       import MovimientoInventario, Producto

# Declaración estática para que Pylance comprenda las relaciones inversas del ORM
if TYPE_CHECKING:
    from django.db.models.manager import RelatedManager
    class CompraConDetalles(Compra):
        detalles: RelatedManager[DetalleCompra]


# ─────────────────────────────────────────────
# LISTA DE COMPRAS
# ─────────────────────────────────────────────
@login_requerido
def lista_compras(request):
    from django.core.paginator import Paginator

    estado = request.GET.get('estado', '')
    q      = request.GET.get('q', '')

    qs = Compra.objects.select_related('proveedor', 'creada_por', 'aprobada_por')

    if not request.user.es_admin():
        qs = qs.filter(creada_por=request.user)

    if estado:
        qs = qs.filter(estado=estado)
    if q:
        qs = qs.filter(
            Q(numero_referencia__icontains=q) |
            Q(proveedor__nombre__icontains=q)
        )

    qs = qs.order_by('-fecha_creacion')

    # ── Exportar Excel ──────────────────────────────────────────
    if request.GET.get('export') == 'csv':
        from core.excel_export import ExcelExporter, nueva_respuesta_excel
        from django.utils.timezone import localtime

        response = nueva_respuesta_excel('compras.xlsx')

        exp = ExcelExporter(
            titulo='Reporte de Órdenes de Compra',
            empresa='Inversiones Ramón',
        )
        filtro_label = ''
        if estado:
            filtro_label = f'Filtro: Estado = {dict(Compra.ESTADO_CHOICES).get(estado, estado)}'
        if q:
            filtro_label += f'  |  Búsqueda: "{q}"'

        HEADERS = [
            'N° Referencia', 'Fecha Creación', 'Proveedor', 'RIF Proveedor',
            'Estado', 'Total ordenado Bs.', 'Total recibido Bs.', 'Unid. pendientes',
            'Modalidad Pago', 'Fecha Estimada',
            'Fecha Recepción', 'Creada por', 'Aprobada por',
        ]
        COL_WIDTHS = [16, 15, 28, 16, 22, 17, 17, 12, 16, 15, 15, 22, 22]
        ws = exp.crear_hoja(
            'Compras', headers=HEADERS, col_widths=COL_WIDTHS,
            subtitulo=filtro_label or f'Total registros: {qs.count()}',
        )

        COL_MONEDA = {5, 6}   # Total ordenado / recibido Bs.
        fila = 5
        for compra in qs:
            exp.escribir_fila_datos(ws, fila, [
                compra.numero_referencia,
                compra.fecha_creacion.strftime('%d/%m/%Y') if compra.fecha_creacion else '',
                compra.proveedor.nombre if compra.proveedor else '',
                compra.proveedor.rif if compra.proveedor else '',
                compra.get_estado_display(),
                float(compra.total) if compra.total else 0.0,
                float(compra.total_recibido) if compra.total_recibido else 0.0,
                compra.unidades_pendientes if compra.estado in ('parcial', 'recibida') else '',
                compra.get_modalidad_pago_display() if compra.modalidad_pago else '—',
                compra.fecha_estimada.strftime('%d/%m/%Y') if compra.fecha_estimada else '',
                compra.fecha_recepcion.strftime('%d/%m/%Y') if compra.fecha_recepcion else '',
                compra.creada_por.get_nombre_completo() if compra.creada_por else '',
                compra.aprobada_por.get_nombre_completo() if compra.aprobada_por else '',
            ], formato_moneda=list(COL_MONEDA))
            fila += 1

        # Fila de totales
        from django.db.models import Sum
        agg = qs.aggregate(t=Sum('total'), r=Sum('total_recibido'))
        exp.escribir_fila_totales(ws, fila, [
            f'TOTAL — {qs.count()} orden(es)', '', '', '', '',
            float(agg['t'] or 0), float(agg['r'] or 0), '', '', '', '', '', '',
        ], label_col=0)

        exp.guardar_en_response(response)
        return response

    pendientes = Compra.objects.filter(estado='pendiente').count() if request.user.es_admin() else 0

    # ── Paginación ──
    params = request.GET.copy()
    params.pop('page', None)
    params.pop('export', None)
    filter_params = params.urlencode()

    paginator = Paginator(qs, 20)
    page_obj  = paginator.get_page(request.GET.get('page'))

    return render(request, 'compras/lista_compras.html', {
        'compras':       page_obj,
        'page_obj':      page_obj,
        'filter_params': filter_params,
        'estados':       Compra.ESTADO_CHOICES,
        'estado':        estado,
        'q':             q,
        'pendientes':    pendientes,
    })


# ─────────────────────────────────────────────
# CREAR ORDEN (Sincronizado con HTML Dinámico)
# ─────────────────────────────────────────────
@login_requerido
def crear_compra(request):
    from inventario.models import Producto
    sugerencias = []
    proveedor_id = request.GET.get('proveedor') or request.POST.get('proveedor')

    # En PostgreSQL un valor no numérico en un filtro de FK lanza ValueError
    # al evaluar el queryset. Validamos antes de tocar el ORM.
    if proveedor_id and not proveedor_id.isdigit():
        proveedor_id = None

    if proveedor_id:
        sugerencias = Producto.objects.filter(
            proveedor_id=proveedor_id, activo=True
        ).filter(
            Q(stock_actual__lte=Fexpr('stock_minimo')) | Q(en_tendencia=True)
        ).order_by('stock_actual')[:10]

    if request.method == 'POST':
        form    = CompraForm(request.POST)
        formset = DetalleCompraFormSet(request.POST, prefix='form')

        if form.is_valid() and formset.is_valid():
            try:
                with transaction.atomic():
                    compra             = form.save(commit=False)
                    compra.creada_por  = request.user
                    compra.estado      = 'pendiente'
                    compra.save()

                    # Guardado controlado para forzar cálculos de subtotales por fila
                    detalles_instancias = formset.save(commit=False)
                    for detalle in detalles_instancias:
                        detalle.compra = compra
                        detalle.save()
                    
                    formset.save_m2m()

                    # Cálculo matemático global sobre los subtotales reales asentados
                    compra.calcular_total()

                AuditoriaAccion.registrar(
                    usuario=request.user, accion='crear_compra',
                    descripcion=f'Orden {compra.numero_referencia} creada — {compra.proveedor}',
                    request=request, objeto_tipo='Compra', objeto_id=compra.pk,
                )
                messages.success(
                    request,
                    f'Orden {compra.numero_referencia} creada y enviada al administrador para aprobación.'
                )
                return redirect('compras:detalle_compra', pk=compra.pk)
            except Exception:
                logger.exception('Error al crear orden de compra — usuario: %s', request.user)
                messages.error(request, 'Ocurrió un error al procesar la orden. Intenta de nuevo.')
        else:
            messages.error(request, 'Revisa los errores en el formulario de productos.')
    else:
        form    = CompraForm()
        formset = DetalleCompraFormSet(queryset=DetalleCompra.objects.none(), prefix='form')

    return render(request, 'compras/form_compra.html', {
        'form':        form,
        'formset':     formset,
        'titulo':      'Nueva orden de compra',
        'sugerencias': sugerencias,
    })


# ─────────────────────────────────────────────
# DETALLE DE COMPRA (Tipado Asistido)
# ─────────────────────────────────────────────
@login_requerido
def detalle_compra(request, pk):
    # El casteo mediante comentario le indica a VS Code la estructura extendida
    compra: 'CompraConDetalles' = get_object_or_404(Compra, pk=pk) # type: ignore

    if not request.user.es_admin() and compra.creada_por != request.user:
        messages.error(request, 'No tienes acceso a esta orden.')
        return redirect('compras:lista_compras')

    detalles = compra.detalles.select_related('producto').all()
    cuenta   = getattr(compra, 'cuenta_por_pagar', None)
    recepciones = (
        compra.recepciones
        .select_related('recibida_por')
        .prefetch_related('detalles__detalle_compra__producto')
    )

    return render(request, 'compras/detalle_compra.html', {
        'compra':      compra,
        'detalles':    detalles,
        'cuenta':      cuenta,
        'recepciones': recepciones,
    })


# ─────────────────────────────────────────────
# APROBAR / RECHAZAR (Tipado Asistido)
# ─────────────────────────────────────────────
@solo_admin
def aprobar_compra(request, pk):
    compra: 'CompraConDetalles' = get_object_or_404(Compra, pk=pk, estado='pendiente') # type: ignore

    if request.method == 'POST':
        form = AprobarCompraForm(request.POST)
        if form.is_valid():
            decision = form.cleaned_data['decision']
            motivo   = form.cleaned_data['motivo_rechazo']

            with transaction.atomic():
                compra.estado            = decision
                compra.aprobada_por      = request.user
                compra.fecha_aprobacion  = timezone.now()
                if motivo:
                    compra.motivo_rechazo = motivo
                compra.save()

            accion = 'aprobar_compra' if decision == 'aprobada' else 'rechazar_compra'
            AuditoriaAccion.registrar(
                usuario=request.user, accion=accion,
                descripcion=f'Orden {compra.numero_referencia} {decision}. {motivo}',
                request=request, objeto_tipo='Compra', objeto_id=compra.pk,
            )

            if decision == 'aprobada':
                messages.success(
                    request,
                    f'Orden {compra.numero_referencia} aprobada. El encargado puede ver que está "En camino".'
                )
            else:
                messages.warning(request, f'Orden {compra.numero_referencia} rechazada.')

            return redirect('compras:detalle_compra', pk=compra.pk)
    else:
        form = AprobarCompraForm()

    return render(request, 'compras/aprobar_compra.html', {
        'compra':   compra,
        'detalles': compra.detalles.select_related('producto').all(),
        'form':     form,
    })


# ─────────────────────────────────────────────
# REGISTRAR RECEPCIÓN (Flujo Seguro Completo)
# ─────────────────────────────────────────────
@solo_admin
def recibir_compra(request, pk):
    """
    Registra UNA entrega del proveedor. Una orden puede recibirse en varias
    entregas; lo dañado no ingresa al stock; el pendiente queda a la vista.
    (Las reglas viven en compras/services.py::procesar_recepcion.)
    """
    compra: 'CompraConDetalles' = get_object_or_404(Compra, pk=pk, estado__in=['aprobada', 'parcial'])  # type: ignore
    detalles = list(compra.detalles.select_related('producto').order_by('pk'))

    def _filas_desde_post(post):
        return [{
            'd': d,
            'aceptada': post.get(f'aceptada_{d.pk}', ''),
            'danada':   post.get(f'danada_{d.pk}', ''),
            'motivo':   post.get(f'motivo_{d.pk}', ''),
        } for d in detalles]

    if request.method == 'POST':
        form  = RecepcionForm(request.POST, compra=compra)
        filas = _filas_desde_post(request.POST)

        if form.is_valid():
            cd = form.cleaned_data
            lineas = {
                d.pk: {
                    'aceptada': request.POST.get(f'aceptada_{d.pk}'),
                    'danada':   request.POST.get(f'danada_{d.pk}'),
                    'motivo':   request.POST.get(f'motivo_{d.pk}'),
                } for d in detalles
            }
            try:
                recepcion = services.procesar_recepcion(
                    compra.pk, request.user,
                    fecha_recepcion=cd['fecha_recepcion'],
                    referencia_documento=cd['referencia_documento'],
                    modalidad_pago=cd.get('modalidad_pago'),
                    fecha_vencimiento=cd.get('fecha_vencimiento'),
                    observacion=cd.get('observacion', ''),
                    lineas=lineas,
                )
            except ValidationError as exc:
                for msg in exc.messages:
                    messages.error(request, msg)
            else:
                compra.refresh_from_db()
                aceptadas = sum(x.cantidad_aceptada for x in recepcion.detalles.all())
                danadas   = sum(x.cantidad_danada for x in recepcion.detalles.all())
                AuditoriaAccion.registrar(
                    usuario=request.user, accion='recibir_compra',
                    descripcion=(
                        f'Recepción {recepcion.codigo}: {aceptadas} aceptadas, {danadas} dañadas. '
                        f'Orden ahora "{compra.get_estado_display()}". '
                        f'Pago: {compra.get_modalidad_pago_display()}. '
                        f'Doc: {recepcion.referencia_documento}'
                    ),
                    request=request, objeto_tipo='Compra', objeto_id=compra.pk,
                )
                partes = [f'Recepción {recepcion.codigo} registrada: {aceptadas} unidades ingresaron al stock.']
                if danadas:
                    partes.append(f'{danadas} dañadas NO ingresaron (reclamo al proveedor).')
                if compra.estado == 'parcial':
                    partes.append(f'Quedan {compra.unidades_pendientes} unidades por recibir.')
                elif compra.estado == 'aprobada':
                    partes.append('La orden sigue pendiente: no llegó mercancía utilizable.')
                else:
                    partes.append('Orden completa.')
                if compra.modalidad_pago == 'credito' and recepcion.valor_aceptado_bs > 0:
                    partes.append('Cuenta por pagar actualizada por lo aceptado.')
                (messages.warning if (danadas or compra.estado != 'recibida') else messages.success)(
                    request, ' '.join(partes))
                return redirect('compras:detalle_compra', pk=compra.pk)
        else:
            messages.error(request, 'Revisa los errores antes de continuar.')
    else:
        from django.utils import timezone as _tz
        form = RecepcionForm(
            compra=compra,
            initial={
                'fecha_recepcion': _tz.localtime(_tz.now()).replace(second=0, microsecond=0),
                'modalidad_pago': compra.modalidad_pago or '',
            },
        )
        # Lo más común: llega todo lo pendiente → se precarga para confirmar
        filas = [{'d': d, 'aceptada': d.pendiente, 'danada': 0, 'motivo': ''} for d in detalles]

    return render(request, 'compras/recibir_compra.html', {
        'compra': compra,
        'form':   form,
        'filas':  filas,
        'primera_recepcion': form.primera,
    })


# ─────────────────────────────────────────────
# CERRAR CON FALTANTE / ANULAR ORDEN APROBADA
# ─────────────────────────────────────────────
@solo_admin
def cerrar_faltante(request, pk):
    compra = get_object_or_404(Compra, pk=pk, estado='parcial')
    if request.method == 'POST':
        form = MotivoForm(request.POST)
        if form.is_valid():
            try:
                services.cerrar_con_faltante(compra.pk, request.user, form.cleaned_data['motivo'])
            except ValidationError as exc:
                for msg in exc.messages:
                    messages.error(request, msg)
            else:
                compra.refresh_from_db()
                AuditoriaAccion.registrar(
                    usuario=request.user, accion='cerrar_compra_faltante',
                    descripcion=(f'Orden {compra.numero_referencia} cerrada con faltante de '
                                 f'{compra.unidades_pendientes} unidades. Motivo: {compra.motivo_cierre}'),
                    request=request, objeto_tipo='Compra', objeto_id=compra.pk,
                )
                messages.warning(
                    request,
                    f'Orden {compra.numero_referencia} cerrada con un faltante de '
                    f'{compra.unidades_pendientes} unidades. Solo se adeuda lo recibido '
                    f'(Bs. {compra.total_recibido:,.2f}).')
                return redirect('compras:detalle_compra', pk=compra.pk)
    else:
        form = MotivoForm()
    return render(request, 'compras/cerrar_faltante.html', {
        'compra': compra, 'form': form, 'modo': 'cerrar',
        'detalles': compra.detalles.select_related('producto'),
    })


@solo_admin
def anular_compra(request, pk):
    compra = get_object_or_404(Compra, pk=pk, estado='aprobada')
    if request.method == 'POST':
        form = MotivoForm(request.POST)
        if form.is_valid():
            try:
                services.anular_orden_aprobada(compra.pk, request.user, form.cleaned_data['motivo'])
            except ValidationError as exc:
                for msg in exc.messages:
                    messages.error(request, msg)
            else:
                compra.refresh_from_db()
                AuditoriaAccion.registrar(
                    usuario=request.user, accion='anular_compra',
                    descripcion=f'Orden {compra.numero_referencia} anulada (no entregada). Motivo: {compra.motivo_cierre}',
                    request=request, objeto_tipo='Compra', objeto_id=compra.pk,
                )
                messages.warning(request, f'Orden {compra.numero_referencia} anulada.')
                return redirect('compras:detalle_compra', pk=compra.pk)
    else:
        form = MotivoForm()
    return render(request, 'compras/cerrar_faltante.html', {
        'compra': compra, 'form': form, 'modo': 'anular',
        'detalles': compra.detalles.select_related('producto'),
    })


# ─────────────────────────────────────────────
# CANCELAR COMPRA (Órdenes Inactivas)
# ─────────────────────────────────────────────
@login_requerido
def cancelar_compra(request, pk):
    compra = get_object_or_404(Compra, pk=pk)

    if compra.estado not in ['pendiente']:
        messages.error(request, 'Solo se pueden cancelar órdenes pendientes.')
        return redirect('compras:detalle_compra', pk=pk)

    if not request.user.es_admin() and compra.creada_por != request.user:
        messages.error(request, 'No tienes permiso para cancelar esta orden.')
        return redirect('compras:lista_compras')

    if request.method == 'POST':
        compra.estado = 'cancelada'
        compra.save()
        
        AuditoriaAccion.registrar(
            usuario=request.user, accion='cancelar_compra',
            descripcion=f'Orden {compra.numero_referencia} cancelada.',
            request=request, objeto_tipo='Compra', objeto_id=compra.pk,
        )
        messages.warning(request, f'Orden {compra.numero_referencia} cancelada.')
        return redirect('compras:lista_compras')

    return render(request, 'compras/cancelar_compra.html', {'compra': compra})