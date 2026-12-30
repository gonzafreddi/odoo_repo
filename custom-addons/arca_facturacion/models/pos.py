import logging

from odoo import api, fields, models, _
from odoo.exceptions import ValidationError
from odoo.fields import Command

_logger = logging.getLogger(__name__)


class PosConfig(models.Model):
    _inherit = "pos.config"
    arca_emisor_ids = fields.Many2many("arca.emisor", string="Emisores ARCA")
    arca_emisor_default_id = fields.Many2one(
        "arca.emisor", string="Emisor predeterminado"
    )
    arca_permitir_sin_factura = fields.Boolean(
        string="Permitir ventas sin factura ARCA", default=True
    )
    arca_monto_identificacion_cf = fields.Float(
        string="Tope consumidor final (global)",
        compute="_compute_arca_monto_identificacion_cf",
    )

    def _compute_arca_monto_identificacion_cf(self):
        value = float(
            self.env["ir.config_parameter"]
            .sudo()
            .get_param("arca_facturacion.monto_identificacion_cf", "0")
            or 0
        )
        for config in self:
            config.arca_monto_identificacion_cf = value

    @api.constrains("arca_emisor_ids", "arca_emisor_default_id", "company_id")
    def _check_arca_emisor(self):
        for rec in self:
            if (
                rec.arca_emisor_default_id
                and rec.arca_emisor_default_id not in rec.arca_emisor_ids
            ):
                raise ValidationError(
                    _(
                        "El emisor predeterminado debe estar entre los emisores disponibles."
                    )
                )
            if any(e.company_id != rec.company_id for e in rec.arca_emisor_ids):
                raise ValidationError(
                    _("Los emisores deben pertenecer a la misma compañía del POS.")
                )

    def _load_pos_data_fields(self, config):
        fields_to_load = super()._load_pos_data_fields(config)
        return (
            fields_to_load
            + [
                "arca_emisor_ids",
                "arca_emisor_default_id",
                "arca_permitir_sin_factura",
                "arca_monto_identificacion_cf",
            ]
            if fields_to_load
            else fields_to_load
        )


class ResConfigSettings(models.TransientModel):
    _inherit = "res.config.settings"
    arca_emisor_ids = fields.Many2many(
        related="pos_config_id.arca_emisor_ids", readonly=False
    )
    arca_emisor_default_id = fields.Many2one(
        related="pos_config_id.arca_emisor_default_id", readonly=False
    )
    arca_permitir_sin_factura = fields.Boolean(
        related="pos_config_id.arca_permitir_sin_factura", readonly=False
    )


class ArcaEmisor(models.Model):
    _name = "arca.emisor"
    _inherit = ["arca.emisor", "pos.load.mixin"]

    @api.model
    def _load_pos_data_fields(self, config):
        return [
            "id",
            "name",
            "cuit",
            "condicion_iva",
            "color",
            "razon_social",
            "domicilio_comercial",
            "ingresos_brutos",
            "inicio_actividades",
            "punto_venta",
            "monto_identificacion_cf",
        ]

    @api.model
    def _load_pos_data_domain(self, data, config):
        return [("id", "in", config.arca_emisor_ids.ids), ("active", "=", True)]


class PosSession(models.Model):
    _inherit = "pos.session"

    @api.model
    def _load_pos_data_models(self, config):
        return super()._load_pos_data_models(config) + ["arca.emisor"]


