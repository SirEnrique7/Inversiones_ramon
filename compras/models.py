# ══════════════════════════════════════════════════════════════
# MODELS — Módulo Compras (Versión Definitiva Sin Alertas)
# ══════════════════════════════════════════════════════════════

from django.db import models
from django.utils import timezone
from django.db.models.signals import post_save, post_delete
from django.dispatch import receiver
from decimal import Decimal
from typing import Any


class Compra(models.Model):
    ESTADO_CHOICES = [
        ('pendiente',  'Pendiente de aprobación'),
        ('aprobada',   'Aprobada'),
        ('parcial',    'Recibida parcialmente'),
        ('recibida',   'Recibida'),
        ('rechazada',  'Rechazada'),
        ('cancelada',  'Cancelada'),
    ]
    PAGO_CHOICES = [
        ('contado', 'Contado'),
        ('credito', 'Crédito'),
    ]

    creada_por           = models.ForeignKey('core.Usuario', on_delete=models.SET_NULL,
                                             null=True, related_name='compras_creadas')
    aprobada_por         = models.ForeignKey('core.Usuario', on_delete=models.SET_NULL,
                                             null=True, blank=True, related_name='compras_aprobadas')
    proveedor            = models.ForeignKey('inventario.Proveedor', on_delete=models.PROTECT,
                                             related_name='compras')
    # db_index=True: filtrada en el reporte de compras por rango de fechas.
    fecha_creacion       = models.DateTimeField(auto_now_add=True, db_index=True)
    fecha_aprobacion     = models.DateTimeField(null=True, blank=True)
    fecha_estimada       = models.DateField(null=True, blank=True,
                                             verbose_name='Fecha estimada de entrega')
    fecha_recepcion      = models.DateTimeField(null=True, blank=True,
                                               verbose_name='Fecha real de recepción')
    estado               = models.CharField(max_length=15, choices=ESTADO_CHOICES, default='pendiente')
    modalidad_pago       = models.CharField(max_length=10, choices=PAGO_CHOICES,
                                             null=True, blank=True)
    pagado               = models.BooleanField(default=False)
    fecha_vencimiento    = models.DateField(null=True, blank=True,
                                             verbose_name='Fecha límite de pago')
    
    referencia_documento = models.CharField(max_length=100, blank=True,
                                             verbose_name='Referencia / Nro. documento')
    numero_referencia    = models.CharField(max_length=30, unique=True, blank=True, null=True,
                                             verbose_name='Referencia interna')
    observacion          = models.TextField(blank=True)
    motivo_rechazo       = models.TextField(blank=True)
    total                = models.DecimalField(max_digits=14, decimal_places=2, default=Decimal('0.00'),
                                               verbose_name='Total ordenado')

    # ── Recepciones parciales / cierre con faltante ──────────────────────
    # total_recibido = Σ (unidades ACEPTADAS × precio unitario). Es lo que
    # realmente se le debe al proveedor; `total` es lo que se pidió.
    total_recibido       = models.DecimalField(max_digits=14, decimal_places=2,
                                               default=Decimal('0.00'),
                                               verbose_name='Total recibido')
    cerrada_con_faltante = models.BooleanField(default=False)
    motivo_cierre        = models.TextField(blank=True)
    fecha_cierre         = models.DateTimeField(null=True, blank=True)
    cerrada_por          = models.ForeignKey('core.Usuario', on_delete=models.SET_NULL,
                                             null=True, blank=True,
                                             related_name='compras_cerradas')

    def save(self, *args, **kwargs):
        # Para actualizaciones donde ya existe el ID, asignamos referencia antes del save
        compra_id = getattr(self, 'id', None)
        if not self.numero_referencia and compra_id:
            self.numero_referencia = f"OC-{compra_id:05d}"

        # En inserciones nuevas sin referencia, guardamos NULL para que el
        # UNIQUE de PostgreSQL no colisione mientras el pk no está asignado.
        if self._state.adding and not self.numero_referencia:
            self.numero_referencia = None

        super().save(*args, **kwargs)

        # Si fue la primera inserción, generamos la OC con el ID real asignado por la BD
        if not self.numero_referencia:
            nuevo_id = getattr(self, 'id', 0)
            self.numero_referencia = f"OC-{nuevo_id:05d}"
            # Update directo para no disparar señales recursivas
            Compra.objects.filter(pk=self.pk).update(numero_referencia=self.numero_referencia)

    def calcular_total(self):
        from django.db.models import Sum
        detalles_rel = getattr(self, 'detalles', None)
        if detalles_rel:
            resultado = detalles_rel.aggregate(t=Sum('subtotal'))['t']
            self.total = resultado or Decimal('0.00')
        else:
            self.total = Decimal('0.00')
        
        # Evitamos ejecutar todo el save() complejo usando update_fields
        self.save(update_fields=['total'])

    def puede_aprobar(self, usuario: Any) -> bool:
        return usuario.es_admin() and self.estado == 'pendiente'

    def puede_recibir(self, usuario: Any) -> bool:
        return (usuario.es_admin() or usuario.es_encargado()) and self.estado in ('aprobada', 'parcial')

    def puede_cerrar_con_faltante(self, usuario: Any) -> bool:
        return usuario.es_admin() and self.estado == 'parcial'

    def puede_anular_aprobada(self, usuario: Any) -> bool:
        """Orden aprobada de la que no llegó nada utilizable: el proveedor no entregó."""
        return usuario.es_admin() and self.estado == 'aprobada'

    @property
    def unidades_pendientes(self) -> int:
        return sum(d.pendiente for d in self.detalles.all())

    @property
    def unidades_pedidas(self) -> int:
        return sum(d.cantidad_pedida for d in self.detalles.all())

    @property
    def unidades_recibidas(self) -> int:
        return sum(d.cantidad_recibida for d in self.detalles.all())

    @property
    def unidades_danadas(self) -> int:
        return sum(d.cantidad_danada for d in self.detalles.all())

    @property
    def porcentaje_cumplimiento(self):
        pedidas = self.unidades_pedidas
        if not pedidas:
            return 0
        return round(self.unidades_recibidas * 100 / pedidas, 1)

    def recalcular_total_recibido(self):
        """Σ aceptadas × precio. Se llama tras cada recepción."""
        total = sum(
            (Decimal(d.cantidad_recibida) * d.precio_unitario for d in self.detalles.all()),
            Decimal('0.00'),
        )
        self.total_recibido = total.quantize(Decimal('0.01'))
        return self.total_recibido

    def puede_cancelar(self, usuario: Any) -> bool:
        return self.estado in ['pendiente'] and (
            usuario.es_admin() or self.creada_por == usuario
        )

    @property
    def credito_vencido(self) -> bool:
        from datetime import date
        return (self.modalidad_pago == 'credito' and not self.pagado
                and self.fecha_vencimiento is not None
                and self.fecha_vencimiento < date.today())

    def get_modalidad_pago_display(self) -> str:
        val = self.modalidad_pago or ''
        return dict(self.PAGO_CHOICES).get(val, '—')

    def __str__(self) -> str:
        estado_display = getattr(self, 'get_estado_display', lambda: self.estado)()
        return f"{self.numero_referencia or 'PEND'} — {self.proveedor} ({estado_display})"

    class Meta:
        ordering     = ['-fecha_creacion']
        verbose_name = 'Orden de compra'


