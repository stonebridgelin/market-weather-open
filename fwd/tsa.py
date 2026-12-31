"""RFC 3161 时间戳（设计 4.3）：请求、取得时核验与保全、到期复核。

- 请求：messageImprint = SHA-256，hashedMessage = attest_hash 的 32 字节原值；随机 63 位 nonce（最高位置 1）；certReq = true。
- 核验：状态 granted；消息摘要、nonce 与请求一致；CMS 签名（signedAttrs 的 messageDigest、contentType、
  签名者证书绑定 ESSCertID/ESSCertIDv2、签名值）；签名者证书含 timeStamping 用途；证书链建到
  **签发时登记 SHA-256 的根证书**（不信任响应附带的根），各证书在 genTime 时有效；若存了 CRL，
  签名者证书在 genTime 前被吊销则无效。
- 保守时间 = genTime + accuracy；无 accuracy 时用登记的策略精度；两者都没有 → 证据不足。
"""
from __future__ import annotations
from .fsio import write_new, LocalStoreError
import datetime as dt
import hashlib, json, os, secrets
from asn1crypto import tsp, cms, algos, core, x509 as ax509, crl as acrl
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa, ec
from cryptography.x509.oid import ExtendedKeyUsageOID

UTC = dt.timezone.utc


# ---------------------------------------------------------------- 请求
def make_request(digest: bytes, nonce: int | None = None) -> tuple[bytes, int]:
    if len(digest) != 32:
        raise ValueError("hashedMessage 必须是 32 字节 SHA-256 原值")
    nonce = nonce if nonce is not None else secrets.randbits(63) | (1 << 62)
    req = tsp.TimeStampReq({
        "version": "v1",
        "message_imprint": {"hash_algorithm": {"algorithm": "sha256"}, "hashed_message": digest},
        "nonce": nonce,
        "cert_req": True,
    })
    return req.dump(), nonce


def urllib_post(url: str, data: bytes, timeout: float, *, _allow=None, _ssl_context=None):
    """TSA 请求只发往登记原址，不重发到任何跳转目标。"""
    import http.client
    from urllib.parse import urlsplit
    from .config import load_params

    allowed = _allow if _allow is not None else {s["url"] for s in load_params()["tsa"]}
    if url not in allowed or any(ord(c) <= 32 or ord(c) == 127 or c in "#\\" for c in url):
        raise ValueError("TSA 地址未登记")
    target = urlsplit(url)
    if (target.scheme not in ("http", "https") or not target.hostname or target.username is not None
            or target.port == 0 or target.netloc.endswith(":")):
        raise ValueError("TSA 地址非法")
    if target.scheme == "https":
        conn = http.client.HTTPSConnection(target.hostname, target.port, timeout=timeout, context=_ssl_context)
    else:
        conn = http.client.HTTPConnection(target.hostname, target.port, timeout=timeout)
    try:
        path = (target.path or "/") + ("?" + target.query if target.query else "")
        conn.request("POST", path, data, headers={"Content-Type": "application/timestamp-query",
                                                 "Accept": "application/timestamp-reply",
                                                 "User-Agent": "market_weather R-fwd recorder"})
        with conn.getresponse() as response:
            if not 200 <= response.status < 300:
                raise ValueError("TSA 响应状态异常")
            limit = 1024 * 1024
            body = response.read(limit + 1)
            if len(body) > limit or response.length:
                raise ValueError("TSA 响应超限或不完整")
            return response.status, {k.lower(): v for k, v in response.headers.items()}, body
    finally:
        conn.close()


