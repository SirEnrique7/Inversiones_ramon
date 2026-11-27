# ══════════════════════════════════════════════════════════════
# ENGINE — Motor de tendencias y cálculos DSS
# Consumido por las vistas de reportes
# ══════════════════════════════════════════════════════════════

from django.db.models import Sum, Count, Q, F
from django.utils import timezone
from datetime import date, timedelta
from decimal import Decimal


# ─────────────────────────────────────────────
# 1. ALGORITMO DE VELOCIDAD DE VENTA
# Rango Corto (RC): últimos 7 días
# Rango Largo (RL): 21 días previos al RC
# Condición tendencia: vol_RC > promedio_semanal_RL * 1.20
#
# OPTIMIZADO: 3 queries totales en lugar de N*3
# (una por RC, una por RL, un bulk_update al final)
# ─────────────────────────────────────────────

def calcular_tendencias():
    """
    Recorre todos los productos activos, aplica el algoritmo
    de velocidad de venta y actualiza el campo en_tendencia.
    Retorna lista de dicts con métricas por producto.
    """
    from inventario.models import Producto
    from ventas.models import DetalleVenta

    hoy       = date.today()
    inicio_rc = hoy - timedelta(days=7)
    inicio_rl = hoy - timedelta(days=28)   # 21 días antes del inicio del RC
    fin_rl    = inicio_rc - timedelta(days=1)

    productos = list(
        Producto.objects.filter(activo=True)
        .select_related('categoria', 'proveedor')
    )

    if not productos:
        return []

    ids = [p.id for p in productos]

    # ── Una sola query para todos los volúmenes RC ──
    rc_rows = (
        DetalleVenta.objects.filter(
            producto_id__in=ids,
            venta__fecha__gte=inicio_rc,
            venta__estado__in=['procesada', 'a_credito', 'pagada']
        )
        .values('producto_id')
        .annotate(total=Sum('cantidad'))
    )
    rc_map = {r['producto_id']: r['total'] for r in rc_rows}

    # ── Una sola query para todos los volúmenes RL ──
    rl_rows = (
        DetalleVenta.objects.filter(
            producto_id__in=ids,
            venta__fecha__gte=inicio_rl,
            venta__fecha__lte=fin_rl,
            venta__estado__in=['procesada', 'a_credito', 'pagada']
        )
        .values('producto_id')
        .annotate(total=Sum('cantidad'))
    )
    rl_map = {r['producto_id']: r['total'] for r in rl_rows}

    # ── Calcular métricas y recolectar IDs a actualizar ──
    ids_tendencia_on  = []
    ids_tendencia_off = []
    resultados = []

    for producto in productos:
        vol_rc = rc_map.get(producto.id, 0)
        vol_rl = rl_map.get(producto.id, 0)

        promedio_semanal_rl = Decimal(str(vol_rl)) / Decimal('3')
        umbral              = promedio_semanal_rl * Decimal('1.20')
        en_tendencia        = bool(vol_rc > umbral and vol_rc > 0)

        if producto.en_tendencia != en_tendencia:
            if en_tendencia:
                ids_tendencia_on.append(producto.id)
            else:
                ids_tendencia_off.append(producto.id)

        # Proyección lineal para 2 semanas
        promedio_diario         = Decimal(str(vol_rc)) / Decimal('7')
        cantidad_sugerida_2sem  = max(
            int((promedio_diario * 14) - producto.stock_actual),
            producto.stock_minimo
        )

        resultados.append({
            'producto':              producto,
            'vol_rc':                vol_rc,
            'vol_rl':                vol_rl,
            'promedio_semanal_rl':   round(float(promedio_semanal_rl), 2),
            'umbral':                round(float(umbral), 2),
            'en_tendencia':          en_tendencia,
            'cantidad_sugerida_2sem': cantidad_sugerida_2sem,
        })

    # ── Bulk-update en 2 queries en lugar de N saves individuales ──
    if ids_tendencia_on:
        Producto.objects.filter(id__in=ids_tendencia_on).update(en_tendencia=True)
    if ids_tendencia_off:
        Producto.objects.filter(id__in=ids_tendencia_off).update(en_tendencia=False)

    return sorted(resultados, key=lambda x: x['vol_rc'], reverse=True)