# ─────────────────────────────────────────
class DetalleCompra(models.Model):
    compra            = models.ForeignKey(Compra, on_delete=models.CASCADE, related_name='detalles')
    producto          = models.ForeignKey('inventario.Producto', on_delete=models.PROTECT)
    cantidad_pedida   = models.IntegerField()
    cantidad_recibida = models.IntegerField(default=0,
                                            help_text='Unidades ACEPTADAS (acumulado de todas las recepciones)')
    cantidad_danada   = models.IntegerField(default=0,
                                            help_text='Unidades que llegaron dañadas/rechazadas (acumulado)')
    precio_unitario   = models.DecimalField(max_digits=12, decimal_places=2)
    subtotal          = models.DecimalField(max_digits=14, decimal_places=2, editable=False, default=Decimal('0.00'))

    @property
    def entrega_incompleta(self) -> bool:
        return self.cantidad_recibida < self.cantidad_pedida

    @property
    def diferencia(self) -> int:
        return self.cantidad_pedida - self.cantidad_recibida

    @property
    def pendiente(self) -> int:
        """Unidades aún por llegar. Las dañadas NO reducen el pendiente: el
        proveedor debe reponerlas."""
        return max(self.cantidad_pedida - self.cantidad_recibida, 0)

    def save(self, *args, **kwargs):
        # El subtotal de la orden siempre se calcula con la cantidad solicitada
        cant_a_calcular = int(self.cantidad_pedida)
        
        # Tipado explícito para cálculos financieros estrictos
        self.subtotal = Decimal(cant_a_calcular) * Decimal(str(self.precio_unitario))
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        return f"{self.producto.nombre} — pedido:{self.cantidad_pedida}/recibido:{self.cantidad_recibida}"


