"""Bring into Odoo the comprobantes ARCA has and Odoo does not."""

import logging
import time

import psycopg2

from odoo import api, fields, models, _
from odoo.exceptions import UserError
from odoo.tools import mute_logger

from ..services.arca_client import ArcaRejection, ArcaTransportError
from .arca_constants import RECEPTOR, TIPOS
from .arca_comprobante import ARCA_LOCK_NAMESPACE

_logger = logging.getLogger(__name__)

SYNC_SECONDS = 40
COMMIT_EVERY = 20


class ArcaEmisor(models.Model):
    _inherit = "arca.emisor"

    arca_sync_fecha = fields.Datetime(
        "Última sincronización con ARCA", readonly=True, copy=False
    )

    def _arca_puntos_venta(self, client):
        """Own point of sale plus the CUIT's other web-service ones."""
        self.ensure_one()
        numbers = {self.punto_venta}
        try:
            tree = client.call("FEParamGetPtosVenta")
            numbers |= {
                int(nro)
                for nro in tree.xpath(
                    '//*[local-name()="PtoVenta"]/*[local-name()="Nro"]/text()'
                )
            }
        except ArcaRejection as exc:
            # 602 "Sin Resultados": normal in homologación.
            if not str(exc).startswith("602"):
                raise
        others = self.with_context(active_test=False).search(
            [("cuit", "=", self.cuit), ("id", "!=", self.id), ("ambiente", "=", self.ambiente)]
        )
        return sorted(numbers - set(others.mapped("punto_venta")))

    def _arca_faltantes(self, cr, client, punto_venta, tipo):
        """Numbers authorized by ARCA that no local record has or is resolving.

        The numbering lock is held only while comparing, so any number issued
        by Odoo up to ``ultimo`` is already committed and visible.
        """
        Comprobante = self.env["arca.comprobante"]
        key = Comprobante._arca_lock_key_for(self.id, tipo)
        if not Comprobante._arca_acquire_lock(cr, key, 10):
            raise ArcaTransportError(_("Hay una facturación en curso; intente de nuevo."))
        try:
            cr.commit()  # new snapshot after taking the lock
            ultimo = client.ultimo(punto_venta, int(tipo))
            if not ultimo:
                return []
            cr.execute(
                """
                SELECT numero FROM arca_comprobante
                 WHERE emisor_id = %s AND punto_venta = %s AND tipo_comprobante = %s
                   AND numero > 0
                 UNION
                SELECT numero_intentado FROM arca_comprobante
                 WHERE emisor_id = %s AND punto_venta = %s AND tipo_comprobante = %s
                   AND numero_intentado > 0
                """,
                (self.id, punto_venta, tipo) * 2,
            )
            known = {row[0] for row in cr.fetchall()}
            return [n for n in range(ultimo, 0, -1) if n not in known]
        finally:
            cr.execute("SELECT pg_advisory_unlock(%s, %s)", (ARCA_LOCK_NAMESPACE, key))

    def _arca_vals_consulta(self, tree, punto_venta, tipo, numero):
        """Translate FECompConsultar's ResultGet to comprobante values."""

        def get(tag):
            found = tree.xpath(
                '//*[local-name()="ResultGet"]/*[local-name()="%s"]/text()' % tag
            )
            return found[0].strip() if found else ""

        Comprobante = self.env["arca.comprobante"]
        rate = float(get("MonCotiz") or 1) if get("MonId") not in ("", "PES") else 1

        def amount(tag):
            return round(float(get(tag) or 0) * rate, 2)

        def choice(field, value):
            return value if value in dict(Comprobante._fields[field].selection) else False

        return {
            "emisor_id": self.id,
            "origen": "arca",
            "state": "autorizado",
            "punto_venta": punto_venta,
            "tipo_comprobante": tipo,
            "numero": numero,
            "fecha": Comprobante._arca_parse_date(get("CbteFch")),
            "concepto": choice("concepto", get("Concepto")) or "1",
            "doc_tipo": choice("doc_tipo", get("DocTipo")),
            "doc_nro": get("DocNro"),
            "condicion_iva_receptor": (
                get("CondicionIVAReceptorId")
                if get("CondicionIVAReceptorId") in dict(RECEPTOR)
                else False
            ),
            "importe_total": amount("ImpTotal"),
            "importe_neto": amount("ImpNeto"),
            "importe_iva": amount("ImpIVA"),
            "importe_no_gravado": amount("ImpTotConc"),
            "importe_exento": amount("ImpOpEx"),
            "cae": get("CodAutorizacion"),
            "cae_vencimiento": Comprobante._arca_parse_date(get("FchVto")),
        }

    def _arca_sincronizar(self, seconds=SYNC_SECONDS):
        """Import missing comprobantes, newest first, within a time budget.

        Uses its own cursor and commits as it goes, so an interruption keeps
        what was imported and the next run continues. Returns
        (imported, pending, errors).
        """
        self.ensure_one()
        deadline = time.monotonic() + seconds
        imported = pending = 0
        errors = []
        with self.env.registry.cursor() as cr:
            emisor = self.with_env(self.env(cr=cr, su=True))
            client = emisor._arca_client(timeout=20)
            Comprobante = emisor.env["arca.comprobante"]
            for punto_venta in emisor._arca_puntos_venta(client):
                for tipo, _label in TIPOS:
                    try:
                        missing = emisor._arca_faltantes(cr, client, punto_venta, tipo)
                    except ArcaRejection as exc:
                        errors.append("%05d/%s: %s" % (punto_venta, tipo, exc))
                        continue
                    for index, numero in enumerate(missing):
                        if time.monotonic() > deadline:
                            pending += len(missing) - index
                            break
                        try:
                            tree = client.consultar(punto_venta, int(tipo), numero)
                            vals = emisor._arca_vals_consulta(
                                tree, punto_venta, tipo, numero
                            )
                            with mute_logger("odoo.sql_db"), cr.savepoint():
                                Comprobante.create(vals)
                            imported += 1
                        except ArcaRejection as exc:
                            errors.append(
                                "%05d-%08d: %s" % (punto_venta, numero, exc)
                            )
                        except psycopg2.errors.UniqueViolation:
                            pass  # another run imported it meanwhile
                        if index % COMMIT_EVERY == COMMIT_EVERY - 1:
                            cr.commit()
                    cr.commit()
            emisor.arca_sync_fecha = fields.Datetime.now()
        return imported, pending, errors

    def action_sincronizar_arca(self):
        """Button and menu. Without records: every connected emisor."""
        emisores = (self or self.search([])).filtered(
            lambda e: e.ambiente != "simulado" and e.sudo().certificado
        )
        if not emisores:
            raise UserError(_("No hay emisores conectados con ARCA."))
        messages = []
        ok = True
        remaining = False
        for emisor in emisores:
            try:
                imported, pending, errors = emisor._arca_sincronizar(
                    SYNC_SECONDS / len(emisores)
                )
            except (ArcaRejection, ArcaTransportError) as exc:
                messages.append("%s: %s" % (emisor.name, exc))
                ok = False
                continue
            text = _("%(name)s: %(count)s comprobantes nuevos.", name=emisor.name, count=imported)
            if pending:
                remaining = True
                text += _(" Faltan %s: se siguen trayendo solos.", pending)
            if errors:
                ok = False
                text += _(" Con errores: %s", "; ".join(errors[:3]))
            messages.append(text)
        if remaining:
            self.env.ref(
                "arca_facturacion.ir_cron_sincronizar_comprobantes"
            ).sudo()._trigger()
        self.env.invalidate_all()
        action = self.env["arca.comprobante"]._notify(" ".join(messages))
        action["params"].update(
            type="success" if ok else "warning",
            sticky=not ok,
            next={"type": "ir.actions.client", "tag": "soft_reload"},
        )
        return action

    @api.model
    def _cron_sincronizar(self):
        again = False
        for emisor in self.search([("ambiente", "!=", "simulado")]):
            if not emisor.sudo().certificado:
                continue
            try:
                imported, pending, errors = emisor._arca_sincronizar()
                if errors:
                    _logger.warning("ARCA sync %s: %s", emisor.name, "; ".join(errors[:5]))
                again = again or bool(pending and imported)
            except (ArcaRejection, ArcaTransportError) as exc:
                _logger.warning("ARCA sync %s: %s", emisor.name, exc)
        if again:
            self.env.ref(
                "arca_facturacion.ir_cron_sincronizar_comprobantes"
            )._trigger()
