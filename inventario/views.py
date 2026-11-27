from django.shortcuts import render, redirect, get_object_or_404
from django.contrib import messages
from django.utils import timezone
from django.db import transaction
from django.db.models import Q, F

from inventario.models import (
    Producto, Categoria, Proveedor,
    SolicitudInventario, MovimientoInventario
)
from .forms import (
    ProductoForm, CategoriaForm, ProveedorForm,
    SolicitudInventarioForm, ResponderSolicitudForm
)
from inventario.decorators import solo_admin, login_requerido
from core.models import AuditoriaAccion


# ─────────────────────────────────────────────
# DASHBOARD
# ─────────────────────────────────────────────

@login_requerido
def dashboard(request):
    productos_bajo_stock = Producto.objects.filter(
        activo=True, stock_actual__lte=F('stock_minimo')
    ).order_by('stock_actual')

    solicitudes_pendientes = SolicitudInventario.objects.filter(
        estado='pendiente'
    ).count() if request.user.es_admin() else SolicitudInventario.objects.filter(
        estado='pendiente', empleado=request.user
    ).count()

    total_productos = Producto.objects.filter(activo=True).count()

    context = {
        'productos_bajo_stock':    productos_bajo_stock,
        'solicitudes_pendientes':  solicitudes_pendientes,
        'total_productos':         total_productos,
    }
    return render(request, 'inventario/dashboard.html', context)


# ─────────────────────────────────────────────
# PRODUCTOS
# ─────────────────────────────────────────────

