from decimal import Decimal
from django.db import models

class Categoria(models.Model):
    nombre              = models.CharField(max_length=100)
    descripcion         = models.TextField(blank=True)
    # ── Días de cobertura por defecto para productos de esta categoría ──
    # Si el producto no tiene valor propio, hereda éste. Si la categoría
    # tampoco lo tiene, el sistema usa el fallback global de 7 días.
    dias_cobertura_default = models.PositiveSmallIntegerField(
        null=True, blank=True, default=None,
        verbose_name='Días de cobertura predeterminados',
        help_text='Si se define aquí, los productos de la categoría sin valor '
                  'propio heredarán este número de días para calcular el pedido sugerido.'
    )

    def __str__(self):
        return self.nombre

    class Meta:
        verbose_name_plural = "Categorías"


class Proveedor(models.Model):
    DIA_CHOICES = [
        ('lunes',     'Lunes'),
        ('martes',    'Martes'),
        ('miercoles', 'Miércoles'),
        ('jueves',    'Jueves'),
        ('viernes',   'Viernes'),
        ('sabado',    'Sábado'),
    ]
    nombre     = models.CharField(max_length=150)
    rif        = models.CharField(max_length=20, unique=True)
    telefono   = models.CharField(max_length=20, blank=True)
    direccion  = models.TextField(blank=True)
    empresa    = models.CharField(max_length=150, blank=True)
    dia_visita = models.CharField(max_length=15, choices=DIA_CHOICES, blank=True)
    activo     = models.BooleanField(default=True)

    def __str__(self):
        return f"{self.nombre} ({self.rif})"


class Producto(models.Model):
    # Anotación de tipo para evitar que Pylance marque 'id' como desconocido
    id: int

    codigo         = models.CharField(max_length=20, unique=True, blank=True, null=True)
    nombre         = models.CharField(max_length=150)
    descripcion    = models.TextField(blank=True)
    precio_compra  = models.DecimalField(max_digits=12, decimal_places=2)
    precio_venta   = models.DecimalField(max_digits=12, decimal_places=2)
    stock_actual   = models.IntegerField(default=0)
    stock_minimo   = models.IntegerField(default=5)
    dias_cobertura = models.IntegerField(
        default=None, null=True, blank=True,
        verbose_name='Días de cobertura',
        help_text='Si se deja vacío, se hereda el valor de la categoría (o 7 días por defecto).'
    )
    categoria      = models.ForeignKey(Categoria, on_delete=models.SET_NULL, null=True)
    proveedor      = models.ForeignKey(Proveedor, on_delete=models.SET_NULL, null=True)
    # db_index=True: 'activo' se usa como pre-filtro en casi toda consulta
    # de productos (dashboard, listas, panel de abastecimiento), siempre
    # junto a la comparación stock_actual <= stock_minimo.
    activo         = models.BooleanField(default=True, db_index=True)
    en_tendencia   = models.BooleanField(
        default=False,
        verbose_name='En tendencia',
        help_text='Actualizado por el motor de reportes automáticamente.'
    )

    def save(self, *args, **kwargs):
        # ── Tracking de cambios de precio ───────────────────────────────────
        # Capturamos los valores ANTES del save para detectar si cambiaron.
        # Sólo aplica en actualizaciones (no en inserciones nuevas).
        _usuario = kwargs.pop('usuario', None)
        precios_anteriores = {}
        if not self._state.adding and self.pk:
            try:
                anterior = Producto.objects.get(pk=self.pk)
                precios_anteriores = {
                    'compra': anterior.precio_compra,
                    'venta':  anterior.precio_venta,
                }
            except Producto.DoesNotExist:
                pass

        # En inserciones nuevas sin código, guardamos NULL para que el
        # UNIQUE de PostgreSQL no colisione mientras el pk no está asignado.
        if self._state.adding and not self.codigo:
            self.codigo = None
        super().save(*args, **kwargs)
        if not self.codigo:
            self.codigo = f"PROD-{self.id:04d}"
            Producto.objects.filter(pk=self.pk).update(codigo=self.codigo)

        # ── Registrar historial si los precios cambiaron ─────────────────────
        if precios_anteriores:
            registros = []
            if precios_anteriores['compra'] != self.precio_compra:
                registros.append(HistorialPrecio(
                    producto=self, tipo='compra',
                    precio_anterior=precios_anteriores['compra'],
                    precio_nuevo=self.precio_compra,
                    cambiado_por=_usuario,
                ))
            if precios_anteriores['venta'] != self.precio_venta:
                registros.append(HistorialPrecio(
                    producto=self, tipo='venta',
                    precio_anterior=precios_anteriores['venta'],
                    precio_nuevo=self.precio_venta,
                    cambiado_por=_usuario,
                ))
            if registros:
                HistorialPrecio.objects.bulk_create(registros)

    @property
    def stock_bajo(self):
        return self.stock_actual <= self.stock_minimo

    @property
    def dias_cobertura_efectivo(self):
        """
        Herencia de días de cobertura:
          1. Valor propio del producto (si está definido)
          2. Valor predeterminado de la categoría (si existe)
          3. Fallback global: 7 días
        """
        if self.dias_cobertura is not None:
            return self.dias_cobertura
        if self.categoria and self.categoria.dias_cobertura_default is not None:
            return self.categoria.dias_cobertura_default
        return 7

    @property
    def cantidad_sugerida_pedido(self):
        from ventas.models import DetalleVenta
        from datetime import date, timedelta
        from django.db.models import Sum
        hace_7_dias = date.today() - timedelta(days=7)
        vendido = DetalleVenta.objects.filter(
            producto=self,
            venta__fecha__gte=hace_7_dias,
            venta__estado__in=['procesada', 'a_credito', 'pagada']
        ).aggregate(total=Sum('cantidad'))['total'] or 0
        promedio_diario = vendido / 7
        necesario = (promedio_diario * self.dias_cobertura_efectivo) - self.stock_actual
        return max(int(necesario), self.stock_minimo)

    def __str__(self):
        return f"[{self.codigo or 'PEND'}] {self.nombre}"


