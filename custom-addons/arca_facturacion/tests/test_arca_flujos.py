"""Authorization, recovery, mass invoicing and POS flows."""
from unittest.mock import patch

from odoo.tests import TransactionCase, tagged

from odoo.addons.point_of_sale.tests.common import TestPoSCommon

from ..models.arca_comprobante import ARCA_LOCK_NAMESPACE
from ..models.arca_emisor import ArcaEmisor
from ..services.arca_client import ArcaClient, ArcaTransportError

SOAP = '<soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/"><soap:Body>%s</soap:Body></soap:Envelope>'


class FakeArca:
    """Fake WSFEv1 server: keeps the authorized numbers per (pv, tipo)."""

    def __init__(self):
        self.calls = []
        self.authorized = {}  # numero -> dict(total, doc, cae)
        self.fail_after_send = False
        self.reject_code = None

    def __call__(self, url, payload, action):
        from lxml import etree

        method = action.rsplit("/", 1)[-1]
        self.calls.append(method)
        tree = etree.fromstring(payload)

        def val(tag):
            found = tree.xpath('//*[local-name()="%s"]/text()' % tag)
            return found[0] if found else ""

        if method == "FECompUltimoAutorizado":
            last = max(self.authorized) if self.authorized else 0
            return (SOAP % (
                "<FECompUltimoAutorizadoResponse><FECompUltimoAutorizadoResult>"
                "<PtoVta>3</PtoVta><CbteTipo>11</CbteTipo><CbteNro>%s</CbteNro>"
                "</FECompUltimoAutorizadoResult></FECompUltimoAutorizadoResponse>" % last
            )).encode()
        if method == "FECompConsultar":
            numero = int(val("CbteNro"))
            data = self.authorized.get(numero)
            if not data:
                return (SOAP % (
                    "<FECompConsultarResponse><FECompConsultarResult><Errors><Err>"
                    "<Code>602</Code><Msg>No existen datos</Msg></Err></Errors>"
                    "</FECompConsultarResult></FECompConsultarResponse>"
                )).encode()
            return (SOAP % (
                "<FECompConsultarResponse><FECompConsultarResult><ResultGet>"
                "<CbteDesde>%s</CbteDesde><ImpTotal>%.2f</ImpTotal><DocNro>%s</DocNro>"
                "<CodAutorizacion>%s</CodAutorizacion><FchVto>20270110</FchVto><Resultado>A</Resultado>"
                "</ResultGet></FECompConsultarResult></FECompConsultarResponse>"
                % (numero, data["total"], data["doc"], data["cae"])
            )).encode()
        if method == "FECAESolicitar":
            numero = int(val("CbteDesde"))
            if self.reject_code:
                return (SOAP % (
                    "<FECAESolicitarResponse><FECAESolicitarResult><Errors><Err>"
                    "<Code>%s</Code><Msg>Rechazado</Msg></Err></Errors>"
                    "</FECAESolicitarResult></FECAESolicitarResponse>" % self.reject_code
                )).encode()
            expected = (max(self.authorized) if self.authorized else 0) + 1
            assert numero == expected, "número no correlativo %s != %s" % (numero, expected)
            cae = "7%013d" % numero
            self.authorized[numero] = {
                "total": float(val("ImpTotal")),
                "doc": val("DocNro"),
                "cae": cae,
            }
            if self.fail_after_send:
                self.fail_after_send = False
                raise ArcaTransportError("timeout")
            return (SOAP % (
                "<FECAESolicitarResponse><FECAESolicitarResult><FeDetResp>"
                "<FECAEDetResponse><Resultado>A</Resultado><CAE>%s</CAE>"
                "<CAEFchVto>20270110</CAEFchVto></FECAEDetResponse></FeDetResp>"
                "</FECAESolicitarResult></FECAESolicitarResponse>" % cae
            )).encode()
        raise AssertionError("método inesperado %s" % method)


