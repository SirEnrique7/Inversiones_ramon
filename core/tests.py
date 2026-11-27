"""
SUITE DE REGRESIÓN: todo lo que ya funcionaba antes del módulo de ajustes y
recepciones debe seguir funcionando exactamente igual.

Ejecutar:  python manage.py test --settings=inversiones_ramon.settings_test
"""
import io
import re
from datetime import date, timedelta
from decimal import Decimal
from unittest.mock import patch

from django.core import mail
from django.db import IntegrityError
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from openpyxl import load_workbook

from core import checks
from core.models import AuditoriaAccion, TasaCambio, Usuario
from core.models_bimonetario import CuentaPorCobrar
from core.tests_helpers import crear_compra_aprobada, crear_datos_base
from inventario.models import HistorialPrecio, Producto
from ventas.models import Venta


def payload_venta(producto, cantidad, precio='15.00', metodo='punto', ref='12345678',
                  cliente='', vence=''):
    return {
        'cliente': cliente, 'metodo_pago': metodo, 'referencia_pago': ref,
        'fecha_estimada_pago': vence, 'observacion': '',
        'detalleventa_set-TOTAL_FORMS': '1', 'detalleventa_set-INITIAL_FORMS': '0',
        'detalleventa_set-MIN_NUM_FORMS': '0', 'detalleventa_set-MAX_NUM_FORMS': '1000',
        'detalleventa_set-0-producto': producto.pk, 'detalleventa_set-0-cantidad': str(cantidad),
        'detalleventa_set-0-precio_unitario': precio, 'detalleventa_set-0-DELETE': '',
    }


class AutenticacionTests(TestCase):
    def setUp(self):
        self.d = crear_datos_base()
        # El login dispara un hilo que consulta al BCV; en pruebas (SQLite en memoria) ese
        # hilo choca con la transacción del test. En producción (PostgreSQL) no ocurre.
        p = patch('core.views.actualizar_tasa_hoy')
        p.start()
        self.addCleanup(p.stop)

    def test_login_correcto_e_incorrecto(self):
        c = Client()
        r = c.post(reverse('core:login'), {'username': 'admin', 'password': 'mala'})
        self.assertEqual(r.status_code, 200)
        self.assertFalse(r.wsgi_request.user.is_authenticated)
        r = c.post(reverse('core:login'), {'username': 'admin', 'password': 'Admin1234!'})
        self.assertEqual(r.status_code, 302)

    def test_bloqueo_tras_cinco_intentos(self):
        c = Client()
        for _ in range(5):
            c.post(reverse('core:login'), {'username': 'admin', 'password': 'mala'})
        r = c.post(reverse('core:login'), {'username': 'admin', 'password': 'Admin1234!'})
        self.assertFalse(r.wsgi_request.user.is_authenticated)

    def test_rutas_protegidas_y_roles(self):
        self.assertEqual(Client().get(reverse('core:dashboard')).status_code, 302)
        self.client.force_login(self.d['encargado'])
        self.assertEqual(self.client.get(reverse('core:lista_usuarios')).status_code, 302)
        self.assertEqual(self.client.get(reverse('core:dashboard')).status_code, 200)
        self.client.force_login(self.d['admin'])
        self.assertEqual(self.client.get(reverse('core:lista_usuarios')).status_code, 200)

    def test_auditoria_inmutable(self):
        AuditoriaAccion.registrar(usuario=self.d['admin'], accion='login', descripcion='x')
        log = AuditoriaAccion.objects.first()
        log.descripcion = 'hack'
        with self.assertRaises(ValueError):
            log.save()