class SolicitudInventario(models.Model):
    # Anotación de tipo para evitar que Pylance marque 'id' como desconocido
    id: int

    ESTADO_CHOICES = [
        ('pendiente', 'Pendiente'),
        ('aprobada',   'Aprobada'),
        ('rechazada', 'Rechazada'),
    ]
    empleado            = models.ForeignKey(
        'core.Usuario', on_delete=models.CASCADE,
        related_name='solicitudes_enviadas'
    )
    admin               = models.ForeignKey(
        'core.Usuario', on_delete=models.SET_NULL, null=True, blank=True,
        related_name='solicitudes_recibidas'
    )
    producto            = models.ForeignKey(Producto, on_delete=models.PROTECT)
    cantidad_solicitada = models.IntegerField()
    estado              = models.CharField(max_length=15, choices=ESTADO_CHOICES, default='pendiente')
    observacion         = models.TextField(blank=True)
    fecha_solicitud     = models.DateTimeField(auto_now_add=True)
    fecha_respuesta     = models.DateTimeField(null=True, blank=True)

    def __str__(self):
        return f"Solicitud #{self.id} — {self.empleado} → {self.producto}"


class HistorialPrecio(models.Model):
    """
    Registra cada cambio de precio_compra o precio_venta de un producto.
    Se inserta automáticamente en Producto.save() cuando se detecta un cambio.
    Los registros son inmutables — sólo INSERT, nunca UPDATE ni DELETE.
    """
    TIPO_CHOICES = [
        ('compra', 'Precio de compra'),
        ('venta',  'Precio de venta'),
    ]
    producto       = models.ForeignKey(
        Producto, on_delete=models.CASCADE, related_name='historial_precios'
    )
    tipo           = models.CharField(max_length=6, choices=TIPO_CHOICES)
    precio_anterior = models.DecimalField(max_digits=12, decimal_places=2)
    precio_nuevo    = models.DecimalField(max_digits=12, decimal_places=2)
    fecha           = models.DateTimeField(auto_now_add=True, db_index=True)
    cambiado_por    = models.ForeignKey(
        'core.Usuario', on_delete=models.SET_NULL, null=True, blank=True,
        related_name='cambios_precio'
    )

    class Meta:
        ordering = ['-fecha']
        verbose_name        = 'Historial de precio'
        verbose_name_plural = 'Historial de precios'

    def __str__(self):
        return (
            f'{self.producto.nombre} — {self.get_tipo_display()}: '
            f'{self.precio_anterior} → {self.precio_nuevo}'
        )

    def save(self, *args, **kwargs):
        if self.pk:
            raise ValueError('Los registros de historial de precios son inmutables.')
        super().save(*args, **kwargs)


