import { OrderReceipt } from "@point_of_sale/app/screens/receipt_screen/receipt/order_receipt";
import { qrCodeSrc } from "@point_of_sale/utils";
import { patch } from "@web/core/utils/patch";

patch(OrderReceipt.prototype, {
    get arca() {
        const data = this.order.uiState?.arcaReceipt;
        return data && data.state !== "no_facturar" ? data : false;
    },

    get arcaQr() {
        const arca = this.arca;
        if (!arca || arca.state !== "autorizado") {
            return false;
        }
        return arca.qr_image || (arca.qr_url && qrCodeSrc(arca.qr_url, { size: 180 }));
    },
});
