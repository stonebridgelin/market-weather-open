"""R-fwd 上线验收辅助（不属于冻结的记录器文件；只做探测与记录，不写载荷、不推送）。

用法（项目根目录，Windows 终端）：
  .venv\\Scripts\\python.exe tools\\fwd_acceptance.py tsa            # 两家时间戳服务：取令牌、追证书链到根、核验
  .venv\\Scripts\\python.exe tools\\fwd_acceptance.py fetch          # 三个数据源各取一次
  .venv\\Scripts\\python.exe tools\\fwd_acceptance.py watch          # 美东 16:00–18:45 每 5 分钟取一次，记录最新观测日首次出现的时刻
  .venv\\Scripts\\python.exe tools\\fwd_acceptance.py root digicert <根证书网址>   # 下载根证书，核对自签名，用它核验最近一次探测令牌
  .venv\\Scripts\\python.exe tools\\fwd_acceptance.py probe <TSA 网址> ...       # 只看其他时间戳服务的令牌带不带 accuracy（供决策，不登记）
结果写到 data\\forward\\acceptance\\（只追加或新建）。
"""
from __future__ import annotations
import csv, datetime as dt, hashlib, json, os, secrets, sys, time
from zoneinfo import ZoneInfo

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, ".."))
sys.path.insert(0, ROOT)
from fwd import config as CF, tsa as TS, sources as SR       # noqa: E402

OUT = os.path.join(ROOT, "data", "forward", "acceptance")
ET = ZoneInfo("America/New_York")


def now():
    return dt.datetime.now(dt.timezone.utc)


def _load_any(b: bytes):
    from cryptography import x509
    try:
        return [x509.load_der_x509_certificate(b)]
    except Exception:
        pass
    try:
        return x509.load_pem_x509_certificates(b)
    except Exception:
        pass
    try:                                    # PKCS#7 证书包（.p7c）
        from cryptography.hazmat.primitives.serialization import pkcs7
        try:
            return pkcs7.load_der_pkcs7_certificates(b)
        except Exception:
            return pkcs7.load_pem_pkcs7_certificates(b)
    except Exception:
        return []


def _aia(c):
    from cryptography import x509
    from cryptography.x509.oid import AuthorityInformationAccessOID as A
    try:
        v = c.extensions.get_extension_for_class(x509.AuthorityInformationAccess).value
    except x509.ExtensionNotFound:
        return []
    return [d.access_location.value for d in v if d.access_method == A.CA_ISSUERS
            and isinstance(d.access_location, x509.UniformResourceIdentifier)]


def _self_signed(c):
    if c.issuer != c.subject:
        return False
    try:
        c.verify_directly_issued_by(c); return True
    except Exception:
        return False


def _issued_by(child, parent):
    try:
        child.verify_directly_issued_by(parent); return True
    except Exception:
        return False


def chase_chain(certs, log):
    """从响应里的证书出发，按 AIA caIssuers 下载上级证书，直到自签名根（最多 5 层）。"""
    from cryptography.hazmat.primitives import serialization
    pool = list(certs)
    leafs = [c for c in certs if not any(_issued_by(o, c) for o in certs if o is not c)] or certs
    chain = [leafs[0]]
    for _ in range(6):
        cur = chain[-1]
        if _self_signed(cur):
            break
        parent = next((p for p in pool if p is not cur and _issued_by(cur, p)), None)
        if parent is None:
            for u in _aia(cur):
                try:
                    got = _load_any(TS.urllib_get_bytes(u, 30))
                    log(f"    AIA 下载 {u}：{len(got)} 张证书")
                    pool += got
                except Exception as e:
                    log(f"    AIA 下载失败 {u}：{type(e).__name__}: {e}")
            parent = next((p for p in pool if p is not cur and _issued_by(cur, p)), None)
        if parent is None:
            log(f"    找不到 {cur.issuer.rfc4514_string()} 的证书（需要从服务商官网下载根证书）")
            break
        chain.append(parent)
    pem = lambda c: c.public_bytes(serialization.Encoding.PEM)
    return chain, pem