def urllib_get_bytes(url: str, timeout: float = 30, *, _ssl_context=None) -> bytes:
    """CRL 来自已预核验的证书，允许两跳，进入 HTTPS 后禁止降级。"""
    import http.client
    import time
    from urllib.parse import urljoin, urlsplit

    deadline = time.monotonic() + timeout
    secure = False
    limit = 16 * 1024 * 1024
    for hop in range(3):
        if not url or any(ord(c) <= 32 or ord(c) == 127 or c in "#\\" for c in url):
            raise ValueError("CRL 地址非法")
        if hop:
            url = urljoin(previous, url)
        target = urlsplit(url)
        if (target.scheme not in ("http", "https") or not target.hostname or target.username is not None
                or target.port == 0 or target.netloc.endswith(":") or (secure and target.scheme != "https")):
            raise ValueError("CRL 地址或协议非法")
        secure = target.scheme == "https"
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("CRL 请求超时")
        if secure:
            conn = http.client.HTTPSConnection(target.hostname, target.port, timeout=remaining, context=_ssl_context)
        else:
            conn = http.client.HTTPConnection(target.hostname, target.port, timeout=remaining)
        try:
            path = (target.path or "/") + ("?" + target.query if target.query else "")
            conn.request("GET", path, headers={"User-Agent": "market_weather"})
            with conn.getresponse() as response:
                if response.status in (301, 302, 303, 307, 308):
                    locations = response.headers.get_all("Location", [])
                    if hop == 2 or len(locations) != 1:
                        raise ValueError("CRL 跳转不合规")
                    previous, url = url, locations[0]
                    continue
                if not 200 <= response.status < 300:
                    raise ValueError("CRL 响应状态异常")
                body = response.read(limit + 1)
                if len(body) > limit or response.length:
                    raise ValueError("CRL 响应超限或不完整")
                return body
        finally:
            conn.close()


# ---------------------------------------------------------------- 证书工具
def load_pems(paths: list[str]) -> list[x509.Certificate]:
    out = []
    for p in paths:
        with open(p, "rb") as f:
            b = f.read()
        out.extend(x509.load_pem_x509_certificates(b) if b"BEGIN" in b else [x509.load_der_x509_certificate(b)])
    return out


def cert_sha256(c: x509.Certificate) -> str:
    return hashlib.sha256(c.public_bytes(serialization.Encoding.DER)).hexdigest()


def _nb(c):
    return c.not_valid_before_utc if hasattr(c, "not_valid_before_utc") else c.not_valid_before.replace(tzinfo=UTC)


def _na(c):
    return c.not_valid_after_utc if hasattr(c, "not_valid_after_utc") else c.not_valid_after.replace(tzinfo=UTC)


def _verify_sig(pub, sig: bytes, data: bytes, sig_algo: str, digest_algo: str, pss_params=None):
    h = {"sha256": hashes.SHA256(), "sha384": hashes.SHA384(), "sha512": hashes.SHA512(), "sha1": hashes.SHA1()}[digest_algo]
    if isinstance(pub, rsa.RSAPublicKey):
        if "pss" in sig_algo:
            mgf_h = h
            salt = padding.PSS.AUTO
            if pss_params is not None:
                mgf_h = {"sha256": hashes.SHA256(), "sha384": hashes.SHA384(), "sha512": hashes.SHA512()}[
                    pss_params["mask_gen_algorithm"]["parameters"]["algorithm"].native]
                salt = pss_params["salt_length"].native
            pub.verify(sig, data, padding.PSS(mgf=padding.MGF1(mgf_h), salt_length=salt), h)
        else:
            pub.verify(sig, data, padding.PKCS1v15(), h)
    elif isinstance(pub, ec.EllipticCurvePublicKey):
        pub.verify(sig, data, ec.ECDSA(h))
    else:
        raise ValueError("不支持的签名者公钥类型")


def _can_sign_certs(c: x509.Certificate) -> bool:
    """颁发者证书：basicConstraints CA = true；若有 keyUsage，须含 keyCertSign。"""
    try:
        if not c.extensions.get_extension_for_class(x509.BasicConstraints).value.ca:
            return False
    except x509.ExtensionNotFound:
        return False
    try:
        if not c.extensions.get_extension_for_class(x509.KeyUsage).value.key_cert_sign:
            return False
    except x509.ExtensionNotFound:
        pass
    return True


_KNOWN_CRITICAL = {x509.BasicConstraints.oid, x509.KeyUsage.oid, x509.ExtendedKeyUsage.oid}