@login_requerido
def lista_productos(request):
    from django.core.paginator import Paginator

    query      = request.GET.get('q', '')
    categoria  = request.GET.get('categoria', '')
    solo_bajos = request.GET.get('bajo_stock', '')

    qs = Producto.objects.filter(activo=True).select_related('categoria', 'proveedor')

    if query:
        qs = qs.filter(
            Q(nombre__icontains=query) | Q(codigo__icontains=query)
        )
    if categoria:
        qs = qs.filter(categoria_id=categoria)
    if solo_bajos:
        qs = qs.filter(stock_actual__lte=F('stock_minimo'))

    qs = qs.order_by('nombre')

    # ── Exportar Excel ──────────────────────────────────────────
    if request.GET.get('export') == 'csv':
        from core.excel_export import (
            ExcelExporter, nueva_respuesta_excel,
            COLOR_NEGATIVO, COLOR_POSITIVO, COLOR_NEUTRO,
        )
        from inventario.models import MovimientoInventario

        response = nueva_respuesta_excel('inventario.xlsx')

        filtro_parts = []
        if query:
            filtro_parts.append(f'Búsqueda: "{query}"')
        if categoria:
            from inventario.models import Categoria as Cat
            cat_obj = Cat.objects.filter(pk=categoria).first()
            filtro_parts.append(f'Categoría: {cat_obj.nombre if cat_obj else categoria}')
        if solo_bajos:
            filtro_parts.append('Solo stock bajo mínimo')
        filtro_label = '  |  '.join(filtro_parts) if filtro_parts else f'Total productos: {qs.count()}'

        exp = ExcelExporter('Reporte de Inventario', 'Inversiones Ramón')

        # ── Hoja 1: Productos ──────────────────────────────────
        HEADERS_PROD = [
            'Código', 'Nombre', 'Categoría', 'Proveedor',
            'Precio Compra Bs.', 'Precio Venta Bs.', 'Margen %',
            'Stock Actual', 'Stock Mínimo', 'Cobertura (días)', 'Estado',
        ]
        COL_WIDTHS_PROD = [12, 30, 18, 22, 17, 17, 12, 13, 13, 16, 10]
        ws1 = exp.crear_hoja(
            'Productos', headers=HEADERS_PROD, col_widths=COL_WIDTHS_PROD,
            subtitulo=filtro_label,
        )
        fila = 5
        for p in qs:
            precio_c = float(p.precio_compra) if p.precio_compra else 0
            precio_v = float(p.precio_venta)  if p.precio_venta  else 0
            margen   = round(((precio_v - precio_c) / precio_v * 100), 1) if precio_v else 0
            estado_stock = 'Bajo mínimo' if p.stock_bajo else 'Normal'
            exp.escribir_fila_datos(ws1, fila, [
                p.codigo or '',
                p.nombre,
                p.categoria.nombre if p.categoria else '',
                p.proveedor.nombre if p.proveedor else '',
                precio_c,
                precio_v,
                margen,
                p.stock_actual,
                p.stock_minimo,
                p.dias_cobertura_efectivo,
                estado_stock,
            ], formato_moneda=[4, 5],
               color_condicional={10: ('Bajo mínimo', COLOR_NEGATIVO, COLOR_POSITIVO)})
            fila += 1

        # Totales hoja 1
        from django.db.models import Sum as DSum
        agg = qs.aggregate(s_act=DSum('stock_actual'), s_min=DSum('stock_minimo'))
        exp.escribir_fila_totales(ws1, fila, [
            f'TOTAL — {qs.count()} producto(s)',
            '', '', '', '', '', '',
            float(agg['s_act'] or 0), float(agg['s_min'] or 0), '', '',
        ], label_col=0)

        # ── Hoja 2: Productos bajo stock mínimo ───────────────
        bajos = Producto.objects.filter(activo=True, stock_actual__lte=F('stock_minimo')).select_related('categoria', 'proveedor').order_by('stock_actual')
        if bajos.exists():
            HEADERS_BAJOS = ['Código', 'Nombre', 'Categoría', 'Proveedor',
                             'Stock Actual', 'Stock Mínimo', 'Déficit', 'Pedido Sugerido']
            ws2 = exp.crear_hoja('Críticos (Stock Bajo)', headers=HEADERS_BAJOS,
                                  col_widths=[12, 30, 18, 22, 13, 13, 10, 16],
                                  subtitulo=f'{bajos.count()} producto(s) por debajo del mínimo')
            fila2 = 5
            for p in bajos:
                deficit = p.stock_minimo - p.stock_actual
                exp.escribir_fila_datos(ws2, fila2, [
                    p.codigo or '', p.nombre,
                    p.categoria.nombre if p.categoria else '',
                    p.proveedor.nombre if p.proveedor else '',
                    p.stock_actual, p.stock_minimo, deficit,
                    p.cantidad_sugerida_pedido,
                ], color_condicional={6: (deficit, COLOR_NEGATIVO, COLOR_NEUTRO)})
                fila2 += 1

        # ── Hoja 3: Historial de precios ──────────────────────
        from inventario.models import HistorialPrecio
        hist_qs = HistorialPrecio.objects.select_related('producto', 'cambiado_por').order_by('-fecha')[:500]
        if hist_qs.exists():
            HEADERS_HIST = ['Fecha', 'Producto', 'Tipo', 'Precio Anterior', 'Precio Nuevo', 'Variación', 'Usuario']
            ws3 = exp.crear_hoja('Historial de Precios', headers=HEADERS_HIST,
                                  col_widths=[16, 30, 14, 16, 16, 14, 22],
                                  subtitulo='Últimos 500 cambios de precio')
            fila3 = 5
            for h in hist_qs:
                ant = float(h.precio_anterior)
                nvo = float(h.precio_nuevo)
                variacion = round(((nvo - ant) / ant * 100), 1) if ant else 0
                exp.escribir_fila_datos(ws3, fila3, [
                    h.fecha.strftime('%d/%m/%Y %H:%M'),
                    h.producto.nombre,
                    h.get_tipo_display(),
                    ant, nvo,
                    f'{variacion:+.1f}%',
                    h.cambiado_por.get_nombre_completo() if h.cambiado_por else 'Sistema',
                ], formato_moneda=[3, 4])
                fila3 += 1

        exp.guardar_en_response(response)
        return response

    categorias = Categoria.objects.all()

    # ── Paginación ──
    params = request.GET.copy()
    params.pop('page', None)
    params.pop('export', None)
    filter_params = params.urlencode()

    paginator = Paginator(qs, 25)
    page_obj  = paginator.get_page(request.GET.get('page'))

    return render(request, 'inventario/lista_productos.html', {
        'productos':     page_obj,
        'page_obj':      page_obj,
        'filter_params': filter_params,
        'categorias':    categorias,
        'query':         query,
    })


@login_requerido
def detalle_producto(request, pk):
    producto    = get_object_or_404(Producto, pk=pk)
    movimientos = MovimientoInventario.objects.filter(
        producto=producto
    ).order_by('-fecha')[:20]

    return render(request, 'inventario/detalle_producto.html', {
        'producto':    producto,
        'movimientos': movimientos,
    })


@solo_admin
def crear_producto(request):
    if request.method == 'POST':
        form = ProductoForm(request.POST)
        if form.is_valid():
            producto = form.save()
            # Registrar movimiento inicial si hay stock
            if producto.stock_actual > 0:
                MovimientoInventario.objects.create(
                    producto=producto,
                    tipo='entrada',
                    cantidad=producto.stock_actual,
                    motivo='Stock inicial al crear el producto',
                    usuario=request.user,
                    stock_anterior=0,
                    stock_resultante=producto.stock_actual,
                    referencia='INICIAL',
                    costo_unitario=producto.precio_compra,
                )
            AuditoriaAccion.registrar(
                usuario=request.user, accion='crear_producto',
                descripcion=f'Producto creado: {producto.nombre} (código: {producto.codigo})',
                request=request, objeto_tipo='Producto', objeto_id=producto.pk,
            )
            messages.success(request, f'Producto "{producto.nombre}" creado correctamente.')
            return redirect('inventario:lista_productos')
    else:
        form = ProductoForm()

    return render(request, 'inventario/form_producto.html', {
        'form':   form,
        'titulo': 'Nuevo producto',
        'accion': 'Crear',
    })