@tagged("post_install", "-at_install")
class TestArcaAutorizacion(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.emisor = cls.env["arca.emisor"].create(
            {
                "name": "Homologación",
                "cuit": "20329642330",
                "condicion_iva": "monotributo",
                "punto_venta": 3,
                "ambiente": "homologacion",
            }
        )
        cls.emisor.sudo().write(
            {"token": "T", "sign": "S", "token_expira": "2099-01-01 00:00:00"}
        )
        cls.product = cls.env["product.product"].create(
            {"name": "Producto", "type": "consu", "taxes_id": [(5, 0, 0)]}
        )
        cls.partner = cls.env["res.partner"].create({"name": "Consumidor final"})

    def setUp(self):
        super().setUp()
        self.fake = FakeArca()
        fake = self.fake
        patcher = patch.object(
            ArcaEmisor,
            "_arca_client",
            lambda emisor, timeout=8: ArcaClient(emisor.sudo(), transport=fake),
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def _comprobante(self, price=1000):
        order = self.env["sale.order"].create(
            {
                "partner_id": self.partner.id,
                "order_line": [
                    (0, 0, {"product_id": self.product.id, "product_uom_qty": 1,
                            "price_unit": price, "tax_ids": [(5, 0, 0)]})
                ],
            }
        )
        Comprobante = self.env["arca.comprobante"]
        return Comprobante.create(Comprobante._prepare_from_sale_order(order, self.emisor))

    def _autorizar(self, comp):
        return comp.with_context(arca_inline=True)._autorizar()

    def test_authorize_sequential(self):
        first, second = self._comprobante(), self._comprobante(500)
        self.assertTrue(self._autorizar(first))
        self.assertTrue(self._autorizar(second))
        self.assertEqual((first.numero, second.numero), (1, 2))
        self.assertEqual(first.cae, "70000000000001")
        self.assertEqual(first.numero_intentado, 1)
        self.assertTrue(first.response_xml)

    def test_timeout_then_recover_without_new_request(self):
        comp = self._comprobante()
        self.fake.fail_after_send = True
        self.assertFalse(self._autorizar(comp))
        self.assertEqual(comp.state, "error")
        self.assertTrue(comp.error_transporte)
        self.assertEqual(comp.numero_intentado, 1)
        self.fake.calls.clear()
        self.assertTrue(self._autorizar(comp))
        self.assertEqual(comp.numero, 1)
        self.assertEqual(comp.cae, "70000000000001")
        self.assertNotIn("FECAESolicitar", self.fake.calls)
        self.assertIn("FECompConsultar", self.fake.calls)

    def test_in_flight_never_sent_is_cleared(self):
        comp = self._comprobante()
        comp.write({"numero_intentado": 5, "state": "error", "error_transporte": True})
        self.assertTrue(self._autorizar(comp))
        self.assertEqual(comp.numero, 1)

    def test_earlier_in_flight_resolved_before_new_number(self):
        earlier = self._comprobante()
        self.fake.fail_after_send = True
        self._autorizar(earlier)
        later = self._comprobante(700)
        self.assertTrue(self._autorizar(later))
        # The earlier one was recovered as number 1 while serving the later.
        self.assertEqual(earlier.state, "autorizado")
        self.assertEqual(earlier.numero, 1)
        self.assertEqual(later.numero, 2)

    def test_consulted_number_with_other_data_is_not_reused(self):
        comp = self._comprobante()
        self.fake.authorized[1] = {"total": 999.0, "doc": "0", "cae": "71111111111111"}
        comp.write({"numero_intentado": 1, "state": "error", "error_transporte": True})
        self.assertFalse(self._autorizar(comp))
        self.assertEqual(comp.state, "error")
        self.assertIn("otros datos", comp.error_message)
        self.assertFalse(comp.cae)
        self.assertEqual(comp.numero_intentado, 0)

    def test_rejection_10016_is_retryable(self):
        comp = self._comprobante()
        self.fake.reject_code = "10016"
        self.assertFalse(self._autorizar(comp))
        self.assertTrue(comp.error_transporte)
        self.assertEqual(comp.numero_intentado, 0)
        self.fake.reject_code = "10048"
        comp.write({"state": "en_cola"})
        self.assertFalse(self._autorizar(comp))
        self.assertFalse(comp.error_transporte)

    def test_wsfe_request_element_order(self):
        comp = self._comprobante()
        req = comp._wsfe_request(7)
        det = req.xpath('//*[local-name()="FECAEDetRequest"]')[0]
        names = [child.tag.split("}")[1] for child in det]
        self.assertLess(names.index("ImpTrib"), names.index("ImpIVA"))
        self.assertLess(names.index("MonCotiz"), names.index("CondicionIVAReceptorId"))
        self.assertEqual(det.xpath('./*[local-name()="ImpTotal"]/text()'), ["1000.00"])

    def test_advisory_lock_released(self):
        """The real (dedicated cursor) path releases its lock even on errors."""
        comp = self._comprobante()
        key = comp._arca_lock_key()
        # The record is not committed: the dedicated cursor can't see it and
        # returns without keeping any lock.
        self.assertFalse(comp._autorizar(wait=0))
        self.env.cr.execute(
            "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' "
            "AND classid = %s AND objid = %s",
            (ARCA_LOCK_NAMESPACE, key),
        )
        self.assertEqual(self.env.cr.fetchone()[0], 0)


@tagged("post_install", "-at_install")
class TestArcaPos(TestPoSCommon):
    def setUp(self):
        super().setUp()
        self.config = self.basic_config
        self.emisor = self.env["arca.emisor"].create(
            {
                "name": "Local",
                "cuit": "20329642330",
                "condicion_iva": "monotributo",
                "punto_venta": 4,
                "ambiente": "simulado",
            }
        )
        self.emisor2 = self.env["arca.emisor"].create(
            {
                "name": "Otro CUIT",
                "cuit": "27287725162",
                "condicion_iva": "monotributo",
                "punto_venta": 5,
                "ambiente": "simulado",
            }
        )
        self.config.write({"arca_emisor_ids": [(6, 0, (self.emisor | self.emisor2).ids)]})
        self.product = self.create_product("Proteína", self.categ_basic, 1210)
        self.open_new_session()

    def _sync(self, data):
        self.env["pos.order"].sync_from_ui([data])
        # sync_from_ui also returns the refunded original orders: match by uuid.
        return self.env["pos.order"].search([("uuid", "=", data["uuid"])])

    def test_sync_creates_comprobante_and_refund_credit_note(self):
        data = self.create_ui_order_data([(self.product, 2)])
        data["arca_emisor_id"] = self.emisor.id
        order = self._sync(data)
        self.assertEqual(order.arca_emisor_id, self.emisor)
        comp = order.arca_comprobante_ids
        self.assertEqual(len(comp), 1)
        self.assertEqual(comp.tipo_comprobante, "11")
        self.assertEqual(comp.importe_total, 2420)
        receipt = order.arca_autorizar_desde_pos()[0]
        self.assertEqual(receipt["state"], "autorizado")
        self.assertEqual(receipt["letra"], "C")
        self.assertTrue(receipt["cae"])
        self.assertTrue(receipt["qr_image"].startswith("data:image/png;base64,"))
        self.assertTrue(receipt["simulado"])

        refund = self.create_ui_order_data([(self.product, -1)])
        refund["lines"][0][2]["refunded_orderline_id"] = order.lines[0].id
        refund["payment_ids"][0][2]["amount"] = -1210
        refund["amount_paid"] = -1210
        # The POS does not send an emisor for refunds: the server picks it.
        refund_order = self._sync(refund)
        nc = refund_order.arca_comprobante_ids
        self.assertEqual(len(nc), 1)
        self.assertEqual(nc.tipo_comprobante, "13")
        self.assertEqual(nc.emisor_id, self.emisor)
        self.assertEqual(nc.comprobante_asociado_id, order.arca_comprobante_id)
        self.assertEqual(nc.importe_total, 1210)
        self.assertTrue(all(line.cantidad > 0 for line in nc.line_ids))

    def test_sync_without_emisor_and_refund_of_uninvoiced(self):
        order = self._sync(self.create_ui_order_data([(self.product, 1)]))
        self.assertFalse(order.arca_comprobante_ids)
        self.assertEqual(order.arca_estado, "no_facturar")
        refund = self.create_ui_order_data([(self.product, -1)])
        refund["lines"][0][2]["refunded_orderline_id"] = order.lines[0].id
        refund["payment_ids"][0][2]["amount"] = -1210
        refund["amount_paid"] = -1210
        refund_order = self._sync(refund)
        self.assertFalse(refund_order.arca_comprobante_ids)
        self.assertFalse(refund_order.arca_refund_facturable)
        self.assertIn(
            refund_order,
            self.env["pos.order"].search([("arca_refund_facturable", "=", False)]),
        )

    def test_mass_wizard_pos_and_web(self):
        orders = self.env["pos.order"]
        for _i in range(2):
            orders |= self._sync(self.create_ui_order_data([(self.product, 1)]))
        invoiced = self._sync(
            dict(self.create_ui_order_data([(self.product, 1)]), arca_emisor_id=self.emisor.id)
        )
        big = self._sync(self.create_ui_order_data([(self.product, 10)]))
        self.emisor2.monto_identificacion_cf = 5000
        partner = self.env["res.partner"].create({"name": "Cliente web"})
        sale = self.env["sale.order"].create(
            {
                "partner_id": partner.id,
                "order_line": [(0, 0, {"product_id": self.product.id, "product_uom_qty": 1,
                                       "price_unit": 1210, "tax_ids": [(5, 0, 0)]})],
            }
        )
        sale.action_confirm()

        Wizard = self.env["arca.facturar.masivo.wizard"]
        pos_wizard = Wizard.with_context(
            active_model="pos.order", active_ids=(orders | invoiced | big).ids
        ).create({"emisor_id": self.emisor2.id})
        self.assertEqual(len(pos_wizard.pos_order_ids), 4)
        # The preview is computed when the form opens; 1 order is already invoiced.
        self.assertIn("4 ventas POS y 0 ventas web", pos_wizard.preview)
        self.assertIn("Se omitirán 1 ya facturadas", pos_wizard.preview)
        action = pos_wizard.action_facturar()
        lote = self.env["arca.comprobante"].search(action["domain"])
        self.assertEqual(len(lote), 3)  # 2 normal + 1 error, invoiced one skipped
        self.assertEqual(set(lote.mapped("origen")), {"pos"})
        self.assertEqual(lote.filtered(lambda c: c.state == "error").pos_order_id, big)
        self.assertEqual(len(invoiced.arca_comprobante_ids), 1)

        web_wizard = Wizard.with_context(
            active_model="sale.order", active_ids=sale.ids
        ).create({"emisor_id": self.emisor2.id})
        self.assertIn("0 ventas POS y 1 ventas web", web_wizard.preview)
        self.assertIn("Se omitirán 0 ya facturadas", web_wizard.preview)
        web_lote = self.env["arca.comprobante"].search(web_wizard.action_facturar()["domain"])
        self.assertEqual(web_lote.origen, "web")
        self.assertEqual(sale.arca_estado, "pendiente")

        # Running the wizard again does not duplicate queued comprobantes.
        again = Wizard.with_context(
            active_model="pos.order", active_ids=orders.ids
        ).create({"emisor_id": self.emisor2.id})
        self.assertFalse(self.env["arca.comprobante"].search(again.action_facturar()["domain"]))

        # The two good POS ones get sequential numbers for emisor2.
        for comp in lote.filtered(lambda c: c.state == "en_cola"):
            comp._autorizar()
        self.assertEqual(
            sorted(lote.filtered(lambda c: c.state == "autorizado").mapped("numero")), [1, 2]
        )

    def test_pos_load_fields_untouched_when_super_loads_all(self):
        self.assertEqual(self.env["pos.order"]._load_pos_data_fields(self.config), [])
        self.assertEqual(self.env["pos.config"]._load_pos_data_fields(self.config), [])