def _path_checks(chain: list[x509.Certificate]) -> str | None:
    """RFC 5280 §6.1.4 的路径约束：
    - pathLenConstraint：位置 k（叶为 0）的 CA 证书之下的非自签发中间 CA 个数不得超过其 pathLen；
    - 任何证书含本实现不处理的 critical 扩展（如 nameConstraints、policyConstraints）→ 拒绝（不静默忽略）。"""
    for k, c in enumerate(chain):
        for ext in c.extensions:
            if ext.critical and ext.oid not in _KNOWN_CRITICAL:
                return f"证书 {c.subject.rfc4514_string()} 含未处理的 critical 扩展 {ext.oid.dotted_string}"
        if k == 0:
            continue
        try:
            bc = c.extensions.get_extension_for_class(x509.BasicConstraints).value
        except x509.ExtensionNotFound:
            return f"颁发者证书 {c.subject.rfc4514_string()} 没有 basicConstraints"
        below = sum(1 for j in range(1, k) if chain[j].subject != chain[j].issuer)
        if bc.path_length is not None and below > bc.path_length:
            return f"违反路径长度约束：{c.subject.rfc4514_string()} 的 pathLen={bc.path_length}，其下有 {below} 个中间 CA"
    return None


def build_chain(leaf: x509.Certificate, pool: list[x509.Certificate], roots: list[x509.Certificate],
                at: dt.datetime) -> tuple[list[x509.Certificate], str | None]:
    """从签名者证书向上建链，直到登记的根。返回 (链, 错误)。根只来自 roots（登记），pool 只作中间证书。"""
    chain = [leaf]
    cur = leaf
    root_fps = {cert_sha256(r) for r in roots}
    for _ in range(8):
        if not (_nb(cur) <= at <= _na(cur)):
            return chain, f"证书 {cur.subject.rfc4514_string()} 在 genTime 不在有效期内"
        # 先找登记根
        for r in roots:
            if r.subject == cur.issuer:
                try:
                    cur.verify_directly_issued_by(r)
                except Exception:
                    continue
                if not (_nb(r) <= at <= _na(r)):
                    return chain, "根证书在 genTime 不在有效期内"
                if not _can_sign_certs(r):
                    return chain, "根证书不是可签发证书的 CA"
                chain.append(r)
                return chain, _path_checks(chain)
        if cert_sha256(cur) in root_fps:
            return chain, _path_checks(chain)
        nxt = None
        for c in pool:
            if c.subject == cur.issuer and c != cur and cert_sha256(c) not in root_fps:
                try:
                    cur.verify_directly_issued_by(c)
                except Exception:
                    continue
                if not _can_sign_certs(c):
                    continue
                nxt = c
                break
        if nxt is None:
            return chain, "无法建链到登记的根证书"
        chain.append(nxt)
        cur = nxt
    return chain, "证书链过长"


