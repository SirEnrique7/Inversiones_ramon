"""
Pruebas de AJUSTES DE INVENTARIO, KARDEX y TOMA DE INVENTARIO FÍSICO.

Ejecutar:  python manage.py test inventario --settings=inversiones_ramon.settings_test
"""
from decimal import Decimal

from django.contrib import admin as django_admin
from django.core.exceptions import ValidationError
from django.test import TestCase
from django.urls import reverse

from core.models import AuditoriaAccion
from core.tests_helpers import crear_datos_base

from . import services
from .forms import AjusteInventarioForm
from .models import (AjusteInventario, ConteoFisico, MovimientoInventario, Producto)


def nuevo_ajuste(datos, usuario, producto=None, motivo='merma', sentido='salida', cantidad=5,
                 descripcion='Cajas dañadas por humedad en bodega'):
    producto = producto or datos['arroz']
    a = AjusteInventario(producto=producto, motivo=motivo, sentido=sentido, cantidad=cantidad,
                         descripcion=descripcion, costo_unitario=producto.precio_compra,
                         solicitado_por=usuario)
    a.full_clean(exclude=['numero'])
    a.save()
    return a


class AjusteLogicaTests(TestCase):
    def setUp(self):
        self.d = crear_datos_base()
        self.arroz = self.d['arroz']          # stock 100, costo 10

    def stock(self):
        self.arroz.refresh_from_db()
        return self.arroz.stock_actual

    def test_ajuste_pendiente_no_toca_el_stock(self):
        a = nuevo_ajuste(self.d, self.d['encargado'])
        self.assertEqual(a.estado, 'pendiente')
        self.assertTrue(a.numero.startswith('AJ-'))
        self.assertEqual(self.stock(), 100)
        self.assertEqual(a.valor_bs, Decimal('50.00'))            # 5 × 10

    def test_aprobar_salida_descuenta_y_deja_kardex(self):
        a = nuevo_ajuste(self.d, self.d['encargado'], cantidad=8)
        a.aprobar(self.d['admin'])
        self.assertEqual(self.stock(), 92)
        a.refresh_from_db()
        self.assertEqual((a.estado, a.stock_anterior, a.stock_nuevo), ('aprobado', 100, 92))
        self.assertEqual(a.resuelto_por, self.d['admin'])
        mov = MovimientoInventario.objects.filter(producto=self.arroz).latest('id')
        self.assertEqual((mov.tipo, mov.cantidad, mov.stock_anterior, mov.stock_resultante),
                         ('ajuste_neg', 8, 100, 92))
        self.assertEqual(mov.referencia, a.numero)

    def test_aprobar_entrada_suma(self):
        a = nuevo_ajuste(self.d, self.d['admin'], motivo='sobrante', sentido='entrada', cantidad=4,
                         descripcion='Aparecieron 4 unidades en otro anaquel')
        a.aprobar(self.d['admin'])
        self.assertEqual(self.stock(), 104)
        self.assertEqual(MovimientoInventario.objects.filter(producto=self.arroz).latest('id').tipo, 'ajuste_pos')

    def test_no_se_puede_aprobar_dos_veces(self):
        a = nuevo_ajuste(self.d, self.d['encargado'], cantidad=8)
        a.aprobar(self.d['admin'])
        with self.assertRaises(ValidationError):
            a.aprobar(self.d['admin'])
        otra_copia = AjusteInventario.objects.get(pk=a.pk)
        with self.assertRaises(ValidationError):
            otra_copia.aprobar(self.d['admin'])
        self.assertEqual(self.stock(), 92)                        # se descontó UNA sola vez

    def test_stock_nunca_queda_negativo_al_aprobar(self):
        a = nuevo_ajuste(self.d, self.d['encargado'], cantidad=80)
        # mientras tanto se vendió casi todo
        Producto.objects.filter(pk=self.arroz.pk).update(stock_actual=30)
        with self.assertRaises(ValidationError):
            a.aprobar(self.d['admin'])
        self.assertEqual(self.stock(), 30)
        a.refresh_from_db()
        self.assertEqual(a.estado, 'pendiente')                   # sigue pendiente, sin cambios

    def test_rechazar_no_cambia_stock_y_exige_motivo(self):
        a = nuevo_ajuste(self.d, self.d['encargado'])
        with self.assertRaises(ValidationError):
            a.rechazar(self.d['admin'], 'no')
        a.rechazar(self.d['admin'], 'No hay evidencia de la merma')
        a.refresh_from_db()
        self.assertEqual(a.estado, 'rechazado')
        self.assertEqual(self.stock(), 100)
        self.assertFalse(MovimientoInventario.objects.filter(referencia=a.numero).exists())

    def test_un_ajuste_resuelto_es_inmutable(self):
        a = nuevo_ajuste(self.d, self.d['encargado'])
        a.aprobar(self.d['admin'])
        a2 = AjusteInventario.objects.get(pk=a.pk)
        a2.cantidad = 1
        with self.assertRaises(ValueError):
            a2.save()
        with self.assertRaises(ValidationError):                  # ni aprobar ni rechazar de nuevo
            a2.rechazar(self.d['admin'], 'cambio de opinión')

    def test_valorizacion_usa_el_costo_vigente_al_aprobar(self):
        a = nuevo_ajuste(self.d, self.d['encargado'], cantidad=10)
        Producto.objects.filter(pk=self.arroz.pk).update(precio_compra=Decimal('12.00'))
        a.aprobar(self.d['admin'])
        a.refresh_from_db()
        self.assertEqual(a.costo_unitario, Decimal('12.00'))
        self.assertEqual(a.valor_bs, Decimal('120.00'))