def cmd_tsa(a):
    P = CF.load_params()
    for svc in P["tsa"]:
        name = svc["name"]
        d = os.path.join(OUT, "tsa", name, now().strftime("%Y%m%dT%H%M%SZ"))
        os.makedirs(d, exist_ok=True)
        lines = []
        log = lambda m: (print(m), lines.append(m))
        log(f"== {name} {svc['url']}")
        digest = secrets.token_bytes(32)
        req, nonce = TS.make_request(digest)
        open(os.path.join(d, "probe.tsq"), "xb").write(req)
        t0 = now()
        try:
            st, hd, body = TS.urllib_post(svc["url"], req, 30)
        except Exception as e:
            log(f"  请求失败：{type(e).__name__}: {e}")
            open(os.path.join(d, "log.txt"), "x", encoding="utf-8").write("\n".join(lines)); continue
        t1 = now()
        open(os.path.join(d, "probe.tsr"), "xb").write(body)
        log(f"  HTTP {st}，耗时 {(t1 - t0).total_seconds():.2f} 秒，响应 {len(body)} 字节")
        certs = _load_any(TS.response_certs_pem(body))
        log(f"  响应内证书 {len(certs)} 张：" + "; ".join(c.subject.rfc4514_string() for c in certs))
        chain, pem = chase_chain(certs, log)
        for i, c in enumerate(chain):
            role = "根（自签名）" if _self_signed(c) else ("签名者" if i == 0 else "中间")
            fn = os.path.join(d, f"chain_{i}.pem")
            open(fn, "xb").write(pem(c))
            log(f"  链[{i}] {role}：{c.subject.rfc4514_string()}  有效期至 {c.not_valid_after_utc.date()}  "
                f"SHA-256 {TS.cert_sha256(c)}")
        roots = [c for c in chain if _self_signed(c)]
        inter = [c for c in chain[1:] if not _self_signed(c)]
        v = TS.verify_response(body, digest, nonce, roots, inter, None, svc.get("policy_accuracy_seconds"))
        log(f"  核验：valid={v['valid']} evidence={v['evidence']} genTime={v['gen_time']} "
            f"accuracy={v['accuracy_s']}（{v['accuracy_source']}）保守时间={v['conservative_time']} policy={v['policy']}")
        if v["errors"]:
            log("  问题：" + "；".join(v["errors"]))
        if v["gen_time"]:
            skew = (dt.datetime.fromisoformat(v["gen_time"]) - t1).total_seconds()
            log(f"  genTime 与本机收到时刻相差 {skew:+.2f} 秒（正数 = 服务器时间晚于本机）")
        open(os.path.join(d, "log.txt"), "x", encoding="utf-8").write("\n".join(lines))
        json.dump(dict(service=name, verify={k: v[k] for k in v if k not in ("signer_cert_der", "chain_pem")},
                       root_sha256=[TS.cert_sha256(c) for c in roots]),
                  open(os.path.join(d, "result.json"), "x", encoding="utf-8"), ensure_ascii=False, indent=1, default=str)
        print(f"  → 已保存到 {d}")


VIX_YAHOO = "https://query1.finance.yahoo.com/v8/finance/chart/%5EVIX?range=5d&interval=1d"


