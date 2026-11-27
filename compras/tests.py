"""
Pruebas de la RECEPCIÓN DE MERCANCÍA: entregas parciales, mercancía dañada,
cierre con faltante, anulación y su efecto en stock, kardex y cuentas por pagar.

Ejecutar:  python manage.py test compras --settings=inversiones_ramon.settings_test
"""
from datetime import date, timedelta
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from core.models_bimonetario import CuentaPorPagar
from core.tests_helpers import crear_compra_aprobada, crear_datos_base
from inventario.models import MovimientoInventario

from . import services
from .models import Compra, RecepcionCompra


def recibir(compra, usuario, lineas, *, modalidad='contado', vence=None, ref='GUIA-001', obs=''):
    """Atajo: lineas = {detalle: (aceptada, danada, motivo)}"""
    return services.procesar_recepcion(
        compra.pk, usuario,
        fecha_recepcion=timezone.now(), referencia_documento=ref,
        modalidad_pago=modalidad, fecha_vencimiento=vence, observacion=obs,
        lineas={d.pk: {'aceptada': a, 'danada': dn, 'motivo': m}
                for d, (a, dn, m) in lineas.items()},
    )


class RecepcionBase(TestCase):
    def setUp(self):
        self.d = crear_datos_base()
        self.compra = crear_compra_aprobada(self.d, [(self.d['arroz'], 20, '10.00')])
        self.det = self.compra.detalles.get()

    def stock(self, producto=None):
        p = producto or self.d['arroz']
        p.refresh_from_db()
        return p.stock_actual


class RecepcionCompletaTests(RecepcionBase):
    def test_entrega_completa_cierra_la_orden_y_suma_stock(self):
        recibir(self.compra, self.d['admin'], {self.det: (20, 0, '')})
        self.compra.refresh_from_db()
        self.assertEqual(self.compra.estado, 'recibida')
        self.assertEqual(self.stock(), 120)
        self.assertEqual(self.compra.total_recibido, Decimal('200.00'))
        self.assertTrue(self.compra.pagado)                       # contado
        self.assertFalse(CuentaPorPagar.objects.filter(compra=self.compra).exists())

    def test_deja_kardex_con_saldo_anterior_y_resultante(self):
        recibir(self.compra, self.d['admin'], {self.det: (20, 0, '')})
        mov = MovimientoInventario.objects.filter(producto=self.d['arroz']).latest('id')
        self.assertEqual((mov.tipo, mov.cantidad), ('entrada', 20))
        self.assertEqual((mov.stock_anterior, mov.stock_resultante), (100, 120))
        self.assertIn('R1', mov.referencia)

    def test_credito_crea_cuenta_por_pagar_por_lo_recibido(self):
        recibir(self.compra, self.d['admin'], {self.det: (20, 0, '')},
                modalidad='credito', vence=date.today() + timedelta(days=15))
        cpp = CuentaPorPagar.objects.get(compra=self.compra)
        self.assertEqual(cpp.monto_bs, Decimal('200.00'))
        self.assertEqual(cpp.saldo_restante, Decimal('200.00'))
        self.assertEqual(cpp.monto_usd, Decimal('4.00'))          # 200 / tasa 50

    def test_referencia_documento_es_obligatoria(self):
        with self.assertRaises(ValidationError):
            recibir(self.compra, self.d['admin'], {self.det: (20, 0, '')}, ref='   ')
        self.assertEqual(self.stock(), 100)

    def test_credito_exige_fecha_limite(self):
        with self.assertRaises(ValidationError):
            recibir(self.compra, self.d['admin'], {self.det: (20, 0, '')}, modalidad='credito')

    def test_no_registrar_nada_es_error(self):
        with self.assertRaises(ValidationError):
            recibir(self.compra, self.d['admin'], {self.det: (0, 0, '')})