@solo_admin
def editar_producto(request, pk):
    producto = get_object_or_404(Producto, pk=pk)

    if request.method == 'POST':
        form = ProductoForm(request.POST, instance=producto)
        if form.is_valid():
            # commit=False para poder pasar usuario a save() y registrar historial de precios.
            # El STOCK no se modifica aquí (campo bloqueado): toda corrección de stock
            # debe pasar por un Ajuste de inventario (motivo + aprobación + kardex).
            producto = form.save(commit=False)
            producto.save(usuario=request.user)
            AuditoriaAccion.registrar(
                usuario=request.user, accion='editar_producto',
                descripcion=f'Producto editado: {producto.nombre} (código: {producto.codigo})',
                request=request, objeto_tipo='Producto', objeto_id=producto.pk,
            )
            messages.success(request, f'Producto "{producto.nombre}" actualizado.')
            return redirect('inventario:detalle_producto', pk=producto.pk)
    else:
        form = ProductoForm(instance=producto)

    return render(request, 'inventario/form_producto.html', {
        'form':     form,
        'titulo':   f'Editar: {producto.nombre}',
        'accion':   'Guardar cambios',
        'producto': producto,
    })


@solo_admin
def desactivar_producto(request, pk):
    producto = get_object_or_404(Producto, pk=pk, activo=True)

    if request.method == 'POST':
        confirmar_stock = request.POST.get('confirmar_stock', '')
        # Si tiene stock y no confirmó explícitamente, no se desactiva
        if producto.stock_actual > 0 and confirmar_stock != 'si':
            messages.warning(
                request,
                f'El producto "{producto.nombre}" tiene {producto.stock_actual} unidades en inventario. '
                'Confirme que desea desactivarlo marcando la casilla de verificación.'
            )
            return render(request, 'inventario/confirmar_desactivar.html', {
                'producto': producto,
                'con_stock': True,
            })
        producto.activo = False
        producto.save(update_fields=['activo'])
        messages.warning(request, f'Producto "{producto.nombre}" desactivado.')
        return redirect('inventario:lista_productos')

    # GET → mostrar confirmación antes de ejecutar
    return render(request, 'inventario/confirmar_desactivar.html', {
        'producto': producto,
        'con_stock': producto.stock_actual > 0,
    })


# ─────────────────────────────────────────────
# CATEGORÍAS
# ─────────────────────────────────────────────

@solo_admin
def lista_categorias(request):
    categorias = Categoria.objects.all().order_by('nombre')
    return render(request, 'inventario/lista_categorias.html', {'categorias': categorias})


@solo_admin
def crear_categoria(request):
    if request.method == 'POST':
        form = CategoriaForm(request.POST)
        if form.is_valid():
            form.save()
            messages.success(request, 'Categoría creada.')
            return redirect('inventario:lista_categorias')
    else:
        form = CategoriaForm()
    return render(request, 'inventario/form_categoria.html', {'form': form, 'titulo': 'Nueva categoría'})


@solo_admin
def editar_categoria(request, pk):
    categoria = get_object_or_404(Categoria, pk=pk)
    if request.method == 'POST':
        form = CategoriaForm(request.POST, instance=categoria)
        if form.is_valid():
            form.save()
            messages.success(request, 'Categoría actualizada.')
            return redirect('inventario:lista_categorias')
    else:
        form = CategoriaForm(instance=categoria)
    return render(request, 'inventario/form_categoria.html', {
        'form': form, 'titulo': f'Editar: {categoria.nombre}'
    })


# ─────────────────────────────────────────────
# PROVEEDORES
# ─────────────────────────────────────────────

@solo_admin
def lista_proveedores(request):
    proveedores = Proveedor.objects.all().order_by('nombre')
    return render(request, 'inventario/lista_proveedores.html', {'proveedores': proveedores})


@solo_admin
def crear_proveedor(request):
    if request.method == 'POST':
        form = ProveedorForm(request.POST)
        if form.is_valid():
            form.save()
            messages.success(request, 'Proveedor registrado.')
            return redirect('inventario:lista_proveedores')
    else:
        form = ProveedorForm()
    return render(request, 'inventario/form_proveedor.html', {'form': form, 'titulo': 'Nuevo proveedor'})


