"""Minimal WSAA / WSFEv1 client. SOAP is assembled with lxml; no zeep dependency."""
import base64
import ssl
from datetime import datetime, timedelta, timezone

import requests
from lxml import etree
from requests.adapters import HTTPAdapter
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.serialization import pkcs7

NS = 'http://ar.gov.afip.dif.FEV1/'
SOAP = 'http://schemas.xmlsoap.org/soap/envelope/'


class ArcaTransportError(Exception):
    pass


class ArcaRejection(Exception):
    pass


class LegacyTLSAdapter(HTTPAdapter):
    def init_poolmanager(self, *args, **kwargs):
        ctx = ssl.create_default_context()
        ctx.set_ciphers('DEFAULT@SECLEVEL=1')
        kwargs['ssl_context'] = ctx
        return super().init_poolmanager(*args, **kwargs)


class ArcaClient:
    def __init__(self, emisor, timeout=8, transport=None):
        self.emisor, self.timeout, self.transport = emisor, timeout, transport
        prod = emisor.ambiente == 'produccion'
        self.wsaa = 'https://wsaa.afip.gov.ar/ws/services/LoginCms' if prod else 'https://wsaahomo.afip.gov.ar/ws/services/LoginCms'
        self.wsfe = 'https://servicios1.afip.gov.ar/wsfev1/service.asmx' if prod else 'https://wswhomo.afip.gov.ar/wsfev1/service.asmx'

    def _request(self, url, body, action):
        if self.transport:
            return self.transport(url, body, action)
        session = requests.Session(); session.mount('https://', LegacyTLSAdapter())
        try:
            resp = session.post(url, data=body, headers={'Content-Type': 'text/xml; charset=utf-8', 'SOAPAction': action}, timeout=self.timeout)
            resp.raise_for_status(); return resp.content
        except requests.RequestException as exc:
            raise ArcaTransportError(str(exc)) from exc

    def _soap(self, method, inner, wsaa=False):
        root = etree.Element('{%s}Envelope' % SOAP, nsmap={'soap': SOAP, 'ar': NS})
        body = etree.SubElement(root, '{%s}Body' % SOAP)
        op = etree.SubElement(body, '{%s}%s' % (NS, method))
        if inner is not None: op.append(inner)
        return etree.tostring(root, xml_declaration=True, encoding='utf-8')

    def _parse(self, xml):
        return etree.fromstring(xml.encode() if isinstance(xml, str) else xml)

    def login(self):
        now = datetime.now(timezone.utc)
        tra = etree.Element('loginTicketRequest', version='1.0')
        header = etree.SubElement(tra, 'header')
        etree.SubElement(header, 'uniqueId').text = str(int(now.timestamp()))
        etree.SubElement(header, 'generationTime').text = (now-timedelta(minutes=10)).isoformat()
        etree.SubElement(header, 'expirationTime').text = (now+timedelta(minutes=10)).isoformat()
        etree.SubElement(tra, 'service').text = 'wsfe'
        cert = x509.load_pem_x509_certificate(base64.b64decode(self.emisor.certificado))
        key = serialization.load_pem_private_key(base64.b64decode(self.emisor.clave_privada), password=None)
        cms = (pkcs7.PKCS7SignatureBuilder().set_data(etree.tostring(tra)).add_signer(cert, key, hashes.SHA256()).sign(serialization.Encoding.DER, [pkcs7.PKCS7Options.Binary]))
        arg = etree.Element('in0'); arg.text = base64.b64encode(cms).decode()
        response = self._request(self.wsaa, self._soap('loginCms', arg, True), 'loginCms')
        tree = self._parse(response)
        token = tree.xpath('//*[local-name()="token"]/text()')
        sign = tree.xpath('//*[local-name()="sign"]/text()')
        exp = tree.xpath('//*[local-name()="expirationTime"]/text()')
        if not token or not sign: raise ArcaTransportError('WSAA no devolvió token y sign')
        self.emisor.sudo().write({'token': token[0], 'sign': sign[0], 'token_expira': exp[0] if exp else False})
        return token[0], sign[0]

    def _auth(self):
        em = self.emisor.sudo()
        if em.token and em.sign and em.token_expira and em.token_expira > datetime.utcnow()+timedelta(minutes=5): return em.token, em.sign
        return self.login()

    def call(self, method, payload=None):
        token, sign = self._auth()
        auth = etree.Element('Auth')
        for k,v in [('Token',token),('Sign',sign),('Cuit',self.emisor.cuit)]: etree.SubElement(auth,k).text = str(v)
        req = etree.Element('arg%s' % method); req.append(auth)
        if payload is not None: req.append(payload)
        tree = self._parse(self._request(self.wsfe, self._soap(method, req), method))
        errors = tree.xpath('//*[local-name()="Err"]')
        if errors:
            msg = '; '.join('%s: %s' % (e.xpath('./*[local-name()="Code"]/text()'), e.xpath('./*[local-name()="Msg"]/text()')) for e in errors)
            raise ArcaRejection(msg)
        return tree

    def dummy(self): return self.call('FEDummy')
    def ultimo(self, pv, tipo):
        req=etree.Element('FECompUltimoAutorizadoRequest'); etree.SubElement(req,'PtoVta').text=str(pv); etree.SubElement(req,'CbteTipo').text=str(tipo)
        t=self.call('FECompUltimoAutorizado', req); vals=t.xpath('//*[local-name()="CbteNro"]/text()'); return int(vals[0]) if vals else 0

    def solicitar(self, comprobante, numero):
        # The complete request is generated from the fiscal record by Odoo.
        req = comprobante._wsfe_request(numero)
        return self.call('FECAESolicitar', req)