# ---------------------------------------------------------------- 核验
def verify_response(resp_bytes: bytes, digest: bytes, nonce: int | None, roots: list[x509.Certificate],
                    intermediates: list[x509.Certificate] | None = None, crl_bytes: list[bytes] | None = None,
                    policy_accuracy_s: float | None = None) -> dict:
    """返回核验结果 dict：valid（密码学有效且绑定）、gen_time、accuracy_s、accuracy_source、
    conservative_time（ISO 或 None）、evidence（"ok" / "证据不足"）、errors。"""
    out = dict(valid=False, gen_time=None, accuracy_s=None, accuracy_source=None, conservative_time=None,
               evidence="证据不足", errors=[], policy=None, serial=None, signer=None, chain=[], signer_cert_der=None,
               chain_pem=None, chain_sha256=[], crl=[])
    E = out["errors"]
    try:
        r = tsp.TimeStampResp.load(resp_bytes)
        st = r["status"]["status"].native
        if st not in ("granted", "granted_with_mods"):
            E.append(f"状态 {st}")
            return out
        tok = r["time_stamp_token"]
        if tok["content_type"].native != "signed_data":
            E.append("令牌不是 SignedData"); return out
        sd = tok["content"]
        eci = sd["encap_content_info"]
        if eci["content_type"].native != "tst_info":
            E.append("封装内容不是 TSTInfo"); return out
        tst_bytes = eci["content"].contents
        ti = eci["content"].parsed
        mi = ti["message_imprint"]
        if mi["hash_algorithm"]["algorithm"].native != "sha256":
            E.append("messageImprint 算法不是 SHA-256")
        if mi["hashed_message"].native != digest:
            E.append("messageImprint 与请求摘要不符")
        if nonce is not None and ti["nonce"].native != nonce:
            E.append("nonce 不符")
        gt = ti["gen_time"].native
        out["gen_time"] = gt.astimezone(UTC).isoformat(timespec="microseconds")
        out["policy"] = ti["policy"].dotted
        out["serial"] = str(ti["serial_number"].native)
        acc = ti["accuracy"]
        if acc.native is not None:
            a = acc.native
            out["accuracy_s"] = (a.get("seconds") or 0) + (a.get("millis") or 0) / 1e3 + (a.get("micros") or 0) / 1e6
            out["accuracy_source"] = "token"
        elif policy_accuracy_s is not None:
            out["accuracy_s"] = float(policy_accuracy_s)
            out["accuracy_source"] = "registered_policy"
        # 签名者
        sis = sd["signer_infos"]
        if len(sis) != 1:
            E.append("签名者数量不是 1"); return out
        si = sis[0]
        certs = [x509.load_der_x509_certificate(c.chosen.dump()) for c in (sd["certificates"] or [])
                 if c.name == "certificate"]
        pool = certs + list(intermediates or [])
        sid = si["sid"]
        signer = None
        for c in pool:
            ac = ax509.Certificate.load(c.public_bytes(serialization.Encoding.DER))
            if sid.name == "issuer_and_serial_number":
                if ac.issuer == sid.chosen["issuer"] and ac.serial_number == sid.chosen["serial_number"].native:
                    signer = c; break
            else:
                if ac.key_identifier == sid.chosen.native:
                    signer = c; break
        if signer is None:
            E.append("响应中找不到签名者证书"); return out
        der = signer.public_bytes(serialization.Encoding.DER)
        out["signer"] = signer.subject.rfc4514_string()
        out["signer_cert_der"] = der.hex()
        dalg = si["digest_algorithm"]["algorithm"].native
        sattrs = si["signed_attrs"]
        if not sattrs:
            E.append("缺少 signedAttrs"); return out
        attrs = {a["type"].native: a["values"] for a in sattrs}
        if attrs.get("content_type") is None or attrs["content_type"][0].native != "tst_info":
            E.append("signedAttrs contentType 不是 TSTInfo")
        md = hashlib.new(dalg, tst_bytes).digest()
        if attrs.get("message_digest") is None or attrs["message_digest"][0].native != md:
            E.append("signedAttrs messageDigest 与 TSTInfo 不符")
        # ESS 证书绑定（RFC 2634/5035）：certs 列表的第一个 ESSCertID 标识签名证书；若带 issuerSerial 也须一致
        bound = False
        asig = ax509.Certificate.load(der)

        def _ess_ok(cid, hash_alg):
            if hashlib.new(hash_alg, der).digest() != cid["cert_hash"].native:
                return False
            iss = cid["issuer_serial"]
            if iss.native is not None:
                if iss["serial_number"].native != asig.serial_number:
                    return False
                names = [g.chosen for g in iss["issuer"] if g.name == "directory_name"]
                if names and names[0] != asig.issuer:
                    return False
            return True
        if "signing_certificate_v2" in attrs:
            lst = attrs["signing_certificate_v2"][0]["certs"]
            if len(lst):
                cid = lst[0]
                ha = cid["hash_algorithm"]["algorithm"].native if cid["hash_algorithm"].native else "sha256"
                bound = _ess_ok(cid, ha)
        elif "signing_certificate" in attrs:
            lst = attrs["signing_certificate"][0]["certs"]
            if len(lst):
                bound = _ess_ok(lst[0], "sha1")
        if not bound:
            E.append("签名者证书未被 ESSCertID（首项）绑定")
        data = sattrs.dump()
        data = b"\x31" + data[1:]                      # [0] IMPLICIT → SET OF
        salg = si["signature_algorithm"]
        try:
            name = salg["algorithm"].native
            pss = salg["parameters"] if name == "rsassa_pss" else None
            halg = pss["hash_algorithm"]["algorithm"].native if pss is not None else (
                dalg if name in ("rsassa_pkcs1v15", "rsaes_pkcs1v15") else salg.hash_algo)
            _verify_sig(signer.public_key(), si["signature"].native, data, salg.signature_algo, halg, pss)
        except Exception as e:
            E.append(f"签名无效：{type(e).__name__}")
        # 用途（RFC 3161 §2.3）：扩展密钥用途必须存在、标为 critical，且只含 timeStamping
        try:
            eku = signer.extensions.get_extension_for_class(x509.ExtendedKeyUsage)
            if not eku.critical:
                E.append("签名者证书的扩展密钥用途未标为 critical")
            if list(eku.value) != [ExtendedKeyUsageOID.TIME_STAMPING]:
                E.append("签名者证书的扩展密钥用途不是专用 timeStamping")
        except x509.ExtensionNotFound:
            E.append("签名者证书没有扩展密钥用途")
        # 链（在 genTime 核验）
        chain, err = build_chain(signer, pool, roots, gt)
        out["chain"] = [c.subject.rfc4514_string() for c in chain]
        out["chain_pem"] = b"".join(c.public_bytes(serialization.Encoding.PEM) for c in chain).decode("ascii")
        out["chain_sha256"] = [cert_sha256(c) for c in chain]
        if err:
            E.append(err)
        # 吊销（RFC 5280 §6.3）：CRL 须由签名者证书的颁发者签发、签名有效，才用于判断；否则只记"CRL 不适用"
        out["crl"] = []
        issuer = chain[1] if len(chain) > 1 else None
        for cb in (crl_bytes or []):
            cl = None
            for loader in (x509.load_der_x509_crl, x509.load_pem_x509_crl):
                try:
                    cl = loader(cb); break
                except Exception:
                    continue
            if cl is None:
                out["crl"].append("无法解析"); continue
            if issuer is None or cl.issuer != signer.issuer or not cl.is_signature_valid(issuer.public_key()):
                out["crl"].append("颁发者或签名不符，不适用"); continue
            out["crl"].append("适用")
            rv = cl.get_revoked_certificate_by_serial_number(signer.serial_number)
            if rv is not None:
                rd = rv.revocation_date_utc if hasattr(rv, "revocation_date_utc") else rv.revocation_date.replace(tzinfo=UTC)
                if rd <= gt:
                    E.append("签名者证书在 genTime 之前已被吊销")
        out["valid"] = not E
        if out["valid"] and out["accuracy_s"] is not None:
            ct = gt + dt.timedelta(seconds=out["accuracy_s"])
            out["conservative_time"] = ct.astimezone(UTC).isoformat(timespec="microseconds")
            out["evidence"] = "ok"
        elif out["valid"]:
            out["evidence"] = "证据不足"
    except Exception as e:  # 解析失败
        E.append(f"解析失败：{type(e).__name__}: {e}")
    return out


