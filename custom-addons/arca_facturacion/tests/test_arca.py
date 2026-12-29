import base64
import json
from datetime import timedelta
from odoo.tests import TransactionCase, tagged
from odoo import fields
from odoo.exceptions import ValidationError, UserError


@tagged("post_install", "-at_install")
class TestArca(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.company = cls.env.company
        cls.emisor = cls.env["arca.emisor"].create(
            {
                "name": "Emisor de prueba",
                "razon_social": "Emisor de prueba SA",
                "cuit": "27287725162",
                "condicion_iva": "responsable_inscripto",
                "punto_venta": 3,
                "ambiente": "simulado",
                "company_id": cls.company.id,
            }
        )

    def test_cuit_checksum(self):
        with self.assertRaises(ValidationError):
            self.env["arca.emisor"].create(
                {
                    "name": "Inválido",
                    "cuit": "20123456789",
                    "punto_venta": 1,
                    "company_id": self.company.id,
                }
            )

    def test_qr_payload_and_simulated_sequence(self):
        partner = self.env["res.partner"].create(
            {"name": "Cliente consumidor final", "arca_condicion_iva": "5"}
        )
        product = self.env["product.product"].create(
            {
                "name": "Producto de prueba",
                "type": "consu",
                "list_price": 1210,
                "taxes_id": [(5, 0, 0)],
            }
        )
        order = self.env["sale.order"].create(
            {
                "partner_id": partner.id,
                "company_id": self.company.id,
                "order_line": [
                    (
                        0,
                        0,
                        {
                            "product_id": product.id,
                            "product_uom_qty": 1,
                            "price_unit": 1210,
                        },
                    )
                ],
            }
        )
        # Sale lines do not need order confirmation for deterministic preparation tests.
        vals = self.env["arca.comprobante"]._prepare_from_sale_order(order, self.emisor)
        self.assertEqual(vals["tipo_comprobante"], "6")
        self.assertEqual(vals["importe_neto"], 1000)
        self.assertEqual(vals["importe_iva"], 210)
        comp = self.env["arca.comprobante"].create(vals)
        comp._autorizar()
        self.assertEqual(comp.state, "autorizado")
        data = base64.b64decode(comp.qr_url.split("p=")[1])
        payload = json.loads(data)
        self.assertEqual(payload["cuit"], int(self.emisor.cuit))
        self.assertEqual(payload["nroCmp"], 1)
        second = self.env["arca.comprobante"].create(
            self.env["arca.comprobante"]._prepare_from_sale_order(order, self.emisor)
        )
        second._autorizar()
        self.assertEqual(second.numero, 2)
        with self.assertRaises(UserError):
            comp.unlink()

    def _sale_order(self, partner=None, price=1210, taxes=None):
        """Create a small order for comprobante preparation tests."""
        partner = partner or self.env["res.partner"].create(
            {"name": "Consumidor final"}
        )
        product = self.env["product.product"].create(
            {"name": "Producto IVA", "type": "consu", "taxes_id": [(5, 0, 0)]}
        )
        return self.env["sale.order"].create(
            {
                "partner_id": partner.id,
                "company_id": self.company.id,
                "order_line": [
                    (
                        0,
                        0,
                        {
                            "product_id": product.id,
                            "product_uom_qty": 1,
                            "price_unit": price,
                            "tax_ids": [(6, 0, taxes or [])],
                        },
                    )
                ],
            }
        )

    def test_cuit_valid_and_receptor_validation(self):
        issuer = self.env["arca.emisor"].create(
            {
                "name": "Emisor válido",
                "cuit": "20329642330",
                "punto_venta": 15,
                "company_id": self.company.id,
            }
        )
        self.assertEqual(issuer.cuit, "20329642330")
        comp = self.env["arca.comprobante"]
        cf_order = self._sale_order()
        self.assertEqual(
            comp._prepare_from_sale_order(cf_order, self.emisor)["tipo_comprobante"],
            "6",
        )
        ri = self.env["res.partner"].create(
            {
                "name": "Responsable inscripto",
                "vat": "20329642330",
                "arca_condicion_iva": "1",
            }
        )
        self.assertEqual(
            comp._prepare_from_sale_order(self._sale_order(ri), self.emisor)[
                "tipo_comprobante"
            ],
            "1",
        )
        ri_missing = self.env["res.partner"].create(
            {"name": "RI sin CUIT", "arca_condicion_iva": "1"}
        )
        invalid = comp._prepare_from_sale_order(
            self._sale_order(ri_missing), self.emisor
        )
        self.assertEqual(invalid["state"], "error")
        self.emisor.monto_identificacion_cf = 100
        over_limit = comp._prepare_from_sale_order(cf_order, self.emisor)
        self.assertEqual(over_limit["state"], "error")
        self.assertIn("Supera el monto", over_limit["error_message"])

    def test_monotributo_and_unsupported_iva_rate(self):
        comp = self.env["arca.comprobante"]
        order = self._sale_order()
        self.emisor.condicion_iva = "monotributo"
        values = comp._prepare_from_sale_order(order, self.emisor)
        self.assertEqual(values["tipo_comprobante"], "11")
        self.assertEqual(values["importe_neto"], values["importe_total"])
        self.assertFalse(values["iva_line_ids"])
        tax = self.env["account.tax"].create(
            {
                "name": "IVA 19%",
                "amount": 19,
                "amount_type": "percent",
                "type_tax_use": "sale",
                "company_id": self.company.id,
            }
        )
        order.order_line.tax_ids = [(6, 0, tax.ids)]
        self.emisor.condicion_iva = "responsable_inscripto"
        invalid = comp._prepare_from_sale_order(order, self.emisor)
        self.assertEqual(invalid["state"], "error")
        self.assertIn("no está soportada", invalid["error_message"])

    def test_fake_transport_namespaces_and_errors(self):
        from datetime import datetime, timedelta
        from types import SimpleNamespace
        from lxml import etree
        from ..services.arca_client import ArcaClient, ArcaRejection

        issuer = SimpleNamespace(
            ambiente="homologacion",
            cuit="27287725162",
            token="token",
            sign="sign",
            token_expira=datetime.utcnow() + timedelta(hours=1),
        )
        sent = []

        def ok_transport(url, payload, action):
            sent.append((payload, action))
            return b'<soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/"><soap:Body><FECompUltimoAutorizadoResponse><CbteNro>12</CbteNro></FECompUltimoAutorizadoResponse></soap:Body></soap:Envelope>'

        client = ArcaClient(issuer, transport=ok_transport)
        self.assertEqual(client.ultimo(3, 6), 12)
        envelope = etree.fromstring(sent[0][0])
        ns = {
            "soap": "http://schemas.xmlsoap.org/soap/envelope/",
            "ar": "http://ar.gov.afip.dif.FEV1/",
        }
        self.assertEqual(
            len(
                envelope.xpath(
                    "/soap:Envelope/soap:Body/ar:FECompUltimoAutorizado/ar:Auth/ar:Token",
                    namespaces=ns,
                )
            ),
            1,
        )
        self.assertEqual(
            sent[0][1], "http://ar.gov.afip.dif.FEV1/FECompUltimoAutorizado"
        )
        client.transport = (
            lambda *args: b"<Envelope><Body><FECAESolicitarResponse><FeDetResp><FECAEDetResponse><Resultado>A</Resultado><CAE>12345678901234</CAE><CAEFchVto>20270110</CAEFchVto></FECAEDetResponse></FeDetResp></FECAESolicitarResponse></Body></Envelope>"
        )
        request = etree.Element("{http://ar.gov.afip.dif.FEV1/}FeCAEReq")
        detail = etree.SubElement(
            request, "{http://ar.gov.afip.dif.FEV1/}FECAEDetRequest"
        )
        etree.SubElement(detail, "{http://ar.gov.afip.dif.FEV1/}ImpTotal").text = (
            "1210.00"
        )
        approved = client.solicitar(request)
        self.assertEqual(approved.xpath('//*[local-name()="Resultado"]/text()'), ["A"])
        request_tree = etree.fromstring(client.last_request_xml.encode())
        self.assertEqual(
            request_tree.xpath('//*[local-name()="ImpTotal"]/text()'), ["1210.00"]
        )
        client.transport = (
            lambda *args: b"<Envelope><Body><Response><Errors><Err><Code>100</Code><Msg>Rechazado</Msg></Err></Errors></Response></Body></Envelope>"
        )
        with self.assertRaises(ArcaRejection):
            client.call(
                "FECAESolicitar",
                etree.Element("{http://ar.gov.afip.dif.FEV1/}FeCAEReq"),
            )

    def test_wsaa_escaped_ticket_response(self):
        from ..services.arca_client import ArcaClient

        xml = b"""<soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/"><soap:Body><loginCmsResponse><loginCmsReturn>&lt;loginTicketResponse&gt;&lt;credentials&gt;&lt;token&gt;TOKEN-OK&lt;/token&gt;&lt;sign&gt;SIGN-OK&lt;/sign&gt;&lt;/credentials&gt;&lt;header&gt;&lt;expirationTime&gt;2027-01-01T12:00:00-03:00&lt;/expirationTime&gt;&lt;/header&gt;&lt;/loginTicketResponse&gt;</loginCmsReturn></loginCmsResponse></soap:Body></soap:Envelope>"""
        self.assertEqual(
            ArcaClient.parse_ticket_response(xml),
            ("TOKEN-OK", "SIGN-OK", "2027-01-01T12:00:00-03:00"),
        )
