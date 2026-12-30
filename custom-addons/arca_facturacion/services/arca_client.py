"""Small, injectable SOAP client for ARCA WSAA and WSFEv1."""

import base64
import ssl
from datetime import datetime, timedelta, timezone

import requests
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.serialization import pkcs7
from lxml import etree
from requests.adapters import HTTPAdapter

WSFE_NS = "http://ar.gov.afip.dif.FEV1/"
WSAA_NS = "http://wsaa.view.sua.dvadac.desein.afip.gov"
SOAP_NS = "http://schemas.xmlsoap.org/soap/envelope/"


class ArcaTransportError(Exception):
    """Network or SOAP transport failed; the authorization may have reached ARCA."""


class ArcaRejection(Exception):
    """ARCA rejected a request or returned an application error."""


class LegacyTLSAdapter(HTTPAdapter):
    """Allow the cipher suite required by ARCA's legacy TLS endpoint."""

    def init_poolmanager(self, *args, **kwargs):
        context = ssl.create_default_context()
        context.set_ciphers("DEFAULT@SECLEVEL=1")
        kwargs["ssl_context"] = context
        return super().init_poolmanager(*args, **kwargs)


class ArcaClient:
    """Send namespaced SOAP requests with an optional callable transport."""

    def __init__(self, emisor, timeout=8, transport=None):
        self.emisor = emisor
        self.timeout = timeout
        self.transport = transport
        production = emisor.ambiente == "produccion"
        self.wsaa_url = (
            "https://wsaa.afip.gov.ar/ws/services/LoginCms"
            if production
            else "https://wsaahomo.afip.gov.ar/ws/services/LoginCms"
        )
        self.wsfe_url = (
            "https://servicios1.afip.gov.ar/wsfev1/service.asmx"
            if production
            else "https://wswhomo.afip.gov.ar/wsfev1/service.asmx"
        )
        self.last_request_xml = ""
        self.last_response_xml = ""

    def _post(self, url, payload, action):
        headers = {
            "Content-Type": "text/xml; charset=utf-8",
            "SOAPAction": action,
        }
        try:
            if self.transport:
                result = self.transport(url, payload, action)
                return result.content if hasattr(result, "content") else result
            session = requests.Session()
            session.mount("https://", LegacyTLSAdapter())
            response = session.post(
                url, data=payload, headers=headers, timeout=self.timeout
            )
            if (
                url == self.wsaa_url
                and response.status_code == 500
                and b"faultstring" in response.content
            ):
                # WSAA explains rejections in a SOAP fault sent as HTTP 500.
                return response.content
            response.raise_for_status()
            return response.content
        except ArcaTransportError:
            raise
        except requests.RequestException as exc:
            raise ArcaTransportError(str(exc)) from exc
        except TimeoutError as exc:
            raise ArcaTransportError(str(exc)) from exc

    @staticmethod
    def _soap_body(method, children, namespace=WSFE_NS):
        """Build an operation element directly under SOAP Body."""
        envelope = etree.Element(
            "{%s}Envelope" % SOAP_NS,
            nsmap={"soap": SOAP_NS, "ar": namespace},
        )
        body = etree.SubElement(envelope, "{%s}Body" % SOAP_NS)
        operation = etree.SubElement(body, "{%s}%s" % (namespace, method))
        for child in children:
            operation.append(child)
        return etree.tostring(
            envelope, xml_declaration=True, encoding="utf-8", pretty_print=True
        )

    @staticmethod
    def _parse(xml):
        if isinstance(xml, etree._Element):
            return xml
        return etree.fromstring(xml.encode() if isinstance(xml, str) else xml)

    @staticmethod
    def _pretty(tree):
        return etree.tostring(tree, encoding="unicode", pretty_print=True)

    @classmethod
    def parse_ticket_response(cls, xml):
        """Parse WSAA's SOAP response and its escaped loginTicketResponse body."""
        outer = cls._parse(xml)
        fault = outer.xpath('//*[local-name()="faultstring"]/text()')
        if fault:
            message = fault[0]
            if "ya posee un ta valido" in message.lower():
                raise ArcaRejection("WSAA: ya posee un TA válido")
            raise ArcaRejection("WSAA: %s" % message)
        returned = outer.xpath('//*[local-name()="loginCmsReturn"]/text()')
        ticket = cls._parse(returned[0]) if returned else outer
        token = ticket.xpath('//*[local-name()="token"]/text()')
        sign = ticket.xpath('//*[local-name()="sign"]/text()')
        expiration = ticket.xpath('//*[local-name()="expirationTime"]/text()')
        if not token or not sign:
            raise ArcaRejection("WSAA no devolvió token y sign")
        return token[0], sign[0], expiration[0] if expiration else False

    def login(self):
        """Request a WSAA ticket and parse loginCmsReturn's escaped XML."""
        now = datetime.now(timezone(timedelta(hours=-3)))
        tra = etree.Element("loginTicketRequest", version="1.0")
        header = etree.SubElement(tra, "header")
        etree.SubElement(header, "uniqueId").text = str(
            int(now.timestamp()) % 2147483647
        )
        etree.SubElement(header, "generationTime").text = (
            now - timedelta(minutes=10)
        ).isoformat(timespec="seconds")
        etree.SubElement(header, "expirationTime").text = (
            now + timedelta(minutes=10)
        ).isoformat(timespec="seconds")
        etree.SubElement(tra, "service").text = "wsfe"
        try:
            certificate = x509.load_pem_x509_certificate(
                base64.b64decode(self.emisor.certificado)
            )
            private_key = serialization.load_pem_private_key(
                base64.b64decode(self.emisor.clave_privada), password=None
            )
            cms = (
                pkcs7.PKCS7SignatureBuilder()
                .set_data(etree.tostring(tra))
                .add_signer(certificate, private_key, hashes.SHA256())
                .sign(serialization.Encoding.DER, [pkcs7.PKCS7Options.Binary])
            )
        except Exception as exc:
            raise ArcaRejection("No se pudo firmar el TRA de WSAA: %s" % exc) from exc
        argument = etree.Element("{%s}in0" % WSAA_NS)
        argument.text = base64.b64encode(cms).decode()
        request_xml = self._soap_body("loginCms", [argument], WSAA_NS)
        self.last_request_xml = request_xml.decode()
        raw_response = self._post(self.wsaa_url, request_xml, '""')
        outer = self._parse(raw_response)
        try:
            token_value, sign_value, expiration_value = self.parse_ticket_response(
                outer
            )
        except ArcaRejection as exc:
            if "ya posee un ta válido" in str(exc).lower():
                cached = self._cached_auth()
                if cached:
                    return cached
            raise
        if hasattr(self.emisor, "sudo"):
            expires = (
                self._parse_expiration(expiration_value) if expiration_value else False
            )
            self.emisor.sudo().write(
                {"token": token_value, "sign": sign_value, "token_expira": expires}
            )
        self.last_response_xml = self._pretty(outer)
        return token_value, sign_value

    @staticmethod
    def _parse_expiration(value):
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return parsed.astimezone(timezone.utc).replace(tzinfo=None)

    def _cached_auth(self):
        issuer = self.emisor.sudo() if hasattr(self.emisor, "sudo") else self.emisor
        expires = issuer.token_expira
        if isinstance(expires, str):
            expires = datetime.fromisoformat(expires)
        if issuer.token and issuer.sign and expires:
            if expires > datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(
                minutes=5
            ):
                return issuer.token, issuer.sign
        return None

    def _auth(self):
        cached = self._cached_auth()
        return cached or self.login()

    @staticmethod
    def _auth_element(token, sign, cuit):
        auth = etree.Element("{%s}Auth" % WSFE_NS)
        for name, value in (("Token", token), ("Sign", sign), ("Cuit", cuit)):
            etree.SubElement(auth, "{%s}%s" % (WSFE_NS, name)).text = str(value)
        return auth

    def call(self, method, payload=None, auth=True):
        """Call a WSFE method, preserving pretty XML for diagnostics."""
        children = []
        if auth:
            token, sign = self._auth()
            children.append(self._auth_element(token, sign, self.emisor.cuit))
        if isinstance(payload, list):
            children.extend(payload)
        elif payload is not None:
            payload = (
                self._parse(payload) if isinstance(payload, (str, bytes)) else payload
            )
            children.append(payload)
        request_xml = self._soap_body(method, children)
        self.last_request_xml = request_xml.decode()
        safe_xml = self.last_request_xml
        for secret in (
            getattr(self.emisor, "token", ""),
            getattr(self.emisor, "sign", ""),
        ):
            if secret:
                safe_xml = safe_xml.replace(secret, "[REDACTADO]")
        self.last_request_xml = safe_xml
        try:
            raw_response = self._post(self.wsfe_url, request_xml, WSFE_NS + method)
        except ArcaTransportError:
            raise
        tree = self._parse(raw_response)
        self.last_response_xml = self._pretty(tree)
        fault = tree.xpath('//*[local-name()="faultstring"]/text()')
        if fault:
            raise ArcaRejection("ARCA: %s" % fault[0])
        errors = tree.xpath('//*[local-name()="Errors"]/*[local-name()="Err"]')
        if errors:
            messages = []
            for error in errors:
                code = error.xpath('./*[local-name()="Code"]/text()')
                message = error.xpath('./*[local-name()="Msg"]/text()')
                messages.append(
                    "%s: %s"
                    % (code[0] if code else "ARCA", message[0] if message else "Error")
                )
            raise ArcaRejection("; ".join(messages))
        return tree

    def dummy(self):
        """Call FEDummy, which has no Auth element."""
        return self.call("FEDummy", auth=False)

    def ultimo(self, punto_venta, tipo):
        pto_vta = etree.Element("{%s}PtoVta" % WSFE_NS)
        pto_vta.text = str(punto_venta)
        cbte_tipo = etree.Element("{%s}CbteTipo" % WSFE_NS)
        cbte_tipo.text = str(tipo)
        tree = self.call("FECompUltimoAutorizado", [pto_vta, cbte_tipo])
        values = tree.xpath('//*[local-name()="CbteNro"]/text()')
        return int(values[0]) if values else 0

    def consultar(self, punto_venta, tipo, numero):
        payload = etree.Element("{%s}FeCompConsReq" % WSFE_NS)
        for name, value in (
            ("CbteTipo", tipo),
            ("CbteNro", numero),
            ("PtoVta", punto_venta),
        ):
            etree.SubElement(payload, "{%s}%s" % (WSFE_NS, name)).text = str(value)
        return self.call("FECompConsultar", payload)

    def solicitar(self, payload):
        """Submit the already-built FeCAEReq element."""
        return self.call("FECAESolicitar", payload)
