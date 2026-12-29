import uuid
from datetime import timedelta
from odoo import api, fields, models, _
from odoo.exceptions import UserError

class ArcaFacturarMasivo(models.TransientModel):
    _name='arca.facturar.masivo.wizard'; _description='Facturación masiva ARCA'
    emisor_id=fields.Many2one('arca.emisor',required=True,default=lambda s:s.env['arca.emisor'].search([('company_id','=',s.env.company.id),('active','=',True)],limit=1))
    fecha=fields.Date(required=True,default=fields.Date.context_today)
    pos_order_ids=fields.Many2many('pos.order'); sale_order_ids=fields.Many2many('sale.order')
    preview=fields.Html(compute='_compute_preview',sanitize=False)
    @api.depends('pos_order_ids','sale_order_ids','emisor_id')
    def _compute_preview(self):
        for w in self:
            mixed=(w.pos_order_ids.filtered(lambda o:o.company_id!=w.emisor_id.company_id) | w.sale_order_ids.filtered(lambda o:o.company_id!=w.emisor_id.company_id)) if w.emisor_id else (w.pos_order_ids|w.sale_order_ids)
            existing=(w.pos_order_ids.filtered(lambda o:any(c.state=='autorizado' and c.tipo_comprobante not in ('3','8','13') for c in o.arca_comprobante_ids)) | w.sale_order_ids.filtered(lambda o:any(c.state=='autorizado' and c.tipo_comprobante not in ('3','8','13') for c in o.arca_comprobante_ids)))
            w.preview=_('<p>Seleccionadas: %(pos)s ventas POS y %(web)s ventas web.</p><p>Total: %(total).2f</p><p>Se omitirán %(existing)s ya facturadas y %(mixed)s de otra compañía.</p>',pos=len(w.pos_order_ids),web=len(w.sale_order_ids),total=sum(w.pos_order_ids.mapped('amount_total'))+sum(w.sale_order_ids.mapped('amount_total')),existing=len(existing),mixed=len(mixed))
    def action_facturar(self):
        self.ensure_one()
        today=fields.Date.context_today(self)
        if not today-timedelta(days=5)<=self.fecha<=today+timedelta(days=5): raise UserError(_('La fecha debe estar dentro de los cinco días anteriores o posteriores.'))
        if self.emisor_id.company_id!=self.env.company: raise UserError(_('El emisor debe pertenecer a la compañía activa.'))
        batch=uuid.uuid4().hex[:12]; Comprobante=self.env['arca.comprobante']; created=Comprobante
        for orders,origin in ((self.pos_order_ids,'pos'),(self.sale_order_ids,'web')):
            for order in orders:
                if order.company_id!=self.emisor_id.company_id or order.arca_comprobante_ids.filtered(lambda c:c.state=='autorizado' and c.tipo_comprobante not in ('3','8','13')): continue
                vals=Comprobante._prepare_from_pos_order(order,self.emisor_id,self.fecha) if origin=='pos' else Comprobante._prepare_from_sale_order(order,self.emisor_id,self.fecha)
                vals['lote']=batch; created |= Comprobante.create(vals); order.arca_emisor_id=self.emisor_id
        cron=self.env.ref('arca_facturacion.ir_cron_autorizar_comprobantes',raise_if_not_found=False)
        if cron: cron._trigger()
        return {'type':'ir.actions.act_window','name':_('Comprobantes del lote'),'res_model':'arca.comprobante','view_mode':'list,form','domain':[('lote','=',batch)],'target':'current'}
