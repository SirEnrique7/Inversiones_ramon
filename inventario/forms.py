from django import forms
from .models import Producto, Categoria, Proveedor, SolicitudInventario


class ProductoForm(forms.ModelForm):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance and self.instance.pk:
            # Producto existente: el stock solo cambia por compras, ventas o AJUSTES.
            self.fields['stock_actual'].disabled = True
            self.fields['stock_actual'].help_text = (
                'Bloqueado: para corregir el stock use un Ajuste de inventario.')

    class Meta:
        model  = Producto
        fields = [
            'nombre', 'descripcion', 'categoria', 'proveedor',
            'precio_compra', 'precio_venta',
            'stock_actual', 'stock_minimo', 'dias_cobertura', 'activo'
        ]
        widgets = {
            'nombre':         forms.TextInput(attrs={'class': 'form-control', 'placeholder': 'Nombre del producto'}),
            'descripcion':    forms.Textarea(attrs={'class': 'form-control', 'rows': 3, 'placeholder': 'Descripción opcional'}),
            'categoria':      forms.Select(attrs={'class': 'form-select'}),
            'proveedor':      forms.Select(attrs={'class': 'form-select'}),
            'precio_compra':  forms.NumberInput(attrs={'class': 'form-control', 'step': '0.01', 'min': '0'}),
            'precio_venta':   forms.NumberInput(attrs={'class': 'form-control', 'step': '0.01', 'min': '0'}),
            'stock_actual':   forms.NumberInput(attrs={'class': 'form-control', 'min': '0'}),
            'stock_minimo':   forms.NumberInput(attrs={'class': 'form-control', 'min': '1'}),
            'dias_cobertura': forms.NumberInput(attrs={'class': 'form-control', 'min': '1', 'max': '90',
                                                        'placeholder': 'Dejar vacío para heredar de categoría'}),
            'activo':         forms.CheckboxInput(attrs={'class': 'form-check-input'}),
        }
        labels = {
            'nombre':         'Nombre',
            'descripcion':    'Descripción',
            'categoria':      'Categoría',
            'proveedor':      'Proveedor',
            'precio_compra': 'Precio de compra (Bs)',
            'precio_venta':  'Precio de venta (Bs)',
            'stock_actual':  'Stock actual',
            'stock_minimo':  'Stock mínimo',
            'dias_cobertura': 'Días de cobertura (vacío = heredar de categoría)',
            'activo':         'Producto activo',
        }

    def clean(self):
        cleaned = super().clean()
        compra = cleaned.get('precio_compra')
        venta  = cleaned.get('precio_venta')
        if compra and venta and venta <= compra:
            raise forms.ValidationError(
                'El precio de venta debe ser mayor al precio de compra.'
            )
        return cleaned


class CategoriaForm(forms.ModelForm):
    class Meta:
        model  = Categoria
        fields = ['nombre', 'descripcion', 'dias_cobertura_default']
        widgets = {
            'nombre':      forms.TextInput(attrs={'class': 'form-control', 'placeholder': 'Nombre de la categoría'}),
            'descripcion': forms.Textarea(attrs={'class': 'form-control', 'rows': 2}),
            'dias_cobertura_default': forms.NumberInput(attrs={
                'class': 'form-control', 'min': '1', 'max': '90',
                'placeholder': 'Dejar vacío para usar 7 días por defecto'
            }),
        }
        labels = {
            'dias_cobertura_default': 'Días de cobertura predeterminados',
        }
        help_texts = {
            'dias_cobertura_default': 'Los productos de esta categoría que no tengan valor propio usarán este número.',
        }


class ProveedorForm(forms.ModelForm):
    class Meta:
        model  = Proveedor
        # Se incluye 'activo' para permitir el control de baja lógica desde el formulario
        fields = ['nombre', 'rif', 'empresa', 'telefono', 'direccion', 'dia_visita', 'activo']
        widgets = {
            'nombre':     forms.TextInput(attrs={'class': 'form-control'}),
            'rif':        forms.TextInput(attrs={'class': 'form-control', 'placeholder': 'J-XXXXXXXX-X'}),
            'empresa':    forms.TextInput(attrs={'class': 'form-control'}),
            'telefono':   forms.TextInput(attrs={'class': 'form-control'}),
            'direccion':  forms.Textarea(attrs={'class': 'form-control', 'rows': 2}),
            'dia_visita': forms.Select(attrs={'class': 'form-select'}),
            'activo':     forms.CheckboxInput(attrs={'class': 'form-check-input'}),
        }
        labels = {
            'nombre':     'Nombre / Razón Social',
            'rif':        'RIF',
            'empresa':    'Empresa',
            'telefono':   'Teléfono',
            'direccion':  'Dirección',
            'dia_visita': 'Día de visita',
            'activo':     'Proveedor activo',
        }

    def clean_rif(self):
        import re
        rif = self.cleaned_data.get('rif', '').strip().upper().replace('.', '')
        if not re.match(r'^[VJGE]-\d{6,12}(-\d)?$', rif):
            raise forms.ValidationError(
                'El formato del RIF no es válido. Ejemplos: J-12345678-9, V-12345678.'
            )
        # Verificar duplicado excluyendo la instancia actual
        qs = Proveedor.objects.filter(rif=rif)
        if self.instance and self.instance.pk:
            qs = qs.exclude(pk=self.instance.pk)
        if qs.exists():
            raise forms.ValidationError('Ya existe un proveedor registrado con este RIF.')
        return rif


