import { PaymentScreen } from "@point_of_sale/app/screens/payment_screen/payment_screen";
import { patch } from "@web/core/utils/patch";
import { arcaShortCuit } from "./arca_utils";

patch(PaymentScreen.prototype, {
    onMounted() {
        super.onMounted(...arguments);
        this.arcaApplyDefault();
    },

    get arcaEmisores() {
        return this.pos.config.arca_emisor_ids || [];
    },

    /** Default emisor once per order (new orders only get it here). */
    arcaApplyDefault() {
        const order = this.currentOrder;
        if (!order || !this.arcaEmisores.length || order.uiState.arcaDefaultApplied) {
            return;
        }
        order.uiState.arcaDefaultApplied = true;
        if (order.isRefund) {
            // The server decides: credit note only if the original was invoiced.
            order.update({ arca_emisor_id: false });
            return;
        }
        if (!order.arca_emisor_id) {
            const fallback = this.pos.config.arca_permitir_sin_factura
                ? false
                : this.arcaEmisores[0];
            order.update({
                arca_emisor_id: this.pos.config.arca_emisor_default_id || fallback,
            });
        }
    },

    arcaSelect(emisor) {
        this.currentOrder.update({ arca_emisor_id: emisor || false });
    },

    arcaIsSelected(emisor) {
        const current = this.currentOrder.arca_emisor_id;
        return emisor ? current?.id === emisor.id : !current;
    },

    arcaCuit(emisor) {
        return arcaShortCuit(emisor.cuit);
    },
});
