import base64
import json
import logging
import random
import re
import time
from datetime import date, timedelta
from io import BytesIO

import qrcode
from lxml import etree
from odoo import api, fields, models, _
from odoo.exceptions import UserError, ValidationError
from odoo.tools import float_round
from .arca_constants import IVA_CODES, RECEPTOR, TIPOS, RATE, digits, valid_cuit
from ..services.arca_client import WSFE_NS, ArcaTransportError, ArcaRejection

_logger = logging.getLogger(__name__)

# Advisory-lock namespace for this module (pg_advisory_lock(int, int)).
ARCA_LOCK_NAMESPACE = 20260301
# ARCA codes worth retrying automatically (10016: número/fecha no correlativo).
RETRYABLE_CODES = {"10016"}
NOTAS_CREDITO = ("3", "8", "13")
COMPROBANTES_C = ("11", "12", "13")
LETRAS = {"1": "A", "2": "A", "3": "A", "6": "B", "7": "B", "8": "B", "11": "C", "12": "C", "13": "C"}


class ArcaComprobante(models.Model):
    _name = "arca.comprobante"
    _description = "Comprobante fiscal ARCA"
    _order = "fecha desc, id desc"
    _check_company_auto = True
    name = fields.Char(compute="_compute_name", store=True, string="Comprobante")
    emisor_id = fields.Many2one(
        "arca.emisor", required=True, check_company=True, ondelete="restrict", string="Emisor"
    )
    company_id = fields.Many2one(
        related="emisor_id.company_id", store=True, readonly=True, string="Compañía"
    )
    origen = fields.Selection(
        [
            ("pos", "Punto de venta"),
            ("web", "Venta web / pedido"),
            ("arca", "Emitido fuera de Odoo"),
        ],
        required=True,
        default="pos",
    )
    pos_order_id = fields.Many2one("pos.order", ondelete="restrict", string="Venta POS")
    sale_order_id = fields.Many2one("sale.order", ondelete="restrict", string="Pedido web")
    tipo_comprobante = fields.Selection(TIPOS, required=True, string="Tipo")
    punto_venta = fields.Integer(required=True, string="Punto de venta")
    numero = fields.Integer(default=0, string="Número")
    fecha = fields.Date(
        required=True, default=lambda self: self.env["arca.comprobante"]._arca_today()
    )
    concepto = fields.Selection(
        [("1", "Productos"), ("2", "Servicios"), ("3", "Productos y servicios")],
        default="1",
        required=True,
    )
    partner_id = fields.Many2one("res.partner", string="Cliente")
    doc_tipo = fields.Selection(
        [("80", "CUIT"), ("86", "CUIL"), ("96", "DNI"), ("99", "Sin identificar")],
        default="99", string="Tipo de documento",
    )
    doc_nro = fields.Char(string="N.º de documento")
    condicion_iva_receptor = fields.Selection(RECEPTOR, default="5", string="Condición de IVA del cliente")
    currency_id = fields.Many2one(
        "res.currency", required=True, default=lambda s: s.env.company.currency_id
    )
    importe_total = fields.Monetary(currency_field="currency_id", string="Total")
    importe_neto = fields.Monetary(currency_field="currency_id", string="Neto")
    importe_iva = fields.Monetary(currency_field="currency_id", string="IVA")
    importe_no_gravado = fields.Monetary(currency_field="currency_id", string="No gravado")
    importe_exento = fields.Monetary(currency_field="currency_id", string="Exento")
    # Credit notes subtract: these are the amounts to add up in reports.
    importe_firmado = fields.Monetary(
        "Facturado",
        compute="_compute_firmado",
        store=True,
        currency_field="currency_id",
    )
    neto_firmado = fields.Monetary(
        "Neto facturado",
        compute="_compute_firmado",
        store=True,
        currency_field="currency_id",
    )
    iva_firmado = fields.Monetary(
        "IVA facturado",
        compute="_compute_firmado",
        store=True,
        currency_field="currency_id",
    )
    ambiente = fields.Selection(related="emisor_id.ambiente")
    iva_line_ids = fields.One2many("arca.comprobante.iva", "comprobante_id")
    comprobante_asociado_id = fields.Many2one("arca.comprobante", ondelete="restrict", string="Comprobante asociado")
    cae = fields.Char(string="CAE")
    cae_vencimiento = fields.Date(string="Vencimiento del CAE")
    state = fields.Selection(
        [
            ("borrador", "Borrador"),
            ("en_cola", "En cola"),
            ("autorizado", "Autorizado"),
            ("error", "Error"),
            ("cancelado", "Cancelado"),
        ],
        default="borrador",
        required=True,
        index=True, string="Estado",
    )
    error_message = fields.Text(string="Motivo del error")
    request_xml = fields.Text(groups="arca_facturacion.group_arca_manager")
    response_xml = fields.Text(groups="arca_facturacion.group_arca_manager")
    intentos = fields.Integer(default=0)
    qr_url = fields.Char(compute="_compute_qr")
    qr_image = fields.Binary(compute="_compute_qr")
    lote = fields.Char(index=True)
    line_ids = fields.One2many("arca.comprobante.line", "comprobante_id")
    numero_intentado = fields.Integer(string="Último número intentado", copy=False)
    error_transporte = fields.Boolean(
        string="Error de transporte", default=False, copy=False
    )

    def init(self):
        self.env.cr.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS arca_comprobante_numero_unique ON arca_comprobante (emisor_id, tipo_comprobante, punto_venta, numero) WHERE numero > 0"
        )

    @api.depends("tipo_comprobante", "importe_total", "importe_neto", "importe_iva")
    def _compute_firmado(self):
        for rec in self:
            sign = -1 if rec.tipo_comprobante in NOTAS_CREDITO else 1
            rec.importe_firmado = sign * rec.importe_total
            rec.neto_firmado = sign * rec.importe_neto
            rec.iva_firmado = sign * rec.importe_iva

    @api.depends("tipo_comprobante", "punto_venta", "numero")
    def _compute_name(self):
        for r in self:
            r.name = "%s %05d-%08d" % (
                {
                    "1": "FA",
                    "2": "NDA",
                    "3": "NCA",
                    "6": "FB",
                    "7": "NDB",
                    "8": "NCB",
                    "11": "FC",
                    "12": "NDC",
                    "13": "NCC",
                }.get(r.tipo_comprobante, "FC"),
                r.punto_venta,
                r.numero,
            )

    @api.depends(
        "fecha",
        "emisor_id.cuit",
        "punto_venta",
        "tipo_comprobante",
        "numero",
        "importe_total",
        "doc_tipo",
        "doc_nro",
        "cae",
    )
    def _compute_qr(self):
        for r in self:
            r.qr_url = False
            r.qr_image = False
            if not (r.numero and r.cae and r.fecha and r.emisor_id):
                continue
            payload = {
                "ver": 1,
                "fecha": str(r.fecha),
                "cuit": int(r.emisor_id.cuit),
                "ptoVta": r.punto_venta,
                "tipoCmp": int(r.tipo_comprobante),
                "nroCmp": r.numero,
                "importe": r.importe_total,
                "moneda": "PES",
                "ctz": 1,
                "tipoDocRec": int(r.doc_tipo or 99),
                "nroDocRec": int(digits(r.doc_nro) or 0),
                "tipoCodAut": "E",
                "codAut": int(r.cae),
            }
            r.qr_url = (
                "https://www.afip.gob.ar/fe/qr/?p="
                + base64.b64encode(
                    json.dumps(payload, separators=(",", ":")).encode()
                ).decode()
            )
            img = qrcode.make(r.qr_url)
            buf = BytesIO()
            img.save(buf, format="PNG")
            r.qr_image = base64.b64encode(buf.getvalue())

    @api.model
    def _notify(self, message):
        return {
            "type": "ir.actions.client",
            "tag": "display_notification",
            "params": {
                "title": _("ARCA"),
                "message": message,
                "type": "success",
                "sticky": False,
            },
        }

    @api.model
    def _prepare_values(self, order, emisor, origen, fecha=None, asociado=False):
        partner = order.partner_id
        is_credit = bool(asociado)
        total = (
            abs(float_round(order.amount_total, precision_digits=2))
            if is_credit
            else float_round(order.amount_total, precision_digits=2)
        )
        cond = partner.arca_condicion_iva if partner else "5"
        doc = digits(partner.vat) if partner and partner.vat else ""
        dtype = partner.arca_doc_tipo if partner else "99"
        identified = bool(doc and dtype != "99")
        threshold = emisor.monto_identificacion_cf or float(
            self.env["ir.config_parameter"]
            .sudo()
            .get_param("arca_facturacion.monto_identificacion_cf", "0")
        )
        validation_error = False
        if not identified and total >= float(threshold) and float(threshold) > 0:
            validation_error = _(
                "Supera el monto para consumidor final: identifique al cliente (DNI/CUIT)"
            )
        if total <= 0:
            validation_error = _("El total del comprobante debe ser mayor que cero.")
        if (
            emisor.condicion_iva == "responsable_inscripto"
            and cond == "1"
            and (dtype != "80" or not valid_cuit(doc))
        ):
            validation_error = _("Factura A requiere un receptor con CUIT válido.")
        if emisor.condicion_iva == "responsable_inscripto" and cond == "1":
            tipo = "1"
        elif emisor.condicion_iva == "responsable_inscripto":
            tipo = "6"
        else:
            tipo = "11"
        if asociado:
            tipo = {"1": "3", "6": "8", "11": "13"}[asociado.tipo_comprobante]
            cond = asociado.condicion_iva_receptor
            dtype = asociado.doc_tipo
            doc = asociado.doc_nro
        lines = []
        bases = {}
        ivas = {}
        net_total = iva_total = 0
        line_total_sum = 0
        order_lines = order.lines if origen == "pos" else order.order_line
        for line in order_lines:
            qty = line.qty if origen == "pos" else line.product_uom_qty
            if not qty or origen == "web" and getattr(line, "display_type", False):
                continue
            raw_total = (
                line.price_subtotal_incl if origen == "pos" else line.price_total
            )
            line_total = abs(raw_total) if is_credit else raw_total
            line_total_sum += line_total
            taxes = line.tax_ids if origen == "pos" else line.tax_ids
            percent_taxes = taxes.filtered(lambda t: t.amount_type == "percent")
            unsupported = percent_taxes.filtered(
                lambda t: t.amount not in (0, 2.5, 5, 10.5, 21, 27)
            )
            discrimina = emisor.condicion_iva == "responsable_inscripto"
            if unsupported and discrimina:
                validation_error = _(
                    "La alícuota de IVA %(rate)s%% no está soportada.",
                    rate=unsupported[0].amount,
                )
                continue
            # Factura C does not break down IVA: any tax rate is irrelevant.
            tax = (percent_taxes - unsupported)[:1] if discrimina else self.env["account.tax"]
            rate = tax.amount if tax else RATE[emisor.alicuota_iva_default]
            code = {0: "3", 10.5: "4", 21: "5", 27: "6", 5: "8", 2.5: "9"}[rate]
            if emisor.condicion_iva != "responsable_inscripto":
                net, iv = line_total, 0
            elif tax:
                taxamount = abs(
                    (line.price_subtotal_incl - line.price_subtotal)
                    if origen == "pos"
                    else line.price_tax
                )
                net = float_round(line_total - taxamount, precision_digits=2)
                iv = float_round(taxamount, precision_digits=2)
            else:
                net = float_round(line_total / (1 + rate / 100), precision_digits=2)
                iv = float_round(line_total - net, precision_digits=2)
            lines.append(
                (
                    0,
                    0,
                    {
                        "product_id": line.product_id.id,
                        "descripcion": line.product_id.display_name,
                        "cantidad": qty,
                        "precio_unitario": (
                            abs(line.price_unit) if is_credit else line.price_unit
                        ),
                        "subtotal": line_total,
                        "alicuota_code": code,
                        "neto": net,
                        "iva": iv,
                    },
                )
            )
            net_total += net
            iva_total += iv
            bases[code] = bases.get(code, 0) + net
            ivas[code] = ivas.get(code, 0) + iv
        if origen == "pos":
            total = float_round(line_total_sum, precision_digits=2)
        if emisor.condicion_iva != "responsable_inscripto":
            net_total = total
            iva_total = 0
            bases = {}
            ivas = {}
        else:
            net_total = float_round(net_total, precision_digits=2)
            iva_total = float_round(total - net_total, precision_digits=2)
            grouped_iva = float_round(sum(ivas.values()), precision_digits=2)
            adjustment = float_round(iva_total - grouped_iva, precision_digits=2)
            if adjustment and ivas:
                largest_code = max(ivas, key=ivas.get)
                ivas[largest_code] = float_round(
                    ivas[largest_code] + adjustment, precision_digits=2
                )
                largest_line = max(
                    (command[2] for command in lines),
                    key=lambda values: values["iva"],
                )
                largest_line["iva"] = float_round(
                    largest_line["iva"] + adjustment, precision_digits=2
                )
        if total <= 0:
            validation_error = _("El total del comprobante debe ser mayor que cero.")
        if is_credit:
            for line_values in lines:
                line_values[2]["cantidad"] = abs(line_values[2]["cantidad"])
                line_values[2]["precio_unitario"] = abs(
                    line_values[2]["precio_unitario"]
                )
        return {
            "emisor_id": emisor.id,
            "origen": origen,
            "pos_order_id": order.id if origen == "pos" else False,
            "sale_order_id": order.id if origen == "web" else False,
            "tipo_comprobante": tipo,
            "punto_venta": emisor.punto_venta,
            "fecha": fecha or self._arca_today(),
            "partner_id": partner.id if partner else False,
            "doc_tipo": dtype if identified else "99",
            "doc_nro": doc if identified else "0",
            "condicion_iva_receptor": cond,
            "currency_id": (
                order.currency_id.id
                if hasattr(order, "currency_id")
                else emisor.currency_id.id
            ),
            "importe_total": total,
            "importe_neto": net_total,
            "importe_iva": iva_total,
            "iva_line_ids": [
                (0, 0, {"alicuota_code": c, "base": b, "importe": ivas[c]})
                for c, b in bases.items()
            ],
            "line_ids": lines,
            "comprobante_asociado_id": asociado.id if asociado else False,
            "state": "error" if validation_error else "en_cola",
            "error_message": validation_error or False,
        }

    @api.model
    def _arca_today(self):
        """Return the business date in Argentina regardless of the user's timezone."""
        from datetime import datetime
        from zoneinfo import ZoneInfo

        return datetime.now(ZoneInfo("America/Argentina/Buenos_Aires")).date()

    @api.model
    def _prepare_from_pos_order(self, order, emisor, fecha=None):
        original = (
            order.refunded_order_id.arca_comprobante_id
            if order.refunded_order_id
            else False
        )
        return self._prepare_values(
            order,
            emisor,
            "pos",
            fecha,
            original if original and original.state == "autorizado" else False,
        )

    @api.model
    def _prepare_from_sale_order(self, order, emisor, fecha=None):
        return self._prepare_values(order, emisor, "web", fecha)

    def _wsfe_request(self, numero):
        """Build the ``FeCAEReq`` element.

        Element order follows the WSFEv1 WSDL sequence (the .NET service is
        order sensitive): ... ImpOpEx, ImpTrib, ImpIVA, MonId, MonCotiz,
        CondicionIVAReceptorId, CbtesAsoc, Tributos, Iva.
        """
        self.ensure_one()

        def q(name):
            return "{%s}%s" % (WSFE_NS, name)

        def money(value):
            return "%.2f" % (value or 0.0)

        req = etree.Element(q("FeCAEReq"))
        head = etree.SubElement(req, q("FeCabReq"))
        etree.SubElement(head, q("CantReg")).text = "1"
        etree.SubElement(head, q("PtoVta")).text = str(self.punto_venta)
        etree.SubElement(head, q("CbteTipo")).text = self.tipo_comprobante
        det = etree.SubElement(
            etree.SubElement(req, q("FeDetReq")), q("FECAEDetRequest")
        )
        values = [
            ("Concepto", self.concepto),
            ("DocTipo", self.doc_tipo or "99"),
            ("DocNro", digits(self.doc_nro) or "0"),
            ("CbteDesde", str(numero)),
            ("CbteHasta", str(numero)),
            ("CbteFch", self.fecha.strftime("%Y%m%d")),
            ("ImpTotal", money(self.importe_total)),
            ("ImpTotConc", money(self.importe_no_gravado)),
            ("ImpNeto", money(self.importe_neto)),
            ("ImpOpEx", money(self.importe_exento)),
            ("ImpTrib", money(0)),
            ("ImpIVA", money(self.importe_iva)),
            ("MonId", "PES"),
            ("MonCotiz", "1"),
            ("CondicionIVAReceptorId", self.condicion_iva_receptor or "5"),
        ]
        for name, text in values:
            etree.SubElement(det, q(name)).text = text
        if self.comprobante_asociado_id:
            asociado = self.comprobante_asociado_id
            row = etree.SubElement(etree.SubElement(det, q("CbtesAsoc")), q("CbteAsoc"))
            for name, text in (
                ("Tipo", asociado.tipo_comprobante),
                ("PtoVta", str(asociado.punto_venta)),
                ("Nro", str(asociado.numero)),
                ("Cuit", digits(asociado.emisor_id.cuit)),
                ("CbteFch", asociado.fecha.strftime("%Y%m%d")),
            ):
                etree.SubElement(row, q(name)).text = text
        if self.iva_line_ids and self.tipo_comprobante not in COMPROBANTES_C:
            iva = etree.SubElement(det, q("Iva"))
            for line in self.iva_line_ids:
                row = etree.SubElement(iva, q("AlicIva"))
                etree.SubElement(row, q("Id")).text = line.alicuota_code
                etree.SubElement(row, q("BaseImp")).text = money(line.base)
                etree.SubElement(row, q("Importe")).text = money(line.importe)
        return req

    # ------------------------------------------------------------------
    # Autorización ARCA
    # ------------------------------------------------------------------
    #
    # Reglas de numeración (ver README):
    # * El punto de venta de cada emisor se usa SOLO desde este módulo.
    # * Cada (emisor, tipo de comprobante) se serializa con un advisory lock
    #   de sesión de Postgres, que sobrevive a los commits intermedios.
    # * Antes de enviar un número N se persiste ``numero_intentado = N`` y se
    #   hace commit. Si después se corta la comunicación, el próximo intento
    #   (bajo el mismo lock) compara contra FECompUltimoAutorizado:
    #     - numero_intentado <= último autorizado  -> ese número es nuestro:
    #       se consulta con FECompConsultar y se recupera el CAE.
    #     - numero_intentado  > último autorizado  -> nunca llegó a ARCA: se limpia.
    #   Así nunca se pide un número nuevo mientras haya uno "en vuelo" sin
    #   resolver y nunca se asigna el CAE de otra venta.

    def _arca_lock_key(self):
        self.ensure_one()
        return self._arca_lock_key_for(self.emisor_id.id, self.tipo_comprobante)

    @staticmethod
    def _arca_lock_key_for(emisor_id, tipo):
        return emisor_id * 100 + int(tipo)

    @staticmethod
    def _arca_acquire_lock(cr, key, wait):
        """Try to take the session advisory lock for ``wait`` seconds."""
        deadline = time.monotonic() + max(wait, 0)
        while True:
            cr.execute("SELECT pg_try_advisory_lock(%s, %s)", (ARCA_LOCK_NAMESPACE, key))
            if cr.fetchone()[0]:
                return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.2)

    @staticmethod
    def _arca_error_codes(exc):
        return set(re.findall(r"(\d+)\s*:", str(exc)))

    @staticmethod
    def _arca_parse_date(value):
        value = (value or "").strip()
        if len(value) != 8:
            return False
        return date(int(value[:4]), int(value[4:6]), int(value[6:8]))

    def _arca_inline_allowed(self):
        """Inline (same transaction, no commits) authorization.

        Used when the record is not yet visible from a new cursor: always for
        the simulated environment, and for real environments only when the
        caller explicitly asks for it (tests) with ``arca_inline=True``.
        """
        return self.emisor_id.ambiente == "simulado" or self.env.context.get(
            "arca_inline"
        )

    def _autorizar(self, wait=10):
        """Authorize this comprobante with ARCA.

        Runs in a dedicated cursor so a granted CAE is committed immediately
        and never lost by a rollback of the caller. Returns True when the
        comprobante ends authorized.
        """
        self.ensure_one()
        if self.state == "autorizado":
            return True
        if self.env.context.get("arca_inline"):
            return self._autorizar_inline()
        with self.env.registry.cursor() as cr:
            env = self.env(cr=cr, su=True)
            rec = env["arca.comprobante"].browse(self.id)
            if not rec.exists():
                # Created in the caller's uncommitted transaction.
                if self._arca_inline_allowed():
                    return self._autorizar_inline()
                return False
            key = rec._arca_lock_key()
            if not self._arca_acquire_lock(cr, key, wait):
                _logger.info("ARCA: lock ocupado para comprobante %s, queda en cola", rec.id)
                cr.rollback()
                return False
            try:
                # New snapshot after taking the lock (REPEATABLE READ).
                cr.commit()
                env.invalidate_all()
                try:
                    return rec._autorizar_locked(cr.commit)
                except ArcaTransportError as exc:
                    cr.rollback()
                    env.invalidate_all()
                    rec._arca_mark_error(str(exc), transporte=True)
                    cr.commit()
                    return False
                except Exception as exc:  # noqa: BLE001 - never break the caller
                    cr.rollback()
                    env.invalidate_all()
                    if not isinstance(exc, (ArcaRejection, UserError)):
                        _logger.exception("Error al autorizar comprobante ARCA %s", rec.id)
                    codes = self._arca_error_codes(exc)
                    rec._arca_mark_error(
                        str(exc), transporte=bool(codes & RETRYABLE_CODES)
                    )
                    cr.commit()
                    return False
            finally:
                cr.execute(
                    "SELECT pg_advisory_unlock(%s, %s)", (ARCA_LOCK_NAMESPACE, key)
                )
                cr.commit()

    def _autorizar_inline(self):
        """Same algorithm in the current transaction (no commits, xact lock)."""
        self.ensure_one()
        self.env.cr.execute(
            "SELECT pg_advisory_xact_lock(%s, %s)",
            (ARCA_LOCK_NAMESPACE, self._arca_lock_key()),
        )
        rec = self.sudo()
        try:
            return rec._autorizar_locked(lambda: None)
        except ArcaTransportError as exc:
            rec._arca_mark_error(str(exc), transporte=True)
            return False
        except (ArcaRejection, UserError) as exc:
            codes = self._arca_error_codes(exc)
            rec._arca_mark_error(str(exc), transporte=bool(codes & RETRYABLE_CODES))
            return False

    def _arca_mark_error(self, message, transporte=False):
        """Store an error. ``numero_intentado`` is left untouched on purpose:
        only the resolution step decides whether a number was used."""
        self.write(
            {
                "state": "error",
                "error_message": message,
                "error_transporte": transporte,
            }
        )

    def _autorizar_locked(self, commit):
        """Core algorithm; caller holds the lock. ``commit`` persists progress."""
        self.ensure_one()
        rec = self
        if rec.state == "autorizado":
            return True
        emisor = rec.emisor_id
        if emisor.ambiente == "simulado":
            return rec._autorizar_simulado(commit)

        client = emisor._arca_client()
        tipo = int(rec.tipo_comprobante)
        ultimo = client.ultimo(rec.punto_venta, tipo)

        en_vuelo = self.search(
            [
                ("emisor_id", "=", emisor.id),
                ("tipo_comprobante", "=", rec.tipo_comprobante),
                ("punto_venta", "=", rec.punto_venta),
                ("numero_intentado", ">", 0),
                ("state", "!=", "autorizado"),
            ],
            order="numero_intentado",
        )
        resultados = {}
        for pendiente in en_vuelo:
            resultados[pendiente.id] = pendiente._arca_resolver_en_vuelo(client, ultimo)
        commit()
        if rec.state == "autorizado":
            return True
        if resultados.get(rec.id) == "inconsistente":
            # Needs a human: never reuse the number nor request a new one.
            return False

        numero = ultimo + 1
        payload = rec._wsfe_request(numero)
        rec.write(
            {
                "numero_intentado": numero,
                "intentos": rec.intentos + 1,
                "state": "en_cola",
                "request_xml": etree.tostring(
                    payload, encoding="unicode", pretty_print=True
                ),
            }
        )
        commit()
        try:
            tree = client.solicitar(payload)
        except ArcaRejection as exc:
            codes = self._arca_error_codes(exc)
            rec.write(
                {
                    "numero_intentado": 0,
                    "state": "error",
                    "error_transporte": bool(codes & RETRYABLE_CODES),
                    "error_message": str(exc),
                    "response_xml": client.last_response_xml,
                }
            )
            commit()
            return False
        # ArcaTransportError propagates: numero_intentado stays set so the
        # next attempt resolves it.
        return rec._arca_aplicar_respuesta(tree, numero, client, commit)

    def _arca_aplicar_respuesta(self, tree, numero, client, commit):
        rec = self
        result = (tree.xpath('//*[local-name()="FECAEDetResponse"]/*[local-name()="Resultado"]/text()')
                  or tree.xpath('//*[local-name()="Resultado"]/text()'))
        cae = tree.xpath('//*[local-name()="FECAEDetResponse"]/*[local-name()="CAE"]/text()')
        vto = tree.xpath('//*[local-name()="FECAEDetResponse"]/*[local-name()="CAEFchVto"]/text()')
        if result and result[0] == "A" and cae and cae[0].strip():
            rec.write(
                {
                    "numero": numero,
                    "cae": cae[0].strip(),
                    "cae_vencimiento": self._arca_parse_date(vto[0] if vto else ""),
                    "state": "autorizado",
                    "error_message": False,
                    "error_transporte": False,
                    "response_xml": client.last_response_xml,
                }
            )
            commit()
            return True
        observaciones = []
        for obs in tree.xpath('//*[local-name()="Observaciones"]/*[local-name()="Obs"]'):
            code = obs.xpath('./*[local-name()="Code"]/text()')
            msg = obs.xpath('./*[local-name()="Msg"]/text()')
            observaciones.append(
                "%s: %s" % (code[0] if code else "Obs", msg[0] if msg else "")
            )
        message = "; ".join(observaciones) or _("ARCA rechazó el comprobante.")
        codes = self._arca_error_codes(message)
        rec.write(
            {
                "numero_intentado": 0,
                "state": "error",
                "error_transporte": bool(codes & RETRYABLE_CODES),
                "error_message": message,
                "response_xml": client.last_response_xml,
            }
        )
        commit()
        return False

    def _arca_resolver_en_vuelo(self, client, ultimo):
        """Resolve a comprobante whose number may or may not have reached ARCA."""
        self.ensure_one()
        numero = self.numero_intentado
        usado_localmente = self.search_count(
            [
                ("emisor_id", "=", self.emisor_id.id),
                ("tipo_comprobante", "=", self.tipo_comprobante),
                ("punto_venta", "=", self.punto_venta),
                ("numero", "=", numero),
                ("state", "=", "autorizado"),
                ("id", "!=", self.id),
            ]
        )
        if numero > ultimo or usado_localmente:
            self.write({"numero_intentado": 0})
            return "limpiado"
        try:
            tree = client.consultar(self.punto_venta, int(self.tipo_comprobante), numero)
        except ArcaRejection as exc:
            if "602" in self._arca_error_codes(exc):
                self.write({"numero_intentado": 0})
                return "limpiado"
            raise

        def get(tag):
            values = tree.xpath(
                '//*[local-name()="ResultGet"]/*[local-name()="%s"]/text()' % tag
            ) or tree.xpath('//*[local-name()="%s"]/text()' % tag)
            return values[0].strip() if values else ""

        cae = get("CodAutorizacion")
        importe = float(get("ImpTotal") or 0)
        doc_nro = digits(get("DocNro")) or "0"
        doc_local = digits(self.doc_nro) or "0"
        if (
            not cae
            or abs(importe - self.importe_total) >= 0.01
            or int(doc_nro) != int(doc_local)
        ):
            self.write(
                {
                    "numero_intentado": 0,
                    "state": "error",
                    "error_transporte": False,
                    "error_message": _(
                        "El número %(numero)s figura en ARCA con otros datos "
                        "(importe %(importe).2f, documento %(doc)s): revisar manualmente.",
                        numero=numero,
                        importe=importe,
                        doc=doc_nro,
                    ),
                    "response_xml": client.last_response_xml,
                }
            )
            return "inconsistente"
        self.write(
            {
                "numero": numero,
                "cae": cae,
                "cae_vencimiento": self._arca_parse_date(get("FchVto")),
                "state": "autorizado",
                "error_message": False,
                "error_transporte": False,
                "response_xml": client.last_response_xml,
            }
        )
        return "recuperado"

    def _autorizar_simulado(self, commit):
        rec = self
        last = self.search(
            [
                ("emisor_id", "=", rec.emisor_id.id),
                ("tipo_comprobante", "=", rec.tipo_comprobante),
                ("punto_venta", "=", rec.punto_venta),
                ("state", "=", "autorizado"),
            ],
            order="numero desc",
            limit=1,
        ).numero
        rec.write(
            {
                "numero": last + 1,
                "intentos": rec.intentos + 1,
                "cae": "%014d" % random.randrange(10**13, 10**14),
                "cae_vencimiento": rec.fecha + timedelta(days=10),
                "state": "autorizado",
                "error_message": False,
                "error_transporte": False,
            }
        )
        commit()
        return True

    def _arca_letra(self):
        return LETRAS.get(self.tipo_comprobante, "")

    def _arca_receipt_values(self):
        """Non-secret data the POS receipt needs."""
        self.ensure_one()
        emisor = self.emisor_id
        condiciones = dict(emisor._fields["condicion_iva"].selection)
        receptores = dict(self._fields["condicion_iva_receptor"].selection)
        doc_tipos = dict(self._fields["doc_tipo"].selection)
        return {
            "order_id": self.pos_order_id.id or self.sale_order_id.id,
            "comprobante_id": self.id,
            "state": self.state,
            "error_message": self.error_message or False,
            "simulado": emisor.ambiente == "simulado",
            "emisor": {
                "name": emisor.name,
                "razon_social": emisor.razon_social or emisor.name,
                "cuit": emisor.cuit,
                "condicion_iva": condiciones.get(emisor.condicion_iva),
                "ingresos_brutos": emisor.ingresos_brutos or False,
                "inicio_actividades": (
                    emisor.inicio_actividades.strftime("%d/%m/%Y")
                    if emisor.inicio_actividades
                    else False
                ),
                "domicilio": emisor.domicilio_comercial or False,
            },
            "tipo": dict(self._fields["tipo_comprobante"].selection).get(
                self.tipo_comprobante
            ),
            "tipo_codigo": int(self.tipo_comprobante),
            "letra": self._arca_letra(),
            "numero": (
                "%05d-%08d" % (self.punto_venta, self.numero) if self.numero else False
            ),
            "fecha": self.fecha.strftime("%d/%m/%Y") if self.fecha else False,
            "receptor": {
                "nombre": self.partner_id.name or _("Consumidor final"),
                "doc_tipo": doc_tipos.get(self.doc_tipo) if self.doc_tipo != "99" else False,
                "doc_nro": self.doc_nro if self.doc_tipo != "99" else False,
                "condicion_iva": receptores.get(self.condicion_iva_receptor),
            },
            "discrimina_iva": self.tipo_comprobante not in COMPROBANTES_C,
            "importe_total": self.importe_total,
            "importe_neto": self.importe_neto,
            "importe_iva": self.importe_iva,
            "iva": [
                {
                    "alicuota": dict(line._fields["alicuota_code"].selection).get(
                        line.alicuota_code
                    ),
                    "base": line.base,
                    "importe": line.importe,
                }
                for line in self.iva_line_ids
            ],
            "cae": self.cae or False,
            "cae_vencimiento": (
                self.cae_vencimiento.strftime("%d/%m/%Y") if self.cae_vencimiento else False
            ),
            "qr_url": self.qr_url or False,
            "qr_image": (
                "data:image/png;base64,%s" % self.qr_image.decode()
                if self.qr_image
                else False
            ),
        }

    def action_autorizar(self):
        for rec in self:
            if rec.state not in ("borrador", "error", "en_cola"):
                raise UserError(
                    _("Solo se autorizan comprobantes en borrador, cola o error.")
                )
            rec._autorizar()
        return True

    def action_reintentar(self):
        self.write(
            {
                "intentos": 0,
                "error_transporte": False,
                "error_message": False,
                "state": "en_cola",
            }
        )
        return self.action_autorizar()

    def action_imprimir(self):
        return self.env.ref("arca_facturacion.action_report_comprobante").report_action(
            self
        )

    def unlink(self):
        if any(r.state == "autorizado" for r in self):
            raise UserError(_("No se puede eliminar un comprobante autorizado."))
        return super().unlink()

    def write(self, vals):
        if any(r.state == "autorizado" for r in self) and set(vals) - {
            "message_follower_ids"
        }:
            raise UserError(_("No se puede modificar un comprobante autorizado."))
        return super().write(vals)

    @api.model
    def _cron_autorizar(self):
        records = self.search(
            [
                "|",
                ("state", "=", "en_cola"),
                "&",
                ("state", "=", "error"),
                ("error_transporte", "=", True),
                ("intentos", "<", 3),
            ],
            limit=50,
            order="id",
        )
        for rec in records:
            rec._autorizar(wait=30)


