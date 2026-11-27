"""
Pruebas de los reportes nuevos y del ESCENARIO COMPLETO del tutor:
se piden 20, llegan 10 (algunas dañadas), se vende, se ajusta, se cuenta...

Ejecutar:  python manage.py test reportes --settings=inversiones_ramon.settings_test
"""
from datetime import date, timedelta
from decimal import Decimal
from io import StringIO

from django.core.management import call_command
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from compras import services as compras_services
from compras.tests import recibir
from core.models_bimonetario import CuentaPorPagar
from core.tests_helpers import crear_compra_aprobada, crear_datos_base
from inventario import services as inv_services
from inventario.models import AjusteInventario, MovimientoInventario, Producto
from inventario.tests import nuevo_ajuste

from .engine import reporte_ajustes, reporte_compras, reporte_proveedores


class ReportesNuevosTests(TestCase):
    def setUp(self):
        self.d = crear_datos_base()
        self.inicio = date.today() - timedelta(days=1)
        self.fin = date.today() + timedelta(days=1)

    def test_reporte_ajustes_valoriza_perdidas_y_sobrantes(self):
        nuevo_ajuste(self.d, self.d['admin'], cantidad=5).aprobar(self.d['admin'])                    # −5 × 10
        nuevo_ajuste(self.d, self.d['admin'], producto=self.d['aceite'], motivo='perdida',
                     cantidad=2, descripcion='Robo detectado en cámaras').aprobar(self.d['admin'])     # −2 × 20
        nuevo_ajuste(self.d, self.d['admin'], motivo='sobrante', sentido='entrada', cantidad=3,
                     descripcion='Hallazgo en otro anaquel').aprobar(self.d['admin'])                   # +3 × 10
        nuevo_ajuste(self.d, self.d['encargado'], cantidad=1)                                          # pendiente: no cuenta
        r = reporte_ajustes(self.inicio, self.fin)
        t = r['totales']
        self.assertEqual(t['perdidas_valor'], Decimal('90.00'))
        self.assertEqual(t['perdidas_unidades'], 7)
        self.assertEqual(t['sobrantes_valor'], Decimal('30.00'))
        self.assertEqual(t['neto'], Decimal('-60.00'))
        self.assertEqual(t['n_ajustes'], 3)
        self.assertEqual(t['pendientes'], 1)
        # Arroz: 5 × 10 = 50 ; Aceite: 2 × 20 = 40  → el que más pérdida vale es Arroz
        self.assertEqual(r['top_productos'][0]['producto__nombre'], 'Arroz 1kg')
        self.assertEqual(r['top_productos'][0]['valor'], Decimal('50.00'))
        self.assertEqual(r['top_productos'][1]['producto__nombre'], 'Aceite 1lt')

    def test_reporte_ajustes_incluye_danado_al_recibir_y_faltantes(self):
        compra = crear_compra_aprobada(self.d, [(self.d['arroz'], 20, '10.00')])
        det = compra.detalles.get()
        recibir(compra, self.d['admin'], {det: (7, 3, 'Empaque roto')})
        compras_services.cerrar_con_faltante(compra.pk, self.d['admin'], 'El proveedor no repondrá lo faltante')
        r = reporte_ajustes(self.inicio, self.fin)
        self.assertEqual(r['danado_total'], Decimal('30.00'))               # 3 × 10
        self.assertEqual(r['danado_recepcion'][0]['unidades'], 3)
        self.assertEqual(r['ordenes_con_faltante'], 1)

    def test_reporte_proveedores_mide_cumplimiento(self):
        c1 = crear_compra_aprobada(self.d, [(self.d['arroz'], 20, '10.00')])
        recibir(c1, self.d['admin'], {c1.detalles.get(): (10, 2, 'Roto')})        # parcial
        c2 = crear_compra_aprobada(self.d, [(self.d['aceite'], 10, '20.00')])
        recibir(c2, self.d['admin'], {c2.detalles.get(): (10, 0, '')})            # completa
        r = reporte_proveedores(self.inicio, self.fin)
        self.assertEqual(len(r['proveedores']), 1)
        p = r['proveedores'][0]
        self.assertEqual((p['ordenes'], p['pedidas'], p['recibidas'], p['danadas']), (2, 30, 20, 2))
        self.assertEqual(p['pendientes'], 10)
        self.assertEqual(p['cumplimiento'], round(20 * 100 / 30, 1))
        self.assertEqual(p['abiertas'], 1)
        self.assertEqual(p['valor_danado'], Decimal('20.00'))

    def test_reporte_compras_usa_lo_recibido_y_cuenta_parciales(self):
        c = crear_compra_aprobada(self.d, [(self.d['arroz'], 20, '10.00')])
        recibir(c, self.d['admin'], {c.detalles.get(): (10, 0, '')}, modalidad='credito',
                vence=date.today() + timedelta(days=5))
        r = reporte_compras(self.inicio, self.fin)
        self.assertEqual(r['totales']['total_bs'], Decimal('100.00'))        # no 200
        self.assertEqual(r['pendientes_pago'], Decimal('100.00'))

    def test_pantallas_de_reportes(self):
        nuevo_ajuste(self.d, self.d['admin']).aprobar(self.d['admin'])
        self.client.force_login(self.d['admin'])
        for nombre in ('ajustes', 'proveedores', 'compras', 'margen', 'index'):
            self.assertEqual(self.client.get(reverse(f'reportes:{nombre}')).status_code, 200, nombre)
        self.assertContains(self.client.get(reverse('reportes:index')), 'Cumplimiento de Proveedores')
        # el encargado no entra a reportes gerenciales
        self.client.force_login(self.d['encargado'])
        self.assertEqual(self.client.get(reverse('reportes:ajustes')).status_code, 302)
        self.assertEqual(self.client.get(reverse('reportes:proveedores')).status_code, 302)

    def test_margen_considera_compras_parciales(self):
        c = crear_compra_aprobada(self.d, [(self.d['arroz'], 20, '12.00')])
        recibir(c, self.d['admin'], {c.detalles.get(): (10, 0, '')})
        self.client.force_login(self.d['admin'])
        self.assertEqual(self.client.get(reverse('reportes:margen')).status_code, 200)