class RecuperarPasswordTests(TestCase):
    def setUp(self):
        self.d = crear_datos_base()

    def test_flujo_completo_y_enlace_de_un_solo_uso(self):
        self.client.post(reverse('core:recuperar_password'), {'email': 'admin@test.com'})
        self.assertEqual(len(mail.outbox), 1)
        ruta = re.search(r'https?://[^/\s]+(/auth/reset/[^\s]+)', mail.outbox[0].body).group(1)
        self.assertEqual(self.client.get(ruta).status_code, 200)
        self.client.post(ruta, {'new_password1': 'NuevaClave2026!', 'new_password2': 'NuevaClave2026!'})
        self.assertFalse(Client().login(username='admin', password='Admin1234!'))
        self.assertTrue(Client().login(username='admin', password='NuevaClave2026!'))
        r = self.client.get(ruta, follow=True)                       # reutilizar el enlace
        self.assertContains(r, 'inválido')

    def test_mismo_mensaje_exista_o_no_el_correo_y_no_escribe_a_inactivos(self):
        r1 = self.client.post(reverse('core:recuperar_password'), {'email': 'admin@test.com'}, follow=True)
        n1 = len(mail.outbox)
        r2 = self.client.post(reverse('core:recuperar_password'), {'email': 'nadie@x.com'}, follow=True)
        self.assertEqual(len(mail.outbox), n1)
        self.assertEqual([str(m) for m in r1.context['messages']], [str(m) for m in r2.context['messages']])
        Usuario.objects.filter(username='encargado').update(is_active=False)
        self.client.post(reverse('core:recuperar_password'), {'email': 'enc@test.com'})
        self.assertEqual(len(mail.outbox), n1)

    def test_token_manipulado_no_rompe(self):
        for ruta in ('/auth/reset/AAAA/token-falso/', '/auth/reset/OTk5OTk5/algo/'):
            self.assertIn(self.client.get(ruta).status_code, (200, 302))

    def test_fallo_de_smtp_se_registra_pero_no_se_muestra(self):
        with patch('core.views.send_mail', side_effect=Exception('SMTPAuthenticationError')):
            with self.assertLogs('core.views', level='ERROR') as cap:
                r = self.client.post(reverse('core:recuperar_password'), {'email': 'admin@test.com'}, follow=True)
        self.assertEqual(r.status_code, 200)
        self.assertNotContains(r, 'SMTP')
        self.assertTrue(any('No se pudo enviar' in m for m in cap.output))


class VentasRegresionTests(TestCase):
    def setUp(self):
        self.d = crear_datos_base()
        self.client.force_login(self.d['admin'])
        self.arroz = self.d['arroz']

    def stock(self):
        self.arroz.refresh_from_db()
        return self.arroz.stock_actual

    def test_venta_contado_descuenta_stock_y_calcula_iva(self):
        self.client.post(reverse('ventas:crear_venta'), payload_venta(self.arroz, 5))
        v = Venta.objects.get()
        self.assertEqual(self.stock(), 95)
        self.assertEqual(v.subtotal_bs, Decimal('75.00'))
        self.assertEqual(v.iva_bs, Decimal('12.00'))                    # 16 %
        self.assertEqual(v.total_bs, Decimal('87.00'))

    def test_stock_insuficiente_rechaza_toda_la_venta(self):
        self.client.post(reverse('ventas:crear_venta'), payload_venta(self.arroz, 500))
        self.assertEqual((Venta.objects.count(), self.stock()), (0, 100))

    def test_credito_exige_cliente_y_fecha_y_genera_cuenta_por_cobrar(self):
        cli = self.d['cliente']
        self.client.post(reverse('ventas:crear_venta'), payload_venta(self.arroz, 2, metodo='credito', ref=''))
        self.assertEqual(Venta.objects.count(), 0)                       # sin cliente ni fecha
        self.client.post(reverse('ventas:crear_venta'),
                         payload_venta(self.arroz, 2, metodo='credito', ref='', cliente=cli.pk,
                                       vence=str(date.today() + timedelta(days=10))))
        v = Venta.objects.get()
        cpc = CuentaPorCobrar.objects.get(venta=v)
        self.assertEqual(cpc.monto_bs, v.total_bs)

    def test_cancelar_venta_devuelve_stock(self):
        self.client.post(reverse('ventas:crear_venta'), payload_venta(self.arroz, 5))
        v = Venta.objects.get()
        self.client.post(reverse('ventas:cancelar_venta', args=[v.pk]))
        v.refresh_from_db()
        self.assertEqual((v.estado, self.stock()), ('cancelada', 100))

    def test_pago_total_de_cuenta_por_cobrar_marca_venta_pagada(self):
        cli = self.d['cliente']
        self.client.post(reverse('ventas:crear_venta'),
                         payload_venta(self.arroz, 2, metodo='credito', ref='', cliente=cli.pk,
                                       vence=str(date.today() + timedelta(days=10))))
        cpc = CuentaPorCobrar.objects.get()
        self.client.post(reverse('core:registrar_pago_cliente', args=[cpc.pk]),
                         {'monto_bs': '10.00', 'referencia': 'R1', 'tasa_bcv': '50.00'})
        cpc.refresh_from_db()
        self.assertEqual(cpc.estado, 'abonada')
        self.client.post(reverse('core:registrar_pago_cliente', args=[cpc.pk]),
                         {'monto_bs': str(cpc.saldo_restante), 'referencia': 'R2', 'tasa_bcv': '50.00'})
        cpc.refresh_from_db(); v = Venta.objects.get()
        self.assertEqual((cpc.estado, v.estado), ('saldada', 'pagada'))

    def test_venta_pantallas(self):
        self.client.post(reverse('ventas:crear_venta'), payload_venta(self.arroz, 1))
        v = Venta.objects.get()
        for url in (reverse('ventas:lista_ventas'), reverse('ventas:detalle_venta', args=[v.pk]),
                    reverse('ventas:crear_venta')):
            self.assertEqual(self.client.get(url).status_code, 200, url)