def _vix_yahoo_candidate():
    """候选来源观察（2026-10-28 加，只记录，不进入记录器）：Yahoo ^VIX 当日收盘何时出现。
    cache 栏记 meta.regularMarketTime（美东），用于判断是否已是收盘值。"""
    t0 = now()
    r = dict(at_utc=t0.isoformat(timespec="seconds"), at_et=t0.astimezone(ET).isoformat(timespec="seconds"),
             source="vix_yahoo_candidate")
    try:
        st, hd, body = SR.urllib_get(VIX_YAHOO, 30)
        t1 = now()
        d = json.loads(body.decode("utf-8"))["chart"]["result"][0]
        meta = d.get("meta", {})
        if meta.get("symbol") != "^VIX":
            raise ValueError(f"代码不符：{meta.get('symbol')}")
        out = {}
        for t, c in zip(d.get("timestamp") or [], d["indicators"]["quote"][0]["close"]):
            if c is not None:
                out[dt.datetime.fromtimestamp(int(t), tz=dt.timezone.utc).astimezone(ET).date()] = float(c)
        last = max(out)
        rmt = meta.get("regularMarketTime")
        rmt = dt.datetime.fromtimestamp(int(rmt), tz=dt.timezone.utc).astimezone(ET).isoformat(timespec="seconds") if rmt else ""
        r.update(http=st, seconds=round((t1 - t0).total_seconds(), 2), date_header=hd.get("date"), age=hd.get("age"),
                 cache="regularMarketTime=" + rmt, last_obs=str(last), last_value=out[last], n=len(out), error="")
    except Exception as e:
        r.update(error=f"{type(e).__name__}: {e}")
    print(r)
    return r


def fetch_once(P, w=None):
    rows = []
    for n, s in P["sources"].items():
        t0 = now()
        r = dict(at_utc=t0.isoformat(timespec="seconds"), at_et=t0.astimezone(ET).isoformat(timespec="seconds"), source=n)
        try:
            st, hd, body = SR.urllib_get(s["url"], 30)
            t1 = now()
            ser = SR.parse_body(s["kind"], body, n)          # 按来源解析（与记录器 8.8 一致；vix 含收盘门槛）
            r.update(http=st, seconds=round((t1 - t0).total_seconds(), 2), date_header=hd.get("date"),
                     age=hd.get("age"), cache=hd.get("x-cache") or hd.get("cf-cache-status"),
                     last_obs=str(ser.index.max().date()), last_value=float(ser.iloc[-1]), n=len(ser), error="")
        except Exception as e:
            r.update(error=f"{type(e).__name__}: {e}")
        rows.append(r)
        print(r)
    rows.append(_vix_yahoo_candidate())
    os.makedirs(OUT, exist_ok=True)
    p = os.path.join(OUT, "fetch_log.csv")
    cols = ["at_utc", "at_et", "source", "http", "seconds", "date_header", "age", "cache", "last_obs", "last_value", "n", "error"]
    new = not os.path.exists(p)
    with open(p, "a", newline="", encoding="utf-8") as f:
        wr = csv.DictWriter(f, fieldnames=cols, lineterminator="\n")
        if new:
            wr.writeheader()
        for r in rows:
            wr.writerow({k: r.get(k, "") for k in cols})
    return rows


def cmd_fetch(a):
    fetch_once(CF.load_params())


def _latest_probe(svc):
    base = os.path.join(OUT, "tsa", svc)
    runs = sorted(x for x in os.listdir(base) if os.path.exists(os.path.join(base, x, "probe.tsr")))
    return os.path.join(base, runs[-1])


def cmd_root(a):
    """下载候选根证书：显示主题、是否自签名（用公钥核对签名）、SHA-256；用它核验最近一次探测令牌。"""
    from asn1crypto import tsp
    P = CF.load_params()
    svc = next(s for s in P["tsa"] if s["name"] == a.svc)
    b = TS.urllib_get_bytes(a.url, 30)
    certs = _load_any(b)
    if len(certs) != 1:
        print(f"下载到 {len(certs)} 张证书，需要恰好 1 张"); return
    r = certs[0]
    ss = r.issuer == r.subject
    try:
        r.verify_directly_issued_by(r); sig = "签名核对通过"
    except Exception as e:
        sig = f"签名未能核对（{type(e).__name__}）"
    print(f"主题：{r.subject.rfc4514_string()}\n自签名：{ss}，{sig}\n有效期：{r.not_valid_before_utc.date()} 至 {r.not_valid_after_utc.date()}")
    print(f"SHA-256：{TS.cert_sha256(r)}")
    d = _latest_probe(a.svc)
    body = open(os.path.join(d, "probe.tsr"), "rb").read()
    q = tsp.TimeStampReq.load(open(os.path.join(d, "probe.tsq"), "rb").read())
    digest, nonce = q["message_imprint"]["hashed_message"].native, q["nonce"].native
    inter = [c for c in _load_any(TS.response_certs_pem(body)) if TS.cert_sha256(c) != TS.cert_sha256(r)]
    v = TS.verify_response(body, digest, nonce, [r], inter, None, svc.get("policy_accuracy_seconds"))
    print(f"用此根核验 {d}：valid={v['valid']} evidence={v['evidence']} 链={v.get('chain')} 问题={v['errors']}")
    out = os.path.join(d, "candidate_root.pem")
    from cryptography.hazmat.primitives import serialization
    if not os.path.exists(out):
        open(out, "xb").write(r.public_bytes(serialization.Encoding.PEM))
    print(f"候选根证书已保存：{out}（核对官网指纹后再登记）")