class MovimientoInventario(models.Model):
    """
    Kardex: cada cambio de stock deja un registro.
    Los campos stock_anterior / stock_resultante / referencia / costo_unitario
    son opcionales para no invalidar movimientos históricos anteriores al
    módulo de ajustes; todo movimiento NUEVO los completa.
    """
    TIPO_CHOICES = [
        ('entrada',    'Entrada'),
        ('salida',     'Salida'),
        ('ajuste',     'Ajuste'),            # histórico (sin signo)
        ('ajuste_pos', 'Ajuste (+)'),
        ('ajuste_neg', 'Ajuste (−)'),
    ]
    # Tipos que SUMAN al stock; el resto (salida, ajuste_neg) resta.
    TIPOS_POSITIVOS = ('entrada', 'ajuste_pos')

    producto = models.ForeignKey(Producto, on_delete=models.CASCADE)
    tipo     = models.CharField(max_length=10, choices=TIPO_CHOICES)
    cantidad = models.IntegerField()
    motivo   = models.CharField(max_length=200, blank=True)
    fecha    = models.DateTimeField(auto_now_add=True)
    usuario  = models.ForeignKey('core.Usuario', on_delete=models.SET_NULL, null=True)

    stock_anterior   = models.IntegerField(null=True, blank=True)
    stock_resultante = models.IntegerField(null=True, blank=True)
    referencia       = models.CharField(max_length=40, blank=True)
    costo_unitario   = models.DecimalField(max_digits=12, decimal_places=2,
                                           null=True, blank=True)

    @property
    def es_entrada(self):
        return self.tipo in self.TIPOS_POSITIVOS

    @property
    def delta(self):
        """Cambio firmado de stock (None si es un 'ajuste' histórico sin signo)."""
        if self.tipo == 'ajuste':
            if self.stock_anterior is not None and self.stock_resultante is not None:
                return self.stock_resultante - self.stock_anterior
            return None
        return self.cantidad if self.es_entrada else -self.cantidad

    def __str__(self):
        return f"{self.tipo} — {self.producto} ({self.cantidad})"

    class Meta:
        ordering = ['-fecha', '-id']
        indexes = [models.Index(fields=['producto', '-fecha'])]


# ══════════════════════════════════════════════════════════════
# AJUSTES DE INVENTARIO
# ══════════════════════════════════════════════════════════════

