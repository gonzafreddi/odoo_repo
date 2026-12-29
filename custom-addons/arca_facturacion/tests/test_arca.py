import base64
import json
from datetime import timedelta
from odoo.tests import TransactionCase, tagged
from odoo import fields
from odoo.exceptions import ValidationError, UserError

@tagged('post_install', '-at_install')
class TestArca(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.company=cls.env.company
        cls.emisor=cls.env['arca.emisor'].create({'name':'Emisor de prueba','razon_social':'Emisor de prueba SA','cuit':'27287725162','condicion_iva':'responsable_inscripto','punto_venta':3,'ambiente':'simulado','company_id':cls.company.id})

    def test_cuit_checksum(self):
        with self.assertRaises(ValidationError):
            self.env['arca.emisor'].create({'name':'Inválido','cuit':'20123456789','punto_venta':1,'company_id':self.company.id})

    def test_qr_payload_and_simulated_sequence(self):
        partner=self.env['res.partner'].create({'name':'Cliente consumidor final','arca_condicion_iva':'5'})
        product=self.env['product.product'].create({'name':'Producto de prueba','type':'consu','list_price':1210,'taxes_id':[(5,0,0)]})
        order=self.env['sale.order'].create({'partner_id':partner.id,'company_id':self.company.id,'order_line':[(0,0,{'product_id':product.id,'product_uom_qty':1,'price_unit':1210})]})
        # Sale lines do not need order confirmation for deterministic preparation tests.
        vals=self.env['arca.comprobante']._prepare_from_sale_order(order,self.emisor)
        self.assertEqual(vals['tipo_comprobante'],'6')
        self.assertEqual(vals['importe_neto'],1000)
        self.assertEqual(vals['importe_iva'],210)
        comp=self.env['arca.comprobante'].create(vals)
        comp._autorizar()
        self.assertEqual(comp.state,'autorizado')
        data=base64.b64decode(comp.qr_url.split('p=')[1])
        payload=json.loads(data)
        self.assertEqual(payload['cuit'],int(self.emisor.cuit))
        self.assertEqual(payload['nroCmp'],1)
        second=self.env['arca.comprobante'].create(self.env['arca.comprobante']._prepare_from_sale_order(order,self.emisor))
        second._autorizar()
        self.assertEqual(second.numero,2)
        with self.assertRaises(UserError): comp.unlink()
