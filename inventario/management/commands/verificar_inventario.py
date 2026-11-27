# ══════════════════════════════════════════════════════════════
# python manage.py verificar_inventario
#
# Auditoría de integridad del KARDEX. Para cada producto comprueba:
#   1. que el último saldo registrado en el kardex coincida con stock_actual;
#   2. que la cadena de movimientos sea continua (el saldo resultante de un
#      movimiento es el saldo anterior del siguiente).
# Si alguien modificó el stock directamente en la base de datos (saltándose
# compras, ventas y ajustes), aquí queda al descubierto.
#
# Sale con código 1 si encuentra inconsistencias (útil en cron/monitoreo).
# ══════════════════════════════════════════════════════════════
import sys

from django.core.management.base import BaseCommand

from inventario.models import MovimientoInventario, Producto


class Command(BaseCommand):
    help = 'Verifica que el stock de cada producto cuadre con su kardex.'

    def handle(self, *args, **options):
        problemas = []
        revisados = sin_saldos = 0

        for p in Producto.objects.filter(activo=True).order_by('nombre'):
            movs = list(
                MovimientoInventario.objects
                .filter(producto=p, stock_resultante__isnull=False, stock_anterior__isnull=False)
                .order_by('fecha', 'id')
            )
            if not movs:
                sin_saldos += 1
                continue
            revisados += 1

            if movs[-1].stock_resultante != p.stock_actual:
                problemas.append(
                    f'[{p.codigo}] {p.nombre}: el kardex termina en {movs[-1].stock_resultante} '
                    f'pero el stock actual es {p.stock_actual}.')
            for previo, actual in zip(movs, movs[1:]):
                if previo.stock_resultante != actual.stock_anterior:
                    problemas.append(
                        f'[{p.codigo}] {p.nombre}: cadena rota entre el movimiento #{previo.pk} '
                        f'(saldo {previo.stock_resultante}) y #{actual.pk} (parte de {actual.stock_anterior}).')

        self.stdout.write(f'Productos verificados: {revisados} · sin saldos en kardex (histórico): {sin_saldos}')
        if problemas:
            for linea in problemas:
                self.stderr.write(self.style.ERROR('✗ ' + linea))
            self.stderr.write(self.style.ERROR(f'{len(problemas)} inconsistencia(s) detectada(s).'))
            sys.exit(1)
        self.stdout.write(self.style.SUCCESS('✓ El kardex cuadra con el stock de todos los productos.'))