class VerificarInventarioTests(TestCase):
    def setUp(self):
        self.d = crear_datos_base()

    def correr(self):
        out, err = StringIO(), StringIO()
        try:
            call_command('verificar_inventario', stdout=out, stderr=err)
            return 0, out.getvalue(), err.getvalue()
        except SystemExit as e:
            return e.code, out.getvalue(), err.getvalue()

    def test_kardex_integro(self):
        compra = crear_compra_aprobada(self.d, [(self.d['arroz'], 20, '10.00')])
        recibir(compra, self.d['admin'], {compra.detalles.get(): (20, 0, '')})
        nuevo_ajuste(self.d, self.d['admin'], cantidad=4).aprobar(self.d['admin'])
        codigo, out, _ = self.correr()
        self.assertEqual(codigo, 0)
        self.assertIn('cuadra', out)

    def test_detecta_manipulacion_directa_del_stock(self):
        nuevo_ajuste(self.d, self.d['admin'], cantidad=4).aprobar(self.d['admin'])
        Producto.objects.filter(pk=self.d['arroz'].pk).update(stock_actual=500)
        codigo, _, err = self.correr()
        self.assertEqual(codigo, 1)
        self.assertIn('Arroz', err)

    def test_detecta_cadena_rota(self):
        nuevo_ajuste(self.d, self.d['admin'], cantidad=4).aprobar(self.d['admin'])
        nuevo_ajuste(self.d, self.d['admin'], cantidad=2).aprobar(self.d['admin'])
        primero = MovimientoInventario.objects.filter(producto=self.d['arroz']).order_by('id').first()
        MovimientoInventario.objects.filter(pk=primero.pk).update(stock_resultante=1)
        codigo, _, err = self.correr()
        self.assertEqual(codigo, 1)
        self.assertIn('cadena rota', err)