def cmd_probe(a):
    from asn1crypto import tsp
    for u in a.urls:
        digest = secrets.token_bytes(32)
        req, nonce = TS.make_request(digest)
        try:
            st, hd, body = TS.urllib_post(u, req, 30)
            ti = tsp.TimeStampResp.load(body)["time_stamp_token"]["content"]["encap_content_info"]["content"].parsed
            acc = ti["accuracy"].native if ti["accuracy"].native else None
            print(f"{u}\n  HTTP {st}  genTime={ti['gen_time'].native}  accuracy={acc}  policy={ti['policy'].native}  "
                  f"ordering={ti['ordering'].native}")
        except Exception as e:
            print(f"{u}\n  失败：{type(e).__name__}: {e}")


def cmd_fred(a):
    """FRED 超时诊断：同一网址分别用记录器 UA、完整浏览器 UA、只取近 3 个月，各等 60 秒。"""
    import urllib.request
    base = CF.load_params()["sources"]["oas"]["url"]
    browser = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
               "Chrome/130.0 Safari/537.36")
    tries = [("记录器 UA", base, SR.UA), ("浏览器 UA", base, browser),
             ("浏览器 UA + 近 3 个月", base + "&cosd=" + (now() - dt.timedelta(days=92)).strftime("%Y-%m-%d"), browser),
             ("无 UA 头", base, None)]
    for label, url, ua in tries:
        t0 = now()
        try:
            h = {"Accept": "*/*"}
            if ua:
                h["User-Agent"] = ua
            with urllib.request.urlopen(urllib.request.Request(url, headers=h), timeout=60) as r:
                b = r.read()
            ser = SR.parse_body("fred_csv", b, "oas")
            print(f"{label}: HTTP {r.status} {(now() - t0).total_seconds():.1f} 秒, {len(b)} 字节, 最新 {ser.index.max().date()} = {ser.iloc[-1]}")
        except Exception as e:
            print(f"{label}: 失败 {(now() - t0).total_seconds():.1f} 秒 {type(e).__name__}: {e}")


def cmd_watch(a):
    P = CF.load_params()
    start, stop = dt.time(16, 0), dt.time(18, 45)   # 2026-10-28 起每轮另记 Yahoo ^VIX 候选
    print("每 5 分钟取一次，直到美东 18:45；可以最小化窗口，不要关闭。")
    while True:
        t = now().astimezone(ET)
        if t.time() >= stop:
            break
        if t.time() >= start:
            fetch_once(P)
        time.sleep(300 if t.time() >= start else 60)
    print("结束。结果在 data\\forward\\acceptance\\fetch_log.csv")


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser()
    sp = ap.add_subparsers(dest="cmd", required=True)
    sp.add_parser("tsa"); sp.add_parser("fetch"); sp.add_parser("watch")
    r = sp.add_parser("root"); r.add_argument("svc"); r.add_argument("url")
    pr = sp.add_parser("probe"); pr.add_argument("urls", nargs="+")
    sp.add_parser("fred")
    a = ap.parse_args()
    dict(tsa=cmd_tsa, fetch=cmd_fetch, watch=cmd_watch, root=cmd_root, probe=cmd_probe, fred=cmd_fred)[a.cmd](a)
