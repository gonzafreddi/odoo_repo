import base64
import json
import random
import re
from datetime import date, timedelta
from io import BytesIO

import qrcode
from odoo import api, fields, models, _, SUPERUSER_ID
from odoo.exceptions import UserError, ValidationError
from odoo.tools import float_round
from .arca_client import ArcaClient, ArcaTransportError, ArcaRejection

IVA_CODES = [('3','0%'),('4','10,5%'),('5','21%'),('6','27%'),('8','5%'),('9','2,5%')]
RECEPTOR = [('1','IVA Responsable Inscripto'),('4','IVA Sujeto Exento'),('5','Consumidor Final'),('6','Responsable Monotributo'),('7','Sujeto No Categorizado'),('13','Monotributista Social'),('16','Monotributo Trabajador Independiente Promovido')]
TIPOS = [('1','Factura A'),('2','Nota de débito A'),('3','Nota de crédito A'),('6','Factura B'),('7','Nota de débito B'),('8','Nota de crédito B'),('11','Factura C'),('12','Nota de débito C'),('13','Nota de crédito C')]
RATE = {'3':0,'4':10.5,'5':21,'6':27,'8':5,'9':2.5}

def digits(value): return re.sub(r'\D', '', value or '')

class ArcaEmisor(models.Model):
    _name='arca.emisor'; _description='Emisor ARCA'; _check_company_auto=True
    name=fields.Char(required=True); razon_social=fields.Char(); cuit=fields.Char(required=True, size=11)
    condicion_iva=fields.Selection([('monotributo','Monotributo'),('responsable_inscripto','Responsable Inscripto'),('exento','IVA Exento')],required=True,default='responsable_inscripto')
    ingresos_brutos=fields.Char(); inicio_actividades=fields.Date(); domicilio_comercial=fields.Text(); punto_venta=fields.Integer(required=True)
    ambiente=fields.Selection([('simulado','Simulado (sin ARCA, CAE falso)'),('homologacion','Homologación'),('produccion','Producción')],default='simulado',required=True)
    certificado=fields.Binary(attachment=True); certificado_filename=fields.Char(); clave_privada=fields.Binary(attachment=True,groups='arca_facturacion.group_arca_manager'); clave_privada_filename=fields.Char(groups='arca_facturacion.group_arca_manager')
    alicuota_iva_default=fields.Selection(IVA_CODES,default='5',required=True); monto_identificacion_cf=fields.Monetary(default=0,help='Si es 0 se utiliza arca_facturacion.monto_identificacion_cf.'); active=fields.Boolean(default=True)
    company_id=fields.Many2one('res.company',required=True,default=lambda s:s.env.company); currency_id=fields.Many2one(related='company_id.currency_id',readonly=True)
    logo=fields.Image(); token=fields.Char(readonly=True,groups='arca_facturacion.group_arca_manager'); sign=fields.Char(readonly=True,groups='arca_facturacion.group_arca_manager'); token_expira=fields.Datetime(readonly=True,groups='arca_facturacion.group_arca_manager'); color=fields.Integer(default=0)
    _cuit_pv_company_unique = models.Constraint('unique(cuit,punto_venta,company_id)', 'Ya existe un emisor con este CUIT y punto de venta en la compañía.')

    @api.constrains('cuit')
    def _check_cuit(self):
        for rec in self:
            value=digits(rec.cuit)
            weights=[5,4,3,2,7,6,5,4,3,2]
            check=11-(sum(int(value[i])*weights[i] for i in range(10))%11) if len(value)==11 else -1
            valid=len(value)==11 and (check==int(value[10]) or check==11 and int(value[10])==0 or check==10 and int(value[10])==9)
            if not valid: raise ValidationError(_('El CUIT debe tener 11 dígitos y un dígito verificador válido.'))

    def _arca_client(self, timeout=8): return ArcaClient(self, timeout=timeout)
    def action_probar_conexion(self):
        self.ensure_one()
        if self.ambiente=='simulado': return self.env['arca.comprobante']._notify(_('Ambiente simulado: no se realizó conexión con ARCA.'))
        client=self._arca_client(); client.dummy(); last=client.ultimo(self.punto_venta,11)
        return self.env['arca.comprobante']._notify(_('Conexión correcta. Último comprobante C: %s',last))
    def action_consultar_ultimo(self):
        self.ensure_one(); last=0 if self.ambiente=='simulado' else self._arca_client().ultimo(self.punto_venta,11)
        return self.env['arca.comprobante']._notify(_('Último comprobante: %s',last))