class AjusteFormularioTests(TestCase):
    def setUp(self):
        self.d = crear_datos_base()

    def form(self, **kw):
        datos = {'producto': self.d['arroz'].pk, 'motivo': 'merma', 'sentido': '', 'cantidad': 5,
                 'descripcion': 'Cajas dañadas por humedad'}
        datos.update(kw)
        return AjusteInventarioForm(datos)

    def test_el_sentido_se_infiere_del_motivo(self):
        f = self.form()
        self.assertTrue(f.is_valid(), f.errors)
        self.assertEqual(f.cleaned_data['sentido'], 'salida')
        f = self.form(motivo='sobrante')
        self.assertTrue(f.is_valid(), f.errors)
        self.assertEqual(f.cleaned_data['sentido'], 'entrada')

    def test_motivo_incompatible_con_sentido_se_rechaza(self):
        f = self.form(motivo='merma', sentido='entrada')
        self.assertFalse(f.is_valid())
        self.assertIn('sentido', f.errors)

    def test_motivos_ambiguos_exigen_sentido(self):
        self.assertFalse(self.form(motivo='error_registro').is_valid())
        self.assertTrue(self.form(motivo='error_registro', sentido='entrada').is_valid())

    def test_no_se_puede_descontar_mas_de_lo_que_hay(self):
        f = self.form(cantidad=101)
        self.assertFalse(f.is_valid())
        self.assertIn('cantidad', f.errors)

    def test_cantidad_cero_o_negativa_y_justificacion_corta(self):
        self.assertFalse(self.form(cantidad=0).is_valid())
        self.assertFalse(self.form(cantidad=-4).is_valid())
        self.assertFalse(self.form(descripcion='corto').is_valid())

    def test_producto_inactivo_no_es_elegible(self):
        Producto.objects.filter(pk=self.d['arroz'].pk).update(activo=False)
        self.assertFalse(self.form().is_valid())