class ComprasRegresionTests(TestCase):
    def setUp(self):
        self.d = crear_datos_base()

    def crear_por_http(self, usuario):
        self.client.force_login(usuario)
        return self.client.post(reverse('compras:crear_compra'), {
            'proveedor': self.d['proveedor'].pk, 'observacion': 'x', 'fecha_estimada': '2030-01-01',
            'form-TOTAL_FORMS': '1', 'form-INITIAL_FORMS': '0', 'form-MIN_NUM_FORMS': '1',
            'form-MAX_NUM_FORMS': '1000', 'form-0-producto': self.d['arroz'].pk,
            'form-0-cantidad_pedida': '20', 'form-0-precio_unitario': '10.00', 'form-0-DELETE': ''})

    def test_crear_aprobar_y_permisos(self):
        from compras.models import Compra
        self.crear_por_http(self.d['encargado'])
        c = Compra.objects.get()
        self.assertEqual((c.estado, c.total), ('pendiente', Decimal('200.00')))
        self.client.post(reverse('compras:aprobar_compra', args=[c.pk]), {'decision': 'aprobada'})
        c.refresh_from_db()
        self.assertEqual(c.estado, 'pendiente')                         # el encargado no aprueba
        self.client.force_login(self.d['admin'])
        self.client.post(reverse('compras:aprobar_compra', args=[c.pk]), {'decision': 'aprobada', 'motivo_rechazo': ''})
        c.refresh_from_db()
        self.assertEqual(c.estado, 'aprobada')

    def test_cancelar_pendiente_si_recibida_no(self):
        from compras.models import Compra
        self.crear_por_http(self.d['admin'])
        c = Compra.objects.get()
        self.client.post(reverse('compras:cancelar_compra', args=[c.pk]))
        c.refresh_from_db()
        self.assertEqual(c.estado, 'cancelada')
        recibida = crear_compra_aprobada(self.d, [(self.d['arroz'], 5, '10.00')])
        Compra.objects.filter(pk=recibida.pk).update(estado='recibida')
        self.client.post(reverse('compras:cancelar_compra', args=[recibida.pk]))
        recibida.refresh_from_db()
        self.assertEqual(recibida.estado, 'recibida')

    def test_compra_sin_productos_se_rechaza(self):
        from compras.models import Compra
        self.client.force_login(self.d['admin'])
        self.client.post(reverse('compras:crear_compra'), {
            'proveedor': self.d['proveedor'].pk, 'observacion': '',
            'form-TOTAL_FORMS': '0', 'form-INITIAL_FORMS': '0', 'form-MIN_NUM_FORMS': '1',
            'form-MAX_NUM_FORMS': '1000'})
        self.assertEqual(Compra.objects.count(), 0)

    def test_pago_de_cuenta_por_pagar_desde_la_compra(self):
        from compras import services
        from core.models_bimonetario import CuentaPorPagar
        c = crear_compra_aprobada(self.d, [(self.d['arroz'], 20, '10.00')])
        services.procesar_recepcion(
            c.pk, self.d['admin'], fecha_recepcion=None, referencia_documento='G-1', modalidad_pago='credito',
            fecha_vencimiento=date.today() + timedelta(days=5), observacion='',
            lineas={c.detalles.get().pk: {'aceptada': 20, 'danada': 0, 'motivo': ''}})
        cpp = CuentaPorPagar.objects.get(compra=c)
        self.client.force_login(self.d['admin'])
        det = self.client.get(reverse('compras:detalle_compra', args=[c.pk]))
        self.assertContains(det, 'Registrar pago')
        r = self.client.post(reverse('core:registrar_abono_proveedor', args=[cpp.pk]),
                             {'monto_bs': str(cpp.saldo_restante), 'referencia': 'REF-1', 'tasa_bcv': '50.00',
                              'next': reverse('compras:detalle_compra', args=[c.pk])})
        self.assertRedirects(r, reverse('compras:detalle_compra', args=[c.pk]))
        cpp.refresh_from_db(); c.refresh_from_db()
        self.assertEqual((cpp.estado, c.pagado), ('saldada', True))


