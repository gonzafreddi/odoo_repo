from odoo import api, fields, models
from odoo.exceptions import ValidationError


class SaleStoreShippingBox(models.Model):
    _name = "sale.store.shipping.box"
    _description = "Caja para envíos de Correo Argentino"
    _order = "sequence, volume, id"

    name = fields.Char(string="Nombre", required=True)
    active = fields.Boolean(default=True)
    is_default = fields.Boolean(string="Caja predeterminada", default=False)
    sequence = fields.Integer(default=10)
    inner_length_cm = fields.Integer(string="Largo interno (cm)", required=True)
    inner_width_cm = fields.Integer(string="Ancho interno (cm)", required=True)
    inner_height_cm = fields.Integer(string="Alto interno (cm)", required=True)
    outer_length_cm = fields.Integer(string="Largo externo (cm)", required=True)
    outer_width_cm = fields.Integer(string="Ancho externo (cm)", required=True)
    outer_height_cm = fields.Integer(string="Alto externo (cm)", required=True)
    tare_weight_g = fields.Integer(
        string="Peso caja y embalaje (g)",
        help="Peso de la caja vacía más el material de embalaje habitual.",
    )
    max_weight_g = fields.Integer(string="Peso máximo bruto (g)", required=True)
    volume = fields.Integer(compute="_compute_volume", store=True)

    def init(self):
        # Existing databases may already have boxes when this field is added.
        self.env.cr.execute(
            """UPDATE sale_store_shipping_box
               SET is_default = TRUE
               WHERE id = (
                   SELECT id FROM sale_store_shipping_box
                   WHERE active IS TRUE
                   ORDER BY sequence, volume, id LIMIT 1
               )
               AND NOT EXISTS (
                   SELECT 1 FROM sale_store_shipping_box WHERE is_default IS TRUE
               )"""
        )

    @api.model_create_multi
    def create(self, vals_list):
        boxes = self.env["sale.store.shipping.box"].sudo()
        has_default = bool(boxes.search_count([("is_default", "=", True)]))
        default_requested = False
        for vals in vals_list:
            if vals.get("is_default"):
                if default_requested:
                    vals["is_default"] = False
                else:
                    boxes.search([("is_default", "=", True)]).write({"is_default": False})
                    default_requested = True
                    has_default = True
            elif not has_default and vals.get("active", True):
                vals["is_default"] = True
                has_default = True
        return super().create(vals_list)

    def write(self, vals):
        if vals.get("is_default"):
            self.env["sale.store.shipping.box"].sudo().search(
                [("is_default", "=", True), ("id", "not in", self.ids)]
            ).write({"is_default": False})
        if vals.get("active") is False and self.filtered("is_default"):
            vals = {**vals, "is_default": False}
        result = super().write(vals)
        if vals.get("active") is False and self.ids:
            next_box = self.env["sale.store.shipping.box"].sudo().search(
                [("active", "=", True), ("is_default", "=", False)],
                order="sequence, volume, id",
                limit=1,
            )
            if next_box:
                next_box.write({"is_default": True})
        return result

    @api.depends("inner_length_cm", "inner_width_cm", "inner_height_cm")
    def _compute_volume(self):
        for box in self:
            box.volume = (
                box.inner_length_cm * box.inner_width_cm * box.inner_height_cm
            )

    @api.constrains(
        "inner_length_cm",
        "inner_width_cm",
        "inner_height_cm",
        "outer_length_cm",
        "outer_width_cm",
        "outer_height_cm",
        "tare_weight_g",
        "max_weight_g",
    )
    def _check_shipping_box_dimensions(self):
        for box in self:
            inner = (
                box.inner_length_cm,
                box.inner_width_cm,
                box.inner_height_cm,
            )
            outer = (
                box.outer_length_cm,
                box.outer_width_cm,
                box.outer_height_cm,
            )
            if any(value <= 0 for value in inner + outer):
                raise ValidationError("Las medidas de la caja deben ser mayores a cero.")
            if any(inside > outside for inside, outside in zip(inner, outer)):
                raise ValidationError(
                    "Las medidas externas no pueden ser menores que las internas."
                )
            if box.tare_weight_g <= 0 or box.max_weight_g <= box.tare_weight_g:
                raise ValidationError(
                    "Ingresá una tara positiva y un peso máximo superior a ella."
                )
            if max(outer) > 150 or box.max_weight_g > 25000:
                raise ValidationError(
                    "Correo Argentino admite hasta 150 cm por lado y 25.000 g por bulto en la cotización."
                )