class AjusteInventario(models.Model):
    """
    Corrección documentada del stock: merma, daño, pérdida, vencimiento,
    sobrante, error de registro o diferencia de conteo físico.

    Flujo:  solicita (Encargado/Admin) → aprueba o rechaza (solo Admin).
    El stock NO cambia hasta la aprobación, y el cambio ocurre de forma
    atómica con bloqueo de fila (select_for_update).
    Un ajuste resuelto es inmutable (igual que la auditoría).
    """
    # clave: (etiqueta, sentido permitido)  sentido: 'salida' | 'entrada' | 'ambos'
    MOTIVOS = {
        'merma':           ('Merma / deterioro',                    'salida'),
        'danio':           ('Producto dañado',                      'salida'),
        'perdida':         ('Pérdida / robo / extravío',            'salida'),
        'vencimiento':     ('Producto vencido',                     'salida'),
        'consumo':         ('Consumo interno / muestra',            'salida'),
        'devolucion_prov': ('Devolución a proveedor',               'salida'),
        'sobrante':        ('Sobrante encontrado',                  'entrada'),
        'error_registro':  ('Corrección por error de registro',     'ambos'),
        'conteo':          ('Diferencia de conteo físico',          'ambos'),
    }
    MOTIVO_CHOICES = [(k, v[0]) for k, v in MOTIVOS.items()]

    SENTIDO_CHOICES = [('salida', 'Salida (−)'), ('entrada', 'Entrada (+)')]
    ESTADO_CHOICES = [
        ('pendiente', 'Pendiente de aprobación'),
        ('aprobado',  'Aprobado'),
        ('rechazado', 'Rechazado'),
    ]

    numero     = models.CharField(max_length=20, unique=True, null=True, blank=True)
    producto   = models.ForeignKey(Producto, on_delete=models.PROTECT, related_name='ajustes')
    motivo     = models.CharField(max_length=20, choices=MOTIVO_CHOICES)
    sentido    = models.CharField(max_length=10, choices=SENTIDO_CHOICES)
    cantidad   = models.PositiveIntegerField()
    descripcion = models.TextField(verbose_name='Justificación')

    # Valorización: costo del producto al momento de la solicitud
    costo_unitario = models.DecimalField(max_digits=12, decimal_places=2,
                                         default=Decimal('0.00'))

    estado = models.CharField(max_length=10, choices=ESTADO_CHOICES,
                              default='pendiente', db_index=True)
    stock_anterior = models.IntegerField(null=True, blank=True)
    stock_nuevo    = models.IntegerField(null=True, blank=True)

    solicitado_por  = models.ForeignKey('core.Usuario', on_delete=models.SET_NULL,
                                        null=True, related_name='ajustes_solicitados')
    fecha_solicitud = models.DateTimeField(auto_now_add=True, db_index=True)
    resuelto_por    = models.ForeignKey('core.Usuario', on_delete=models.SET_NULL,
                                        null=True, blank=True, related_name='ajustes_resueltos')
    fecha_resolucion = models.DateTimeField(null=True, blank=True)
    motivo_rechazo   = models.TextField(blank=True)

    # Si nació de una toma de inventario físico
    conteo = models.ForeignKey('inventario.ConteoFisico', on_delete=models.SET_NULL,
                               null=True, blank=True, related_name='ajustes')

    class Meta:
        ordering = ['-fecha_solicitud', '-id']
        verbose_name = 'Ajuste de inventario'
        verbose_name_plural = 'Ajustes de inventario'

    # ── Presentación ──────────────────────────────────────────
    @property
    def valor_bs(self):
        return (Decimal(self.cantidad) * self.costo_unitario).quantize(Decimal('0.01'))

    @property
    def delta(self):
        return self.cantidad if self.sentido == 'entrada' else -self.cantidad

    @classmethod
    def sentido_permitido(cls, motivo):
        return cls.MOTIVOS[motivo][1]

    def __str__(self):
        return f"{self.numero or 'AJ-PEND'} — {self.producto.nombre} ({self.delta:+d})"

    # ── Reglas ────────────────────────────────────────────────
    def clean(self):
        from django.core.exceptions import ValidationError
        errores = {}
        if self.motivo in self.MOTIVOS:
            permitido = self.sentido_permitido(self.motivo)
            if permitido != 'ambos' and self.sentido != permitido:
                nombre = 'una salida (−)' if permitido == 'salida' else 'una entrada (+)'
                errores['sentido'] = (
                    f'"{self.MOTIVOS[self.motivo][0]}" solo puede registrarse como {nombre}.'
                )
        if self.cantidad is not None and self.cantidad <= 0:
            errores['cantidad'] = 'La cantidad debe ser mayor a cero.'
        if self.descripcion is not None and len(self.descripcion.strip()) < 10:
            errores['descripcion'] = 'Explica el motivo con al menos 10 caracteres.'
        if errores:
            raise ValidationError(errores)

    def save(self, *args, **kwargs):
        # Un ajuste resuelto es inmutable: solo las transiciones controladas
        # (aprobar/rechazar) pasan por _guardar_resolucion().
        if self.pk and not getattr(self, '_permitir_guardado', False):
            previo = AjusteInventario.objects.filter(pk=self.pk).values_list('estado', flat=True).first()
            if previo is not None and previo != 'pendiente':
                raise ValueError('Un ajuste ya resuelto es inmutable.')
        if self._state.adding and not self.numero:
            self.numero = None
        super().save(*args, **kwargs)
        if not self.numero:
            self.numero = f"AJ-{self.pk:05d}"
            AjusteInventario.objects.filter(pk=self.pk).update(numero=self.numero)

    # ── Transiciones (atómicas) ───────────────────────────────
    def aprobar(self, usuario):
        """
        Aplica el ajuste al stock. Lanza ValidationError si:
          • ya fue resuelto, o
          • es una salida y el stock actual no alcanza (el stock jamás queda < 0).
        """
        from django.core.exceptions import ValidationError
        from django.db import transaction
        from django.utils import timezone

        with transaction.atomic():
            ajuste = AjusteInventario.objects.select_for_update().get(pk=self.pk)
            if ajuste.estado != 'pendiente':
                raise ValidationError('Este ajuste ya fue resuelto por otra sesión.')

            prod = Producto.objects.select_for_update().get(pk=ajuste.producto_id)
            nuevo = prod.stock_actual + ajuste.delta
            if nuevo < 0:
                raise ValidationError(
                    f'Stock insuficiente: "{prod.nombre}" tiene {prod.stock_actual} '
                    f'unidades y el ajuste descuenta {ajuste.cantidad}.'
                )
            anterior = prod.stock_actual
            prod.stock_actual = nuevo
            prod.save(update_fields=['stock_actual'])

            ajuste.estado = 'aprobado'
            ajuste.stock_anterior = anterior
            ajuste.stock_nuevo = nuevo
            ajuste.resuelto_por = usuario
            ajuste.fecha_resolucion = timezone.now()
            # El costo se re-fija al valor vigente en el momento de aplicar
            ajuste.costo_unitario = prod.precio_compra
            ajuste._permitir_guardado = True
            ajuste.save()

            MovimientoInventario.objects.create(
                producto=prod,
                tipo='ajuste_pos' if ajuste.sentido == 'entrada' else 'ajuste_neg',
                cantidad=ajuste.cantidad,
                motivo=f'{ajuste.numero} — {self.MOTIVOS[ajuste.motivo][0]}',
                usuario=usuario,
                stock_anterior=anterior,
                stock_resultante=nuevo,
                referencia=ajuste.numero,
                costo_unitario=prod.precio_compra,
            )
        # Reflejar el estado en la instancia del llamador
        self.__dict__.update({k: v for k, v in ajuste.__dict__.items() if k != '_state'})
        return self

    def rechazar(self, usuario, motivo_rechazo):
        from django.core.exceptions import ValidationError
        from django.db import transaction
        from django.utils import timezone

        if len((motivo_rechazo or '').strip()) < 5:
            raise ValidationError('Indica el motivo del rechazo (mínimo 5 caracteres).')
        with transaction.atomic():
            ajuste = AjusteInventario.objects.select_for_update().get(pk=self.pk)
            if ajuste.estado != 'pendiente':
                raise ValidationError('Este ajuste ya fue resuelto por otra sesión.')
            ajuste.estado = 'rechazado'
            ajuste.resuelto_por = usuario
            ajuste.fecha_resolucion = timezone.now()
            ajuste.motivo_rechazo = motivo_rechazo.strip()
            ajuste._permitir_guardado = True
            ajuste.save()
        self.__dict__.update({k: v for k, v in ajuste.__dict__.items() if k != '_state'})
        return self