class SolicitudInventarioForm(forms.ModelForm):
    class Meta:
        model  = SolicitudInventario
        fields = ['producto', 'cantidad_solicitada', 'observacion']
        widgets = {
            'producto':            forms.Select(attrs={'class': 'form-select'}),
            'cantidad_solicitada': forms.NumberInput(attrs={'class': 'form-control', 'min': '1'}),
            'observacion':         forms.Textarea(attrs={'class': 'form-control', 'rows': 3,
                                                         'placeholder': 'Motivo o nota adicional (opcional)'}),
        }
        labels = {
            'producto':            'Producto',
            'cantidad_solicitada': 'Cantidad a solicitar',
            'observacion':         'Observación',
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        
        producto_field = self.fields.get('producto')
        # Validación estricta de tipo para blindar a Pylance contra advertencias de atributos dinámicos
        if isinstance(producto_field, forms.ModelChoiceField):
            producto_field.queryset = Producto.objects.filter(activo=True).order_by('nombre')


class ResponderSolicitudForm(forms.Form):
    DECISION_CHOICES = [
        ('aprobada',  'Aprobar'),
        ('rechazada', 'Rechazar'),
    ]
    # Se añade la clase 'form-check-input' para unificar la estética de los RadioSelect en todo el sistema
    decision    = forms.ChoiceField(
        choices=DECISION_CHOICES, 
        widget=forms.RadioSelect(attrs={'class': 'form-check-input'})
    )
    observacion = forms.CharField(
        required=False,
        widget=forms.Textarea(attrs={'class': 'form-control', 'rows': 2,
                                    'placeholder': 'Razón del rechazo u observación (opcional)'})
    )

# ══════════════════════════════════════════════════════════════
# AJUSTES DE INVENTARIO
# ══════════════════════════════════════════════════════════════
from .models import AjusteInventario, ConteoFisico  # noqa: E402


class AjusteInventarioForm(forms.ModelForm):
    # El sentido puede inferirse del motivo (merma siempre resta, sobrante siempre suma)
    sentido = forms.ChoiceField(
        choices=[('', 'Automático según el motivo')] + AjusteInventario.SENTIDO_CHOICES,
        required=False, label='¿Suma o resta?',
        widget=forms.Select(attrs={'class': 'form-select', 'id': 'id_sentido'}),
    )

    class Meta:
        model = AjusteInventario
        fields = ['producto', 'motivo', 'sentido', 'cantidad', 'descripcion']
        widgets = {
            'producto':    forms.Select(attrs={'class': 'form-select', 'id': 'id_producto'}),
            'motivo':      forms.Select(attrs={'class': 'form-select', 'id': 'id_motivo'}),
            'cantidad':    forms.NumberInput(attrs={'class': 'form-control', 'min': '1'}),
            'descripcion': forms.Textarea(attrs={
                'class': 'form-control', 'rows': 3,
                'placeholder': 'Qué pasó, dónde, quién lo detectó... (mínimo 10 caracteres)'}),
        }
        labels = {'cantidad': 'Cantidad de unidades', 'descripcion': 'Justificación'}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['producto'].queryset = Producto.objects.filter(activo=True).order_by('nombre')
        self.fields['producto'].label_from_instance = (
            lambda p: f'{p.codigo or "—"} · {p.nombre} (stock: {p.stock_actual})')
        self.fields['producto'].empty_label = '— Seleccione un producto —'
        self.fields['motivo'].choices = [('', '— Seleccione el motivo —')] + AjusteInventario.MOTIVO_CHOICES

    def clean(self):
        cleaned = super().clean()
        motivo, sentido = cleaned.get('motivo'), cleaned.get('sentido')
        producto, cantidad = cleaned.get('producto'), cleaned.get('cantidad')

        if motivo in AjusteInventario.MOTIVOS:
            permitido = AjusteInventario.sentido_permitido(motivo)
            if permitido != 'ambos':
                if sentido and sentido != permitido:
                    nombre = 'una salida (−)' if permitido == 'salida' else 'una entrada (+)'
                    self.add_error('sentido', f'Este motivo solo puede ser {nombre}.')
                else:
                    cleaned['sentido'] = permitido           # inferido
            elif not sentido:
                self.add_error('sentido', 'Indique si el ajuste suma o resta unidades.')

        # Revisión preventiva (la definitiva ocurre al aprobar, con el stock bloqueado)
        sentido = cleaned.get('sentido')
        if producto and cantidad and sentido == 'salida' and cantidad > producto.stock_actual:
            self.add_error(
                'cantidad',
                f'"{producto.nombre}" solo tiene {producto.stock_actual} unidades; '
                f'no se pueden descontar {cantidad}.')
        return cleaned


class RechazoAjusteForm(forms.Form):
    motivo_rechazo = forms.CharField(
        min_length=5, label='Motivo del rechazo',
        widget=forms.Textarea(attrs={'class': 'form-control', 'rows': 2}),
        error_messages={'min_length': 'Indica el motivo del rechazo (mínimo 5 caracteres).',
                        'required': 'Indica el motivo del rechazo.'},
    )


class NuevoConteoForm(forms.Form):
    categoria = forms.ModelChoiceField(
        queryset=Categoria.objects.all().order_by('nombre'), required=False,
        empty_label='Todas las categorías (inventario completo)',
        label='Categoría a contar',
        widget=forms.Select(attrs={'class': 'form-select'}),
    )
    observacion = forms.CharField(
        required=False, label='Observaciones',
        widget=forms.Textarea(attrs={'class': 'form-control', 'rows': 2,
                                     'placeholder': 'Ej.: conteo de cierre de mes, almacén principal'}),
    )
