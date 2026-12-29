import uuid
from datetime import timedelta
from odoo import api, fields, models, _
from odoo.exceptions import UserError


class ArcaFacturarMasivo(models.TransientModel):
    _name = "arca.facturar.masivo.wizard"
    _description = "Facturación masiva ARCA"
    emisor_id = fields.Many2one(
        "arca.emisor",
        required=True,
        default=lambda s: s.env["arca.emisor"].search(
            [("company_id", "=", s.env.company.id), ("active", "=", True)], limit=1
        ),
    )
    fecha = fields.Date(
        required=True, default=lambda self: self.env["arca.comprobante"]._arca_today()
    )
    pos_order_ids = fields.Many2many("pos.order")
    sale_order_ids = fields.Many2many("sale.order")
    preview = fields.Html(compute="_compute_preview", sanitize=False)

    @api.model
    def default_get(self, field_names):
        """Load selected POS or web orders from a list server action."""
        values = super().default_get(field_names)
        active_ids = self.env.context.get("active_ids", [])
        active_model = self.env.context.get("active_model")
        if active_model == "pos.order" and "pos_order_ids" in field_names:
            values["pos_order_ids"] = [(6, 0, active_ids)]
        elif active_model == "sale.order" and "sale_order_ids" in field_names:
            values["sale_order_ids"] = [(6, 0, active_ids)]
        return values

    @api.depends("pos_order_ids", "sale_order_ids", "emisor_id")
    def _compute_preview(self):
        for w in self:
            mixed = (
                (
                    w.pos_order_ids.filtered(
                        lambda o: o.company_id != w.emisor_id.company_id
                    )
                    | w.sale_order_ids.filtered(
                        lambda o: o.company_id != w.emisor_id.company_id
                    )
                )
                if w.emisor_id
                else (w.pos_order_ids | w.sale_order_ids)
            )
            existing = w.pos_order_ids.filtered(
                lambda o: any(
                    c.state == "autorizado"
                    and c.tipo_comprobante not in ("3", "8", "13")
                    for c in o.arca_comprobante_ids
                )
            ) | w.sale_order_ids.filtered(
                lambda o: any(
                    c.state == "autorizado"
                    and c.tipo_comprobante not in ("3", "8", "13")
                    for c in o.arca_comprobante_ids
                )
            )
            credit_notes = w.pos_order_ids.filtered(
                lambda order: order.refunded_order_id
                and order.refunded_order_id.arca_comprobante_id
            )
            w.preview = _(
                "<p>Seleccionadas: %(pos)s ventas POS y %(web)s ventas web.</p><p>Total: %(total).2f</p><p>Se emitirán %(credits)s notas de crédito. Se omitirán %(existing)s ya facturadas y %(mixed)s de otra compañía.</p>",
                pos=len(w.pos_order_ids),
                web=len(w.sale_order_ids),
                total=sum(w.pos_order_ids.mapped("amount_total"))
                + sum(w.sale_order_ids.mapped("amount_total")),
                existing=len(existing),
                mixed=len(mixed),
                credits=len(credit_notes),
            )

    def action_facturar(self):
        self.ensure_one()
        today = self.env["arca.comprobante"]._arca_today()
        if not today - timedelta(days=5) <= self.fecha <= today + timedelta(days=5):
            raise UserError(
                _(
                    "La fecha debe estar dentro de los cinco días anteriores o posteriores."
                )
            )
        if self.emisor_id.company_id != self.env.company:
            raise UserError(_("El emisor debe pertenecer a la compañía activa."))
        batch = uuid.uuid4().hex[:12]
        Comprobante = self.env["arca.comprobante"]
        for orders, origin in (
            (self.pos_order_ids, "pos"),
            (self.sale_order_ids, "web"),
        ):
            for order in orders:
                if origin == "pos" and order.refunded_order_id:
                    original = order.refunded_order_id.arca_comprobante_id
                    if not original or original.state != "autorizado":
                        continue
                    issuer = original.emisor_id
                else:
                    issuer = self.emisor_id
                if (
                    order.company_id != issuer.company_id
                    or order.arca_comprobante_ids.filtered(
                        lambda c: c.state == "autorizado"
                        and c.tipo_comprobante not in ("3", "8", "13")
                    )
                ):
                    continue
                try:
                    with self.env.cr.savepoint():
                        vals = (
                            Comprobante._prepare_from_pos_order(
                                order, issuer, self.fecha
                            )
                            if origin == "pos"
                            else Comprobante._prepare_from_sale_order(
                                order, issuer, self.fecha
                            )
                        )
                        vals["lote"] = batch
                        Comprobante.create(vals)
                        order.arca_emisor_id = issuer
                except Exception:
                    import logging

                    logging.getLogger(__name__).exception(
                        "Error al preparar comprobante ARCA para pedido %s", order.id
                    )
        cron = self.env.ref(
            "arca_facturacion.ir_cron_autorizar_comprobantes", raise_if_not_found=False
        )
        if cron:
            cron._trigger()
        return {
            "type": "ir.actions.act_window",
            "name": _("Comprobantes del lote"),
            "res_model": "arca.comprobante",
            "view_mode": "list,form",
            "domain": [("lote", "=", batch)],
            "target": "current",
        }
