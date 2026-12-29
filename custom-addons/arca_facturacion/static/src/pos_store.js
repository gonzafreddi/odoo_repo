import { PosStore } from "@point_of_sale/app/services/pos_store";
import { patch } from "@web/core/utils/patch";
import { arcaWithTimeout } from "./arca_utils";

patch(PosStore.prototype, {
    /** Reprints (ticket screen) load the comprobante data before printing. */
    async printReceipt({ order = this.getOrder() } = {}) {
        await this.arcaEnsureReceiptData(order);
        return await super.printReceipt(...arguments);
    },

    async arcaEnsureReceiptData(order) {
        if (!order || !this.config.arca_emisor_ids?.length) {
            return;
        }
        const receipt = order.uiState?.arcaReceipt;
        if (receipt && receipt.state === "autorizado") {
            return;
        }
        if (!order.isSynced || typeof order.id !== "number") {
            return;
        }
        if (!order.arca_emisor_id && !order.isRefund) {
            return;
        }
        try {
            const result = await arcaWithTimeout(
                this.data.call("pos.order", "arca_receipt_data", [[order.id]]),
                8000
            );
            if (result?.[0]) {
                order.uiState.arcaReceipt = result[0];
            }
        } catch {
            // Keep whatever we had: printing must go on.
        }
    },
});