# ─────────────────────────────────────────────
# 2. PANEL DE ABASTECIMIENTO CRÍTICO
# Productos en tendencia o bajo stock por proveedor
#
# OPTIMIZADO: 1 query batch para volúmenes de 7 días
# ─────────────────────────────────────────────

def panel_abastecimiento(proveedor_id=None):
    """
    Retorna productos que necesitan reposición urgente,
    agrupados por proveedor, con cantidad sugerida para 2 semanas.
    """
    from inventario.models import Producto
    from ventas.models import DetalleVenta

    hoy    = date.today()
    hace_7 = hoy - timedelta(days=7)

    qs = Producto.objects.filter(activo=True).select_related('proveedor', 'categoria')
    if proveedor_id:
        qs = qs.filter(proveedor_id=proveedor_id)

    # Pre-filtrar candidatos críticos en Python para reducir el batch posterior
    todos        = list(qs)
    criticos_raw = [
        p for p in todos
        if p.stock_actual <= p.stock_minimo or getattr(p, 'en_tendencia', False)
    ]

    if not criticos_raw:
        return []

    ids_criticos = [p.id for p in criticos_raw]

    # ── Una sola query para todos los volúmenes de 7 días ──
    vol_rows = (
        DetalleVenta.objects.filter(
            producto_id__in=ids_criticos,
            venta__fecha__gte=hace_7,
            venta__estado__in=['procesada', 'a_credito', 'pagada']
        )
        .values('producto_id')
        .annotate(t=Sum('cantidad'))
    )
    vol_map = {r['producto_id']: r['t'] for r in vol_rows}

    criticos = []
    for p in criticos_raw:
        bajo_stock   = p.stock_actual <= p.stock_minimo
        en_tendencia = getattr(p, 'en_tendencia', False)
        vol_7d       = vol_map.get(p.id, 0)

        prom_diario = Decimal(str(vol_7d)) / Decimal('7')
        sugerido    = max(int(prom_diario * 14) - p.stock_actual, p.stock_minimo)

        criticos.append({
            'producto':     p,
            'bajo_stock':   bajo_stock,
            'en_tendencia': en_tendencia,
            'vol_7d':       vol_7d,
            'sugerido':     sugerido,
        })

    return sorted(criticos, key=lambda x: (not x['en_tendencia'], x['producto'].stock_actual))


# ─────────────────────────────────────────────
# 3. REPORTE DE VENTAS POR PERÍODO
# ─────────────────────────────────────────────

def reporte_ventas(fecha_inicio, fecha_fin, q=None):
    from ventas.models import Venta, DetalleVenta
    from django.db.models import Q as DQ

    ventas = Venta.objects.filter(
        fecha__gte=fecha_inicio,
        fecha__lte=fecha_fin,
        estado__in=['procesada', 'a_credito', 'pagada']
    )

    if q:
        ventas = ventas.filter(
            DQ(numero_factura__icontains=q)     |
            DQ(cliente__nombre__icontains=q)     |
            DQ(cliente__apellido__icontains=q)   |
            DQ(cliente__cedula_rif__icontains=q)
        )

    totales = ventas.aggregate(
        total_bs  = Sum('total_bs'),
        total_usd = Sum('total_usd'),
        cantidad  = Count('id'),
    )

    # Ventas por día — CORRECCIÓN: 'fecha' es DateField (no DateTimeField),
    # TruncDate no aplica y falla con USE_TZ=True en algunos backends.
    por_dia = list(
        ventas
        .values('fecha')
        .annotate(total=Sum('total_bs'), cantidad=Count('id'))
        .order_by('fecha')
    )

    # Top productos — FIX: filtra por venta__in=ventas para respetar el filtro q
    top_productos = list(
        DetalleVenta.objects
        .filter(venta__in=ventas)
        .values('producto__nombre', 'producto__codigo')
        .annotate(
            unidades = Sum('cantidad'),
            ingresos = Sum('subtotal'),
        )
        .order_by('-unidades')[:10]
    )

    # Por método de pago
    por_metodo = list(
        ventas
        .values('metodo_pago')
        .annotate(total=Sum('total_bs'), cantidad=Count('id'))
        .order_by('-total')
    )

    return {
        'totales':       totales,
        'por_dia':       por_dia,
        'top_productos': top_productos,
        'por_metodo':    por_metodo,
        'fecha_inicio':  fecha_inicio,
        'fecha_fin':     fecha_fin,
        'q':             q or '',
    }