def crl_urls(cert_der_hex: str | None) -> list[str]:
    if not cert_der_hex:
        return []
    c = x509.load_der_x509_certificate(bytes.fromhex(cert_der_hex))
    try:
        dp = c.extensions.get_extension_for_class(x509.CRLDistributionPoints).value
    except x509.ExtensionNotFound:
        return []
    urls = []
    for p in dp:
        for n in (p.full_name or []):
            if isinstance(n, x509.UniformResourceIdentifier) and n.value.startswith("http"):
                urls.append(n.value)
    return urls


def response_certs_pem(resp_bytes: bytes) -> bytes:
    try:
        sd = tsp.TimeStampResp.load(resp_bytes)["time_stamp_token"]["content"]
        out = b""
        for c in (sd["certificates"] or []):
            if c.name == "certificate":
                out += x509.load_der_x509_certificate(c.chosen.dump()).public_bytes(serialization.Encoding.PEM)
        return out
    except Exception:
        return b""


# ---------------------------------------------------------------- 取得（主→备，超时，期限）
def _next_index(outdir: str) -> int:
    """跨重试唯一的序号：取已有 .tsq 文件的最大序号 + 1（只追加，不覆盖旧文件）。"""
    n = 0
    for fn in os.listdir(outdir):
        if fn.endswith(".tsq"):
            try:
                n = max(n, int(fn[:-4].rsplit("_", 1)[1]))
            except (IndexError, ValueError):
                pass
    return n + 1


