# ══════════════════════════════════════════════════════════════
# FORMS — Módulo Compras (Versión Final Definitiva - Pylance Zero Alerts)
# ══════════════════════════════════════════════════════════════

from django import forms
from django.forms import inlineformset_factory, ModelChoiceField
from .models import Compra, DetalleCompra
from inventario.models import Producto


class CompraForm(forms.ModelForm):
    class Meta:
        model = Compra
        fields = ['proveedor', 'fecha_estimada', 'observacion']
        widgets = {
            'proveedor': forms.Select(attrs={
                'class': 'form-select', 
                'id': 'id_proveedor_principal'
            }),
            'fecha_estimada': forms.DateInput(
                format='%Y-%m-%d',
                attrs={'class': 'form-control', 'type': 'date'}
            ),
            'observacion': forms.Textarea(attrs={
                'class': 'form-control', 
                'rows': 2,
                'placeholder': 'Motivo del pedido u observación'
            }),
        }
        labels = {
            'proveedor': 'Proveedor',
            'fecha_estimada': 'Fecha estimada de entrega',
            'observacion': 'Observaciones',
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        proveedor_field = self.fields.get('proveedor')
        
        if isinstance(proveedor_field, ModelChoiceField):
            from django.apps import apps
            try:
                # Obtenemos el modelo usando el registro global de Django. Invisible para Pylance.
                Proveedor = apps.get_model('inventario', 'Proveedor')
                proveedor_field.queryset = Proveedor.objects.filter(activo=True).order_by('nombre')
            except (LookupError, AttributeError):
                pass


class DetalleCompraForm(forms.ModelForm):
    class Meta:
        model = DetalleCompra
        fields = ['producto', 'cantidad_pedida', 'precio_unitario']
        widgets = {
            'producto': forms.Select(attrs={
                'class': 'form-select producto-select'
            }),
            'cantidad_pedida': forms.NumberInput(attrs={
                'class': 'form-control cant-field', 
                'min': '1', 
                'placeholder': '0'
            }),
            'precio_unitario': forms.NumberInput(attrs={
                'class': 'form-control precio-field',
                'step': '0.01', 
                'min': '0.01', 
                'placeholder': '0.00'
            }),
        }
        labels = {
            'producto': 'Producto',
            'cantidad_pedida': 'Cantidad',
            'precio_unitario': 'Precio unit. (Bs.)',
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        producto_field = self.fields.get('producto')
        
        if isinstance(producto_field, ModelChoiceField):
            producto_field.queryset = (
                Producto.objects.filter(activo=True).order_by('nombre')
            )
            producto_field.empty_label = '— Seleccionar —'


# Formset utilizado exclusivamente para la CREACIÓN y EDICIÓN del pedido original
DetalleCompraFormSet = inlineformset_factory(
    Compra, DetalleCompra,
    form=DetalleCompraForm,
    extra=0, 
    min_num=1,
    validate_min=True, 
    can_delete=True,
)


class AprobarCompraForm(forms.Form):
    DECISION_CHOICES = [
        ('aprobada', 'Aprobar orden'),
        ('rechazada', 'Rechazar orden'),
    ]
    decision = forms.ChoiceField(
        choices=DECISION_CHOICES,
        widget=forms.RadioSelect(attrs={'class': 'form-check-input'})
    )
    motivo_rechazo = forms.CharField(
        required=False, 
        label='Motivo del rechazo',
        widget=forms.Textarea(attrs={
            'class': 'form-control', 
            'rows': 2,
            'placeholder': 'Obligatorio si rechaza'
        })
    )

    def clean(self):
        cleaned = super().clean()
        decision = cleaned.get('decision')
        motivo_rechazo = cleaned.get('motivo_rechazo')

        if decision == 'rechazada' and not motivo_rechazo:
            self.add_error('motivo_rechazo', 'Debe indicar el motivo del rechazo.')
        return cleaned


class RecepcionForm(forms.Form):
    """
    Cabecera de UNA entrega del proveedor. Las cantidades por renglón se
    validan aparte (compras/services.py::validar_lineas) porque dependen de lo
    que aún está pendiente de cada producto.
    En la primera entrega se pacta la modalidad de pago; en las siguientes
    queda fija (los campos se muestran bloqueados).
    """
    modalidad_pago = forms.ChoiceField(
        choices=[('', '— Seleccione —')] + Compra.PAGO_CHOICES, required=False,
        label='Modalidad de pago',
        widget=forms.Select(attrs={'class': 'form-select', 'id': 'id_modalidad_pago'}),
    )
    fecha_vencimiento = forms.DateField(
        required=False, label='Fecha límite (si es crédito)',
        widget=forms.DateInput(format='%Y-%m-%d',
                               attrs={'class': 'form-control', 'type': 'date',
                                      'id': 'id_fecha_vencimiento'}),
    )
    referencia_documento = forms.CharField(
        max_length=100, label='Guía / factura del proveedor',
        widget=forms.TextInput(attrs={
            'class': 'form-control',
            'placeholder': 'Nro. de guía, factura o nota de entrega'}),
    )
    fecha_recepcion = forms.DateTimeField(
        label='Fecha y hora de recepción',
        input_formats=['%Y-%m-%dT%H:%M', '%Y-%m-%dT%H:%M:%S', '%Y-%m-%d %H:%M',
                       '%Y-%m-%d %H:%M:%S'],
        widget=forms.DateTimeInput(format='%Y-%m-%dT%H:%M',
                                   attrs={'class': 'form-control', 'type': 'datetime-local'}),
    )
    observacion = forms.CharField(
        required=False, label='Observaciones de la entrega',
        widget=forms.Textarea(attrs={'class': 'form-control', 'rows': 2,
                                     'placeholder': 'Ej.: caja golpeada, faltó parte del pedido...'}),
    )

    def __init__(self, *args, compra=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.compra = compra
        self.primera = compra is None or compra.modalidad_pago is None
        if not self.primera:
            # Modalidad ya pactada: se muestra bloqueada
            self.fields['modalidad_pago'].disabled = True
            self.fields['fecha_vencimiento'].disabled = True
            self.initial['modalidad_pago'] = compra.modalidad_pago
            self.initial['fecha_vencimiento'] = compra.fecha_vencimiento

    def clean_fecha_recepcion(self):
        from django.utils import timezone
        from datetime import timedelta
        f = self.cleaned_data['fecha_recepcion']
        if f > timezone.now() + timedelta(minutes=5):
            raise forms.ValidationError('La fecha de recepción no puede estar en el futuro.')
        return f

    def clean(self):
        cleaned = super().clean()
        if self.primera:
            modalidad = cleaned.get('modalidad_pago')
            if modalidad not in ('contado', 'credito'):
                self.add_error('modalidad_pago', 'Indique la modalidad de pago.')
            if modalidad == 'credito' and not cleaned.get('fecha_vencimiento'):
                self.add_error('fecha_vencimiento',
                               'Debe indicar la fecha límite de pago para crédito.')
        return cleaned


class MotivoForm(forms.Form):
    """Motivo obligatorio para cerrar con faltante o anular una orden."""
    motivo = forms.CharField(
        min_length=10, label='Motivo',
        widget=forms.Textarea(attrs={'class': 'form-control', 'rows': 3,
                                     'placeholder': 'Explique qué ocurrió con el proveedor...'}),
        error_messages={'min_length': 'Explique el motivo con al menos 10 caracteres.',
                        'required': 'El motivo es obligatorio.'},
    )


class MarcarPagadoForm(forms.Form):
    confirmacion = forms.BooleanField(
        label='Confirmo que el pago fue realizado',
        widget=forms.CheckboxInput(attrs={'class': 'form-check-input'})
    )