class EntregaParcialTests(RecepcionBase):
    """El caso del tutor: se pidieron 20 y llegan 10."""

    def test_llegan_10_de_20_queda_parcial_con_10_pendientes(self):
        recibir(self.compra, self.d['admin'], {self.det: (10, 0, '')})
        self.compra.refresh_from_db(); self.det.refresh_from_db()
        self.assertEqual(self.compra.estado, 'parcial')
        self.assertEqual(self.det.cantidad_recibida, 10)
        self.assertEqual(self.det.pendiente, 10)
        self.assertEqual(self.compra.unidades_pendientes, 10)
        self.assertEqual(self.stock(), 110)                       # solo lo recibido
        self.assertEqual(self.compra.total_recibido, Decimal('100.00'))
        self.assertEqual(self.compra.total, Decimal('200.00'))    # lo ordenado no cambia

    def test_cuenta_por_pagar_solo_por_las_10_unidades(self):
        recibir(self.compra, self.d['admin'], {self.det: (10, 0, '')},
                modalidad='credito', vence=date.today() + timedelta(days=10))
        cpp = CuentaPorPagar.objects.get(compra=self.compra)
        self.assertEqual(cpp.monto_bs, Decimal('100.00'))         # NO 200

    def test_segunda_entrega_completa_la_orden_y_amplia_la_cuenta(self):
        recibir(self.compra, self.d['admin'], {self.det: (10, 0, '')},
                modalidad='credito', vence=date.today() + timedelta(days=10), ref='G-1')
        recibir(self.compra, self.d['admin'], {self.det: (10, 0, '')}, ref='G-2')
        self.compra.refresh_from_db()
        cpp = CuentaPorPagar.objects.get(compra=self.compra)
        self.assertEqual(self.compra.estado, 'recibida')
        self.assertEqual(self.stock(), 120)
        self.assertEqual(cpp.monto_bs, Decimal('200.00'))
        self.assertEqual(cpp.saldo_restante, Decimal('200.00'))
        self.assertEqual(cpp.monto_bs, self.compra.total_recibido)
        self.assertEqual(RecepcionCompra.objects.filter(compra=self.compra).count(), 2)

    def test_no_se_puede_recibir_mas_de_lo_pendiente(self):
        with self.assertRaises(ValidationError):
            recibir(self.compra, self.d['admin'], {self.det: (21, 0, '')})
        self.assertEqual(self.stock(), 100)
        self.assertEqual(RecepcionCompra.objects.count(), 0)      # todo o nada

    def test_el_limite_aplica_al_acumulado_de_entregas(self):
        recibir(self.compra, self.d['admin'], {self.det: (15, 0, '')})
        with self.assertRaises(ValidationError):
            recibir(self.compra, self.d['admin'], {self.det: (6, 0, '')})
        self.assertEqual(self.stock(), 115)

    def test_cantidades_negativas_o_texto_se_rechazan(self):
        for malo in ('-3', 'abc', '2.5'):
            with self.assertRaises(ValidationError):
                recibir(self.compra, self.d['admin'], {self.det: (malo, 0, '')})
        self.assertEqual(self.stock(), 100)

    def test_la_modalidad_pactada_no_cambia_en_entregas_posteriores(self):
        recibir(self.compra, self.d['admin'], {self.det: (10, 0, '')},
                modalidad='credito', vence=date.today() + timedelta(days=10))
        recibir(self.compra, self.d['admin'], {self.det: (10, 0, '')}, modalidad='contado')
        self.compra.refresh_from_db()
        self.assertEqual(self.compra.modalidad_pago, 'credito')
        self.assertFalse(self.compra.pagado)

    def test_orden_ya_recibida_no_admite_mas_entregas(self):
        recibir(self.compra, self.d['admin'], {self.det: (20, 0, '')})
        with self.assertRaises(ValidationError):
            recibir(self.compra, self.d['admin'], {self.det: (1, 0, '')})

    def test_ampliar_cuenta_saldada_la_reabre(self):
        recibir(self.compra, self.d['admin'], {self.det: (10, 0, '')},
                modalidad='credito', vence=date.today() + timedelta(days=10))
        cpp = CuentaPorPagar.objects.get(compra=self.compra)
        cpp.registrar_abono(monto_abono=Decimal('100.00'), referencia='REF-1',
                            usuario=self.d['admin'], tasa_bcv=Decimal('50'))
        cpp.refresh_from_db()
        self.assertEqual(cpp.estado, 'saldada')
        recibir(self.compra, self.d['admin'], {self.det: (10, 0, '')}, ref='G-2')
        cpp.refresh_from_db()
        self.assertEqual(cpp.estado, 'abonada')
        self.assertEqual(cpp.saldo_restante, Decimal('100.00'))
        self.assertEqual(cpp.monto_bs, Decimal('200.00'))


