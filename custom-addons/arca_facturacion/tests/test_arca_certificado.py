"""Certificate request, loading and WSAA ticket handling from the form."""
import base64
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

from odoo.exceptions import UserError, ValidationError
from odoo.tests import Form, TransactionCase, tagged

from ..services.arca_client import ArcaClient, ArcaRejection


@tagged("post_install", "-at_install")
class TestArcaCertificado(TransactionCase):
    def setUp(self):
        super().setUp()
        self.emisor = self.env["arca.emisor"].create(
            {
                "name": "Cert",
                "razon_social": "Ñandú & Compañía",
                "cuit": "20329642330",
                "condicion_iva": "monotributo",
                "punto_venta": 9871,
                "ambiente": "homologacion",
            }
        )

    def _sign(self, csr_text, encoding=serialization.Encoding.PEM):
        """Act as ARCA's CA: issue a certificate for the request."""
        csr = x509.load_pem_x509_csr(csr_text.encode())
        self.assertTrue(csr.is_signature_valid)
        now = datetime.now(timezone.utc)
        cert = (
            x509.CertificateBuilder()
            .subject_name(csr.subject)
            .issuer_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "CA")]))
            .public_key(csr.public_key())
            .serial_number(1)
            .not_valid_before(now - timedelta(days=1))
            .not_valid_after(now + timedelta(days=700))
            .sign(rsa.generate_private_key(65537, 2048), hashes.SHA256())
        )
        return cert.public_bytes(encoding)

    def test_full_flow_from_form(self):
        self.assertEqual(self.emisor.certificado_paso, "pedido")
        self.emisor.action_generar_csr()
        self.assertEqual(self.emisor.certificado_paso, "certificado")
        subject = x509.load_pem_x509_csr(self.emisor.csr_texto.encode()).subject
        serial = subject.get_attributes_for_oid(NameOID.SERIAL_NUMBER)[0].value
        self.assertEqual(serial, "CUIT 20329642330")
        with Form(self.emisor) as form:
            form.certificado_texto = self._sign(self.emisor.csr_texto).decode()
        self.assertEqual(self.emisor.certificado_paso, "listo")
        self.assertTrue(self.emisor.certificado_vence)

        def transport(url, payload, action):
            self.assertIn("wsaahomo", url)
            return (
                b"<r><token>T1</token><sign>S1</sign>"
                b"<expirationTime>2099-01-01T12:00:00-03:00</expirationTime></r>"
            )

        ArcaClient(self.emisor.sudo(), transport=transport).login()
        self.assertEqual(self.emisor.token, "T1")

    def test_key_reused_until_restart(self):
        self.emisor.action_generar_csr()
        key = self.emisor.clave_privada
        self.emisor.action_generar_csr()
        self.assertEqual(self.emisor.clave_privada, key)
        self.emisor.action_nueva_clave()
        self.assertNotEqual(self.emisor.clave_privada, key)

    def test_der_accepted_and_bad_certificates_rejected(self):
        self.emisor.action_generar_csr()
        good = self._sign(self.emisor.csr_texto, serialization.Encoding.DER)
        self.emisor.certificado = base64.b64encode(good)
        self.assertIn("BEGIN CERTIFICATE", self.emisor.certificado_texto)
        with self.assertRaises(ValidationError):
            self.emisor.certificado_texto = "cualquier cosa"
        self.emisor.action_nueva_clave()
        with self.assertRaises(ValidationError):
            self.emisor.certificado = base64.b64encode(good)

    def test_token_cleared_when_identity_changes(self):
        token = {"token": "T", "sign": "S", "token_expira": "2099-01-01 00:00:00"}
        self.emisor.write(token)
        self.emisor.name = "Otro nombre"
        self.assertEqual(self.emisor.token, "T")
        self.emisor.ambiente = "produccion"
        self.assertFalse(self.emisor.token or self.emisor.sign)

    def test_connection_error_does_not_raise(self):
        with self.assertRaises(UserError):
            self.emisor.action_probar_conexion()
        self.emisor.action_generar_csr()
        self.emisor.certificado_texto = self._sign(self.emisor.csr_texto).decode()
        with patch.object(ArcaClient, "ultimo", side_effect=ArcaRejection("PV inválido")):
            action = self.emisor.action_probar_conexion()
        self.assertEqual(action["params"]["type"], "danger")
        self.assertIn("PV inválido", action["params"]["message"])
