"""测试用合成 TSA（只用于验收测试，不用于正式运行）：可控 genTime、accuracy、证书有效期与密钥。"""
from __future__ import annotations
import datetime as dt
import hashlib
from asn1crypto import tsp, cms, algos, core, x509 as ax509
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa, padding
from cryptography.x509.oid import NameOID, ExtendedKeyUsageOID

UTC = dt.timezone.utc


def _key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


def _name(cn):
    return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, cn)])


class CA:
    def __init__(self, cn="Test Root", nb=None, na=None):
        self.key = _key()
        nb = nb or dt.datetime(2020, 1, 1, tzinfo=UTC); na = na or dt.datetime(2040, 1, 1, tzinfo=UTC)
        self.cert = (x509.CertificateBuilder().subject_name(_name(cn)).issuer_name(_name(cn))
                     .public_key(self.key.public_key()).serial_number(x509.random_serial_number())
                     .not_valid_before(nb).not_valid_after(na)
                     .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
                     .sign(self.key, hashes.SHA256()))

    def pem(self):
        return self.cert.public_bytes(serialization.Encoding.PEM)

    def issue(self, cn, nb, na, ca=False, eku=True, key=None, eku_critical=True, extra_eku=False, path_length=None):
        key = key or _key()
        b = (x509.CertificateBuilder().subject_name(_name(cn)).issuer_name(self.cert.subject)
             .public_key(key.public_key()).serial_number(x509.random_serial_number())
             .not_valid_before(nb).not_valid_after(na)
             .add_extension(x509.BasicConstraints(ca=ca, path_length=path_length if ca else None), critical=True))
        if eku:
            us = [ExtendedKeyUsageOID.TIME_STAMPING] + ([ExtendedKeyUsageOID.CODE_SIGNING] if extra_eku else [])
            b = b.add_extension(x509.ExtendedKeyUsage(us), critical=eku_critical)
        return key, b.sign(self.key, hashes.SHA256())

    def crl(self, serials, when, issuer_name=None):
        """由本 CA 签发的 CRL；issuer_name 可伪造为别的名字（测试用）。"""
        b = x509.CertificateRevocationListBuilder().issuer_name(issuer_name or self.cert.subject) \
            .last_update(when).next_update(when + dt.timedelta(days=7))
        for sn in serials:
            b = b.add_revoked_certificate(x509.RevokedCertificateBuilder().serial_number(sn)
                                          .revocation_date(when).build())
        return b.sign(self.key, hashes.SHA256()).public_bytes(serialization.Encoding.DER)


class TSA:
    def __init__(self, root: CA, cn="Test TSA", nb=None, na=None, eku=True, eku_critical=True, extra_eku=False):
        self.root = root
        nb = nb or dt.datetime(2021, 1, 1, tzinfo=UTC); na = na or dt.datetime(2035, 1, 1, tzinfo=UTC)
        self.key, self.cert = root.issue(cn, nb, na, eku=eku, eku_critical=eku_critical, extra_eku=extra_eku)
        self.serial = 1

    def respond(self, req_bytes: bytes, gen_time: dt.datetime, accuracy=(1, None, None), override_digest=None,
                status="granted", include_certs=True, tamper_sig=False) -> bytes:
        if status != "granted":
            return tsp.TimeStampResp({"status": {"status": status}}).dump()
        req = tsp.TimeStampReq.load(req_bytes)
        mi = req["message_imprint"]
        hm = override_digest if override_digest is not None else mi["hashed_message"].native
        self.serial += 1
        ti = {"version": "v1", "policy": "1.2.3.4.5",
              "message_imprint": {"hash_algorithm": {"algorithm": "sha256"}, "hashed_message": hm},
              "serial_number": self.serial, "gen_time": gen_time.astimezone(UTC), "nonce": req["nonce"].native}
        if accuracy is not None:
            s, ms, us = accuracy
            a = {}
            if s is not None: a["seconds"] = s
            if ms is not None: a["millis"] = ms
            if us is not None: a["micros"] = us
            ti["accuracy"] = a
        tst = tsp.TSTInfo(ti)
        tst_der = tst.dump()
        der = self.cert.public_bytes(serialization.Encoding.DER)
        acert = ax509.Certificate.load(der)
        attrs = cms.CMSAttributes([
            cms.CMSAttribute({"type": "content_type", "values": ["tst_info"]}),
            cms.CMSAttribute({"type": "message_digest", "values": [hashlib.sha256(tst_der).digest()]}),
            cms.CMSAttribute({"type": "signing_certificate_v2", "values": [
                {"certs": [{"cert_hash": hashlib.sha256(der).digest()}]}]}),
        ])
        sig = self.key.sign(attrs.dump(), padding.PKCS1v15(), hashes.SHA256())
        if tamper_sig:
            sig = bytes([sig[0] ^ 1]) + sig[1:]
        si = cms.SignerInfo({
            "version": "v1",
            "sid": cms.SignerIdentifier({"issuer_and_serial_number": {"issuer": acert.issuer, "serial_number": acert.serial_number}}),
            "digest_algorithm": {"algorithm": "sha256"},
            "signed_attrs": attrs,
            "signature_algorithm": {"algorithm": "rsassa_pkcs1v15"},
            "signature": sig,
        })
        sd = cms.SignedData({
            "version": "v3",
            "digest_algorithms": [{"algorithm": "sha256"}],
            "encap_content_info": {"content_type": "tst_info", "content": cms.ParsableOctetString(tst_der)},
            "certificates": [acert] if include_certs else None,
            "signer_infos": [si],
        })
        tok = cms.ContentInfo({"content_type": "signed_data", "content": sd})
        return tsp.TimeStampResp({"status": {"status": "granted"}, "time_stamp_token": tok}).dump()


class SubCA(CA):
    """由上级 CA 签发的中间 CA（测试路径约束用）。"""
    def __init__(self, parent: CA, cn: str, path_length=None):
        self.key, self.cert = parent.issue(cn, dt.datetime(2020, 6, 1, tzinfo=UTC), dt.datetime(2039, 1, 1, tzinfo=UTC),
                                           ca=True, eku=False, path_length=path_length)