# ─────────────────────────────────────────────
# 4. REPORTE DE COMPRAS POR PERÍODO
# ─────────────────────────────────────────────

def reporte_compras(fecha_inicio, fecha_fin, proveedor_id=None):
    from compras.models import Compra

    compras = Compra.objects.filter(
        fecha_creacion__date__gte=fecha_inicio,
        fecha_creacion__date__lte=fecha_fin,
        # 'parcial' también cuenta: ya ingresó mercancía y ya hay deuda por lo recibido
        estado__in=['recibida', 'parcial']
    ).select_related('proveedor')

    if proveedor_id:
        compras = compras.filter(proveedor_id=proveedor_id)

    # Se suma lo REALMENTE RECIBIDO (total_recibido), no lo pedido: si de 20
    # unidades llegaron 10, solo esas 10 son gasto real.
    totales = compras.aggregate(
        total_bs = Sum('total_recibido'),
        cantidad = Count('id'),
    )

    por_proveedor = list(
        compras
        .values('proveedor__nombre')
        .annotate(total=Sum('total_recibido'), cantidad=Count('id'))
        .order_by('-total')
    )

    pendientes_pago = (
        compras.filter(modalidad_pago='credito', pagado=False)
        .aggregate(deuda=Sum('total_recibido'))['deuda']
        or Decimal('0')
    )

    return {
        'totales':          totales,
        'por_proveedor':    por_proveedor,
        'pendientes_pago':  pendientes_pago,
        'fecha_inicio':     fecha_inicio,
        'fecha_fin':        fecha_fin,
        'proveedor_id':     proveedor_id or '',
    }


# ─────────────────────────────────────────────
# 5. REPORTE DE INVENTARIO
#
# OPTIMIZADO: cantidad_sugerida se calcula en batch
# (una sola query para todos los productos con bajo stock)
# El template recibe bajo_stock como lista de dicts:
#   {'producto': Producto, 'cantidad_sugerida': int}
# ─────────────────────────────────────────────

def reporte_inventario():
    from inventario.models import Producto
    from ventas.models import DetalleVenta
    from django.db.models import F, ExpressionWrapper, DecimalField

    productos = Producto.objects.filter(activo=True).select_related('categoria', 'proveedor')

    # Valoración patrimonial (stock * precio_compra)
    valorizacion = (
        productos
        .annotate(
            valor=ExpressionWrapper(
                F('stock_actual') * F('precio_compra'),
                output_field=DecimalField()
            )
        )
        .aggregate(total=Sum('valor'))['total'] or Decimal('0')
    )

    # Evaluación única del queryset; Django lo cachea internamente
    bajo_stock_prods = [p for p in productos if p.stock_bajo]
    en_tendencia     = [p for p in productos if getattr(p, 'en_tendencia', False)]

    # ── Batch: ventas últimos 7 días para todos los productos con bajo stock ──
    ventas_map = {}
    if bajo_stock_prods:
        ids_bajo = [p.id for p in bajo_stock_prods]
        hace_7   = date.today() - timedelta(days=7)
        rows = (
            DetalleVenta.objects.filter(
                producto_id__in=ids_bajo,
                venta__fecha__gte=hace_7,
                venta__estado__in=['procesada', 'a_credito', 'pagada']
            )
            .values('producto_id')
            .annotate(total=Sum('cantidad'))
        )
        ventas_map = {r['producto_id']: r['total'] for r in rows}

    # Construir lista enriquecida para el template
    bajo_stock = []
    for p in bajo_stock_prods:
        vendido         = ventas_map.get(p.id, 0)
        promedio_diario = vendido / 7
        necesario       = (promedio_diario * p.dias_cobertura_efectivo) - p.stock_actual
        bajo_stock.append({
            'producto':         p,
            'cantidad_sugerida': max(int(necesario), p.stock_minimo),
        })

    por_categoria = list(
        productos
        .values('categoria__nombre')
        .annotate(cantidad=Count('id'), stock_total=Sum('stock_actual'))
        .order_by('-stock_total')
    )

    return {
        'productos':       productos,
        'valorizacion':    valorizacion,
        'bajo_stock':      bajo_stock,      # lista de dicts {producto, cantidad_sugerida}
        'en_tendencia':    en_tendencia,
        'por_categoria':   por_categoria,
        'total_productos': productos.count(),
    }


