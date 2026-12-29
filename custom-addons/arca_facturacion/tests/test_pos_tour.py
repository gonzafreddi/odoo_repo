from odoo.tests import tagged

from odoo.addons.point_of_sale.tests.test_frontend import TestPointOfSaleHttpCommon


@tagged("post_install", "-at_install")
class TestArcaPosTour(TestPointOfSaleHttpCommon):
    def test_arca_pos_tour(self):
        emisor = self.env["arca.emisor"].create(
            {
                "name": "Local",
                "razon_social": "Local de prueba",
                "cuit": "20329642330",
                "condicion_iva": "monotributo",
                "punto_venta": 7,
                "ambiente": "simulado",
                "company_id": self.main_pos_config.company_id.id,
            }
        )
        self.main_pos_config.write(
            {"arca_emisor_ids": [(6, 0, emisor.ids)], "arca_permitir_sin_factura": True}
        )
        self.main_pos_config.with_user(self.pos_user).open_ui()
        # Tests run before the modules are marked installed: without this the
        # POS would not load their QWeb templates (same trick as core tests).
        self.env["ir.module.module"].search(
            [("name", "in", ("point_of_sale", "arca_facturacion"))]
        ).state = "installed"
        self.start_pos_tour("ArcaPosTour")

        orders = self.env["pos.order"].search(
            [("session_id", "=", self.main_pos_config.current_session_id.id)]
        )
        self.assertEqual(len(orders), 2)
        invoiced = orders.filtered("arca_emisor_id")
        self.assertEqual(len(invoiced), 1)
        self.assertEqual(invoiced.arca_estado, "facturado")
        self.assertEqual(invoiced.arca_comprobante_id.tipo_comprobante, "11")
        self.assertEqual((orders - invoiced).arca_estado, "no_facturar")
