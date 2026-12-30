"""Data for the "Facturado por emisor" dashboard."""

from datetime import timedelta

from dateutil.relativedelta import relativedelta

from odoo import api, fields, models
from odoo.fields import Domain

from .arca_comprobante import NOTAS_CREDITO

MAX_DAILY_BARS = 62
ORDERS = {
    "fecha": "fecha",
    "name": "punto_venta %s, numero",
    "importe": "importe_firmado",
}


class ArcaComprobante(models.Model):
    _inherit = "arca.comprobante"

    @api.model
    def _arca_panel_domain(self, filtros):
        """Everything but the period and the chosen emisor."""
        domain = Domain("state", "=", "autorizado")
        if filtros.get("origen"):
            domain &= Domain("origen", "=", filtros["origen"])
        if filtros.get("clase") == "nc":
            domain &= Domain("tipo_comprobante", "in", NOTAS_CREDITO)
        elif filtros.get("clase") == "facturas":
            domain &= Domain("tipo_comprobante", "not in", NOTAS_CREDITO)
        text = (filtros.get("buscar") or "").strip()
        if text:
            names = ["name", "partner_id.name", "cae", "doc_nro"]
            # Not every user who sees this can read both kinds of order.
            if self.env["pos.order"].has_access("read"):
                names.append("pos_order_id.name")
            if self.env["sale.order"].has_access("read"):
                names.append("sale_order_id.name")
            domain &= Domain.OR([Domain(name, "ilike", text)] for name in names)
        return domain

    @api.model
    def arca_panel_datos(self, filtros, offset=0, limit=20, orden="fecha", desc=True):
        desde = fields.Date.to_date(filtros["desde"])
        hasta = fields.Date.to_date(filtros["hasta"])
        base = self._arca_panel_domain(filtros)
        periodo = base & Domain("fecha", ">=", desde) & Domain("fecha", "<=", hasta)
        elegido = periodo
        if filtros.get("emisor_id"):
            elegido &= Domain("emisor_id", "=", filtros["emisor_id"])
        direction = "desc" if desc else "asc"
        column = ORDERS.get(orden, "fecha")
        column = column % direction if "%s" in column else column
        rows = self.search(
            elegido, offset=offset, limit=limit, order="%s %s, id %s" % (column, direction, direction)
        )
        [(total, count)] = self._read_group(
            elegido, aggregates=["importe_firmado:sum", "__count"]
        )
        return {
            "currency_id": self.env.company.currency_id.id,
            "cards": self._arca_panel_cards(base, periodo, filtros),
            "serie": self._arca_panel_serie(elegido, desde, hasta),
            "total": total or 0,
            "cantidad": count,
            "filas": [row._arca_panel_fila() for row in rows],
        }

    def _arca_panel_fila(self):
        self.ensure_one()
        rec = self.sudo()  # names of related records only
        return {
            "id": self.id,
            "fecha": fields.Date.to_string(self.fecha),
            "name": self.name,
            "tipo": dict(self._fields["tipo_comprobante"].selection)[self.tipo_comprobante],
            "nc": self.tipo_comprobante in NOTAS_CREDITO,
            "emisor": rec.emisor_id.name,
            "cliente": rec.partner_id.name or "",
            "origen": self.origen,
            "pedido": rec.pos_order_id.name or rec.sale_order_id.name or "",
            "importe": self.importe_firmado,
        }

    @api.model
    def _arca_panel_cards(self, base, periodo, filtros):
        """One card per emisor, also for those with nothing in the period."""
        groups = {}
        for emisor, origen, tipo, total, count in self._read_group(
            periodo,
            ["emisor_id", "origen", "tipo_comprobante"],
            ["importe_firmado:sum", "__count"],
        ):
            data = groups.setdefault(
                emisor.id, {"total": 0, "facturas": 0, "nc": 0, "origenes": {}}
            )
            data["total"] += total
            data["nc" if tipo in NOTAS_CREDITO else "facturas"] += count
            data["origenes"][origen] = data["origenes"].get(origen, 0) + total
        previous = {}
        if filtros.get("previo_desde") and filtros.get("previo_hasta"):
            previous = {
                emisor.id: total
                for emisor, total in self._read_group(
                    base
                    & Domain("fecha", ">=", filtros["previo_desde"])
                    & Domain("fecha", "<=", filtros["previo_hasta"]),
                    ["emisor_id"],
                    ["importe_firmado:sum"],
                )
            }
        problems = {
            emisor.id: count
            for emisor, count in self._read_group(
                [("state", "in", ("error", "en_cola"))], ["emisor_id"], ["__count"]
            )
        }
        emisores = self.env["arca.emisor"].search([])
        emisores |= self.env["arca.emisor"].browse(groups)
        cards = []
        for emisor in emisores:
            data = groups.get(emisor.id, {"total": 0, "facturas": 0, "nc": 0, "origenes": {}})
            cards.append(
                {
                    **data,
                    "id": emisor.id,
                    "name": emisor.name,
                    "cuit": emisor.cuit,
                    "punto_venta": emisor.punto_venta,
                    "ambiente": emisor.ambiente,
                    "previo": previous.get(emisor.id, 0),
                    "problemas": problems.get(emisor.id, 0),
                }
            )
        # Real invoicing first; then a stable order, whatever the amounts.
        cards.sort(key=lambda c: (c["ambiente"] != "produccion", c["name"].lower(), c["id"]))
        return cards

    @api.model
    def _arca_panel_serie(self, domain, desde, hasta):
        """Totals per day, or per month for long periods, including zeros."""
        daily = (hasta - desde).days < MAX_DAILY_BARS
        unit = "day" if daily else "month"
        step = timedelta(days=1) if daily else relativedelta(months=1)
        totals = {
            fields.Date.to_date(day): total
            for day, total in self._read_group(
                domain, ["fecha:%s" % unit], ["importe_firmado:sum"]
            )
        }
        current = desde if daily else desde.replace(day=1)
        points = []
        while current <= hasta:
            points.append(
                {"fecha": fields.Date.to_string(current), "total": totals.get(current, 0)}
            )
            current += step
        return {"unidad": unit, "puntos": points}