class InventarioRegresionTests(TestCase):
    def setUp(self):
        self.d = crear_datos_base()
        self.client.force_login(self.d['admin'])

    def test_herencia_de_dias_de_cobertura(self):
        cat = self.d['categoria']
        cat.dias_cobertura_default = 14
        cat.save()
        p = self.d['arroz']
        p.dias_cobertura = None
        p.save()
        self.assertEqual(p.dias_cobertura_efectivo, 14)
        p.dias_cobertura = 3
        self.assertEqual(p.dias_cobertura_efectivo, 3)

    def test_historial_de_precios(self):
        p = self.d['arroz']
        self.client.post(reverse('inventario:editar_producto', args=[p.pk]), {
            'nombre': p.nombre, 'descripcion': '', 'categoria': p.categoria_id, 'proveedor': p.proveedor_id,
            'precio_compra': '11.00', 'precio_venta': '16.00', 'stock_minimo': '20', 'dias_cobertura': '',
            'activo': 'on'})
        self.assertEqual(HistorialPrecio.objects.filter(producto=p).count(), 2)
        h = HistorialPrecio.objects.first()
        h.precio_nuevo = 1
        with self.assertRaises(ValueError):
            h.save()

    def test_desactivar_con_stock_exige_confirmacion(self):
        p = self.d['arroz']
        self.client.post(reverse('inventario:desactivar_producto', args=[p.pk]), {})
        p.refresh_from_db()
        self.assertTrue(p.activo)
        self.client.post(reverse('inventario:desactivar_producto', args=[p.pk]), {'confirmar_stock': 'si'})
        p.refresh_from_db()
        self.assertFalse(p.activo)

    def test_apis_json(self):
        p = self.d['arroz']
        r = self.client.get(reverse('inventario:api_producto') + f'?producto={p.pk}')
        self.assertEqual(r.json()['stock'], 100)
        self.assertEqual(self.client.get(reverse('inventario:api_producto')).status_code, 400)
        self.assertEqual(self.client.get(reverse('inventario:api_producto') + '?producto=9999').status_code, 404)
        self.assertEqual(self.client.get(f'/ventas/api/stock/?producto={p.pk}').status_code, 200)
        self.assertEqual(self.client.get(reverse('inventario:api_sugerencia') + f'?producto={p.pk}').status_code, 200)

    def test_pantallas_de_inventario(self):
        p = self.d['arroz']
        for url in (reverse('inventario:dashboard'), reverse('inventario:lista_productos'),
                    reverse('inventario:detalle_producto', args=[p.pk]), reverse('inventario:lista_categorias'),
                    reverse('inventario:lista_proveedores'), reverse('inventario:lista_solicitudes'),
                    reverse('inventario:crear_producto'), reverse('inventario:editar_producto', args=[p.pk])):
            self.assertEqual(self.client.get(url).status_code, 200, url)

    def test_solicitud_de_inventario_aprobada_suma_stock_y_deja_kardex(self):
        from inventario.models import SolicitudInventario, MovimientoInventario
        p = self.d['arroz']
        s = SolicitudInventario.objects.create(empleado=self.d['encargado'], producto=p, cantidad_solicitada=15)
        self.client.post(reverse('inventario:responder_solicitud', args=[s.pk]),
                         {'decision': 'aprobada', 'observacion': 'ok'})
        p.refresh_from_db()
        self.assertEqual(p.stock_actual, 115)
        mov = MovimientoInventario.objects.filter(producto=p).latest('id')
        self.assertEqual((mov.stock_anterior, mov.stock_resultante), (100, 115))


class ReportesYExcelRegresionTests(TestCase):
    def setUp(self):
        self.d = crear_datos_base()
        self.client.force_login(self.d['admin'])
        self.client.post(reverse('ventas:crear_venta'), payload_venta(self.d['arroz'], 3))

    def test_todos_los_reportes_responden(self):
        for nombre in ('index', 'ventas', 'compras', 'inventario', 'financiero', 'tendencias',
                       'abastecimiento', 'margen'):
            self.assertEqual(self.client.get(reverse(f'reportes:{nombre}')).status_code, 200, nombre)

    def test_filtros_invalidos_no_rompen(self):
        self.assertEqual(self.client.get(reverse('reportes:abastecimiento') + '?proveedor=hack!!').status_code, 200)
        self.assertEqual(self.client.get(reverse('reportes:compras') + '?proveedor=<script>').status_code, 200)

    def test_reporte_de_ventas_muestra_la_fecha_por_dia(self):
        r = self.client.get(reverse('reportes:ventas'))
        self.assertContains(r, date.today().strftime('%d/%m/%Y'))

    def test_exportaciones_a_excel(self):
        for url, hoja in ((reverse('ventas:lista_ventas'), 'Ventas'),
                          (reverse('compras:lista_compras'), 'Compras'),
                          (reverse('inventario:lista_productos'), 'Productos')):
            r = self.client.get(url + '?export=csv')
            self.assertEqual(r.status_code, 200)
            wb = load_workbook(io.BytesIO(r.content))
            self.assertIn(hoja, wb.sheetnames)
            self.assertTrue(wb[hoja].cell(1, 1).value)