class AjusteVistasTests(TestCase):
    def setUp(self):
        self.d = crear_datos_base()

    def post_ajuste(self, cliente, **kw):
        datos = {'producto': self.d['arroz'].pk, 'motivo': 'danio', 'sentido': '', 'cantidad': 6,
                 'descripcion': 'Se cayó el pallet en el montacargas'}
        datos.update(kw)
        return cliente.post(reverse('inventario:crear_ajuste'), datos)

    def stock(self):
        self.d['arroz'].refresh_from_db()
        return self.d['arroz'].stock_actual

    def test_encargado_solicita_y_el_stock_no_cambia(self):
        self.client.force_login(self.d['encargado'])
        self.assertEqual(self.client.get(reverse('inventario:crear_ajuste')).status_code, 200)
        r = self.post_ajuste(self.client)
        a = AjusteInventario.objects.get()
        self.assertRedirects(r, reverse('inventario:detalle_ajuste', args=[a.pk]))
        self.assertEqual((a.estado, self.stock()), ('pendiente', 100))
        self.assertTrue(AuditoriaAccion.objects.filter(accion='crear_ajuste').exists())

    def test_encargado_no_puede_aprobar_ni_rechazar(self):
        a = nuevo_ajuste(self.d, self.d['encargado'])
        self.client.force_login(self.d['encargado'])
        for nombre, extra in (('aprobar_ajuste', {}), ('rechazar_ajuste', {'motivo_rechazo': 'prueba x'})):
            r = self.client.post(reverse(f'inventario:{nombre}', args=[a.pk]), extra)
            self.assertEqual(r.status_code, 302)
        a.refresh_from_db()
        self.assertEqual((a.estado, self.stock()), ('pendiente', 100))

    def test_admin_aprueba_por_http(self):
        a = nuevo_ajuste(self.d, self.d['encargado'], cantidad=6)
        self.client.force_login(self.d['admin'])
        self.client.post(reverse('inventario:aprobar_ajuste', args=[a.pk]))
        self.assertEqual(self.stock(), 94)
        self.assertTrue(AuditoriaAccion.objects.filter(accion='aprobar_ajuste').exists())
        # aprobar de nuevo por HTTP no vuelve a descontar
        self.client.post(reverse('inventario:aprobar_ajuste', args=[a.pk]))
        self.assertEqual(self.stock(), 94)

    def test_admin_rechaza_por_http(self):
        a = nuevo_ajuste(self.d, self.d['encargado'])
        self.client.force_login(self.d['admin'])
        self.client.post(reverse('inventario:rechazar_ajuste', args=[a.pk]), {'motivo_rechazo': 'Sin sustento'})
        a.refresh_from_db()
        self.assertEqual((a.estado, a.motivo_rechazo), ('rechazado', 'Sin sustento'))
        self.assertEqual(self.stock(), 100)

    def test_admin_registra_y_aplica_en_un_paso(self):
        self.client.force_login(self.d['admin'])
        self.post_ajuste(self.client)
        a = AjusteInventario.objects.get()
        self.assertEqual((a.estado, self.stock()), ('aprobado', 94))

    def test_un_encargado_no_ve_ajustes_ajenos(self):
        a = nuevo_ajuste(self.d, self.d['admin'])
        self.client.force_login(self.d['encargado'])
        r = self.client.get(reverse('inventario:detalle_ajuste', args=[a.pk]))
        self.assertEqual(r.status_code, 302)
        lista = self.client.get(reverse('inventario:lista_ajustes'))
        self.assertNotContains(lista, a.numero)

    def test_listas_filtros_y_excel(self):
        a = nuevo_ajuste(self.d, self.d['encargado'])
        self.client.force_login(self.d['admin'])
        url = reverse('inventario:lista_ajustes')
        for q in ('', '?estado=pendiente', '?motivo=merma', '?q=Arroz', '?desde=2020-01-01&hasta=2099-01-01',
                  '?desde=basura&hasta=otra'):
            self.assertEqual(self.client.get(url + q).status_code, 200, q)
        self.assertContains(self.client.get(url), a.numero)
        r = self.client.get(url + '?export=excel')
        self.assertEqual(r.status_code, 200)
        self.assertIn('spreadsheetml', r['Content-Type'])

    def test_alerta_en_el_dashboard(self):
        nuevo_ajuste(self.d, self.d['encargado'])
        self.client.force_login(self.d['admin'])
        self.assertContains(self.client.get(reverse('core:dashboard')), 'espera su aprobación')

    def test_exceso_por_http_se_rechaza(self):
        self.client.force_login(self.d['admin'])
        r = self.post_ajuste(self.client, cantidad=500)
        self.assertEqual(r.status_code, 200)
        self.assertEqual((AjusteInventario.objects.count(), self.stock()), (0, 100))


