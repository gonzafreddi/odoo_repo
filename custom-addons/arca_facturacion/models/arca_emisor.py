"""Issuer configuration and connection actions."""

from odoo import api, fields, models, _
from odoo.exceptions import ValidationError
from .arca_constants import IVA_CODES, digits
from ..services.arca_client import ArcaClient


class ArcaEmisor(models.Model):
    _name = "arca.emisor"
    _description = "Emisor ARCA"
    _check_company_auto = True
    name = fields.Char(required=True)
    razon_social = fields.Char()
    cuit = fields.Char(required=True, size=11)
    condicion_iva = fields.Selection(
        [
            ("monotributo", "Monotributo"),
            ("responsable_inscripto", "Responsable Inscripto"),
            ("exento", "IVA Exento"),
        ],
        required=True,
        default="responsable_inscripto",
    )
    ingresos_brutos = fields.Char()
    inicio_actividades = fields.Date()
    domicilio_comercial = fields.Text()
    punto_venta = fields.Integer(required=True)
    ambiente = fields.Selection(
        [
            ("simulado", "Simulado (sin ARCA, CAE falso)"),
            ("homologacion", "Homologación"),
            ("produccion", "Producción"),
        ],
        default="simulado",
        required=True,
    )
    certificado = fields.Binary(
        attachment=True, groups="arca_facturacion.group_arca_manager"
    )
    certificado_filename = fields.Char(groups="arca_facturacion.group_arca_manager")
    clave_privada = fields.Binary(
        attachment=True, groups="arca_facturacion.group_arca_manager"
    )
    clave_privada_filename = fields.Char(groups="arca_facturacion.group_arca_manager")
    alicuota_iva_default = fields.Selection(IVA_CODES, default="5", required=True)
    monto_identificacion_cf = fields.Monetary(
        default=0, help="Si es 0 se utiliza arca_facturacion.monto_identificacion_cf."
    )
    active = fields.Boolean(default=True)
    company_id = fields.Many2one(
        "res.company", required=True, default=lambda s: s.env.company
    )
    currency_id = fields.Many2one(related="company_id.currency_id", readonly=True)
    logo = fields.Image()
    token = fields.Char(readonly=True, groups="arca_facturacion.group_arca_manager")
    sign = fields.Char(readonly=True, groups="arca_facturacion.group_arca_manager")
    token_expira = fields.Datetime(
        readonly=True, groups="arca_facturacion.group_arca_manager"
    )
    color = fields.Integer(default=0)
    _cuit_pv_company_unique = models.Constraint(
        "unique(cuit,punto_venta,company_id)",
        "Ya existe un emisor con este CUIT y punto de venta en la compañía.",
    )

    @api.constrains("cuit")
    def _check_cuit(self):
        for rec in self:
            value = digits(rec.cuit)
            weights = [5, 4, 3, 2, 7, 6, 5, 4, 3, 2]
            check = (
                11 - (sum(int(value[i]) * weights[i] for i in range(10)) % 11)
                if len(value) == 11
                else -1
            )
            valid = len(value) == 11 and (
                check == int(value[10])
                or check == 11
                and int(value[10]) == 0
                or check == 10
                and int(value[10]) == 9
            )
            if not valid:
                raise ValidationError(
                    _("El CUIT debe tener 11 dígitos y un dígito verificador válido.")
                )

    def _arca_client(self, timeout=8):
        return ArcaClient(self.sudo(), timeout=timeout)

    def action_probar_conexion(self):
        self.ensure_one()
        if self.ambiente == "simulado":
            return self.env["arca.comprobante"]._notify(
                _("Ambiente simulado: no se realizó conexión con ARCA.")
            )
        client = self._arca_client()
        client._auth()
        client.dummy()
        tipo = self._arca_tipo_factura()
        last = client.ultimo(self.punto_venta, int(tipo))
        return self.env["arca.comprobante"]._notify(
            _("Conexión correcta. Último comprobante tipo %(tipo)s: %(last)s", tipo=tipo, last=last)
        )

    def _arca_tipo_factura(self):
        """Factura code used for connection checks (C, or B for RI)."""
        self.ensure_one()
        return "6" if self.condicion_iva == "responsable_inscripto" else "11"

    def action_consultar_ultimo(self):
        self.ensure_one()
        last = (
            0
            if self.ambiente == "simulado"
            else self._arca_client().ultimo(self.punto_venta, int(self._arca_tipo_factura()))
        )
        return self.env["arca.comprobante"]._notify(_("Último comprobante: %s", last))
