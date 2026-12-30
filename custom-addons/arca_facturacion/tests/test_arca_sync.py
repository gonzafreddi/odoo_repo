"""Import of comprobantes issued outside Odoo and the per-emisor summary."""
from unittest.mock import patch

from lxml import etree

from odoo.tests import TransactionCase, tagged

from ..models.arca_emisor import ArcaEmisor
from ..services.arca_client import ArcaClient

SOAP = "<r>%s</r>"


class FakeArcaConsulta:
    """Answers like the real service (tags taken from homologación)."""

    def __init__(self):
        self.issued = {}  # (pv, tipo, numero) -> total
        self.puntos = []
        self.consulted = []

    def __call__(self, url, payload, action):
        tree = etree.fromstring(payload)

        def val(tag):
            return tree.xpath('//*[local-name()="%s"]/text()' % tag)[0]

        method = action.rsplit("/", 1)[-1]
        if method == "FEParamGetPtosVenta":
            if not self.puntos:
                return "<r><Errors><Err><Code>602</Code><Msg>Sin Resultados</Msg></Err></Errors></r>"
            return SOAP % "".join("<PtoVenta><Nro>%s</Nro></PtoVenta>" % p for p in self.puntos)
        pv, tipo = int(val("PtoVta")), val("CbteTipo")
        if method == "FECompUltimoAutorizado":
            numbers = [n for p, t, n in self.issued if (p, t) == (pv, tipo)]
            return SOAP % ("<CbteNro>%s</CbteNro>" % max(numbers, default=0))
        assert method == "FECompConsultar", "la sincronización no debe emitir: %s" % method
        numero = int(val("CbteNro"))
        self.consulted.append((pv, tipo, numero))
        total = self.issued[pv, tipo, numero]
        return SOAP % (
            "<ResultGet><Concepto>1</Concepto><DocTipo>99</DocTipo><DocNro>0</DocNro>"
            "<CbteFch>20261115</CbteFch><ImpTotal>%s</ImpTotal><ImpNeto>%s</ImpNeto>"
            "<ImpIVA>0</ImpIVA><MonId>PES</MonId><MonCotiz>1</MonCotiz>"
            "<CondicionIVAReceptorId>5</CondicionIVAReceptorId><Resultado>A</Resultado>"
            "<CodAutorizacion>8652126677%04d</CodAutorizacion><FchVto>20261125</FchVto>"
            "</ResultGet>" % (total, total, numero)
        )


@tagged("post_install", "-at_install")
class TestArcaSync(TransactionCase):
    def setUp(self):
        super().setUp()
        self.emisor = self.env["arca.emisor"].create(
            {
                "name": "Sync",
                "cuit": "20329642330",
                "condicion_iva": "monotributo",
                "punto_venta": 9801,
                "ambiente": "homologacion",
            }
        )
        self.emisor.sudo().write(
            {"token": "T", "sign": "S", "token_expira": "2099-01-01 00:00:00"}
        )
        self.fake = fake = FakeArcaConsulta()
        patcher = patch.object(
            ArcaEmisor,
            "_arca_client",
            lambda emisor, timeout=8: ArcaClient(emisor.sudo(), transport=fake),
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        # The sync opens its own cursor: make it share the test transaction.
        self.registry_enter_test_mode()

    def _sync(self, **kwargs):
        self.env.flush_all()
        return self.emisor._arca_sincronizar(**kwargs)

    def _local(self, **vals):
        return self.env["arca.comprobante"].create(
            {
                "emisor_id": self.emisor.id,
                "punto_venta": 9801,
                "tipo_comprobante": "11",
                "importe_total": 100,
                **vals,
            }
        )

    def _imported(self):
        self.env.invalidate_all()
        return self.env["arca.comprobante"].search(
            [("emisor_id", "=", self.emisor.id), ("origen", "=", "arca")]
        )

    def test_imports_only_missing_and_totals(self):
        self._local(numero=2, state="autorizado", cae="1")
        self.fake.issued = {
            (9801, "11", 1): 1000,
            (9801, "11", 2): 100,
            (9801, "11", 3): 500,
            (9801, "13", 1): 200,
        }
        self.assertEqual(self._sync(), (3, 0, []))
        self.assertNotIn((9801, "11", 2), self.fake.consulted)
        first = self._imported().filtered(
            lambda c: c.numero == 1 and c.tipo_comprobante == "11"
        )
        self.assertEqual(first.cae, "86521266770001")
        self.assertEqual(str(first.fecha), "2026-11-15")
        # 1000 + 100 + 500 - credit note 200
        [(total,)] = self.env["arca.comprobante"]._read_group(
            [("emisor_id", "=", self.emisor.id), ("state", "=", "autorizado")],
            aggregates=["importe_firmado:sum"],
        )
        self.assertEqual(total, 1400)
        self.assertEqual(self._sync(), (0, 0, []))

    def test_in_flight_number_is_left_for_its_owner(self):
        """Importing it would make the pending sale be invoiced twice."""
        self._local(numero_intentado=1, state="error", error_transporte=True)
        self.fake.issued = {(9801, "11", 1): 100}
        self.assertEqual(self._sync(), (0, 0, []))
        self.assertFalse(self._imported())

    def test_other_points_of_sale_without_double_count(self):
        self.env["arca.emisor"].create(
            {
                "name": "Mismo CUIT",
                "cuit": "20329642330",
                "condicion_iva": "monotributo",
                "punto_venta": 9802,
                "ambiente": "homologacion",
            }
        )
        self.fake.puntos = [9801, 9802, 9803]
        self.fake.issued = {(9802, "11", 1): 10, (9803, "11", 1): 20}
        self._sync()
        self.assertEqual(self._imported().mapped("punto_venta"), [9803])

    def test_time_budget_reports_pending(self):
        self.fake.issued = {(9801, "11", n): 10 for n in range(1, 6)}
        self.assertEqual(self._sync(seconds=0), (0, 5, []))