class ArcaComprobante(models.Model):
    _name='arca.comprobante'; _description='Comprobante fiscal ARCA'; _order='fecha desc, id desc'; _check_company_auto=True
    name=fields.Char(compute='_compute_name',store=True); emisor_id=fields.Many2one('arca.emisor',required=True,check_company=True,ondelete='restrict'); company_id=fields.Many2one(related='emisor_id.company_id',store=True,readonly=True)
    origen=fields.Selection([('pos','Punto de venta'),('web','Venta web / pedido')],required=True,default='pos'); pos_order_id=fields.Many2one('pos.order',ondelete='restrict'); sale_order_id=fields.Many2one('sale.order',ondelete='restrict')
    tipo_comprobante=fields.Selection(TIPOS,required=True); punto_venta=fields.Integer(required=True); numero=fields.Integer(default=0); fecha=fields.Date(required=True,default=fields.Date.context_today)
    concepto=fields.Selection([('1','Productos'),('2','Servicios'),('3','Productos y servicios')],default='1',required=True); partner_id=fields.Many2one('res.partner'); doc_tipo=fields.Selection([('80','CUIT'),('86','CUIL'),('96','DNI'),('99','Sin identificar')],default='99'); doc_nro=fields.Char(); condicion_iva_receptor=fields.Selection(RECEPTOR,default='5')
    currency_id=fields.Many2one('res.currency',required=True,default=lambda s:s.env.company.currency_id); importe_total=fields.Monetary(currency_field='currency_id'); importe_neto=fields.Monetary(currency_field='currency_id'); importe_iva=fields.Monetary(currency_field='currency_id'); importe_no_gravado=fields.Monetary(currency_field='currency_id'); importe_exento=fields.Monetary(currency_field='currency_id')
    iva_line_ids=fields.One2many('arca.comprobante.iva','comprobante_id'); comprobante_asociado_id=fields.Many2one('arca.comprobante',ondelete='restrict'); cae=fields.Char(); cae_vencimiento=fields.Date(); state=fields.Selection([('borrador','Borrador'),('en_cola','En cola'),('autorizado','Autorizado'),('error','Error'),('cancelado','Cancelado')],default='borrador',required=True,index=True); error_message=fields.Text(); request_xml=fields.Text(groups='arca_facturacion.group_arca_manager'); response_xml=fields.Text(groups='arca_facturacion.group_arca_manager'); intentos=fields.Integer(default=0); qr_url=fields.Char(compute='_compute_qr'); qr_image=fields.Binary(compute='_compute_qr'); lote=fields.Char(index=True)
    line_ids=fields.One2many('arca.comprobante.line','comprobante_id')
    def init(self):
        self.env.cr.execute('CREATE UNIQUE INDEX IF NOT EXISTS arca_comprobante_numero_unique ON arca_comprobante (emisor_id, tipo_comprobante, punto_venta, numero) WHERE numero > 0')

    @api.depends('tipo_comprobante','punto_venta','numero')
    def _compute_name(self):
        for r in self: r.name='%s %05d-%08d' % ({'1':'FA','3':'NCA','6':'FB','8':'NCB','11':'FC','13':'NCC'}.get(r.tipo_comprobante,'FC'),r.punto_venta,r.numero)
    @api.depends('fecha','emisor_id.cuit','punto_venta','tipo_comprobante','numero','importe_total','doc_tipo','doc_nro','cae')
    def _compute_qr(self):
        for r in self:
            r.qr_url=False; r.qr_image=False
            if not (r.numero and r.cae and r.fecha and r.emisor_id): continue
            payload={'ver':1,'fecha':str(r.fecha),'cuit':int(r.emisor_id.cuit),'ptoVta':r.punto_venta,'tipoCmp':int(r.tipo_comprobante),'nroCmp':r.numero,'importe':r.importe_total,'moneda':'PES','ctz':1,'tipoDocRec':int(r.doc_tipo or 99),'nroDocRec':int(digits(r.doc_nro) or 0),'tipoCodAut':'E','codAut':int(r.cae)}
            r.qr_url='https://www.afip.gob.ar/fe/qr/?p='+base64.b64encode(json.dumps(payload,separators=(',',':')).encode()).decode()
            img=qrcode.make(r.qr_url); buf=BytesIO(); img.save(buf,format='PNG'); r.qr_image=base64.b64encode(buf.getvalue())

    @api.model
    def _notify(self,message): return {'type':'ir.actions.client','tag':'display_notification','params':{'title':_('ARCA'),'message':message,'type':'success','sticky':False}}
    @api.model
    def _prepare_values(self, order, emisor, origen, fecha=None, asociado=False):
        partner=order.partner_id; total=float_round(order.amount_total,precision_digits=2)
        cond=partner.arca_condicion_iva if partner else '5'; doc=digits(partner.vat) if partner and partner.vat else ''
        dtype=partner.arca_doc_tipo if partner else '99'; identified=bool(doc and dtype!='99')
        threshold=emisor.monto_identificacion_cf or float(self.env['ir.config_parameter'].sudo().get_param('arca_facturacion.monto_identificacion_cf','0'))
        if not identified and total>=float(threshold) and float(threshold)>0: raise UserError(_('Supera el monto para consumidor final: identifique al cliente (DNI/CUIT)'))
        if emisor.condicion_iva=='responsable_inscripto' and cond=='1': tipo='1'
        elif emisor.condicion_iva=='responsable_inscripto': tipo='6'
        else: tipo='11'
        if asociado: tipo={'1':'3','6':'8','11':'13'}[asociado.tipo_comprobante]; cond=asociado.condicion_iva_receptor; dtype=asociado.doc_tipo; doc=asociado.doc_nro
        lines=[]; bases={}; ivas={}; net_total=iva_total=0
        order_lines=order.lines if origen=='pos' else order.order_line
        for line in order_lines:
            qty=line.qty if origen=='pos' else line.product_uom_qty
            if not qty or origen=='web' and getattr(line,'display_type',False): continue
            line_total=line.price_subtotal_incl if origen=='pos' else line.price_total
            taxes=(line.tax_ids if origen=='pos' else line.tax_ids).filtered(lambda t:t.amount_type=='percent' and t.amount in (0,2.5,5,10.5,21,27))
            tax=taxes[:1]; rate=tax.amount if tax else RATE[emisor.alicuota_iva_default]
            code={0:'3',10.5:'4',21:'5',27:'6',5:'8',2.5:'9'}[rate]
            if emisor.condicion_iva!='responsable_inscripto': net,iv=line_total,0
            elif tax:
                taxamount=(line.price_subtotal_incl-line.price_subtotal) if origen=='pos' else line.price_tax
                net=float_round(line_total-taxamount,precision_digits=2); iv=float_round(taxamount,precision_digits=2)
            else: net=float_round(line_total/(1+rate/100),precision_digits=2); iv=float_round(line_total-net,precision_digits=2)
            lines.append((0,0,{'product_id':line.product_id.id,'descripcion':line.product_id.display_name,'cantidad':qty,'precio_unitario':line.price_unit if origen=='pos' else line.price_unit,'subtotal':line_total,'alicuota_code':code,'neto':net,'iva':iv}))
            net_total+=net; iva_total+=iv; bases[code]=bases.get(code,0)+net; ivas[code]=ivas.get(code,0)+iv
        if emisor.condicion_iva!='responsable_inscripto': net_total=total; iva_total=0; bases={}; ivas={}
        else: net_total=float_round(net_total,precision_digits=2); iva_total=float_round(total-net_total,precision_digits=2)
        return {'emisor_id':emisor.id,'origen':origen,'pos_order_id':order.id if origen=='pos' else False,'sale_order_id':order.id if origen=='web' else False,'tipo_comprobante':tipo,'punto_venta':emisor.punto_venta,'fecha':fecha or fields.Date.context_today(self),'partner_id':partner.id,'doc_tipo':dtype if identified else '99','doc_nro':doc if identified else '0','condicion_iva_receptor':cond,'currency_id':order.currency_id.id if hasattr(order,'currency_id') else emisor.currency_id.id,'importe_total':total,'importe_neto':net_total,'importe_iva':iva_total,'iva_line_ids':[(0,0,{'alicuota_code':c,'base':b,'importe':ivas[c]}) for c,b in bases.items()],'line_ids':lines,'comprobante_asociado_id':asociado.id if asociado else False,'state':'en_cola'}

    @api.model
    def _prepare_from_pos_order(self,order,emisor,fecha=None):
        original=order.refunded_order_id.arca_comprobante_id if order.refunded_order_id else False
        return self._prepare_values(order,emisor,'pos',fecha,original if original and original.state=='autorizado' else False)
    @api.model
    def _prepare_from_sale_order(self,order,emisor,fecha=None): return self._prepare_values(order,emisor,'web',fecha)

    def _wsfe_request(self,numero):
        from lxml import etree
        r=self; req=etree.Element('FeCAEReq'); head=etree.SubElement(req,'FeCabReq'); etree.SubElement(head,'CantReg').text='1'; etree.SubElement(head,'PtoVta').text=str(r.punto_venta); etree.SubElement(head,'CbteTipo').text=r.tipo_comprobante
        dets=etree.SubElement(req,'FeDetReq'); det=etree.SubElement(dets,'FECAEDetRequest')
        for name,val in [('Concepto',r.concepto),('DocTipo',r.doc_tipo),('DocNro',r.doc_nro or '0'),('CbteDesde',numero),('CbteHasta',numero),('CbteFch',r.fecha.strftime('%Y%m%d')),('ImpTotal',r.importe_total),('ImpTotConc',0),('ImpNeto',r.importe_neto),('ImpOpEx',r.importe_exento),('ImpIVA',r.importe_iva),('ImpTrib',r.importe_no_gravado),('MonId','PES'),('MonCotiz',1),('CondicionIVAReceptorId',r.condicion_iva_receptor)]: etree.SubElement(det,name).text=str(val)
        if r.iva_line_ids and r.tipo_comprobante not in ('11','12','13'):
            iva=etree.SubElement(det,'Iva')
            for line in r.iva_line_ids:
                row=etree.SubElement(iva,'AlicIva'); etree.SubElement(row,'Id').text=line.alicuota_code; etree.SubElement(row,'BaseImp').text=str(line.base); etree.SubElement(row,'Importe').text=str(line.importe)
        if r.comprobante_asociado_id:
            assoc=etree.SubElement(det,'CbtesAsoc'); row=etree.SubElement(assoc,'CbteAsoc'); a=r.comprobante_asociado_id
            for k,v in [('Tipo',a.tipo_comprobante),('PtoVta',a.punto_venta),('Nro',a.numero),('Cuit',a.emisor_id.cuit)]: etree.SubElement(row,k).text=str(v)
        return req

    def _autorizar(self):
        self.ensure_one()
        if self.state=='autorizado': return True
        # Independent cursor preserves a granted CAE even when the caller's transaction rolls back.
        with self.env.registry.cursor() as cr:
            env=self.env(cr=cr); rec=env['arca.comprobante'].browse(self.id)
            if not rec.exists():
                # Newly enqueued records may belong to the caller's uncommitted transaction.
                # Complete those synchronously in that transaction; later retries use the isolated cursor.
                return self._autorizar_in_current_transaction()
            em=rec.emisor_id
            cr.execute('SELECT id FROM arca_emisor WHERE id=%s FOR UPDATE',(em.id,))
            rec.write({'intentos':rec.intentos+1})
            try:
                if em.ambiente=='simulado':
                    last=env['arca.comprobante'].search([('emisor_id','=',em.id),('tipo_comprobante','=',rec.tipo_comprobante),('punto_venta','=',rec.punto_venta),('state','=','autorizado')],order='numero desc',limit=1).numero
                    n=last+1; rec.write({'numero':n,'cae':'%014d'%random.randrange(10**13,10**14),'cae_vencimiento':rec.fecha+timedelta(days=10),'state':'autorizado','error_message':False}); cr.commit(); return True
                client=em._arca_client(); n=client.ultimo(rec.punto_venta,int(rec.tipo_comprobante))+1
                tree=client.solicitar(rec,n); result=tree.xpath('//*[local-name()="Resultado"]/text()'); cae=tree.xpath('//*[local-name()="CAE"]/text()'); exp=tree.xpath('//*[local-name()="CAEFchVto"]/text()')
                xml=tree.decode() if hasattr(tree,'decode') else ''
                if result and result[0]=='A' and cae:
                    rec.write({'numero':n,'cae':cae[0],'cae_vencimiento':date(int(exp[0][:4]),int(exp[0][4:6]),int(exp[0][6:8])) if exp else False,'state':'autorizado','response_xml':xml,'error_message':False})
                else:
                    errs=tree.xpath('//*[local-name()="Msg"]/text()'); rec.write({'numero':n,'state':'error','error_message':'; '.join(errs) or 'ARCA rechazó el comprobante','response_xml':xml})
                cr.commit(); return rec.state=='autorizado'
            except ArcaTransportError as exc: rec.write({'state':'en_cola','error_message':str(exc)}); cr.commit(); return False
            except (ArcaRejection,UserError,Exception) as exc: rec.write({'state':'error','error_message':str(exc)}); cr.commit(); return False

    def _autorizar_in_current_transaction(self):
        self.ensure_one(); em=self.emisor_id
        if em.ambiente=='simulado':
            last=self.search([('emisor_id','=',em.id),('tipo_comprobante','=',self.tipo_comprobante),('punto_venta','=',self.punto_venta),('state','=','autorizado')],order='numero desc',limit=1).numero
            self.write({'numero':last+1,'cae':'%014d'%random.randrange(10**13,10**14),'cae_vencimiento':self.fecha+timedelta(days=10),'state':'autorizado','error_message':False}); return True
        return False

    def action_autorizar(self):
        for rec in self:
            if rec.state not in ('borrador','error','en_cola'): raise UserError(_('Solo se autorizan comprobantes en borrador, cola o error.'))
            rec._autorizar()
        return True
    def action_reintentar(self): return self.action_autorizar()
    def action_imprimir(self): return self.env.ref('arca_facturacion.action_report_comprobante').report_action(self)
    def unlink(self):
        if any(r.state=='autorizado' for r in self): raise UserError(_('No se puede eliminar un comprobante autorizado.'))
        return super().unlink()
    def write(self,vals):
        if any(r.state=='autorizado' for r in self) and set(vals)-{'message_follower_ids'}: raise UserError(_('No se puede modificar un comprobante autorizado.'))
        return super().write(vals)
    @api.model
    def _cron_autorizar(self):
        records=self.search([('state','=','en_cola')],limit=50,order='id')
        for rec in records: rec._autorizar()

class ArcaComprobanteIva(models.Model):
    _name='arca.comprobante.iva'; _description='IVA de comprobante'
    comprobante_id=fields.Many2one('arca.comprobante',required=True,ondelete='cascade'); alicuota_code=fields.Selection(IVA_CODES,required=True); base=fields.Monetary(currency_field='currency_id'); importe=fields.Monetary(currency_field='currency_id'); currency_id=fields.Many2one(related='comprobante_id.currency_id')

class ArcaComprobanteLine(models.Model):
    _name='arca.comprobante.line'; _description='Línea de comprobante'; _order='id'
    comprobante_id=fields.Many2one('arca.comprobante',required=True,ondelete='cascade'); product_id=fields.Many2one('product.product'); descripcion=fields.Char(required=True); cantidad=fields.Float(); precio_unitario=fields.Monetary(currency_field='currency_id'); subtotal=fields.Monetary(currency_field='currency_id'); alicuota_code=fields.Selection(IVA_CODES); neto=fields.Monetary(currency_field='currency_id'); iva=fields.Monetary(currency_field='currency_id'); currency_id=fields.Many2one(related='comprobante_id.currency_id')
