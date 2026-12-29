from odoo import api, fields, models, _
from odoo.exceptions import ValidationError
from odoo.fields import Command

class PosConfig(models.Model):
    _inherit='pos.config'
    arca_emisor_ids=fields.Many2many('arca.emisor',string='Emisores ARCA')
    arca_emisor_default_id=fields.Many2one('arca.emisor',string='Emisor predeterminado')
    arca_permitir_sin_factura=fields.Boolean(string='Permitir ventas sin factura ARCA',default=True)
    @api.constrains('arca_emisor_ids','arca_emisor_default_id','company_id')
    def _check_arca_emisor(self):
        for rec in self:
            if rec.arca_emisor_default_id and rec.arca_emisor_default_id not in rec.arca_emisor_ids: raise ValidationError(_('El emisor predeterminado debe estar entre los emisores disponibles.'))
            if any(e.company_id!=rec.company_id for e in rec.arca_emisor_ids): raise ValidationError(_('Los emisores deben pertenecer a la misma compañía del POS.'))
    def _load_pos_data_fields(self,config): return super()._load_pos_data_fields(config)+['arca_emisor_ids','arca_emisor_default_id','arca_permitir_sin_factura']

class ResConfigSettings(models.TransientModel):
    _inherit='res.config.settings'
    arca_emisor_ids=fields.Many2many(related='pos_config_id.arca_emisor_ids',readonly=False)
    arca_emisor_default_id=fields.Many2one(related='pos_config_id.arca_emisor_default_id',readonly=False)
    arca_permitir_sin_factura=fields.Boolean(related='pos_config_id.arca_permitir_sin_factura',readonly=False)

class ArcaEmisor(models.Model):
    _inherit='arca.emisor'
    @api.model
    def _load_pos_data_fields(self,config): return ['id','name','cuit','condicion_iva','color','razon_social','domicilio_comercial','ingresos_brutos','inicio_actividades','punto_venta']
    @api.model
    def _load_pos_data_domain(self,data,config): return [('id','in',config.arca_emisor_ids.ids),('active','=',True)]

class PosSession(models.Model):
    _inherit='pos.session'
    @api.model
    def _load_pos_data_models(self,config): return super()._load_pos_data_models(config)+['arca.emisor']

class PosOrder(models.Model):
    _inherit='pos.order'
    arca_emisor_id=fields.Many2one('arca.emisor',check_company=True)
    arca_comprobante_ids=fields.One2many('arca.comprobante','pos_order_id',string='Comprobantes ARCA')
    arca_comprobante_id=fields.Many2one('arca.comprobante',compute='_compute_arca_comprobante',string='Último comprobante ARCA')
    arca_estado=fields.Selection([('no_facturar','Sin factura'),('pendiente','Pendiente'),('facturado','Facturado'),('error','Error')],compute='_compute_arca_estado',store=True)
    @api.depends('arca_comprobante_ids.state')
    def _compute_arca_comprobante(self):
        for o in self: o.arca_comprobante_id=o.arca_comprobante_ids.filtered(lambda c:c.state=='autorizado').sorted('id')[-1:] or False
    @api.depends('arca_emisor_id','arca_comprobante_ids.state')
    def _compute_arca_estado(self):
        for o in self:
            comps=o.arca_comprobante_ids.filtered(lambda c:c.state!='cancelado')
            o.arca_estado='facturado' if any(c.state=='autorizado' for c in comps) else 'error' if any(c.state=='error' for c in comps) else 'pendiente' if o.arca_emisor_id or comps else 'no_facturar'
    @api.model
    def _load_pos_data_fields(self,config): return super()._load_pos_data_fields(config)+['arca_emisor_id']
    @api.model
    def _process_order(self,order,existing_order):
        emisor=order.get('arca_emisor_id')
        if isinstance(emisor,(list,tuple)): emisor=emisor[0] if emisor else False
        oid=super()._process_order(order,existing_order)
        rec=self.browse(oid)
        if emisor and rec.state=='paid' and not rec.arca_comprobante_ids:
            rec.arca_emisor_id=emisor
            self.env['arca.comprobante'].create(self.env['arca.comprobante']._prepare_from_pos_order(rec,rec.arca_emisor_id))
        return oid
    def arca_autorizar_desde_pos(self):
        result=[]
        for order in self:
            comp=order.arca_comprobante_ids.filtered(lambda c:c.state not in ('cancelado',))[:1]
            if comp and comp.state in ('en_cola','borrador'): comp._autorizar()
            result.append({'order_id':order.id,'emisor':order.arca_emisor_id.name,'cuit':order.arca_emisor_id.cuit,'tipo':dict(comp._fields['tipo_comprobante'].selection).get(comp.tipo_comprobante) if comp else False,'letra':{'1':'A','3':'A','6':'B','8':'B','11':'C','13':'C'}.get(comp.tipo_comprobante) if comp else False,'numero':'%05d-%08d'%(comp.punto_venta,comp.numero) if comp else False,'fecha':str(comp.fecha) if comp else False,'cae':comp.cae if comp else False,'cae_vencimiento':str(comp.cae_vencimiento) if comp and comp.cae_vencimiento else False,'qr_url':comp.qr_url if comp else False,'state':comp.state if comp else 'no_facturar','error_message':comp.error_message if comp else False})
        return result
