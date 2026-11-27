"""
Pruebas de CONCURRENCIA REAL (hilos simultáneos). Solo tienen sentido en PostgreSQL,
que es la base de producción; en SQLite se omiten.

Ejecutar:  python manage.py test inventario.tests_concurrencia --settings=<settings con PostgreSQL>
"""
import threading
from datetime import date, timedelta
from unittest import skipUnless

from django.core.exceptions import ValidationError
from django.db import connection
from django.test import TransactionTestCase
from django.utils import timezone

from core.tests_helpers import crear_compra_aprobada, crear_datos_base
from inventario import services
from inventario.models import AjusteInventario, ConteoFisico, Producto
from inventario.tests import nuevo_ajuste


def en_paralelo(*funciones):
    """Lanza las funciones a la vez (barrera) y devuelve [(ok, resultado_o_excepcion), ...]."""
    barrera = threading.Barrier(len(funciones))
    salida = [None] * len(funciones)

    def correr(i, f):
        try:
            barrera.wait(timeout=10)
            salida[i] = (True, f())
        except Exception as exc:      # noqa: BLE001
            salida[i] = (False, exc)
        finally:
            connection.close()

    hilos = [threading.Thread(target=correr, args=(i, f)) for i, f in enumerate(funciones)]
    for h in hilos: h.start()
    for h in hilos: h.join(timeout=30)
    return salida


@skipUnless(connection.vendor == 'postgresql', 'Concurrencia real: solo en PostgreSQL')
class ConcurrenciaTests(TransactionTestCase):
    def setUp(self):
        self.d = crear_datos_base()

    def test_dos_aprobaciones_simultaneas_del_mismo_ajuste_descuentan_una_sola_vez(self):
        a = nuevo_ajuste(self.d, self.d['encargado'], cantidad=30)
        admin = self.d['admin']
        r = en_paralelo(lambda: AjusteInventario.objects.get(pk=a.pk).aprobar(admin),
                        lambda: AjusteInventario.objects.get(pk=a.pk).aprobar(admin),
                        lambda: AjusteInventario.objects.get(pk=a.pk).aprobar(admin))
        exitos = [x for x in r if x[0]]
        self.assertEqual(len(exitos), 1, r)
        self.assertTrue(all(isinstance(x[1], ValidationError) for x in r if not x[0]))
        self.d['arroz'].refresh_from_db()
        self.assertEqual(self.d['arroz'].stock_actual, 70)          # 100 − 30, UNA vez

    def test_ajustes_distintos_simultaneos_no_dejan_stock_negativo(self):
        ajustes = [nuevo_ajuste(self.d, self.d['encargado'], cantidad=40) for _ in range(4)]   # piden 160 de 100
        admin = self.d['admin']
        r = en_paralelo(*[(lambda a=a: AjusteInventario.objects.get(pk=a.pk).aprobar(admin)) for a in ajustes])
        self.d['arroz'].refresh_from_db()
        self.assertEqual(sum(1 for x in r if x[0]), 2)              # solo caben 2 de 40
        self.assertEqual(self.d['arroz'].stock_actual, 20)
        self.assertGreaterEqual(self.d['arroz'].stock_actual, 0)

    def test_dos_recepciones_simultaneas_no_superan_lo_pedido(self):
        from compras import services as cs
        compra = crear_compra_aprobada(self.d, [(self.d['arroz'], 20, '10.00')])
        det = compra.detalles.get()

        def recibir_15():
            return cs.procesar_recepcion(
                compra.pk, self.d['admin'], fecha_recepcion=timezone.now(), referencia_documento='G-x',
                modalidad_pago='contado', fecha_vencimiento=None, observacion='',
                lineas={det.pk: {'aceptada': 15, 'danada': 0, 'motivo': ''}})

        r = en_paralelo(recibir_15, recibir_15)
        self.assertEqual(sum(1 for x in r if x[0]), 1, r)           # solo una entrega de 15 cabe en 20
        self.d['arroz'].refresh_from_db(); det.refresh_from_db()
        self.assertEqual(self.d['arroz'].stock_actual, 115)
        self.assertEqual(det.cantidad_recibida, 15)

    def test_dos_tomas_de_inventario_simultaneas_solo_abre_una(self):
        admin = self.d['admin']
        r = en_paralelo(lambda: services.abrir_conteo(admin), lambda: services.abrir_conteo(admin))
        self.assertEqual(sum(1 for x in r if x[0]), 1, r)
        self.assertEqual(ConteoFisico.objects.filter(estado='abierto').count(), 1)
