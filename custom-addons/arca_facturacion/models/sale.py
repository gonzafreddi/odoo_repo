from odoo import api, fields, models, _
from odoo.fields import Command


class SaleOrder(models.Model):
    _inherit = "sale.order"
    arca_emisor_id = fields.Many2one("arca.emisor", check_company=True)
    arca_comprobante_ids = fields.One2many(
        "arca.comprobante", "sale_order_id", string="Comprobantes ARCA"
    )
    arca_comprobante_id = fields.Many2one(
        "arca.comprobante",
        compute="_compute_arca_comprobante",
        string="Último comprobante ARCA",
    )
    arca_comprobante_count = fields.Integer(compute="_compute_arca_comprobante_count")
    arca_estado = fields.Selection(
        [
            ("no_facturar", "Sin factura"),
            ("pendiente", "Pendiente"),
            ("facturado", "Facturado"),
            ("error", "Error"),
        ],
        compute="_compute_arca_estado",
        store=True,
    )

    @api.depends("arca_comprobante_ids.state")
    def _compute_arca_comprobante(self):
        for o in self:
            o.arca_comprobante_id = (
                o.arca_comprobante_ids.filtered(
                    lambda c: c.state == "autorizado"
                ).sorted("id")[-1:]
                or False
            )

    @api.depends("arca_comprobante_ids")
    def _compute_arca_comprobante_count(self):
        for order in self:
            order.arca_comprobante_count = len(order.arca_comprobante_ids)

    def action_view_arca_comprobantes(self):
        self.ensure_one()
        return {
            "type": "ir.actions.act_window",
            "name": _("Comprobantes ARCA"),
            "res_model": "arca.comprobante",
            "view_mode": "list,form",
            "domain": [("sale_order_id", "=", self.id)],
        }

    @api.depends("arca_emisor_id", "arca_comprobante_ids.state")
    def _compute_arca_estado(self):
        for o in self:
            cs = o.arca_comprobante_ids.filtered(lambda c: c.state != "cancelado")
            o.arca_estado = (
                "facturado"
                if any(c.state == "autorizado" for c in cs)
                else (
                    "error"
                    if any(c.state == "error" for c in cs)
                    else "pendiente" if o.arca_emisor_id or cs else "no_facturar"
                )
            )

    def action_confirm(self):
        res = super().action_confirm()
        for order in self.filtered(
            lambda o: o.arca_emisor_id and not o.arca_comprobante_ids
        ):
            try:
                with self.env.cr.savepoint():
                    self.env["arca.comprobante"].create(
                        self.env["arca.comprobante"]._prepare_from_sale_order(
                            order, order.arca_emisor_id
                        )
                    )
            except Exception:
                import logging

                logging.getLogger(__name__).exception(
                    "No se pudo crear el comprobante ARCA para el pedido web %s",
                    order.id,
                )
        return res