def acquire(digest: bytes, services: list[dict], roots_by: dict, inter_by: dict, deadline: dt.datetime,
            outdir: str, clock, post=urllib_post, fetch=urllib_get_bytes, timeout: float = 30, attempts: int = 3,
            log=print, compromised: dict | None = None) -> list[dict]:
    """依次请求各服务，取得**合格**令牌（有效、证据充足、保守时间 ≤ 期限）即停。
    - 主服务的令牌有效但证据不足、或保守时间越过期限：继续请求备服务（不同服务的精度不同）；
    - 期限已过时（补写或旧日归档）：只需取得一张有效令牌作记录（不按时）；
    - 文件名跨重试唯一，只追加，从不覆盖已保存的请求、令牌与核验结果。
    - 已登记的泄露（I6-I01）：每次请求前按当时时刻判断，泄露时点不晚于现在的服务不再请求；收到令牌后按
      同一登记与令牌 genTime 判断，泄露时点不晚于 genTime 的令牌记"证据不足（已登记泄露）"，继续请求下一个服务。
    返回本次所有尝试的记录（含无效的，只记日志）。"""
    from .timeutil import parse_iso
    comp = {k: parse_iso(v) for k, v in (compromised or {}).items()}
    os.makedirs(outdir, exist_ok=True)
    recs = []
    late_mode = clock.now() > deadline
    for svc in services:
        for k in range(attempts):
            if not late_mode and clock.now() > deadline:
                log(f"已过存证期限，停止请求（{svc['name']} 第 {k + 1} 次前）")
                return recs
            if svc["name"] in comp and comp[svc["name"]] <= clock.now():
                log(f"{svc['name']} 已登记泄露（{comp[svc['name']].isoformat()} 不晚于现在），改请求下一个服务")
                break
            tag = f"{svc['name']}_{_next_index(outdir)}"
            req, nonce = make_request(digest)
            write_new(os.path.join(outdir, tag + ".tsq"), req)
            rec = dict(tsa=svc["name"], tag=tag, nonce=str(nonce), requested_at=clock.now().isoformat())
            try:
                st, hd, body = post(svc["url"], req, timeout)
            except Exception as e:
                rec.update(ok=False, error=f"请求失败：{type(e).__name__}: {e}")
                recs.append(rec); _wj(outdir, tag, rec); log(rec["error"]); continue
            rec["received_at"] = clock.now().isoformat()
            write_new(os.path.join(outdir, tag + ".tsr"), body)
            rec["tsr_sha256"] = hashlib.sha256(body).hexdigest()
            pem = response_certs_pem(body)
            if pem:
                write_new(os.path.join(outdir, tag + "_resp_certs.pem"), pem)
            pre = verify_response(body, digest, nonce, roots_by.get(svc["name"], []), inter_by.get(svc["name"], []),
                                  None, svc.get("policy_accuracy_seconds"))
            crls = []
            urls = crl_urls(pre.get("signer_cert_der")) if pre["valid"] else []
            for i, u in enumerate(urls):
                try:
                    cb = fetch(u, timeout)
                    write_new(os.path.join(outdir, f"{tag}_crl{i}.crl"), cb)
                    crls.append(cb)
                except LocalStoreError:
                    raise
                except Exception as e:
                    rec.setdefault("crl_errors", []).append(f"crl#{i}: {type(e).__name__}")
            v = verify_response(body, digest, nonce, roots_by.get(svc["name"], []), inter_by.get(svc["name"], []),
                                crls, svc.get("policy_accuracy_seconds")) if crls else pre
            if v.get("chain_pem"):                     # 实际采用的完整证书链（叶 → 中间 → 登记根）
                write_new(os.path.join(outdir, tag + "_chain_used.pem"), v["chain_pem"].encode("ascii"))
            v = {k2: v2 for k2, v2 in v.items() if k2 not in ("signer_cert_der", "chain_pem")}
            if v.get("valid") and v.get("gen_time") and svc["name"] in comp \
                    and comp[svc["name"]] <= dt.datetime.fromisoformat(v["gen_time"]):
                v["evidence"] = "compromised"                # 与 evaluate_saved 同一口径：泄露时点不晚于 genTime
            rec.update(ok=v["valid"], verify=v, revocation="crl_saved" if crls else "unavailable", http_status=st)
            recs.append(rec); _wj(outdir, tag, rec)
            if not v["valid"]:
                continue                                  # 无效：同一服务再试
            if v["evidence"] == "compromised":
                log(f"{svc['name']} 令牌签发时该服务已登记泄露，改请求下一个服务")
                break
            if late_mode:
                return recs                               # 期限后只需一张有效令牌作记录
            if v["evidence"] == "ok" and dt.datetime.fromisoformat(v["conservative_time"]) <= deadline:
                return recs                               # 合格
            log(f"{svc['name']} 令牌有效但{'证据不足' if v['evidence'] != 'ok' else '保守时间晚于期限'}，改请求下一个服务")
            break
    return recs


