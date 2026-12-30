# ARCA – Facturación Electrónica

Módulo genérico para emitir comprobantes WSFEv1 vinculados a ventas POS y pedidos web. Los comprobantes fiscales son registros `arca.comprobante`; no se crean facturas contables.

## Configuración

1. En **Facturación ARCA → Emisores**, cree un emisor por CUIT y punto de venta; complete razón social, domicilio y condición de IVA.
2. En la pestaña **Certificados** del emisor elija el ambiente y presione **Generar pedido**. Odoo crea y guarda la clave privada; no se usa ninguna herramienta externa. Lleve el pedido (CSR) a la web de ARCA, cree el certificado, autorice el servicio **wsfe** y pegue el certificado en la misma pantalla. En producción cree además un punto de venta **Web Services**. Use un emisor distinto para homologación y para producción.
3. Seleccione **Simulado**, **Homologación** o **Producción**. Simulado no conecta con ARCA y genera CAE ficticio sin validez fiscal. Si `monto_identificacion_cf` es cero, se toma el parámetro `arca_facturacion.monto_identificacion_cf`.
4. En los ajustes de cada POS defina emisores disponibles, emisor predeterminado (vacío significa no facturar) y si se permiten ventas sin factura.
5. Para pedidos existentes use **Facturar con ARCA** en las listas de ventas POS o web. El cron procesa la cola cada cinco minutos.

Los productos sin impuesto explícito se consideran IVA incluido y usan la alícuota predeterminada. No se crean `account.move`.

## Reglas de numeración

- El punto de venta de cada emisor debe usarse **solo** desde este módulo (no emitir desde el portal de ARCA ni desde otro sistema con ese mismo punto de venta).
- Cada emisor + tipo de comprobante se procesa de a uno (advisory lock de Postgres), así dos cajas nunca piden el mismo número.
- Antes de enviar el número N a ARCA se guarda `numero_intentado = N`. Si se corta la comunicación, el próximo intento consulta el último número autorizado en ARCA: si N ya figura, se recupera su CAE con `FECompConsultar` (sin pedir uno nuevo); si no figura, se descarta y se pide de nuevo.
- Si ARCA tiene ese número con otro importe/documento, el comprobante queda en error para revisión manual y el número no se reutiliza.
- Las devoluciones del POS generan nota de crédito automáticamente con el emisor de la factura original; si la venta original no se facturó, la devolución tampoco.