class StockProtegidoTests(TestCase):
    """El stock ya no se puede cambiar 'a mano' sin pasar por un ajuste."""

    def setUp(self):
        self.d = crear_datos_base()

    def test_editar_producto_ignora_cambios_de_stock(self):
        p = self.d['arroz']
        self.client.force_login(self.d['admin'])
        r = self.client.post(reverse('inventario:editar_producto', args=[p.pk]), {
            'nombre': p.nombre, 'descripcion': '', 'categoria': p.categoria_id, 'proveedor': p.proveedor_id,
            'precio_compra': '10.00', 'precio_venta': '15.00', 'stock_actual': '999',
            'stock_minimo': '20', 'dias_cobertura': '', 'activo': 'on'})
        self.assertEqual(r.status_code, 302)
        p.refresh_from_db()
        self.assertEqual(p.stock_actual, 100)
        self.assertFalse(MovimientoInventario.objects.filter(producto=p, tipo='ajuste').exists())

    def test_el_formulario_de_edicion_muestra_el_campo_bloqueado(self):
        p = self.d['arroz']
        self.client.force_login(self.d['admin'])
        r = self.client.get(reverse('inventario:editar_producto', args=[p.pk]))
        self.assertContains(r, 'disabled')
        self.assertContains(r, 'Ajuste de inventario')

    def test_admin_de_django_tampoco_permite_editar_stock(self):
        ma = django_admin.site._registry[Producto]
        ro = ma.get_readonly_fields(None, self.d['arroz'])
        self.assertIn('stock_actual', ro)
        self.assertNotIn('stock_actual', ma.get_readonly_fields(None, None))   # al crear sí se puede

    def test_crear_producto_registra_stock_inicial_en_kardex(self):
        self.client.force_login(self.d['admin'])
        self.client.post(reverse('inventario:crear_producto'), {
            'nombre': 'Harina', 'descripcion': '', 'categoria': self.d['categoria'].pk,
            'proveedor': self.d['proveedor'].pk, 'precio_compra': '8.00', 'precio_venta': '12.00',
            'stock_actual': '30', 'stock_minimo': '5', 'dias_cobertura': '', 'activo': 'on'})
        mov = MovimientoInventario.objects.get(producto__nombre='Harina')
        self.assertEqual((mov.stock_anterior, mov.stock_resultante, mov.referencia), (0, 30, 'INICIAL'))


class KardexTests(TestCase):
    def setUp(self):
        self.d = crear_datos_base()

    def test_kardex_cuadra_tras_venta_ajuste_y_cancelacion(self):
        p = self.d['arroz']
        self.client.force_login(self.d['admin'])
        # 1) venta de 5 por HTTP
        r = self.client.post(reverse('ventas:crear_venta'), {
            'cliente': '', 'metodo_pago': 'punto', 'referencia_pago': '12345678',
            'fecha_estimada_pago': '', 'observacion': '',
            'detalleventa_set-TOTAL_FORMS': '1', 'detalleventa_set-INITIAL_FORMS': '0',
            'detalleventa_set-MIN_NUM_FORMS': '0', 'detalleventa_set-MAX_NUM_FORMS': '1000',
            'detalleventa_set-0-producto': p.pk, 'detalleventa_set-0-cantidad': '5',
            'detalleventa_set-0-precio_unitario': '15.00', 'detalleventa_set-0-DELETE': ''})
        p.refresh_from_db()
        self.assertEqual(p.stock_actual, 95)
        venta_mov = MovimientoInventario.objects.get(producto=p, tipo='salida')
        self.assertEqual((venta_mov.stock_anterior, venta_mov.stock_resultante), (100, 95))
        # 2) ajuste aprobado
        nuevo_ajuste(self.d, self.d['admin'], cantidad=3).aprobar(self.d['admin'])
        # 3) kardex consistente
        r = self.client.get(reverse('inventario:kardex_producto', args=[p.pk]))
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, 'Cuadra con el stock')
        self.assertEqual(r.context['entradas'], 0)
        self.assertEqual(r.context['salidas'], 8)

    def test_kardex_detecta_un_descuadre(self):
        p = self.d['arroz']
        nuevo_ajuste(self.d, self.d['admin'], cantidad=3).aprobar(self.d['admin'])
        Producto.objects.filter(pk=p.pk).update(stock_actual=1)   # alguien manipuló la BD directamente
        self.client.force_login(self.d['admin'])
        self.assertContains(self.client.get(reverse('inventario:kardex_producto', args=[p.pk])), 'No cuadra')

    def test_filtros_y_excel(self):
        p = self.d['arroz']
        nuevo_ajuste(self.d, self.d['admin'], cantidad=3).aprobar(self.d['admin'])
        self.client.force_login(self.d['encargado'])
        url = reverse('inventario:kardex_producto', args=[p.pk])
        for q in ('', '?tipo=ajuste_neg', '?desde=2020-01-01', '?desde=xx'):
            self.assertEqual(self.client.get(url + q).status_code, 200, q)
        self.assertIn('spreadsheetml', self.client.get(url + '?export=excel')['Content-Type'])


