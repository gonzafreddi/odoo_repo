import { _t } from "@web/core/l10n/translation";

export function arcaDigits(value) {
    return String(value || "").replace(/\D/g, "");
}

export function arcaShortCuit(cuit) {
    const d = arcaDigits(cuit);
    return d.length === 11 ? `${d.slice(0, 2)}-${d.slice(2, 10)}-${d.slice(10)}` : d;
}

/**
 * Return a message when the order cannot be invoiced with ``emisor`` as is,
 * mirroring the server rules (arca.comprobante._prepare_values).
 */
export function arcaIdentificationProblem(order, emisor, config) {
    if (!emisor) {
        return false;
    }
    const partner = order.getPartner();
    const doc = arcaDigits(partner?.vat);
    const docTipo = partner?.arca_doc_tipo;
    const identified = Boolean(doc && docTipo && docTipo !== "99");
    if (
        emisor.condicion_iva === "responsable_inscripto" &&
        partner?.arca_condicion_iva === "1" &&
        (docTipo !== "80" || doc.length !== 11)
    ) {
        return _t("Factura A: el cliente Responsable Inscripto necesita un CUIT válido.");
    }
    const threshold = emisor.monto_identificacion_cf || config.arca_monto_identificacion_cf || 0;
    const total = Math.abs(order.getTotalWithTax());
    if (threshold > 0 && total >= threshold && !identified) {
        return _t(
            "El importe supera el tope para consumidor final: hay que identificar al cliente (DNI o CUIT)."
        );
    }
    return false;
}

export function arcaWithTimeout(promise, ms) {
    return Promise.race([
        promise,
        new Promise((_resolve, reject) =>
            setTimeout(() => reject(new Error("ARCA timeout")), ms)
        ),
    ]);
}