class EscenarioCompletoTutorTests(TestCase):
    """
    'Si se pidieron 20 no pueden llegar 10, o si se dañan, pierden y demás,
    ¿cómo quedan las cosas?'  →  recorrido integral y cuadre final.
    """

    def test_pedido_20_llegan_10_danos_perdidas_y_conteo(self):
        d = crear_datos_base()
        arroz = d['arroz']                                                   # stock 100, costo 10
        compra = crear_compra_aprobada(d, [(arroz, 20, '10.00')])
        det = compra.detalles.get()

        # 1) Llegan 10 pero 2 vienen rotas → entran 8
        recibir(compra, d['admin'], {det: (8, 2, 'Bolsas rotas')}, modalidad='credito',
                vence=date.today() + timedelta(days=15), ref='GUIA-100')
        arroz.refresh_from_db(); compra.refresh_from_db()
        self.assertEqual(arroz.stock_actual, 108)
        self.assertEqual((compra.estado, compra.unidades_pendientes), ('parcial', 12))
        cpp = CuentaPorPagar.objects.get(compra=compra)
        self.assertEqual(cpp.monto_bs, Decimal('80.00'))                     # solo lo aceptado

        # 2) Se vende parte (por la vista real)
        self.client.force_login(d['admin'])
        self.client.post(reverse('ventas:crear_venta'), {
            'cliente': '', 'metodo_pago': 'punto', 'referencia_pago': '12345678', 'fecha_estimada_pago': '',
            'observacion': '', 'detalleventa_set-TOTAL_FORMS': '1', 'detalleventa_set-INITIAL_FORMS': '0',
            'detalleventa_set-MIN_NUM_FORMS': '0', 'detalleventa_set-MAX_NUM_FORMS': '1000',
            'detalleventa_set-0-producto': arroz.pk, 'detalleventa_set-0-cantidad': '10',
            'detalleventa_set-0-precio_unitario': '15.00', 'detalleventa_set-0-DELETE': ''})
        arroz.refresh_from_db()
        self.assertEqual(arroz.stock_actual, 98)

        # 3) El proveedor entrega 6 más y avisa que no repondrá el resto → cierre con faltante
        recibir(compra, d['admin'], {det: (6, 0, '')}, ref='GUIA-101')
        compras_services.cerrar_con_faltante(compra.pk, d['admin'], 'El proveedor agotó existencias de arroz')
        compra.refresh_from_db(); arroz.refresh_from_db()
        cpp.refresh_from_db()
        self.assertEqual(arroz.stock_actual, 104)
        self.assertEqual(compra.estado, 'recibida')
        self.assertTrue(compra.cerrada_con_faltante)
        self.assertEqual(compra.unidades_pendientes, 6)                      # 20 − 14 buenas
        self.assertEqual(compra.total_recibido, Decimal('140.00'))           # 14 × 10
        self.assertEqual(cpp.monto_bs, Decimal('140.00'))                    # se paga solo lo recibido

        # 4) Se pierden 4 unidades (robo): solicita el encargado, aprueba el admin
        aj = nuevo_ajuste(d, d['encargado'], motivo='perdida', cantidad=4, descripcion='Faltante tras revisar bodega')
        arroz.refresh_from_db()
        self.assertEqual(arroz.stock_actual, 104)                            # aún no cambia
        aj.aprobar(d['admin'])
        arroz.refresh_from_db()
        self.assertEqual(arroz.stock_actual, 100)

        # 5) Conteo físico: se cuentan 99 → ajuste automático de −1
        c = inv_services.abrir_conteo(d['admin'])
        det_c = {x.producto_id: x.pk for x in c.detalles.all()}
        inv_services.guardar_capturas(c, {det_c[arroz.pk]: '99', det_c[d['aceite'].pk]: '50'})
        resumen = inv_services.finalizar_conteo(c.pk, d['admin'])
        arroz.refresh_from_db()
        self.assertEqual((arroz.stock_actual, resumen['ajustes']), (99, 1))

        # 6) El kardex cuadra de punta a punta y los reportes reflejan todo
        call_command('verificar_inventario', stdout=StringIO(), stderr=StringIO())      # no lanza SystemExit
        movs = list(MovimientoInventario.objects.filter(producto=arroz).order_by('id'))
        self.assertEqual(movs[-1].stock_resultante, 99)
        r = reporte_ajustes(date.today() - timedelta(days=1), date.today() + timedelta(days=1))
        self.assertEqual(r['totales']['perdidas_unidades'], 5)               # 4 robo + 1 conteo
        self.assertEqual(r['danado_total'], Decimal('20.00'))                # 2 × 10
        self.assertEqual(r['ordenes_con_faltante'], 1)
        prov = reporte_proveedores(date.today() - timedelta(days=1), date.today() + timedelta(days=1))
        self.assertEqual(prov['proveedores'][0]['cumplimiento'], 70.0)       # 14 / 20
