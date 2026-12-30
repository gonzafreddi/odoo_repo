"""Figures shown by the "Facturado por emisor" dashboard."""
from odoo.tests import TransactionCase, new_test_user, tagged


@tagged("post_install", "-at_install")
class TestArcaPanel(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.uno, cls.dos = cls.env["arca.emisor"].create(
            [
                {"name": "Uno", "cuit": "20329642330", "punto_venta": 9701, "condicion_iva": "monotributo"},
                {"name": "Dos", "cuit": "27287725162", "punto_venta": 9702, "condicion_iva": "monotributo"},
            ]
        )
        cliente = cls.env["res.partner"].create({"name": "Cliente Buscado"})

        def comp(numero, fecha, importe, tipo="11", **vals):
            return {
                "emisor_id": cls.uno.id,
                "punto_venta": 9701,
                "numero": numero,
                "fecha": fecha,
                "importe_total": importe,
                "tipo_comprobante": tipo,
                "state": "autorizado",
                "cae": "1",
                **vals,
            }

        cls.env["arca.comprobante"].create(
            [
                comp(1, "2031-03-01", 1000, partner_id=cliente.id),
                comp(2, "2031-03-31", 500, origen="web"),
                comp(1, "2031-03-31", 200, tipo="13"),
                comp(3, "2031-02-10", 650),
                comp(4, "2031-04-01", 9999),
                comp(0, "2031-03-15", 7777, state="error"),
            ]
        )

    def _datos(self, user=None, **filtros):
        base = {
            "desde": "2031-03-01",
            "hasta": "2031-03-31",
            "previo_desde": "2031-02-01",
            "previo_hasta": "2031-02-28",
        }
        model = self.env["arca.comprobante"]
        if user:
            model = model.with_user(user)
        return model.arca_panel_datos({**base, **filtros})

    def _card(self, datos, emisor):
        return next(c for c in datos["cards"] if c["id"] == emisor.id)

    def test_cards_and_series(self):
        datos = self._datos()
        card = self._card(datos, self.uno)
        self.assertEqual(card["total"], 1300)
        self.assertEqual((card["facturas"], card["nc"], card["problemas"]), (2, 1, 1))
        self.assertEqual(card["origenes"], {"pos": 800, "web": 500})
        self.assertEqual(card["previo"], 650)
        self.assertEqual(self._card(datos, self.dos)["total"], 0)
        puntos = datos["serie"]["puntos"]
        self.assertEqual(len(puntos), 31)
        self.assertEqual((puntos[0]["total"], puntos[-1]["total"]), (1000, 300))
        self.assertEqual(sum(p["total"] for p in puntos), datos["total"])

    def test_filters(self):
        self.assertEqual(self._datos(origen="web")["total"], 500)
        self.assertEqual(self._datos(clase="nc")["total"], -200)
        self.assertEqual(self._datos(clase="facturas")["total"], 1500)
        self.assertEqual(self._datos(buscar="buscado")["total"], 1000)
        otro = self._datos(emisor_id=self.dos.id)
        self.assertEqual((otro["total"], otro["cantidad"]), (0, 0))
        # The other cards stay visible while one is selected.
        self.assertEqual(self._card(otro, self.uno)["total"], 1300)

    def test_months_for_long_periods(self):
        serie = self._datos(desde="2031-01-15", hasta="2031-12-31")["serie"]
        self.assertEqual((serie["unidad"], len(serie["puntos"])), ("month", 12))
        self.assertEqual(serie["puntos"][2]["total"], 1300)

    def test_every_order_and_restricted_user(self):
        model = self.env["arca.comprobante"]
        filtros = {"desde": "2031-03-01", "hasta": "2031-03-31"}
        for orden in ("fecha", "name", "importe"):
            for desc in (True, False):
                filas = model.arca_panel_datos(filtros, orden=orden, desc=desc)["filas"]
                self.assertEqual(len(filas), 3)
        self.assertEqual(filas[0]["importe"], -200)
        seller = new_test_user(self.env, "arca_seller", groups="sales_team.group_sale_salesman")
        self.assertEqual(self._datos(user=seller, buscar="buscado")["total"], 1000)