@solo_admin
def editar_proveedor(request, pk):
    proveedor = get_object_or_404(Proveedor, pk=pk)
    if request.method == 'POST':
        form = ProveedorForm(request.POST, instance=proveedor)
        if form.is_valid():
            form.save()
            messages.success(request, 'Proveedor actualizado.')
            return redirect('inventario:lista_proveedores')
    else:
        form = ProveedorForm(instance=proveedor)
    return render(request, 'inventario/form_proveedor.html', {
        'form': form, 'titulo': f'Editar: {proveedor.nombre}'
    })


# ─────────────────────────────────────────────
# SOLICITUDES DE INVENTARIO
# ─────────────────────────────────────────────

@login_requerido
def lista_solicitudes(request):
    from django.core.paginator import Paginator

    if request.user.es_admin():
        qs = SolicitudInventario.objects.all().select_related(
            'empleado', 'producto', 'admin'
        ).order_by('-fecha_solicitud')
    else:
        qs = SolicitudInventario.objects.filter(
            empleado=request.user
        ).select_related('producto', 'admin').order_by('-fecha_solicitud')

    params = request.GET.copy()
    params.pop('page', None)
    filter_params = params.urlencode()

    paginator = Paginator(qs, 20)
    page_obj  = paginator.get_page(request.GET.get('page'))

    return render(request, 'inventario/lista_solicitudes.html', {
        'solicitudes':   page_obj,
        'page_obj':      page_obj,
        'filter_params': filter_params,
    })


@login_requerido
def crear_solicitud(request):
    if request.user.es_admin():
        messages.info(request, 'El admin gestiona directamente el inventario.')
        return redirect('inventario:lista_productos')

    sugerencia = None   # Inicializar siempre; evita NameError y el antipatrón 'in locals()'

    if request.method == 'POST':
        form = SolicitudInventarioForm(request.POST)
        if form.is_valid():
            solicitud = form.save(commit=False)
            solicitud.empleado = request.user
            solicitud.save()
            messages.success(request, 'Solicitud enviada al administrador.')
            return redirect('inventario:lista_solicitudes')
    else:
        # Pre-seleccionar producto si viene por URL
        producto_id = request.GET.get('producto')

        # En PostgreSQL un pk no numérico lanza ValueError/DataError antes de
        # llegar a DoesNotExist. Validamos antes de tocar el ORM.
        if producto_id and not producto_id.isdigit():
            producto_id = None

        form = SolicitudInventarioForm(initial={'producto': producto_id} if producto_id else {})

        if producto_id:
            try:
                p = Producto.objects.get(pk=producto_id, activo=True)
                sugerencia = p.cantidad_sugerida_pedido
            except Producto.DoesNotExist:
                pass

    return render(request, 'inventario/form_solicitud.html', {
        'form':      form,
        'sugerencia': sugerencia,
    })


@solo_admin
def responder_solicitud(request, pk):
    solicitud = get_object_or_404(SolicitudInventario, pk=pk, estado='pendiente')

    if request.method == 'POST':
        form = ResponderSolicitudForm(request.POST)
        if form.is_valid():
            decision    = form.cleaned_data['decision']
            observacion = form.cleaned_data['observacion']

            with transaction.atomic():
                solicitud.estado          = decision
                solicitud.admin           = request.user
                solicitud.observacion     = observacion
                solicitud.fecha_respuesta = timezone.now()
                solicitud.save()

                # Si se aprueba: actualizar stock dentro de la misma transacción
                # con lock para evitar condición de carrera
                if decision == 'aprobada':
                    producto = (
                        Producto.objects
                        .select_for_update()
                        .get(pk=solicitud.producto_id)
                    )
                    producto.stock_actual += solicitud.cantidad_solicitada
                    producto.save(update_fields=['stock_actual'])

                    MovimientoInventario.objects.create(
                        producto=producto,
                        tipo='entrada',
                        cantidad=solicitud.cantidad_solicitada,
                        motivo=f'Solicitud #{solicitud.id} aprobada por {request.user.username}',
                        usuario=request.user,
                        stock_anterior=producto.stock_actual - solicitud.cantidad_solicitada,
                        stock_resultante=producto.stock_actual,
                        referencia=f'SOL-{solicitud.id}',
                    )
                    messages.success(request, f'Solicitud aprobada. Stock de "{producto.nombre}" actualizado.')
                else:
                    messages.warning(request, 'Solicitud rechazada.')

            return redirect('inventario:lista_solicitudes')
    else:
        form = ResponderSolicitudForm()

    return render(request, 'inventario/responder_solicitud.html', {
        'solicitud': solicitud,
        'form':      form,
    })
