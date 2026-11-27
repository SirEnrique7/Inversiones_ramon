"""
Datos de prueba compartidos por las pruebas automáticas de todas las apps.
No se usa en producción.
"""
from datetime import date
from decimal import Decimal

from core.models import TasaCambio, Usuario
from core.models_bimonetario import Cliente
from inventario.models import Categoria, Producto, Proveedor


def crear_datos_base():
    admin = Usuario.objects.create_superuser(
        username='admin', password='Admin1234!', email='admin@test.com',
        cedula='V-10000001', first_name='Ramón', last_name='García', rol='admin')
    encargado = Usuario.objects.create_user(
        username='encargado', password='Test1234!', email='enc@test.com',
        cedula='V-10000002', first_name='Ana', last_name='Pérez', rol='encargado')
    TasaCambio.objects.create(fecha=date.today(), tasa_bs_usd=Decimal('50.00'))
    categoria = Categoria.objects.create(nombre='Alimentos')
    proveedor = Proveedor.objects.create(nombre='Distribuidora Central', rif='J-12345678-9',
                                         telefono='0281-0000000')
    arroz = Producto.objects.create(
        nombre='Arroz 1kg', precio_compra=Decimal('10.00'), precio_venta=Decimal('15.00'),
        stock_actual=100, stock_minimo=20, categoria=categoria, proveedor=proveedor)
    aceite = Producto.objects.create(
        nombre='Aceite 1lt', precio_compra=Decimal('20.00'), precio_venta=Decimal('30.00'),
        stock_actual=50, stock_minimo=10, categoria=categoria, proveedor=proveedor)
    cliente = Cliente.objects.create(nombre='Juan', apellido='Pérez',
                                     cedula_rif='V-15678901', telefono='0414-0000000')
    return {'admin': admin, 'encargado': encargado, 'categoria': categoria,
            'proveedor': proveedor, 'arroz': arroz, 'aceite': aceite, 'cliente': cliente}


def crear_compra_aprobada(datos, items):
    """
    items = [(producto, cantidad_pedida, precio_unitario), ...]
    Devuelve una Compra ya aprobada, lista para recibir.
    """
    from django.utils import timezone
    from compras.models import Compra, DetalleCompra

    compra = Compra.objects.create(proveedor=datos['proveedor'], creada_por=datos['admin'])
    for producto, cantidad, precio in items:
        DetalleCompra.objects.create(compra=compra, producto=producto,
                                     cantidad_pedida=cantidad, precio_unitario=Decimal(str(precio)))
    compra.refresh_from_db()
    compra.estado = 'aprobada'
    compra.aprobada_por = datos['admin']
    compra.fecha_aprobacion = timezone.now()
    compra.save()
    return compra