class PosOrder(models.Model):
    _inherit = "pos.order"

    arca_emisor_id = fields.Many2one(
        "arca.emisor", string="Emisor ARCA", check_company=True, copy=False
    )
    arca_comprobante_ids = fields.One2many(
        "arca.comprobante", "pos_order_id", string="Comprobantes ARCA"
    )
    arca_comprobante_id = fields.Many2one(
        "arca.comprobante",
        compute="_compute_arca_comprobante",
        string="Último comprobante ARCA",
    )
    arca_comprobante_count = fields.Integer(compute="_compute_arca_comprobante")
    arca_estado = fields.Selection(
        [
            ("no_facturar", "Sin factura"),
            ("pendiente", "Pendiente"),
            ("facturado", "Facturado"),
            ("error", "Error"),
        ],
        string="Estado ARCA",
        compute="_compute_arca_estado",
        store=True,
    )
    arca_refund_facturable = fields.Boolean(
        string="Facturable en ARCA",
        compute="_compute_arca_refund_facturable",
        search="_search_arca_refund_facturable",
        help="Falso para devoluciones cuyo pedido original no fue facturado.",
    )

    @api.depends("arca_comprobante_ids.state")
    def _compute_arca_comprobante(self):
        for order in self:
            authorized = order.arca_comprobante_ids.filtered(
                lambda c: c.state == "autorizado"
            ).sorted("id")
            order.arca_comprobante_id = authorized[-1:] or False
            order.arca_comprobante_count = len(order.arca_comprobante_ids)

    def _compute_arca_refund_facturable(self):
        for order in self:
            original = order.refunded_order_id
            order.arca_refund_facturable = bool(
                not original or original.arca_comprobante_id
            )

    def _search_arca_refund_facturable(self, operator, value):
        if operator not in ("=", "!="):
            raise NotImplementedError()
        positive = (operator == "=") == bool(value)
        # Refund orders whose original order has no authorized comprobante.
        self.env.cr.execute(
            """
            SELECT DISTINCT refund.order_id
              FROM pos_order_line refund
              JOIN pos_order_line orig ON orig.id = refund.refunded_orderline_id
             WHERE NOT EXISTS (
                   SELECT 1 FROM arca_comprobante c
                    WHERE c.pos_order_id = orig.order_id
                      AND c.state = 'autorizado'
                      AND c.tipo_comprobante NOT IN ('3', '8', '13'))
            """
        )
        not_facturable = [row[0] for row in self.env.cr.fetchall()]
        return [("id", "not in" if positive else "in", not_facturable)]

    def action_view_arca_comprobantes(self):
        self.ensure_one()
        return {
            "type": "ir.actions.act_window",
            "name": _("Comprobantes ARCA"),
            "res_model": "arca.comprobante",
            "view_mode": "list,form",
            "domain": [("pos_order_id", "=", self.id)],
        }

    @api.depends("arca_emisor_id", "arca_comprobante_ids.state")
    def _compute_arca_estado(self):
        for order in self:
            comps = order.arca_comprobante_ids.filtered(lambda c: c.state != "cancelado")
            if any(c.state == "autorizado" for c in comps):
                order.arca_estado = "facturado"
            elif any(c.state == "error" for c in comps):
                order.arca_estado = "error"
            elif order.arca_emisor_id or comps:
                order.arca_estado = "pendiente"
            else:
                order.arca_estado = "no_facturar"

    @api.model
    def _load_pos_data_fields(self, config):
        fields_to_load = super()._load_pos_data_fields(config)
        return fields_to_load + ["arca_emisor_id"] if fields_to_load else fields_to_load

    # ------------------------------------------------------------------
    # Sync from the POS
    # ------------------------------------------------------------------

    @api.model
    def _process_order(self, order, existing_order):
        """Create the ARCA comprobante for paid orders. Never breaks the sync."""
        emisor_id = order.get("arca_emisor_id")
        if isinstance(emisor_id, (list, tuple)):
            emisor_id = emisor_id[0] if emisor_id else False
        if isinstance(emisor_id, dict):
            emisor_id = emisor_id.get("id")
        order_id = super()._process_order(order, existing_order)
        pos_order = self.browse(order_id)
        try:
            with self.env.cr.savepoint():
                pos_order._arca_crear_comprobante_pos(emisor_id)
        except Exception:  # noqa: BLE001 - invoicing must never block a sale
            _logger.exception(
                "No se pudo crear el comprobante ARCA para el pedido POS %s", order_id
            )
        return order_id

    def _arca_crear_comprobante_pos(self, emisor_id=False):
        self.ensure_one()
        if self.state not in ("paid", "done") or self.arca_comprobante_ids:
            return False
        Comprobante = self.env["arca.comprobante"]
        if self.refunded_order_id:
            # Credit note only if the original was invoiced, always with the
            # original's emisor, whatever the POS sent.
            original = self.refunded_order_id.arca_comprobante_id
            if not original or original.tipo_comprobante in ("3", "8", "13"):
                self.arca_emisor_id = False
                return False
            emisor = original.emisor_id
        else:
            emisor = self.env["arca.emisor"].browse(emisor_id).exists() if emisor_id else False
            if not emisor:
                return False
        self.arca_emisor_id = emisor
        # Values are computed server-side from the order: create as superuser
        # so cashiers don't need write access to fiscal records.
        Comprobante = Comprobante.sudo()
        return Comprobante.create(Comprobante._prepare_from_pos_order(self.sudo(), emisor.sudo()))

    # ------------------------------------------------------------------
    # Receipt data
    # ------------------------------------------------------------------

    def arca_autorizar_desde_pos(self):
        """Called by the POS after the order is synced. Returns receipt data."""
        self.check_access("read")
        result = []
        for order in self:
            comp = order.sudo().arca_comprobante_ids.filtered(
                lambda c: c.state not in ("cancelado",)
            ).sorted("id")[-1:]
            if comp and comp.state in ("en_cola", "borrador") or (
                comp and comp.state == "error" and comp.error_transporte
            ):
                comp._autorizar(wait=5)
                self.env.invalidate_all()
                result.append(order._arca_receipt_data_fresh())
                continue
            result.append(order._arca_receipt_data())
        return result

    def _arca_receipt_data_fresh(self):
        """Receipt data read from a new cursor.

        ``_autorizar`` commits the CAE in its own transaction, which this one
        cannot see (REPEATABLE READ): reading here would print "pendiente".
        """
        self.ensure_one()
        with self.env.registry.cursor() as cr:
            order = self.with_env(self.env(cr=cr))
            if order.exists():
                return order._arca_receipt_data()
        return self._arca_receipt_data()

    def arca_receipt_data(self):
        """Receipt data for reprints, without trying to authorize."""
        self.check_access("read")
        return [order._arca_receipt_data() for order in self]

    def _arca_receipt_data(self):
        self.ensure_one()
        comp = self.sudo().arca_comprobante_ids.filtered(
            lambda c: c.state != "cancelado"
        ).sorted("id")[-1:]
        if not comp:
            return {"order_id": self.id, "state": "no_facturar"}
        return comp._arca_receipt_values()