class ConteoFisicoTests(TestCase):
    def setUp(self):
        self.d = crear_datos_base()
        self.arroz, self.aceite = self.d['arroz'], self.d['aceite']     # 100 y 50

    def stock(self, p):
        p.refresh_from_db()
        return p.stock_actual

    def capturar(self, conteo, arroz, aceite):
        det = {x.producto_id: x.pk for x in conteo.detalles.all()}
        return services.guardar_capturas(conteo, {det[self.arroz.pk]: arroz, det[self.aceite.pk]: aceite})

    def test_abrir_toma_guarda_foto_del_sistema(self):
        c = services.abrir_conteo(self.d['admin'])
        self.assertEqual(c.detalles.count(), 2)
        self.assertEqual(c.detalles.get(producto=self.arroz).stock_sistema, 100)
        self.assertTrue(c.numero.startswith('CF-'))

    def test_solo_una_toma_abierta_a_la_vez(self):
        services.abrir_conteo(self.d['admin'])
        with self.assertRaises(ValidationError):
            services.abrir_conteo(self.d['admin'])

    def test_no_se_finaliza_con_productos_sin_contar(self):
        c = services.abrir_conteo(self.d['admin'])
        self.capturar(c, '98', '')
        with self.assertRaises(ValidationError):
            services.finalizar_conteo(c.pk, self.d['admin'])
        self.assertEqual(self.stock(self.arroz), 100)

    def test_capturas_invalidas_se_reportan(self):
        c = services.abrir_conteo(self.d['admin'])
        errores = self.capturar(c, '-4', 'abc')
        self.assertEqual(len(errores), 2)

    def test_finalizar_genera_ajustes_y_deja_el_stock_igual_al_conteo(self):
        c = services.abrir_conteo(self.d['admin'])
        self.capturar(c, '97', '55')                  # falta 3 de arroz, sobran 5 de aceite
        resumen = services.finalizar_conteo(c.pk, self.d['admin'])
        self.assertEqual(self.stock(self.arroz), 97)
        self.assertEqual(self.stock(self.aceite), 55)
        self.assertEqual(resumen['ajustes'], 2)
        self.assertEqual(resumen['valor_faltante'], Decimal('30.00'))   # 3 × 10
        self.assertEqual(resumen['valor_sobrante'], Decimal('100.00'))  # 5 × 20
        ajustes = AjusteInventario.objects.filter(conteo=c)
        self.assertEqual(ajustes.count(), 2)
        self.assertTrue(all(a.estado == 'aprobado' and a.motivo == 'conteo' for a in ajustes))
        c.refresh_from_db()
        self.assertEqual(c.estado, 'finalizado')
        self.assertEqual(c.detalles.get(producto=self.arroz).diferencia, -3)
        mov = MovimientoInventario.objects.filter(producto=self.arroz).latest('id')
        self.assertEqual((mov.stock_anterior, mov.stock_resultante), (100, 97))

    def test_si_coincide_no_se_genera_ajuste(self):
        c = services.abrir_conteo(self.d['admin'])
        self.capturar(c, '100', '50')
        resumen = services.finalizar_conteo(c.pk, self.d['admin'])
        self.assertEqual(resumen['ajustes'], 0)
        self.assertEqual(AjusteInventario.objects.count(), 0)

    def test_contar_cero_es_valido(self):
        c = services.abrir_conteo(self.d['admin'])
        self.capturar(c, '0', '50')
        services.finalizar_conteo(c.pk, self.d['admin'])
        self.assertEqual(self.stock(self.arroz), 0)

    def test_ventas_durante_el_conteo_no_se_ajustan_de_mas(self):
        c = services.abrir_conteo(self.d['admin'])           # foto: 100
        Producto.objects.filter(pk=self.arroz.pk).update(stock_actual=90)   # se vendieron 10
        self.capturar(c, '90', '50')                         # el conteo físico ya refleja la venta
        resumen = services.finalizar_conteo(c.pk, self.d['admin'])
        self.assertEqual(resumen['ajustes'], 0)
        self.assertEqual(self.stock(self.arroz), 90)

    def test_no_se_finaliza_dos_veces(self):
        c = services.abrir_conteo(self.d['admin'])
        self.capturar(c, '97', '50')
        services.finalizar_conteo(c.pk, self.d['admin'])
        with self.assertRaises(ValidationError):
            services.finalizar_conteo(c.pk, self.d['admin'])
        self.assertEqual(self.stock(self.arroz), 97)

    def test_filtro_por_categoria_y_anulacion(self):
        from .models import Categoria, Producto as P
        otra = Categoria.objects.create(nombre='Limpieza')
        P.objects.create(nombre='Cloro', precio_compra=3, precio_venta=5, stock_actual=7, stock_minimo=1,
                         categoria=otra, proveedor=self.d['proveedor'])
        c = services.abrir_conteo(self.d['admin'], categoria=otra)
        self.assertEqual(c.detalles.count(), 1)
        services.anular_conteo(c.pk)
        c.refresh_from_db()
        self.assertEqual(c.estado, 'anulado')
        self.assertEqual(self.stock(self.arroz), 100)
        with self.assertRaises(ValidationError):
            services.finalizar_conteo(c.pk, self.d['admin'])

    def test_flujo_http_y_permisos(self):
        self.client.force_login(self.d['encargado'])
        self.assertEqual(self.client.get(reverse('inventario:lista_conteos')).status_code, 302)
        self.client.force_login(self.d['admin'])
        self.assertEqual(self.client.get(reverse('inventario:lista_conteos')).status_code, 200)
        r = self.client.post(reverse('inventario:nuevo_conteo'), {'categoria': '', 'observacion': 'cierre'})
        c = ConteoFisico.objects.get()
        self.assertRedirects(r, reverse('inventario:capturar_conteo', args=[c.pk]))
        self.assertEqual(self.client.get(reverse('inventario:capturar_conteo', args=[c.pk])).status_code, 200)
        det = {x.producto_id: x.pk for x in c.detalles.all()}
        self.client.post(reverse('inventario:capturar_conteo', args=[c.pk]), {
            f'fisico_{det[self.arroz.pk]}': '95', f'fisico_{det[self.aceite.pk]}': '50', 'accion': 'finalizar'})
        c.refresh_from_db()
        self.assertEqual((c.estado, self.stock(self.arroz)), ('finalizado', 95))
        self.assertEqual(self.client.get(reverse('inventario:detalle_conteo', args=[c.pk])).status_code, 200)
        self.assertTrue(AuditoriaAccion.objects.filter(accion='conteo_fisico').exists())