class MercanciaDanadaTests(RecepcionBase):
    def test_lo_danado_no_entra_al_stock_y_no_reduce_el_pendiente(self):
        recibir(self.compra, self.d['admin'], {self.det: (7, 3, 'Empaque roto')})
        self.compra.refresh_from_db(); self.det.refresh_from_db()
        self.assertEqual(self.stock(), 107)                       # solo las 7 buenas
        self.assertEqual(self.det.cantidad_recibida, 7)
        self.assertEqual(self.det.cantidad_danada, 3)
        self.assertEqual(self.det.pendiente, 13)                  # proveedor debe reponer
        self.assertEqual(self.compra.total_recibido, Decimal('70.00'))
        self.assertEqual(self.compra.estado, 'parcial')

    def test_el_motivo_del_dano_es_obligatorio(self):
        with self.assertRaises(ValidationError):
            recibir(self.compra, self.d['admin'], {self.det: (7, 3, '')})
        self.assertEqual(self.stock(), 100)

    def test_buenas_mas_danadas_no_pueden_superar_lo_pendiente(self):
        with self.assertRaises(ValidationError):
            recibir(self.compra, self.d['admin'], {self.det: (15, 6, 'Roto')})

    def test_si_solo_llega_mercancia_danada_la_orden_sigue_aprobada(self):
        recibir(self.compra, self.d['admin'], {self.det: (0, 5, 'Todo vencido')})
        self.compra.refresh_from_db()
        self.assertEqual(self.compra.estado, 'aprobada')
        self.assertEqual(self.stock(), 100)
        self.assertEqual(self.compra.total_recibido, Decimal('0.00'))
        self.assertEqual(self.compra.recepciones.count(), 1)

    def test_reposicion_del_proveedor_completa_la_orden(self):
        recibir(self.compra, self.d['admin'], {self.det: (7, 3, 'Roto')}, ref='G-1')
        recibir(self.compra, self.d['admin'], {self.det: (13, 0, '')}, ref='G-2')
        self.compra.refresh_from_db()
        self.assertEqual(self.compra.estado, 'recibida')
        self.assertEqual(self.stock(), 120)
        self.assertEqual(self.compra.total_recibido, Decimal('200.00'))

    def test_el_kardex_registra_solo_lo_aceptado(self):
        recibir(self.compra, self.d['admin'], {self.det: (7, 3, 'Roto')})
        mov = MovimientoInventario.objects.filter(producto=self.d['arroz']).latest('id')
        self.assertEqual(mov.cantidad, 7)
        self.assertEqual(mov.stock_resultante, 107)


class CierreYAnulacionTests(RecepcionBase):
    def test_cerrar_con_faltante_termina_la_orden_sin_tocar_stock_ni_deuda(self):
        recibir(self.compra, self.d['admin'], {self.det: (10, 0, '')},
                modalidad='credito', vence=date.today() + timedelta(days=10))
        services.cerrar_con_faltante(self.compra.pk, self.d['admin'],
                                     'El proveedor se quedó sin existencias')
        self.compra.refresh_from_db()
        cpp = CuentaPorPagar.objects.get(compra=self.compra)
        self.assertEqual(self.compra.estado, 'recibida')
        self.assertTrue(self.compra.cerrada_con_faltante)
        self.assertEqual(self.compra.unidades_pendientes, 10)     # queda documentado
        self.assertEqual(cpp.monto_bs, Decimal('100.00'))
        self.assertEqual(self.stock(), 110)
        # ya no admite más entregas
        with self.assertRaises(ValidationError):
            recibir(self.compra, self.d['admin'], {self.det: (1, 0, '')})

    def test_cerrar_con_faltante_exige_motivo(self):
        recibir(self.compra, self.d['admin'], {self.det: (10, 0, '')})
        with self.assertRaises(ValidationError):
            services.cerrar_con_faltante(self.compra.pk, self.d['admin'], 'corto')

    def test_solo_se_cierra_con_faltante_una_orden_parcial(self):
        with self.assertRaises(ValidationError):   # aprobada, nada recibido
            services.cerrar_con_faltante(self.compra.pk, self.d['admin'], 'motivo suficiente')

    def test_anular_orden_aprobada_sin_entrega(self):
        services.anular_orden_aprobada(self.compra.pk, self.d['admin'], 'El proveedor nunca entregó')
        self.compra.refresh_from_db()
        self.assertEqual(self.compra.estado, 'cancelada')
        self.assertEqual(self.stock(), 100)

    def test_no_se_anula_una_orden_con_mercancia_recibida(self):
        recibir(self.compra, self.d['admin'], {self.det: (10, 0, '')})
        with self.assertRaises(ValidationError):
            services.anular_orden_aprobada(self.compra.pk, self.d['admin'], 'motivo suficiente')


