import re
from odoo import api, fields, models

COND = [
    ("1", "IVA Responsable Inscripto"),
    ("4", "IVA Sujeto Exento"),
    ("5", "Consumidor Final"),
    ("6", "Responsable Monotributo"),
    ("7", "Sujeto No Categorizado"),
    ("13", "Monotributista Social"),
    ("16", "Monotributo Trabajador Independiente Promovido"),
]


class ResPartner(models.Model):
    _inherit = "res.partner"
    arca_condicion_iva = fields.Selection(
        COND, string="Condición frente al IVA", default="5"
    )
    arca_doc_tipo = fields.Selection(
        [("80", "CUIT"), ("86", "CUIL"), ("96", "DNI"), ("99", "Sin identificar")],
        string="Tipo de documento ARCA",
        compute="_compute_arca_doc_tipo",
        store=True,
        readonly=False,
        default="99",
    )

    @api.depends("vat")
    def _compute_arca_doc_tipo(self):
        for p in self:
            n = re.sub(r"\D", "", p.vat or "")
            p.arca_doc_tipo = (
                "80" if len(n) == 11 else "96" if len(n) in (7, 8) else "99"
            )