# ══════════════════════════════════════════════
# REPORTE DE MARGEN DE GANANCIA
# ══════════════════════════════════════════════

def reporte_margen(inicio, fin):
    """
    Calcula el margen de ganancia por producto para el período dado.

    Para cada producto vendido en el rango:
      - Ingresos:  SUM(DetalleVenta.precio_unitario × cantidad)  — precio real al que se vendió
      - Costos:    SUM(DetalleCompra.precio_unitario × cant_recibida) más reciente antes del período
                   Si no hay compra registrada, usa precio_compra del modelo Producto como fallback.
      - Margen Bs: ingresos - (costo_unitario × unidades_vendidas)
      - Margen %:  (margen_bs / ingresos) × 100

    Retorna un dict con:
      - productos:         lista de dicts por producto ordenados por margen % desc
      - totales:           dict con ingresos_total, costo_total, margen_total, margen_pct_total
      - inicio / fin:      fechas del rango
      - sin_costo:         lista de productos sin precio de compra registrado (alerta)
    """
    from ventas.models import DetalleVenta
    from compras.models import DetalleCompra
    from inventario.models import Producto
    from django.db.models import Sum, F, ExpressionWrapper, DecimalField
    from decimal import Decimal, ROUND_HALF_UP

    # ── 1. Ventas del período, agrupadas por producto ──────────────────────
    ventas_qs = (
        DetalleVenta.objects
        .filter(
            venta__fecha__range=[inicio, fin],
            venta__estado__in=['procesada', 'a_credito', 'pagada'],
        )
        .values('producto_id', 'producto__nombre', 'producto__codigo')
        .annotate(
            unidades_vendidas = Sum('cantidad'),
            ingresos_bs       = Sum(
                ExpressionWrapper(
                    F('precio_unitario') * F('cantidad'),
                    output_field=DecimalField(max_digits=16, decimal_places=2)
                )
            ),
        )
        .order_by('-ingresos_bs')
    )

    # ── 2. Obtener costo_unitario para cada producto ────────────────────────
    # Usamos la última compra recibida con precio registrado.
    # Si no existe, hacemos fallback al precio_compra del modelo Producto.
    producto_ids = [r['producto_id'] for r in ventas_qs]

    # Última compra recibida por producto (precio al que se pagó)
    ultimo_costo_qs = (
        DetalleCompra.objects
        .filter(
            producto_id__in=producto_ids,
            compra__estado__in=['recibida', 'parcial'],
            cantidad_recibida__gt=0,
            compra__fecha_recepcion__date__lte=fin,
        )
        .values('producto_id')
        .annotate(ultimo_precio=Sum('precio_unitario'))  # usamos la última fila
    )
    # Construimos un dict producto_id → precio_compra de la BD de compras
    # (reemplazamos con el precio más reciente via subquery manual)
    from django.db.models import Max
    subq = (
        DetalleCompra.objects
        .filter(
            producto_id__in=producto_ids,
            compra__estado__in=['recibida', 'parcial'],
            cantidad_recibida__gt=0,
            compra__fecha_recepcion__date__lte=fin,
        )
        .values('producto_id')
        .annotate(max_id=Max('id'))
    )
    max_ids = {r['producto_id']: r['max_id'] for r in subq}
    costos_dc = {}
    if max_ids:
        for dc in DetalleCompra.objects.filter(pk__in=max_ids.values()):
            costos_dc[dc.producto_id] = dc.precio_unitario

    # Precios de compra del modelo Producto como fallback
    fallback_precios = {
        p.pk: p.precio_compra
        for p in Producto.objects.filter(pk__in=producto_ids)
    }

    # ── 3. Construir lista de resultados ────────────────────────────────────
    filas      = []
    sin_costo  = []
    tot_ingr   = Decimal('0.00')
    tot_costo  = Decimal('0.00')
    tot_margen = Decimal('0.00')

    for row in ventas_qs:
        pid           = row['producto_id']
        unidades      = row['unidades_vendidas'] or 0
        ingresos      = (row['ingresos_bs'] or Decimal('0.00')).quantize(Decimal('0.01'))
        costo_unit    = costos_dc.get(pid) or fallback_precios.get(pid) or Decimal('0.00')
        costo_total_p = (costo_unit * unidades).quantize(Decimal('0.01'))
        margen_bs     = (ingresos - costo_total_p).quantize(Decimal('0.01'))

        if ingresos > 0:
            margen_pct = (margen_bs / ingresos * 100).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
        else:
            margen_pct = Decimal('0.00')

        if costo_unit == Decimal('0.00'):
            sin_costo.append(row['producto__nombre'])

        filas.append({
            'codigo':        row['producto__codigo'] or '—',
            'nombre':        row['producto__nombre'],
            'unidades':      unidades,
            'ingresos_bs':   ingresos,
            'costo_unit':    costo_unit,
            'costo_total':   costo_total_p,
            'margen_bs':     margen_bs,
            'margen_pct':    margen_pct,
            'fuente_costo':  'compra' if pid in costos_dc else 'catalogo',
        })

        tot_ingr   += ingresos
        tot_costo  += costo_total_p
        tot_margen += margen_bs

    # Ordenar por margen % descendente
    filas.sort(key=lambda x: x['margen_pct'], reverse=True)

    tot_margen_pct = (
        (tot_margen / tot_ingr * 100).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
        if tot_ingr > 0 else Decimal('0.00')
    )

    return {
        'productos':   filas,
        'totales': {
            'ingresos':   tot_ingr,
            'costo':      tot_costo,
            'margen_bs':  tot_margen,
            'margen_pct': tot_margen_pct,
        },
        'inicio':    inicio,
        'fin':       fin,
        'sin_costo': sin_costo,
    }


