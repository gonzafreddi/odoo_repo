"""Issuer configuration and connection actions."""

import base64
import re

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

from odoo import api, fields, models, _
from odoo.exceptions import UserError, ValidationError
from .arca_constants import IVA_CODES, digits
from ..services.arca_client import ArcaClient, ArcaRejection, ArcaTransportError

# A WSAA ticket is only valid for the identity/environment that requested it.
TOKEN_FIELDS = {"ambiente", "cuit", "certificado", "clave_privada"}


class ArcaEmisor(models.Model):
    _name = "arca.emisor"
    _description = "Emisor ARCA"
    _check_company_auto = True
    name = fields.Char(required=True, string="Nombre")
    razon_social = fields.Char(string="Razón social")
    cuit = fields.Char(required=True, size=11, string="CUIT")
    condicion_iva = fields.Selection(
        [
            ("monotributo", "Monotributo"),
            ("responsable_inscripto", "Responsable Inscripto"),
            ("exento", "IVA Exento"),
        ],
        required=True,
        default="responsable_inscripto", string="Condición frente al IVA",
    )
    ingresos_brutos = fields.Char(string="Ingresos Brutos")
    inicio_actividades = fields.Date(string="Inicio de actividades")
    domicilio_comercial = fields.Text(string="Domicilio comercial")
    punto_venta = fields.Integer(required=True, string="Punto de venta")
    ambiente = fields.Selection(
        [
            ("simulado", "Simulado (sin ARCA, CAE falso)"),
            ("homologacion", "Homologación"),
            ("produccion", "Producción"),
        ],
        default="simulado",
        required=True, string="Ambiente",
    )
    certificado = fields.Binary(
        attachment=True, copy=False, groups="arca_facturacion.group_arca_manager", string="Certificado"
    )
    certificado_filename = fields.Char(groups="arca_facturacion.group_arca_manager")
    clave_privada = fields.Binary(
        attachment=True, copy=False, groups="arca_facturacion.group_arca_manager", string="Clave privada"
    )
    clave_privada_filename = fields.Char(groups="arca_facturacion.group_arca_manager")
    csr = fields.Binary(
        "Pedido de certificado (CSR)",
        attachment=True,
        readonly=True,
        copy=False,
        groups="arca_facturacion.group_arca_manager",
    )
    csr_texto = fields.Text(
        "Pedido para copiar en ARCA",
        compute="_compute_csr_texto",
        groups="arca_facturacion.group_arca_manager",
    )
    certificado_texto = fields.Text(
        "Pegar certificado de ARCA",
        compute="_compute_certificado_info",
        inverse="_inverse_certificado_texto",
        groups="arca_facturacion.group_arca_manager",
    )
    certificado_vence = fields.Datetime(
        "Certificado válido hasta",
        compute="_compute_certificado_info",
        groups="arca_facturacion.group_arca_manager",
    )
    certificado_paso = fields.Selection(
        [
            ("pedido", "1. Falta generar el pedido"),
            ("certificado", "2. Falta cargar el certificado de ARCA"),
            ("listo", "3. Certificado cargado"),
        ],
        "Estado del certificado",
        compute="_compute_certificado_info",
        groups="arca_facturacion.group_arca_manager",
    )
    alicuota_iva_default = fields.Selection(IVA_CODES, default="5", required=True, string="Alícuota de IVA por defecto")
    monto_identificacion_cf = fields.Monetary(
        default=0, help="Si es 0 se utiliza arca_facturacion.monto_identificacion_cf.", string="Identificar al cliente desde"
    )
    active = fields.Boolean(default=True, string="Activo")
    company_id = fields.Many2one(
        "res.company", required=True, default=lambda s: s.env.company, string="Compañía"
    )
    currency_id = fields.Many2one(related="company_id.currency_id", readonly=True)
    logo = fields.Image(string="Logo")
    token = fields.Char(readonly=True, copy=False, groups="arca_facturacion.group_arca_manager")
    sign = fields.Char(readonly=True, copy=False, groups="arca_facturacion.group_arca_manager")
    token_expira = fields.Datetime(
        readonly=True, copy=False, groups="arca_facturacion.group_arca_manager"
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

    # -- certificate management -------------------------------------------------

    @staticmethod
    def _arca_load_cert(data):
        """Load a PEM or DER certificate from its base64 field value."""
        try:
            raw = base64.b64decode(data)
            if b"-----BEGIN" in raw:
                return x509.load_pem_x509_certificate(raw.strip())
            return x509.load_der_x509_certificate(raw)
        except ValueError as exc:
            raise ValidationError(
                _(
                    "El certificado no es válido. Copie el texto completo que entrega "
                    "ARCA, desde BEGIN CERTIFICATE hasta END CERTIFICATE."
                )
            ) from exc

    @api.model
    def _arca_normalize_vals(self, vals):
        """Certificates are always stored as PEM."""
        if vals.get("certificado"):
            cert = self._arca_load_cert(vals["certificado"])
            pem = cert.public_bytes(serialization.Encoding.PEM)
            vals = dict(vals, certificado=base64.b64encode(pem))
        return vals

    @api.model_create_multi
    def create(self, vals_list):
        return super().create([self._arca_normalize_vals(v) for v in vals_list])

    def write(self, vals):
        vals = self._arca_normalize_vals(vals)
        if TOKEN_FIELDS & vals.keys() and "token" not in vals:
            vals = dict(vals, token=False, sign=False, token_expira=False)
        if {"cuit", "razon_social"} & vals.keys() and "csr" not in vals:
            vals = dict(vals, csr=False)
        return super().write(vals)

    @api.constrains("certificado", "clave_privada")
    def _check_certificado_clave(self):
        for rec in self.sudo().with_context(bin_size=False):
            if not rec.certificado or not rec.clave_privada:
                continue
            try:
                key = serialization.load_pem_private_key(
                    base64.b64decode(rec.clave_privada), password=None
                )
            except (ValueError, TypeError) as exc:
                raise ValidationError(_("La clave privada no es válida.")) from exc
            cert = self._arca_load_cert(rec.certificado)
            if cert.public_key().public_numbers() != key.public_key().public_numbers():
                raise ValidationError(
                    _(
                        "El certificado no corresponde al pedido generado en este "
                        "emisor. Verifique que lo haya creado en ARCA con este pedido."
                    )
                )

    @api.depends("csr")
    def _compute_csr_texto(self):
        for rec in self.with_context(bin_size=False):
            rec.csr_texto = base64.b64decode(rec.csr).decode() if rec.csr else False

    @api.depends("csr", "certificado", "clave_privada")
    def _compute_certificado_info(self):
        for rec in self.with_context(bin_size=False):
            rec.certificado_texto = False
            rec.certificado_vence = False
            rec.certificado_paso = "certificado" if rec.clave_privada else "pedido"
            if rec.certificado and rec.clave_privada:
                rec.certificado_paso = "listo"
            if rec.certificado:
                cert = self._arca_load_cert(rec.certificado)
                rec.certificado_texto = cert.public_bytes(
                    serialization.Encoding.PEM
                ).decode()
                # not_valid_after_utc only exists since cryptography 42.
                expires = getattr(cert, "not_valid_after_utc", None) or cert.not_valid_after
                rec.certificado_vence = expires.replace(tzinfo=None)

    def _inverse_certificado_texto(self):
        for rec in self:
            text = (rec.certificado_texto or "").strip()
            rec.certificado = base64.b64encode(text.encode()) if text else False

    def action_generar_csr(self):
        """Create the key on the server (only once) and its signing request."""
        for rec in self.with_context(bin_size=False):
            if not (rec.razon_social or "").strip():
                raise UserError(_("Complete la razón social antes de generar el pedido."))
            vals = {}
            if rec.clave_privada:
                key = serialization.load_pem_private_key(
                    base64.b64decode(rec.clave_privada), password=None
                )
            else:
                key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
                pem = key.private_bytes(
                    serialization.Encoding.PEM,
                    serialization.PrivateFormat.PKCS8,
                    serialization.NoEncryption(),
                )
                vals["clave_privada"] = base64.b64encode(pem)
                vals["clave_privada_filename"] = "privada.key"
            subject = x509.Name(
                [
                    x509.NameAttribute(NameOID.COUNTRY_NAME, "AR"),
                    x509.NameAttribute(
                        NameOID.ORGANIZATION_NAME, rec.razon_social.strip()[:64]
                    ),
                    x509.NameAttribute(NameOID.COMMON_NAME, "odoo%s" % rec.id),
                    x509.NameAttribute(
                        NameOID.SERIAL_NUMBER, "CUIT %s" % re.sub(r"\D", "", rec.cuit)
                    ),
                ]
            )
            csr = (
                x509.CertificateSigningRequestBuilder()
                .subject_name(subject)
                .sign(key, hashes.SHA256())
            )
            vals["csr"] = base64.b64encode(csr.public_bytes(serialization.Encoding.PEM))
            rec.write(vals)
        return True

    def action_nueva_clave(self):
        """Discard key and certificate and start again."""
        self.write(
            {
                "clave_privada": False,
                "clave_privada_filename": False,
                "certificado": False,
                "certificado_filename": False,
                "csr": False,
            }
        )
        return self.action_generar_csr()

    def action_descargar_csr(self):
        self.ensure_one()
        return {
            "type": "ir.actions.act_url",
            "url": "/web/content/arca.emisor/%s/csr/pedido_%s.csr?download=true"
            % (self.id, self.cuit),
            "target": "self",
        }

    # -- connection --------------------------------------------------------------

    def _arca_client(self, timeout=8):
        return ArcaClient(self.sudo(), timeout=timeout)

    def _arca_notify_error(self, exc):
        """Report without raising: a rollback would lose the WSAA ticket, and
        ARCA does not issue another one until it expires."""
        action = self.env["arca.comprobante"]._notify(str(exc))
        action["params"].update(type="danger", sticky=True)
        return action

    def _arca_consultar_ultimo(self):
        self.ensure_one()
        emisor = self.sudo()
        if not emisor.certificado or not emisor.clave_privada:
            raise UserError(
                _("Falta el certificado: siga los pasos de la pestaña Certificados.")
            )
        return self._arca_client(timeout=20).ultimo(
            self.punto_venta, int(self._arca_tipo_factura())
        )

    def action_probar_conexion(self):
        self.ensure_one()
        if self.ambiente == "simulado":
            return self.env["arca.comprobante"]._notify(
                _("Ambiente simulado: no se realizó conexión con ARCA.")
            )
        try:
            last = self._arca_consultar_ultimo()
        except (ArcaRejection, ArcaTransportError) as exc:
            return self._arca_notify_error(exc)
        return self.env["arca.comprobante"]._notify(
            _(
                "Conexión correcta. Último comprobante tipo %(tipo)s: %(last)s",
                tipo=self._arca_tipo_factura(),
                last=last,
            )
        )

    def _arca_tipo_factura(self):
        """Factura code used for connection checks (C, or B for RI)."""
        self.ensure_one()
        return "6" if self.condicion_iva == "responsable_inscripto" else "11"

    def action_consultar_ultimo(self):
        self.ensure_one()
        try:
            last = 0 if self.ambiente == "simulado" else self._arca_consultar_ultimo()
        except (ArcaRejection, ArcaTransportError) as exc:
            return self._arca_notify_error(exc)
        return self.env["arca.comprobante"]._notify(_("Último comprobante: %s", last))