# ══════════════════════════════════════════════════════════════
# TOMA DE INVENTARIO FÍSICO (CONTEO)
# ══════════════════════════════════════════════════════════════

class ConteoFisico(models.Model):
    """
    Cabecera de una toma de inventario. Al finalizarla, cada diferencia entre
    lo contado y lo que dice el sistema genera un AjusteInventario (motivo
    'conteo') que se aplica en la misma operación.
    """
    ESTADO_CHOICES = [('abierto', 'En captura'), ('finalizado', 'Finalizado'),
                      ('anulado', 'Anulado')]

    numero      = models.CharField(max_length=20, unique=True, null=True, blank=True)
    categoria   = models.ForeignKey(Categoria, on_delete=models.SET_NULL, null=True, blank=True,
                                    help_text='Vacío = todos los productos activos')
    estado      = models.CharField(max_length=12, choices=ESTADO_CHOICES, default='abierto')
    observacion = models.TextField(blank=True)
    creado_por  = models.ForeignKey('core.Usuario', on_delete=models.SET_NULL, null=True,
                                    related_name='conteos_creados')
    fecha_inicio = models.DateTimeField(auto_now_add=True)
    finalizado_por = models.ForeignKey('core.Usuario', on_delete=models.SET_NULL, null=True,
                                       blank=True, related_name='conteos_finalizados')
    fecha_fin    = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-fecha_inicio']
        verbose_name = 'Toma de inventario'
        verbose_name_plural = 'Tomas de inventario'
        constraints = [
            # A nivel de BASE DE DATOS: nunca puede haber dos tomas abiertas a la vez
            # (aunque dos administradores las abran en el mismo instante).
            models.UniqueConstraint(fields=['estado'], condition=models.Q(estado='abierto'),
                                    name='un_solo_conteo_abierto'),
        ]

    def save(self, *args, **kwargs):
        if self._state.adding and not self.numero:
            self.numero = None
        super().save(*args, **kwargs)
        if not self.numero:
            self.numero = f"CF-{self.pk:05d}"
            ConteoFisico.objects.filter(pk=self.pk).update(numero=self.numero)

    def __str__(self):
        return f"{self.numero or 'CF-PEND'} ({self.get_estado_display()})"


class DetalleConteo(models.Model):
    conteo         = models.ForeignKey(ConteoFisico, on_delete=models.CASCADE, related_name='detalles')
    producto       = models.ForeignKey(Producto, on_delete=models.PROTECT)
    stock_sistema  = models.IntegerField(help_text='Stock según el sistema al abrir el conteo')
    cantidad_fisica = models.PositiveIntegerField(null=True, blank=True)
    diferencia      = models.IntegerField(null=True, blank=True,
                                          help_text='Físico − sistema, calculado al finalizar')

    class Meta:
        unique_together = [('conteo', 'producto')]
        ordering = ['producto__nombre']

    def __str__(self):
        return f"{self.conteo.numero} — {self.producto.nombre}"