# ══════════════════════════════════════════════
# MERMAS Y AJUSTES DE INVENTARIO
# ══════════════════════════════════════════════

def reporte_ajustes(inicio, fin):
    """
    Pérdidas y correcciones de inventario del período (solo ajustes APROBADOS),
    valorizadas al costo, más la mercancía dañada al recibir (reclamable).
    """
    from django.db.models import DecimalField, ExpressionWrapper
    from inventario.models import AjusteInventario
    from compras.models import DetalleRecepcion, Compra

    valor = ExpressionWrapper(F('cantidad') * F('costo_unitario'),
                              output_field=DecimalField(max_digits=16, decimal_places=2))
    cero = Decimal('0.00')

    qs = AjusteInventario.objects.filter(
        estado='aprobado', fecha_resolucion__date__range=[inicio, fin])

    por_motivo = []
    for fila in (qs.values('motivo', 'sentido')
                   .annotate(n=Count('id'), unidades=Sum('cantidad'), valor=Sum(valor))
                   .order_by('-valor')):
        por_motivo.append({
            'motivo': AjusteInventario.MOTIVOS[fila['motivo']][0],
            'sentido': fila['sentido'], 'n': fila['n'],
            'unidades': fila['unidades'], 'valor': fila['valor'] or cero,
        })

    top_productos = list(
        qs.filter(sentido='salida')
          .values('producto__nombre', 'producto__codigo')
          .annotate(unidades=Sum('cantidad'), valor=Sum(valor))
          .order_by('-valor')[:10]
    )

    perdidas = qs.filter(sentido='salida').aggregate(v=Sum(valor), u=Sum('cantidad'))
    sobrantes = qs.filter(sentido='entrada').aggregate(v=Sum(valor), u=Sum('cantidad'))

    danado_recepcion = list(
        DetalleRecepcion.objects.filter(
            cantidad_danada__gt=0,
            recepcion__fecha_recepcion__date__range=[inicio, fin])
        .values('recepcion__compra__proveedor__nombre')
        .annotate(unidades=Sum('cantidad_danada'),
                  valor=Sum(ExpressionWrapper(
                      F('cantidad_danada') * F('detalle_compra__precio_unitario'),
                      output_field=DecimalField(max_digits=16, decimal_places=2))))
        .order_by('-valor')
    )

    faltantes = Compra.objects.filter(
        cerrada_con_faltante=True, fecha_cierre__date__range=[inicio, fin]).count()

    return {
        'inicio': inicio, 'fin': fin,
        'por_motivo': por_motivo, 'top_productos': top_productos,
        'totales': {
            'perdidas_valor': perdidas['v'] or cero, 'perdidas_unidades': perdidas['u'] or 0,
            'sobrantes_valor': sobrantes['v'] or cero, 'sobrantes_unidades': sobrantes['u'] or 0,
            'neto': (sobrantes['v'] or cero) - (perdidas['v'] or cero),
            'n_ajustes': qs.count(),
            'pendientes': AjusteInventario.objects.filter(estado='pendiente').count(),
        },
        'danado_recepcion': danado_recepcion,
        'danado_total': sum((x['valor'] or cero for x in danado_recepcion), cero),
        'ordenes_con_faltante': faltantes,
    }