class EscapadoDeTextoLibreTests(TestCase):
    """Todo texto escrito por usuarios debe mostrarse escapado (nunca ejecutarse)."""
    PAYLOAD = '<script>alert("xss")</script>'

    def setUp(self):
        self.d = crear_datos_base()
        self.client.force_login(self.d['admin'])

    def test_justificacion_y_motivo_de_rechazo_del_ajuste(self):
        a = nuevo_ajuste(self.d, self.d['encargado'],
                         descripcion=f'Merma por humedad {self.PAYLOAD}')
        r = self.client.get(reverse('inventario:detalle_ajuste', args=[a.pk]))
        self.assertNotContains(r, self.PAYLOAD)
        self.assertContains(r, '&lt;script&gt;')
        a.rechazar(self.d['admin'], f'No procede {self.PAYLOAD}')
        r = self.client.get(reverse('inventario:detalle_ajuste', args=[a.pk]))
        self.assertNotContains(r, self.PAYLOAD)

    def test_motivo_de_dano_y_cierre_en_la_compra(self):
        from compras import services
        from compras.tests import recibir
        from core.tests_helpers import crear_compra_aprobada
        c = crear_compra_aprobada(self.d, [(self.d['arroz'], 20, '10.00')])
        det = c.detalles.get()
        recibir(c, self.d['admin'], {det: (5, 2, f'Roto {self.PAYLOAD}')}, obs=f'obs {self.PAYLOAD}')
        services.cerrar_con_faltante(c.pk, self.d['admin'], f'No habrá más {self.PAYLOAD}')
        r = self.client.get(reverse('compras:detalle_compra', args=[c.pk]))
        self.assertNotContains(r, self.PAYLOAD)
        self.assertContains(r, '&lt;script&gt;')

    def test_observacion_del_conteo_y_nombre_en_captura(self):
        c = services.abrir_conteo(self.d['admin'], observacion=self.PAYLOAD)
        for nombre in ('capturar_conteo',):
            r = self.client.get(reverse(f'inventario:{nombre}', args=[c.pk]))
            self.assertNotContains(r, self.PAYLOAD)
