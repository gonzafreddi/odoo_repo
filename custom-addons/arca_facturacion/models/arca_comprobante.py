import base64
import json
import random
from datetime import date, timedelta
from io import BytesIO

import qrcode
from odoo import api, fields, models, _
from odoo.exceptions import UserError, ValidationError
from odoo.tools import float_round
from .arca_constants import IVA_CODES, RECEPTOR, TIPOS, RATE, digits, valid_cuit
from ..services.arca_client import ArcaClient, ArcaTransportError, ArcaRejection


class ArcaComprobante(models.Model):
    _name = "arca.comprobante"
    _description = "Comprobante fiscal ARCA"
    _order = "fecha desc, id desc"
    _check_company_auto = True
    name = fields.Char(compute="_compute_name", store=True)
    emisor_id = fields.Many2one(
        "arca.emisor", required=True, check_company=True, ondelete="restrict"
    )
    company_id = fields.Many2one(
        related="emisor_id.company_id", store=True, readonly=True
    )
    origen = fields.Selection(
        [("pos", "Punto de venta"), ("web", "Venta web / pedido")],
        required=True,
        default="pos",
    )
    pos_order_id = fields.Many2one("pos.order", ondelete="restrict")
    sale_order_id = fields.Many2one("sale.order", ondelete="restrict")
    tipo_comprobante = fields.Selection(TIPOS, required=True)
    punto_venta = fields.Integer(required=True)
    numero = fields.Integer(default=0)
    fecha = fields.Date(
        required=True, default=lambda self: self.env["arca.comprobante"]._arca_today()
    )
    concepto = fields.Selection(
        [("1", "Productos"), ("2", "Servicios"), ("3", "Productos y servicios")],
        default="1",
        required=True,
    )
    partner_id = fields.Many2one("res.partner")
    doc_tipo = fields.Selection(
        [("80", "CUIT"), ("86", "CUIL"), ("96", "DNI"), ("99", "Sin identificar")],
        default="99",
    )
    doc_nro = fields.Char()
    condicion_iva_receptor = fields.Selection(RECEPTOR, default="5")
    currency_id = fields.Many2one(
        "res.currency", required=True, default=lambda s: s.env.company.currency_id
    )
    importe_total = fields.Monetary(currency_field="currency_id")
    importe_neto = fields.Monetary(currency_field="currency_id")
    importe_iva = fields.Monetary(currency_field="currency_id")
    importe_no_gravado = fields.Monetary(currency_field="currency_id")
    importe_exento = fields.Monetary(currency_field="currency_id")
    iva_line_ids = fields.One2many("arca.comprobante.iva", "comprobante_id")
    comprobante_asociado_id = fields.Many2one("arca.comprobante", ondelete="restrict")
    cae = fields.Char()
    cae_vencimiento = fields.Date()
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
        index=True,
    )
    error_message = fields.Text()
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

    @api.depends("tipo_comprobante", "punto_venta", "numero")
    def _compute_name(self):
        for r in self:
            r.name = "%s %05d-%08d" % (
                {
                    "1": "FA",
                    "3": "NCA",
                    "6": "FB",
                    "8": "NCB",
                    "11": "FC",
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
            if unsupported:
                validation_error = _(
                    "La alícuota de IVA %(rate)s%% no está soportada.",
                    rate=unsupported[0].amount,
                )
                continue
            tax = percent_taxes[:1]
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
        from lxml import etree

        ns = "http://ar.gov.afip.dif.FEV1/"
        q = lambda name: "{%s}%s" % (ns, name)
        r = self
        req = etree.Element(q("FeCAEReq"))
        head = etree.SubElement(req, q("FeCabReq"))
        etree.SubElement(head, q("CantReg")).text = "1"
        etree.SubElement(head, q("PtoVta")).text = str(r.punto_venta)
        etree.SubElement(head, q("CbteTipo")).text = r.tipo_comprobante
        dets = etree.SubElement(req, q("FeDetReq"))
        det = etree.SubElement(dets, q("FECAEDetRequest"))
        values = [
            ("Concepto", r.concepto),
            ("DocTipo", r.doc_tipo),
            ("DocNro", r.doc_nro or "0"),
            ("CbteDesde", numero),
            ("CbteHasta", numero),
            ("CbteFch", r.fecha.strftime("%Y%m%d")),
            ("ImpTotal", r.importe_total),
            ("ImpTotConc", r.importe_no_gravado),
            ("ImpNeto", r.importe_neto),
            ("ImpOpEx", r.importe_exento),
            ("ImpIVA", r.importe_iva),
            ("ImpTrib", 0),
            ("MonId", "PES"),
            ("MonCotiz", 1),
            ("CondicionIVAReceptorId", r.condicion_iva_receptor),
        ]
        for name, val in values:
            text = (
                ("%.2f" % val)
                if name.startswith("Imp") or name in ("MonCotiz",)
                else str(val)
            )
            etree.SubElement(det, q(name)).text = text
        if r.iva_line_ids and r.tipo_comprobante not in ("11", "12", "13"):
            iva = etree.SubElement(det, q("Iva"))
            for line in r.iva_line_ids:
                row = etree.SubElement(iva, q("AlicIva"))
                etree.SubElement(row, q("Id")).text = line.alicuota_code
                etree.SubElement(row, q("BaseImp")).text = "%.2f" % line.base
                etree.SubElement(row, q("Importe")).text = "%.2f" % line.importe
        if r.comprobante_asociado_id:
            assoc = etree.SubElement(det, q("CbtesAsoc"))
            row = etree.SubElement(assoc, q("CbteAsoc"))
            a = r.comprobante_asociado_id
            for k, v in [
                ("Tipo", a.tipo_comprobante),
                ("PtoVta", a.punto_venta),
                ("Nro", a.numero),
                ("Cuit", a.emisor_id.cuit),
                ("CbteFch", a.fecha.strftime("%Y%m%d")),
            ]:
                etree.SubElement(row, q(k)).text = str(v)
        return req

    def _autorizar(self):
        self.ensure_one()
        from lxml import etree

        if self.state == "autorizado":
            return True
        # Independent cursor preserves a granted CAE even when the caller's transaction rolls back.
        with self.env.registry.cursor() as cr:
            env = self.env(cr=cr)
            rec = env["arca.comprobante"].browse(self.id)
            if not rec.exists():
                # A fresh cursor cannot see uncommitted caller rows. Production stays queued
                # for cron after commit; only simulation can safely authorize inline.
                if self.emisor_id.ambiente == "simulado":
                    return self._autorizar_in_current_transaction()
                return False
            em = rec.emisor_id
            cr.execute("SELECT id FROM arca_emisor WHERE id=%s FOR UPDATE", (em.id,))
            rec.write({"intentos": rec.intentos + 1})
            client = None
            try:
                if em.ambiente == "simulado":
                    last = (
                        env["arca.comprobante"]
                        .search(
                            [
                                ("emisor_id", "=", em.id),
                                ("tipo_comprobante", "=", rec.tipo_comprobante),
                                ("punto_venta", "=", rec.punto_venta),
                                ("state", "=", "autorizado"),
                            ],
                            order="numero desc",
                            limit=1,
                        )
                        .numero
                    )
                    n = last + 1
                    rec.write(
                        {
                            "numero": n,
                            "cae": "%014d" % random.randrange(10**13, 10**14),
                            "cae_vencimiento": rec.fecha + timedelta(days=10),
                            "state": "autorizado",
                            "error_message": False,
                        }
                    )
                    cr.commit()
                    return True
                client = em._arca_client()
                if rec.numero_intentado:
                    try:
                        recovered = client.consultar(
                            rec.punto_venta,
                            int(rec.tipo_comprobante),
                            rec.numero_intentado,
                        )
                    except ArcaRejection as consult_error:
                        if (
                            "no existe" not in str(consult_error).lower()
                            and "inexistente" not in str(consult_error).lower()
                        ):
                            raise
                        recovered = False
                    detail = (
                        recovered.xpath('//*[local-name()="FECompConsultarResult"]')
                        if recovered is not False
                        else []
                    )
                    if detail:
                        result = detail[0]
                        get = lambda key: result.xpath(
                            './/*[local-name()="%s"]/text()' % key
                        )
                        issue_date = (get("CbteFch") or [""])[0]
                        amount = (get("ImpTotal") or [""])[0]
                        doc_nro = (get("DocNro") or [""])[0]
                        cae = (get("CodAut") or [""])[0]
                        if (
                            issue_date == rec.fecha.strftime("%Y%m%d")
                            and abs(float(amount or 0) - rec.importe_total) < 0.005
                            and str(doc_nro) == str(rec.doc_nro or "0")
                            and cae
                        ):
                            expiry = (get("FchVto") or [""])[0]
                            rec.write(
                                {
                                    "numero": rec.numero_intentado,
                                    "cae": cae,
                                    "cae_vencimiento": (
                                        date(
                                            int(expiry[:4]),
                                            int(expiry[4:6]),
                                            int(expiry[6:8]),
                                        )
                                        if expiry
                                        else False
                                    ),
                                    "state": "autorizado",
                                    "error_transporte": False,
                                    "error_message": False,
                                    "response_xml": client.last_response_xml,
                                }
                            )
                            cr.commit()
                            return True
                n = client.ultimo(rec.punto_venta, int(rec.tipo_comprobante)) + 1
                rec.write({"numero_intentado": n})
                request_payload = rec._wsfe_request(n)
                request_xml = etree.tostring(
                    request_payload, encoding="unicode", pretty_print=True
                )
                rec.write({"request_xml": request_xml})
                cr.commit()
                tree = client.solicitar(request_payload)
                rec.write(
                    {
                        "request_xml": client.last_request_xml,
                        "response_xml": client.last_response_xml,
                    }
                )
                result = tree.xpath('//*[local-name()="Resultado"]/text()')
                cae = tree.xpath('//*[local-name()="CAE"]/text()')
                exp = tree.xpath('//*[local-name()="CAEFchVto"]/text()')
                xml = client.last_response_xml
                if result and result[0] == "A" and cae:
                    rec.write(
                        {
                            "numero": n,
                            "cae": cae[0],
                            "cae_vencimiento": (
                                date(
                                    int(exp[0][:4]), int(exp[0][4:6]), int(exp[0][6:8])
                                )
                                if exp
                                else False
                            ),
                            "state": "autorizado",
                            "response_xml": xml,
                            "error_message": False,
                        }
                    )
                elif result and result[0] == "P":
                    obs = tree.xpath(
                        '//*[local-name()="Observaciones"]/*[local-name()="Obs"]'
                    )
                    rec.write(
                        {
                            "numero": n,
                            "state": "error",
                            "error_message": "; ".join(
                                ": ".join(
                                    (
                                        x.xpath('./*[local-name()="Code"]/text()')
                                        or [""]
                                    )[0:1]
                                    + (
                                        x.xpath('./*[local-name()="Msg"]/text()')
                                        or [""]
                                    )
                                )
                                for x in obs
                            )
                            or "ARCA devolvió autorización parcial.",
                            "response_xml": xml,
                        }
                    )
                else:
                    errs = tree.xpath('//*[local-name()="Msg"]/text()')
                    rec.write(
                        {
                            "numero": n,
                            "state": "error",
                            "error_message": "; ".join(errs)
                            or "ARCA rechazó el comprobante",
                            "response_xml": xml,
                        }
                    )
                cr.commit()
                return rec.state == "autorizado"
            except ArcaTransportError as exc:
                rec.write(
                    {
                        "state": "error",
                        "error_transporte": True,
                        "error_message": str(exc),
                        "request_xml": getattr(
                            client, "last_request_xml", rec.request_xml
                        ),
                        "response_xml": getattr(client, "last_response_xml", ""),
                    }
                )
                cr.commit()
                return False
            except Exception as exc:
                cr.rollback()
                import logging

                logging.getLogger(__name__).exception(
                    "Error al autorizar comprobante ARCA %s", self.id
                )
                with self.env.registry.cursor() as error_cr:
                    error_rec = self.env(cr=error_cr)["arca.comprobante"].browse(
                        self.id
                    )
                    if error_rec.exists():
                        error_rec.write(
                            {
                                "state": "error",
                                "error_transporte": False,
                                "error_message": str(exc),
                                "request_xml": getattr(
                                    client, "last_request_xml", error_rec.request_xml
                                ),
                                "response_xml": getattr(
                                    client, "last_response_xml", error_rec.response_xml
                                ),
                            }
                        )
                    error_cr.commit()
                return False

    def _autorizar_in_current_transaction(self):
        self.ensure_one()
        em = self.emisor_id
        if em.ambiente == "simulado":
            last = self.search(
                [
                    ("emisor_id", "=", em.id),
                    ("tipo_comprobante", "=", self.tipo_comprobante),
                    ("punto_venta", "=", self.punto_venta),
                    ("state", "=", "autorizado"),
                ],
                order="numero desc",
                limit=1,
            ).numero
            self.write(
                {
                    "numero": last + 1,
                    "cae": "%014d" % random.randrange(10**13, 10**14),
                    "cae_vencimiento": self.fecha + timedelta(days=10),
                    "state": "autorizado",
                    "error_message": False,
                }
            )
            return True
        return False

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
            rec._autorizar()


class ArcaComprobanteIva(models.Model):
    _name = "arca.comprobante.iva"
    _description = "IVA de comprobante"
    comprobante_id = fields.Many2one(
        "arca.comprobante", required=True, ondelete="cascade"
    )
    alicuota_code = fields.Selection(IVA_CODES, required=True)
    base = fields.Monetary(currency_field="currency_id")
    importe = fields.Monetary(currency_field="currency_id")
    currency_id = fields.Many2one(related="comprobante_id.currency_id")


class ArcaComprobanteLine(models.Model):
    _name = "arca.comprobante.line"
    _description = "Línea de comprobante"
    _order = "id"
    comprobante_id = fields.Many2one(
        "arca.comprobante", required=True, ondelete="cascade"
    )
    product_id = fields.Many2one("product.product")
    descripcion = fields.Char(required=True)
    cantidad = fields.Float()
    precio_unitario = fields.Monetary(currency_field="currency_id")
    subtotal = fields.Monetary(currency_field="currency_id")
    alicuota_code = fields.Selection(IVA_CODES)
    neto = fields.Monetary(currency_field="currency_id")
    iva = fields.Monetary(currency_field="currency_id")
    currency_id = fields.Many2one(related="comprobante_id.currency_id")