# ══════════════════════════════════════════════
# CUMPLIMIENTO DE PROVEEDORES
# ══════════════════════════════════════════════

def reporte_proveedores(inicio, fin):
    """
    Por proveedor: qué porcentaje de lo pedido realmente entregó, cuánto llegó
    dañado y cuánto sigue pendiente. Mide el cumplimiento de cada proveedor.
    """
    from django.db.models import DecimalField, ExpressionWrapper
    from compras.models import DetalleCompra, Compra

    cero = Decimal('0.00')
    filas = (
        DetalleCompra.objects.filter(
            compra__estado__in=['parcial', 'recibida'],
            compra__fecha_creacion__date__range=[inicio, fin])
        .values('compra__proveedor__nombre')
        .annotate(
            ordenes=Count('compra', distinct=True),
            pedidas=Sum('cantidad_pedida'),
            recibidas=Sum('cantidad_recibida'),
            danadas=Sum('cantidad_danada'),
            valor_danado=Sum(ExpressionWrapper(
                F('cantidad_danada') * F('precio_unitario'),
                output_field=DecimalField(max_digits=16, decimal_places=2))),
        )
        .order_by('compra__proveedor__nombre')
    )
    abiertas = dict(
        Compra.objects.filter(estado='parcial', fecha_creacion__date__range=[inicio, fin])
        .values_list('proveedor__nombre').annotate(n=Count('id'))
    )
    cerradas = dict(
        Compra.objects.filter(cerrada_con_faltante=True, fecha_creacion__date__range=[inicio, fin])
        .values_list('proveedor__nombre').annotate(n=Count('id'))
    )

    resultado = []
    for f in filas:
        nombre = f['compra__proveedor__nombre']
        pedidas, recibidas, danadas = f['pedidas'] or 0, f['recibidas'] or 0, f['danadas'] or 0
        cumplimiento = round(recibidas * 100 / pedidas, 1) if pedidas else 0
        llegado = recibidas + danadas
        pct_danado = round(danadas * 100 / llegado, 1) if llegado else 0
        resultado.append({
            'proveedor': nombre, 'ordenes': f['ordenes'],
            'pedidas': pedidas, 'recibidas': recibidas, 'danadas': danadas,
            'pendientes': max(pedidas - recibidas, 0),
            'cumplimiento': cumplimiento, 'pct_danado': pct_danado,
            'valor_danado': f['valor_danado'] or cero,
            'abiertas': abiertas.get(nombre, 0), 'con_faltante': cerradas.get(nombre, 0),
        })
    resultado.sort(key=lambda x: x['cumplimiento'])        # el menos cumplidor primero
    return {'inicio': inicio, 'fin': fin, 'proveedores': resultado}