# ══════════════════════════════════════════════════════════════
# RECEPCIONES (una orden puede recibirse en varias entregas)
# ══════════════════════════════════════════════════════════════

class RecepcionCompra(models.Model):
    """
    Una entrega física del proveedor. Registra qué se aceptó, qué llegó
    dañado y por qué. Es inmutable: una recepción mal cargada no se edita,
    se corrige con un ajuste de inventario documentado.
    """
    compra       = models.ForeignKey(Compra, on_delete=models.PROTECT, related_name='recepciones')
    numero       = models.PositiveIntegerField(help_text='Consecutivo dentro de la orden')
    fecha_recepcion = models.DateTimeField()
    referencia_documento = models.CharField(max_length=100, blank=True,
                                            verbose_name='Guía / factura del proveedor')
    recibida_por = models.ForeignKey('core.Usuario', on_delete=models.SET_NULL, null=True,
                                     related_name='recepciones_registradas')
    observacion  = models.TextField(blank=True)
    valor_aceptado_bs = models.DecimalField(max_digits=14, decimal_places=2, default=Decimal('0.00'))
    fecha_registro = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['compra_id', 'numero']
        unique_together = [('compra', 'numero')]
        verbose_name = 'Recepción de compra'

    def save(self, *args, **kwargs):
        if self.pk:
            raise ValueError('Las recepciones registradas son inmutables.')
        super().save(*args, **kwargs)

    @property
    def codigo(self):
        return f"{self.compra.numero_referencia}-R{self.numero}"

    def __str__(self):
        return self.codigo


class DetalleRecepcion(models.Model):
    recepcion      = models.ForeignKey(RecepcionCompra, on_delete=models.CASCADE, related_name='detalles')
    detalle_compra = models.ForeignKey(DetalleCompra, on_delete=models.PROTECT, related_name='recepciones')
    cantidad_aceptada = models.PositiveIntegerField(default=0)
    cantidad_danada   = models.PositiveIntegerField(default=0)
    motivo_dano       = models.CharField(max_length=200, blank=True)

    def save(self, *args, **kwargs):
        if self.pk:
            raise ValueError('Los detalles de recepción son inmutables.')
        super().save(*args, **kwargs)

    @property
    def valor_danado_bs(self):
        return (Decimal(self.cantidad_danada) * self.detalle_compra.precio_unitario).quantize(Decimal('0.01'))

    def __str__(self):
        return f"{self.recepcion} · {self.detalle_compra.producto.nombre}"


# ══════════════════════════════════════════════════════════════
# SEÑALES DE INTEGRIDAD DE LA BASE DE DATOS
# ══════════════════════════════════════════════════════════════

@receiver(post_save, sender=DetalleCompra)
@receiver(post_delete, sender=DetalleCompra)
def actualizar_total_compra(sender, instance, **kwargs):
    """
    Sincronización automática de totales:
    Garantiza que el total de la compra se actualice automáticamente
    si un producto es agregado, modificado o eliminado de la orden.
    """
    if instance.compra:
        instance.compra.calcular_total()