class SeguridadYProduccionTests(TestCase):
    def setUp(self):
        self.d = crear_datos_base()

    def test_xss_en_nombre_de_producto_queda_neutralizado_en_el_dashboard(self):
        Producto.objects.create(nombre="Bug'); alert(1); //", precio_compra=1, precio_venta=2,
                                stock_actual=1, stock_minimo=50, categoria=self.d['categoria'],
                                proveedor=self.d['proveedor'])
        self.client.force_login(self.d['admin'])
        r = self.client.get(reverse('core:dashboard'))
        self.assertEqual(r.status_code, 200)
        self.assertNotContains(r, "'); alert(1); //")
        self.assertContains(r, '\\u0027')

    def test_nueva_plantilla_de_ajustes_no_usa_safe(self):
        import pathlib
        raiz = pathlib.Path(__file__).resolve().parent.parent
        ofensores = [str(p) for p in raiz.rglob('*.html') if '|safe' in p.read_text(encoding='utf-8')]
        self.assertEqual(ofensores, [])

    def test_condicion_de_carrera_de_la_tasa_bcv(self):
        from core.bcv_scraper import actualizar_tasa_hoy
        TasaCambio.objects.filter(fecha=date.today()).delete()
        original = TasaCambio.objects.create

        def create_que_pierde_la_carrera(**kw):
            original(**kw)                   # "otro hilo" ya la creó
            raise IntegrityError('UNIQUE constraint failed: core_tasacambio.fecha')

        # La función cierra SU conexión al terminar (correcto en el hilo del login); aquí se
        # sustituye para no cerrar la conexión de la propia prueba (PostgreSQL sí la cerraría).
        with patch('core.bcv_scraper.extraer_tasa_bcv', return_value=Decimal('62.75')), \
             patch('core.bcv_scraper.connection'), \
             patch.object(TasaCambio.objects, 'create', side_effect=create_que_pierde_la_carrera):
            tasa, creada = actualizar_tasa_hoy()
        self.assertEqual((tasa, creada), (Decimal('62.75'), False))
        self.assertEqual(TasaCambio.objects.filter(fecha=date.today()).count(), 1)

    @override_settings(DEBUG=False, CSRF_TRUSTED_ORIGINS=[])
    def test_check_csrf_trusted_origins(self):
        self.assertEqual([e.id for e in checks.check_csrf_trusted_origins_en_produccion(None)], ['core.W001'])

    @override_settings(DEBUG=False, SECRET_KEY='django-insecure-abc')
    def test_check_secret_key_insegura(self):
        self.assertEqual([e.id for e in checks.check_secret_key_por_defecto(None)], ['core.E001'])

    @override_settings(DEBUG=False, CSRF_TRUSTED_ORIGINS=['https://x.com'], SECRET_KEY='clave-real-larga')
    def test_checks_en_silencio_con_config_correcta(self):
        self.assertEqual(checks.check_csrf_trusted_origins_en_produccion(None), [])
        self.assertEqual(checks.check_secret_key_por_defecto(None), [])

    @override_settings(DEBUG=False)
    def test_pagina_404_personalizada(self):
        r = Client(raise_request_exception=False).get('/no-existe-xyz/')
        self.assertEqual(r.status_code, 404)
        self.assertContains(r, 'Inversiones Ramón', status_code=404)

    def test_dashboard_para_ambos_roles(self):
        for u in (self.d['admin'], self.d['encargado']):
            self.client.force_login(u)
            self.assertEqual(self.client.get(reverse('core:dashboard')).status_code, 200)

    def test_cuentas_y_auditoria_responden(self):
        self.client.force_login(self.d['admin'])
        for nombre in ('lista_cuentas_cobrar', 'lista_cuentas_pagar', 'lista_clientes', 'auditoria', 'historial_tasa'):
            try:
                url = reverse(f'core:{nombre}')
            except Exception:
                continue
            self.assertEqual(self.client.get(url).status_code, 200, nombre)