class VariosProductosTests(TestCase):
    def test_renglones_independientes_en_una_misma_orden(self):
        d = crear_datos_base()
        compra = crear_compra_aprobada(d, [(d['arroz'], 20, '10.00'), (d['aceite'], 10, '20.00')])
        d_arroz = compra.detalles.get(producto=d['arroz'])
        d_aceite = compra.detalles.get(producto=d['aceite'])
        recibir(compra, d['admin'], {d_arroz: (20, 0, ''), d_aceite: (4, 1, 'Botella rota')})
        compra.refresh_from_db()
        self.assertEqual(compra.estado, 'parcial')
        self.assertEqual(compra.unidades_pendientes, 6 + 0 + 0 + 0)
        self.assertEqual(compra.total_recibido, Decimal('280.00'))      # 20*10 + 4*20
        d['arroz'].refresh_from_db(); d['aceite'].refresh_from_db()
        self.assertEqual((d['arroz'].stock_actual, d['aceite'].stock_actual), (120, 54))


class RecepcionVistasTests(RecepcionBase):
    def _post(self, cliente, **extra):
        datos = {
            'referencia_documento': 'GUIA-77', 'modalidad_pago': 'contado',
            'fecha_recepcion': timezone.localtime().strftime('%Y-%m-%dT%H:%M'),
            f'aceptada_{self.det.pk}': '10', f'danada_{self.det.pk}': '0',
            f'motivo_{self.det.pk}': '',
        }
        datos.update(extra)
        return cliente.post(reverse('compras:recibir_compra', args=[self.compra.pk]), datos)

    def test_flujo_completo_por_http(self):
        self.client.force_login(self.d['admin'])
        self.assertEqual(self.client.get(reverse('compras:recibir_compra', args=[self.compra.pk])).status_code, 200)
        r = self._post(self.client)
        self.assertRedirects(r, reverse('compras:detalle_compra', args=[self.compra.pk]))
        self.compra.refresh_from_db()
        self.assertEqual(self.compra.estado, 'parcial')
        # el detalle y la lista se renderizan con la entrega parcial
        det = self.client.get(reverse('compras:detalle_compra', args=[self.compra.pk]))
        self.assertContains(det, 'Recibida parcialmente')
        self.assertContains(det, 'Historial de entregas')
        self.assertEqual(self.client.get(reverse('compras:lista_compras')).status_code, 200)
        self.assertEqual(self.client.get(reverse('compras:lista_compras') + '?estado=parcial').status_code, 200)
        # segunda entrega: la modalidad queda bloqueada y se muestra en el formulario
        form = self.client.get(reverse('compras:recibir_compra', args=[self.compra.pk]))
        self.assertContains(form, 'Pactada en la primera entrega')

    def test_exceso_por_http_no_cambia_nada(self):
        self.client.force_login(self.d['admin'])
        r = self._post(self.client, **{f'aceptada_{self.det.pk}': '99'})
        self.assertEqual(r.status_code, 200)                       # vuelve al formulario
        self.assertEqual(self.stock(), 100)
        self.assertContains(r, 'solo quedan 20')

    def test_encargado_no_puede_recibir(self):
        self.client.force_login(self.d['encargado'])
        r = self._post(self.client)
        self.assertEqual(r.status_code, 302)
        self.compra.refresh_from_db()
        self.assertEqual(self.compra.estado, 'aprobada')

    def test_cerrar_y_anular_por_http(self):
        self.client.force_login(self.d['admin'])
        self._post(self.client)                                    # queda parcial
        url = reverse('compras:cerrar_faltante', args=[self.compra.pk])
        self.assertEqual(self.client.get(url).status_code, 200)
        self.client.post(url, {'motivo': 'El proveedor no tiene más mercancía'})
        self.compra.refresh_from_db()
        self.assertTrue(self.compra.cerrada_con_faltante)

        otra = crear_compra_aprobada(self.d, [(self.d['arroz'], 5, '10.00')])
        url = reverse('compras:anular_compra', args=[otra.pk])
        self.client.post(url, {'motivo': 'Nunca llegó el camión del proveedor'})
        otra.refresh_from_db()
        self.assertEqual(otra.estado, 'cancelada')

    def test_excel_de_compras_con_parcial(self):
        self.client.force_login(self.d['admin'])
        self._post(self.client)
        r = self.client.get(reverse('compras:lista_compras') + '?export=csv')
        self.assertEqual(r.status_code, 200)
        self.assertIn('spreadsheetml', r['Content-Type'])
