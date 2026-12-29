import * as ProductScreen from "@point_of_sale/../tests/pos/tours/utils/product_screen_util";
import * as ReceiptScreen from "@point_of_sale/../tests/pos/tours/utils/receipt_screen_util";
import * as PaymentScreen from "@point_of_sale/../tests/pos/tours/utils/payment_screen_util";
import * as Chrome from "@point_of_sale/../tests/pos/tours/utils/chrome_util";
import * as Dialog from "@point_of_sale/../tests/generic_helpers/dialog_util";
import { registry } from "@web/core/registry";

function check(trigger, content) {
    return { content, trigger };
}

registry.category("web_tour.tours").add("ArcaPosTour", {
    steps: () =>
        [
            Chrome.startPoS(),
            Dialog.confirm("Open Register"),
            // 1. Factura C with the "Local" emisor.
            ProductScreen.addOrderline("Letter Tray", "1"),
            ProductScreen.clickPayButton(),
            check(".arca-selector .arca-emisor-button:contains('Local')", "emisor button"),
            check(".arca-selector .arca-sin-factura.active", "default is sin factura"),
            {
                content: "select emisor Local",
                trigger: ".arca-emisor-button:contains('Local')",
                run: "click",
            },
            check(".arca-emisor-button.active:contains('Local')", "emisor selected"),
            PaymentScreen.clickPaymentMethod("Cash"),
            PaymentScreen.clickValidate(),
            ReceiptScreen.receiptIsThere(),
            check(".pos-receipt .arca-numero:contains('Factura C')", "factura C on receipt"),
            check(".pos-receipt .arca-cae:contains('CAE')", "CAE on receipt"),
            check(".pos-receipt .arca-simulado", "simulated warning"),
            check(".pos-receipt img.arca-qr", "QR on receipt"),
            ReceiptScreen.clickNextOrder(),
            // 2. Sin factura.
            ProductScreen.addOrderline("Letter Tray", "1"),
            ProductScreen.clickPayButton(),
            check(".arca-selector .arca-sin-factura.active", "sin factura again by default"),
            PaymentScreen.clickPaymentMethod("Cash"),
            PaymentScreen.clickValidate(),
            ReceiptScreen.receiptIsThere(),
            check(".pos-receipt:not(:has(.arca-receipt-footer))", "no fiscal data"),
        ].flat(),
});
