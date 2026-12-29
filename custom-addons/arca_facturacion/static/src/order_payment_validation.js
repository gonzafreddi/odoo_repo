import OrderPaymentValidation from "@point_of_sale/app/utils/order_payment_validation";
import { ConfirmationDialog } from "@web/core/confirmation_dialog/confirmation_dialog";
import { _t } from "@web/core/l10n/translation";
import { patch } from "@web/core/utils/patch";
import { arcaIdentificationProblem, arcaWithTimeout } from "./arca_utils";

const ARCA_RPC_TIMEOUT = 12000;

patch(OrderPaymentValidation.prototype, {
    async askBeforeValidation() {
        const result = await super.askBeforeValidation(...arguments);
        if (result === false) {
            return false;
        }
        return await this.arcaCheckIdentification();
    },

    /**
     * Before validating, make sure the order can be invoiced with the chosen
     * emisor; otherwise let the cashier pick a customer, sell without invoice
     * or go back.
     */
    async arcaCheckIdentification() {
        const order = this.order;
        const emisor = order.arca_emisor_id;
        if (!emisor || order.isRefund) {
            return true;
        }
        const problem = arcaIdentificationProblem(order, emisor, this.pos.config);
        if (!problem) {
            return true;
        }
        const allowWithout = this.pos.config.arca_permitir_sin_factura;
        const choice = await new Promise((resolve) => {
            this.pos.dialog.add(
                ConfirmationDialog,
                {
                    title: _t("Identificar al cliente"),
                    body: problem,
                    confirmLabel: _t("Elegir cliente"),
                    confirm: () => resolve("partner"),
                    cancelLabel: allowWithout ? _t("Continuar sin factura") : _t("Cancelar"),
                    cancel: () => resolve(allowWithout ? "without" : "cancel"),
                },
                { onClose: () => resolve("cancel") }
            );
        });
        if (choice === "partner") {
            await this.pos.selectPartner();
            return await this.arcaCheckIdentification();
        }
        if (choice === "without") {
            order.update({ arca_emisor_id: false });
            return true;
        }
        return false;
    },

    async afterOrderValidation() {
        await this.arcaFetchReceipt();
        return await super.afterOrderValidation(...arguments);
    },

    /** Ask the server for the CAE; never blocks finishing the sale. */
    async arcaFetchReceipt() {
        const order = this.order;
        if (!this.pos.config.arca_emisor_ids?.length) {
            return;
        }
        if (!order.arca_emisor_id && !order.isRefund) {
            return;
        }
        if (!order.isSynced || typeof order.id !== "number") {
            order.uiState.arcaReceipt = order.arca_emisor_id ? { state: "pendiente" } : false;
            return;
        }
        try {
            const result = await arcaWithTimeout(
                this.pos.data.call("pos.order", "arca_autorizar_desde_pos", [[order.id]]),
                ARCA_RPC_TIMEOUT
            );
            order.uiState.arcaReceipt = result?.[0] || { state: "pendiente" };
        } catch {
            order.uiState.arcaReceipt = { state: "pendiente" };
        }
    },
});