def _wj(outdir, tag, rec):
    write_new(os.path.join(outdir, tag + ".verify.json"),
              json.dumps(rec, ensure_ascii=False, indent=1, default=str).encode("utf-8"))


# ---------------------------------------------------------------- 已保存证据的统一复核（每日存证与 C1 共用，I3-B02）
def evaluate_saved(files: dict, expected_hex: str, deadline: dt.datetime, P: dict, roots_by: dict, inter_by: dict,
                   compromised: dict | None = None, strict: bool = False) -> list[dict]:
    """files：{文件名: 字节}（同一目录内的 <tag>.tsq、<tag>.tsr、<tag>_crl*.crl）。逐张令牌复核：
    请求摘要与 nonce 取自保存的 .tsq；已保存的 CRL 一并用于吊销判断（只采信颁发者签发且签名有效的）；
    已公布的 TSA 密钥泄露（泄露时刻不晚于 genTime）→ 证据不足；保守时间 ≤ 期限（strict 时 < 期限）才合格。"""
    from asn1crypto import tsp as _tsp
    from .timeutil import parse_iso
    svc = {s_["name"]: s_ for s_ in P["tsa"]}
    out = []
    for fn in sorted(files):
        if not fn.endswith(".tsr"):
            continue
        tag = fn[:-4]
        name = tag.rsplit("_", 1)[0]
        if name not in svc:
            out.append(dict(tag=tag, ok=False, valid=False, why="服务不在允许名单")); continue
        q = files.get(tag + ".tsq")
        try:
            req = _tsp.TimeStampReq.load(q)
            qd, nonce = req["message_imprint"]["hashed_message"].native, req["nonce"].native
        except Exception:
            out.append(dict(tag=tag, ok=False, valid=False, why="缺少或无法解析对应的请求 .tsq")); continue
        crls = [files[g] for g in sorted(files) if g.startswith(tag + "_crl")]
        v = verify_response(files[fn], qd, nonce, roots_by.get(name, []), inter_by.get(name, []), crls,
                            svc[name].get("policy_accuracy_seconds"))
        c = dict(tag=tag, tsa=name, valid=v["valid"], evidence=v["evidence"], conservative_time=v["conservative_time"],
                 gen_time=v["gen_time"], errors=v["errors"], crl=v.get("crl"), request_digest=qd.hex(),
                 other_digest=qd.hex() != expected_hex)
        if compromised and name in compromised and v["gen_time"]:
            if parse_iso(compromised[name]) <= parse_iso(v["gen_time"]):
                c["evidence"] = "证据不足"; c["errors"] = c["errors"] + ["TSA 密钥泄露日不晚于 genTime"]
        ct = parse_iso(c["conservative_time"]) if c["conservative_time"] else None
        c["ok"] = bool(not c["other_digest"] and c["valid"] and c["evidence"] == "ok" and ct is not None
                       and (ct < deadline if strict else ct <= deadline))
        out.append(c)
    return sorted(out, key=lambda c: c.get("conservative_time") or "9")
