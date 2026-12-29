# ARCA – Facturación Electrónica

Módulo genérico para emitir comprobantes WSFEv1 vinculados a ventas POS y pedidos web. Los comprobantes fiscales son registros `arca.comprobante`; no se crean facturas contables.

## Configuración

1. En **Facturación ARCA → Emisores**, cree un emisor por CUIT y punto de venta; complete razón social, domicilio y condición de IVA.
2. Genere una clave privada y CSR, por ejemplo `openssl req -new -newkey rsa:2048 -nodes -keyout privada.key -out solicitud.csr`. Registre el certificado en ARCA, en **Administración de certificados digitales**, autorice el servicio **wsfe** y cree un punto de venta **Factura electrónica - Web Services**. Cargue el certificado y su clave privada correspondiente.
3. Seleccione **Simulado**, **Homologación** o **Producción**. Simulado no conecta con ARCA y genera CAE ficticio sin validez fiscal. Si `monto_identificacion_cf` es cero, se toma el parámetro `arca_facturacion.monto_identificacion_cf`.
4. En los ajustes de cada POS defina emisores disponibles, emisor predeterminado (vacío significa no facturar) y si se permiten ventas sin factura.
5. Para pedidos existentes use **Facturar con ARCA** en las listas de ventas POS o web. El cron procesa la cola cada cinco minutos.

Los productos sin impuesto explícito se consideran IVA incluido y usan la alícuota predeterminada. No se crean `account.move`.