class ArcaComprobanteIva(models.Model):
    _name = "arca.comprobante.iva"
    _description = "IVA de comprobante"
    comprobante_id = fields.Many2one(
        "arca.comprobante", required=True, ondelete="cascade"
    )
    alicuota_code = fields.Selection(IVA_CODES, required=True, string="Alícuota")
    base = fields.Monetary(currency_field="currency_id", string="Base")
    importe = fields.Monetary(currency_field="currency_id", string="Importe")
    currency_id = fields.Many2one(related="comprobante_id.currency_id")


class ArcaComprobanteLine(models.Model):
    _name = "arca.comprobante.line"
    _description = "Línea de comprobante"
    _order = "id"
    comprobante_id = fields.Many2one(
        "arca.comprobante", required=True, ondelete="cascade"
    )
    product_id = fields.Many2one("product.product", string="Producto")
    descripcion = fields.Char(required=True, string="Descripción")
    cantidad = fields.Float(string="Cantidad")
    precio_unitario = fields.Monetary(currency_field="currency_id", string="Precio unitario")
    subtotal = fields.Monetary(currency_field="currency_id", string="Subtotal")
    alicuota_code = fields.Selection(IVA_CODES, string="Alícuota")
    neto = fields.Monetary(currency_field="currency_id", string="Neto")
    iva = fields.Monetary(currency_field="currency_id", string="IVA")
    currency_id = fields.Many2one(related="comprobante_id.currency_id")
