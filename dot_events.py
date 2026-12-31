"""Single-owner synthetic MCP Events smoke service for Windows. Python standard library."""
import argparse, base64, ctypes, datetime, getpass, hashlib, hmac, http.client, ipaddress
import json, os, re, secrets, socket, sqlite3, ssl, subprocess, sys, threading, time, uuid
from ctypes import wintypes
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

VERSION = "2025-03-26"
EVENT = "job.ready"
QUEUE = "owner-test"
PRINCIPAL = "private-owner-tunnel"
TID = re.compile(r"probe-[a-z0-9]{8,32}\Z", re.ASCII)
SCOPE = {"type":"object","properties":{"queue_id":{"type":"string","enum":[QUEUE]}},"required":["queue_id"],"additionalProperties":False}
PAYLOAD = {"type":"object","properties":{"queue_id":{"type":"string","enum":[QUEUE]},"task_id":{"type":"string","pattern":r"^probe-[a-z0-9]{8,32}$"},"kind":{"type":"string","enum":["connectivity_probe"]}},"required":["queue_id","task_id","kind"],"additionalProperties":False}
CAT = {"name":EVENT,"description":"A synthetic connectivity-test record is ready in the owner's private test queue.","delivery":["webhook"],"inputSchema":SCOPE,"payloadSchema":PAYLOAD}
TOOL = {"name":"get_test_task","description":"Read a synthetic connectivity test record by its id. Never executes tasks.","inputSchema":{"type":"object","properties":{"task_id":PAYLOAD["properties"]["task_id"]},"required":["task_id"],"additionalProperties":False},"annotations":{"readOnlyHint":True,"openWorldHint":False}}

# Separate proposal channel. The original connectivity-probe catalog/schema stays unchanged.
PROPOSAL_EVENT="task.proposed"
PROPOSAL_QUEUE="owner-proposals"
PTID=re.compile(r"task-[a-f0-9]{32}\Z",re.ASCII)
KEY=re.compile(r"[A-Za-z0-9_.:-]{4,96}\Z",re.ASCII)
SOURCES=("manual","codex","anti","orca")
MAX_DESCRIPTION_BYTES=4096
MAX_PROPOSALS=1000
PROPOSAL_SCOPE={"type":"object","properties":{"queue_id":{"type":"string","enum":[PROPOSAL_QUEUE]}},"required":["queue_id"],"additionalProperties":False}
PROPOSAL_PAYLOAD={"type":"object","properties":{"queue_id":{"type":"string","enum":[PROPOSAL_QUEUE]},"task_id":{"type":"string","pattern":r"^task-[a-f0-9]{32}$"},"kind":{"type":"string","enum":["task_proposal"]}},"required":["queue_id","task_id","kind"],"additionalProperties":False}
PROPOSAL_CAT={"name":PROPOSAL_EVENT,"description":"A local, untrusted task proposal is ready for owner review. It does not authorize execution.","delivery":["webhook"],"inputSchema":PROPOSAL_SCOPE,"payloadSchema":PROPOSAL_PAYLOAD}
PROPOSAL_TOOL={"name":"get_task_proposal","description":"Read one bounded untrusted proposal previously emitted to the owner's active private task subscription. A source label is not verified identity. Never executes tasks or grants authorization.","inputSchema":{"type":"object","properties":{"task_id":PROPOSAL_PAYLOAD["properties"]["task_id"]},"required":["task_id"],"additionalProperties":False},"annotations":{"readOnlyHint":True,"openWorldHint":False}}
STATUS_STATES=("accepted","running","needs_approval","blocked","completed","failed")
STATUS_FIELD_CAPS={"reason":256,"summary":512,"result_path":256,"model_used":128}
STATUS_TOOL={"name":"report_task_status","description":"Record a bounded status update (accepted, running, needs_approval, blocked, completed, or failed) for one task proposal previously delivered to the owner's active private subscription. Optional text fields are capped by UTF-8 byte length (reason<=256B, summary<=512B, result_path<=256B, model_used<=128B); explicit null is treated as omitted. Stores self-reported metadata locally for operator visibility; never executes commands or grants authorization.","inputSchema":{"type":"object","properties":{"task_id":PROPOSAL_PAYLOAD["properties"]["task_id"],"state":{"type":"string","enum":list(STATUS_STATES)},"reason":{"type":"string","maxLength":STATUS_FIELD_CAPS["reason"],"description":"Optional short reason (<=256 UTF-8 bytes)."},"summary":{"type":"string","maxLength":STATUS_FIELD_CAPS["summary"],"description":"Optional concise summary (<=512 UTF-8 bytes)."},"result_path":{"type":"string","maxLength":STATUS_FIELD_CAPS["result_path"],"description":"Optional local result path metadata (<=256 UTF-8 bytes)."},"model_used":{"type":"string","maxLength":STATUS_FIELD_CAPS["model_used"],"description":"Optional model label (<=128 UTF-8 bytes)."}},"required":["task_id","state"],"additionalProperties":False},"annotations":{"readOnlyHint":False,"destructiveHint":False,"idempotentHint":True,"openWorldHint":False}}
QUEUES={EVENT:QUEUE,PROPOSAL_EVENT:PROPOSAL_QUEUE}
def _clean_text(value,max_bytes):
    if not isinstance(value,str) or any(ord(c)<32 and c not in "\n\t" for c in value) or any(0xd800<=ord(c)<=0xdfff or ord(c)==127 for c in value): invalid()
    if len(value.encode("utf-8"))>max_bytes: invalid()
    return value
def proposal_input(source,text,key):
    if source not in SOURCES or not isinstance(text,str) or not text.strip(): invalid()
    _clean_text(text,MAX_DESCRIPTION_BYTES)
    if not isinstance(key,str) or not KEY.fullmatch(key): invalid()
    return source,text,key
def status_report_input(args):
    if not isinstance(args,dict): invalid()
    allowed={"task_id","state",*STATUS_FIELD_CAPS}
    if not {"task_id","state"}<=set(args) or not set(args)<=allowed: invalid()
    tid,state=args["task_id"],args["state"]
    if not isinstance(tid,str) or not PTID.fullmatch(tid) or not isinstance(state,str) or state not in STATUS_STATES: invalid()
    detail={}
    for field,cap in STATUS_FIELD_CAPS.items():
        val=args.get(field)
        if val is None: detail[field]=None
        else:
            cleaned=_clean_text(val,cap).strip()
            detail[field]=cleaned or None
    return tid,state,detail
def proposal_id(source,key):
    return "task-"+hashlib.sha256(blob([source,key])).hexdigest()[:32]

def blob(x): return json.dumps(x,ensure_ascii=False,sort_keys=True,separators=(",",":"),allow_nan=False).encode()
def stamp(sec): return datetime.datetime.fromtimestamp(sec,datetime.timezone.utc).isoformat(timespec="milliseconds").replace("+00:00","Z")
def token(): return secrets.token_urlsafe(32)
class Err(Exception):
    def __init__(self,code,reason): self.code=code; self.reason=reason
def invalid(): raise Err(-32602,"invalid_parameters")
def callback_fail(reason): raise Err(-32015,reason)
def host_value(host):
    if not isinstance(host,str) or len(host)>253 or not re.fullmatch(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z](?:[a-z0-9-]{0,61}[a-z0-9])?",host, re.ASCII): raise ValueError("invalid host")
    if host.endswith((".local",".localhost",".internal",".test",".invalid",".onion",".localdomain")): raise ValueError("not a public host")
    return host
def address(url):
    try:
        if not isinstance(url,str) or not url.isascii() or not 1<=len(url)<=4096 or any(ord(c)<=32 or ord(c)==127 or c in "\\#" for c in url): raise ValueError()
        u=urlsplit(url)
        if u.scheme!="https" or u.username is not None or u.password is not None or u.port not in (None,443) or not u.hostname: raise ValueError()
        host=host_value(u.hostname)
        if u.netloc.lower() not in (host,host+":443"): raise ValueError()
        return host,(u.path or "/")+("?"+u.query if u.query else "")
    except (TypeError,ValueError): callback_fail("invalid_url")
def public_ips(host,resolver=socket.getaddrinfo):
    try: answers=resolver(host,443,socket.AF_UNSPEC,socket.SOCK_STREAM)
    except OSError: callback_fail("dns_error")
    ips=[]
    for ans in answers:
        ip=ipaddress.ip_address(ans[4][0])
        if not ip.is_global or ip.is_multicast or ip.is_reserved or ip.is_unspecified or getattr(ip,"ipv4_mapped",None) or getattr(ip,"sixtofour",None) or getattr(ip,"teredo",None) or (ip.version==6 and (ip in ipaddress.ip_network("64:ff9b::/96") or ip in ipaddress.ip_network("64:ff9b:1::/48"))): callback_fail("non_public_address")
        if ip not in ips: ips.append(ip)
    if not ips: callback_fail("dns_error")
    return ips
def direct_post(url,body,heads):
    h,path=address(url); ip=public_ips(h)[0]  # validate *all* answers; pin a numeric address
    conn=http.client.HTTPSConnection(h,443,timeout=7,context=ssl.create_default_context())
    family=socket.AF_INET if ip.version==4 else socket.AF_INET6
    try:
        with socket.socket(family,socket.SOCK_STREAM) as raw:
            raw.settimeout(7); raw.connect((str(ip),443))
            conn.sock=ssl.create_default_context().wrap_socket(raw,server_hostname=h)
            conn.request("POST",path,body=body,headers=heads)
            resp=conn.getresponse(); data=resp.read(8193)
            if len(data)>8192: callback_fail("oversized_response")
            if 300<=resp.status<400: callback_fail("redirect_blocked")
            return resp.status,data
    finally: conn.close()

OPENAI_WEBHOOK_HOST="connectors.api.openai.com"
DNS_HOST="cloudflare-dns.com"
DNS_IP="1.1.1.1"
def approved_public_address(value):
    try: ip=ipaddress.ip_address(value)
    except ValueError: callback_fail("invalid_dns_address")
    if not ip.is_global or ip.is_multicast or ip.is_reserved or ip.is_unspecified or getattr(ip,"ipv4_mapped",None) or getattr(ip,"sixtofour",None) or getattr(ip,"teredo",None) or (ip.version==6 and (ip in ipaddress.ip_network("64:ff9b::/96") or ip in ipaddress.ip_network("64:ff9b:1::/48"))): callback_fail("non_public_address")
    return ip
def validate_proxy_host(host):
    if not isinstance(host,str) or not host or host!=host.strip(): callback_fail("invalid_proxy_host")
    try: ip=ipaddress.ip_address(host)
    except ValueError: callback_fail("invalid_proxy_host")
    if ip.is_unspecified or ip.is_multicast or (ip.version==4 and str(ip)=="255.255.255.255"): callback_fail("invalid_proxy_host")
    return str(ip)
def validate_control_proxy(url,allow_non_loopback=False):
    proxy=urlsplit(url)
    if proxy.scheme!="http" or not proxy.hostname or not proxy.port or proxy.path or proxy.query or proxy.fragment or proxy.username or proxy.password: raise ValueError("expected an HTTP control-plane proxy URL (http://host:port)")
    if proxy.hostname!="127.0.0.1":
        if not allow_non_loopback: raise ValueError("expected a local HTTP control-plane proxy (pass --allow-non-loopback-proxy for explicit LAN proxy IP)")
        validate_proxy_host(proxy.hostname)
    return url
def proxy_socket(ip,hostname,port,proxy_host="127.0.0.1"):
    # Exactly one explicitly chosen proxy IP (default loopback); CONNECT to a vetted numeric address.
    if not 1<=port<=65535: callback_fail("invalid_proxy_port")
    proxy_host=validate_proxy_host(proxy_host)
    ip=approved_public_address(ip)
    c=http.client.HTTPConnection(proxy_host,port,timeout=6)
    # Python formats IPv6 CONNECT authorities itself.
    c.set_tunnel(str(ip),443)
    try:
        c.connect()
        c.sock=ssl.create_default_context().wrap_socket(c.sock,server_hostname=hostname)
        return c
    except BaseException:
        c.close(); raise
def openai_public_dns(port,connector=proxy_socket,proxy_host="127.0.0.1"):
    proxy_host=validate_proxy_host(proxy_host)
    ips=[]
    for typ,wanted in (("A",1),("AAAA",28)):
        conn=connector(DNS_IP,DNS_HOST,port) if proxy_host=="127.0.0.1" else connector(DNS_IP,DNS_HOST,port,proxy_host=proxy_host)
        try:
            conn.request("GET","/dns-query?name="+OPENAI_WEBHOOK_HOST+"&type="+typ,headers={"Host":DNS_HOST,"Accept":"application/dns-json"})
            r=conn.getresponse()
            if r.status!=200: callback_fail("dns_error")
            payload=r.read(16385)
            if len(payload)>16384: callback_fail("dns_error")
            try:
                doc=json.loads(payload); questions=doc["Question"]
                q=questions[0]
                if doc.get("Status")!=0 or len(questions)!=1 or q["name"].rstrip(".").lower()!=OPENAI_WEBHOOK_HOST or q["type"]!=wanted: callback_fail("dns_error")
                for a in doc.get("Answer",[]):
                    if a.get("type") in (1,28):
                        ip=approved_public_address(a["data"])
                        if ip not in ips: ips.append(ip)
            except (TypeError,KeyError,ValueError,AttributeError,IndexError): callback_fail("dns_error")
        finally: conn.close()
    if not ips: callback_fail("dns_error")
    return ips
def trusted_proxy_post(url,body,heads,port,resolver=openai_public_dns,connector=proxy_socket,proxy_host="127.0.0.1"):
    proxy_host=validate_proxy_host(proxy_host)
    h,path=address(url)
    # This route is specifically for known ChatGPT MCP Events webhooks, not a general proxy.
    if h!=OPENAI_WEBHOOK_HOST or not re.fullmatch(r"/webhook/mcp-events/[A-Za-z0-9_-]{16,128}",path, re.ASCII): callback_fail("proxy_callback_not_allowed")
    ips=[approved_public_address(i) for i in (resolver(port) if proxy_host=="127.0.0.1" else resolver(port,proxy_host=proxy_host))]
    conn=None
    for ip in ips:
        try:
            conn=connector(str(ip),h,port) if proxy_host=="127.0.0.1" else connector(str(ip),h,port,proxy_host=proxy_host); break
        except (OSError,http.client.HTTPException): pass
    if not conn: callback_fail("proxy_tls_unreachable")
    try:
        conn.request("POST",path,body=body,headers={**heads,"Host":h})
        r=conn.getresponse(); data=r.read(8193)
        if len(data)>8192: callback_fail("oversized_response")
        if 300<=r.status<400: callback_fail("redirect_blocked")
        return r.status,data
    finally: conn.close()

def signing_key(secret):
    try:
        if not isinstance(secret,str) or not secret.startswith("whsec_") or len(secret)>100: raise ValueError()
        raw=base64.b64decode(secret[6:],validate=True)
        if not 24<=len(raw)<=64 or base64.b64encode(raw).decode()!=secret[6:]: raise ValueError()
        return raw
    except (ValueError,TypeError): invalid()
def signed(keys,msgid,sid,data,sec):
    b=blob(data); ts=str(int(sec)); msg=(msgid+"."+ts+".").encode()+b
    sig=" ".join("v1,"+base64.b64encode(hmac.digest(signing_key(k),msg,"sha256")).decode() for k in keys)
    return b,{"Content-Type":"application/json","webhook-id":msgid,"webhook-timestamp":ts,"webhook-signature":sig,"X-MCP-Subscription-Id":sid}
def dpapi(raw,unlock=False):
    if os.name!="nt": raise RuntimeError("Windows DPAPI required")
    class B(ctypes.Structure): _fields_=[("cbData",wintypes.DWORD),("pbData",ctypes.POINTER(ctypes.c_ubyte))]
    buf=ctypes.create_string_buffer(raw,len(raw)); source=B(len(raw),ctypes.cast(buf,ctypes.POINTER(ctypes.c_ubyte))); result=B()
    dll=ctypes.WinDLL("crypt32",use_last_error=True)
    fun=dll.CryptUnprotectData if unlock else dll.CryptProtectData
    fun.argtypes=[ctypes.POINTER(B),ctypes.c_void_p,ctypes.c_void_p,ctypes.c_void_p,ctypes.c_void_p,wintypes.DWORD,ctypes.POINTER(B)]; fun.restype=wintypes.BOOL
    if not fun(ctypes.byref(source),None,None,None,None,1,ctypes.byref(result)): raise OSError("current-user DPAPI failed")
    try: return ctypes.string_at(result.pbData,result.cbData)
    finally:
        free=ctypes.WinDLL("kernel32").LocalFree; free.argtypes=[ctypes.c_void_p]; free.restype=ctypes.c_void_p; free(result.pbData)
def validate_p(p,has_key):
    if not isinstance(p,dict) or not isinstance(p.get("name"),str) or p["name"] not in QUEUES or p.get("arguments")!={"queue_id":QUEUES[p["name"]]}: invalid()
    d=p.get("delivery")
    if not isinstance(d,dict) or d.get("mode")!="webhook" or not isinstance(d.get("url"),str): invalid()
    h,route=address(d["url"])
    if p["name"]==PROPOSAL_EVENT and (h!=OPENAI_WEBHOOK_HOST or not re.fullmatch(r"/webhook/mcp-events/[A-Za-z0-9_-]{16,128}",route,re.ASCII)): callback_fail("proposal_callback_not_allowed")
    if has_key: signing_key(d.get("secret"))
    return d,h
def sid_of(p):
    return "sub_"+hashlib.sha256(blob([PRINCIPAL,p["name"],p["arguments"],p["delivery"]["url"]])).hexdigest()[:40]
class Service:
    def __init__(self,db,seal=lambda v:dpapi(v),unseal=lambda v:dpapi(v,True),sender=direct_post,now=time.time,nonce=token):
        self.db=sqlite3.connect(db,isolation_level=None,check_same_thread=False,timeout=5)
        self.db.row_factory=sqlite3.Row
        self.db.executescript("""
          PRAGMA journal_mode=WAL;
          CREATE TABLE IF NOT EXISTS cfg(k TEXT PRIMARY KEY,v BLOB NOT NULL);
          CREATE TABLE IF NOT EXISTS subs(id TEXT PRIMARY KEY, owner TEXT,queue TEXT,host TEXT,creds BLOB,until REAL,verified REAL);
          CREATE TABLE IF NOT EXISTS jobs(id TEXT PRIMARY KEY, eid TEXT UNIQUE, at REAL);
          CREATE TABLE IF NOT EXISTS proposals(id TEXT PRIMARY KEY,eid TEXT UNIQUE,at REAL,data BLOB,read_at REAL);
          CREATE TABLE IF NOT EXISTS proposal_reports(id TEXT PRIMARY KEY,state TEXT NOT NULL,at REAL NOT NULL,detail BLOB NOT NULL);
          CREATE TABLE IF NOT EXISTS outbox(eid TEXT,sid TEXT,state TEXT,tries INTEGER,due REAL,PRIMARY KEY(eid,sid));
        """)
        self.callback_proxy_port=0; self.callback_proxy_host="127.0.0.1"; self.lock=threading.RLock(); self.seal=seal; self.unseal=unseal; self.sender=sender; self.now=now; self.nonce=nonce
    def get(self,k,default=""):
        row=self.db.execute("SELECT v FROM cfg WHERE k=?",(k,)).fetchone()
        return row[0] if row else default
    def set(self,k,v): self.db.execute("INSERT OR REPLACE INTO cfg VALUES(?,?)",(k,v))
    def access(self,purpose):
        with self.lock:
            protected=self.get("key."+purpose)
            if not protected:
                self.db.execute("INSERT OR IGNORE INTO cfg VALUES(?,?)",("key."+purpose,self.seal(token().encode())))
                protected=self.get("key."+purpose)
            return self.unseal(protected).decode()
    def allow(self,host):
        if host: host_value(host)
        with self.lock:
            prev=self.get("approved")
            if prev!=host:
                self.db.execute("DELETE FROM subs")
                self.db.execute("UPDATE outbox SET state='cancelled' WHERE state IN ('pending','attempting')")
            self.set("approved",host)
    def sub(self,p):
        d,host=validate_p(p,True); s=sid_of(p); now=self.now()
        if p.get("cursor") is not None: invalid()
        ttl=p.get("ttlMs"); duration=86400
        if ttl is not None:
            if type(ttl) is not int or ttl<=0 or ttl>2**53: invalid()
            duration=min(duration,ttl/1000)
        with self.lock:
            if self.get("approved")!=host:
                self.set("requested_host",host); callback_fail("destination_not_approved")
            if p["name"]==PROPOSAL_EVENT and self.db.execute("SELECT 1 FROM subs WHERE owner=? AND queue=? AND id<>? AND until>? AND host=?",(PRINCIPAL,PROPOSAL_QUEUE,s,now,host)).fetchone():
                raise Err(-32001,"proposal_subscription_exists_stop_previous_first")
            old=self.db.execute("SELECT * FROM subs WHERE id=? AND owner=?",(s,PRINCIPAL)).fetchone()
            bag=json.loads(self.unseal(old["creds"])) if old else {}
            unexpired=bool(old and old["until"]>now)
            if not (unexpired and old["verified"]+300>now and bag.get("key")==d["secret"]):
                c=self.nonce(); b,h=signed([d["secret"]],"verify_"+self.nonce(),s,{"type":"verification","challenge":c},now)
                start=time.monotonic()
                try:
                    status,out=self.sender(d["url"],b,h)
                    val=json.loads(out).get("challenge","") if 200<=status<300 else ""
                    if not isinstance(val,str) or not hmac.compare_digest(val.encode(),c.encode()) or time.monotonic()-start>12: callback_fail("challenge_failed")
                except (TimeoutError,socket.timeout): callback_fail("timeout")
                except (OSError,ValueError,AttributeError,TypeError): callback_fail("challenge_failed")
                verified=self.now()
            else: verified=old["verified"]
            if unexpired and bag.get("key")!=d["secret"]: previous=[bag["key"],now+90]
            else: previous=bag.get("previous") if unexpired else None
            creds=self.seal(blob({"url":d["url"],"key":d["secret"],"previous":previous}))
            exp=self.now()+duration
            self.db.execute("INSERT OR REPLACE INTO subs VALUES(?,?,?,?,?,?,?)",(s,PRINCIPAL,QUEUES[p["name"]],host,creds,exp,verified))
            return {"id":s,"refreshBefore":stamp(exp),"cursor":None,"truncated":False}
    def unsub(self,p):
        validate_p(p,False); s=sid_of(p)
        with self.lock:
            self.db.execute("DELETE FROM subs WHERE id=? AND owner=?",(s,PRINCIPAL))
            self.db.execute("UPDATE outbox SET state='cancelled' WHERE sid=? AND state IN ('pending','attempting')",(s,))
        return {}
    def probe(self,tid):
        if not isinstance(tid,str) or not TID.fullmatch(tid): invalid()
        with self.lock:
            old=self.db.execute("SELECT eid FROM jobs WHERE id=?",(tid,)).fetchone()
            if old: return {"event_id":old[0],"new":False}
            eid="evt_"+uuid.uuid4().hex; now=self.now()
            self.db.execute("BEGIN IMMEDIATE")
            try:
                self.db.execute("INSERT INTO jobs VALUES(?,?,?)",(tid,eid,now))
                self.db.execute("INSERT INTO outbox SELECT ?,id,'pending',0,? FROM subs WHERE queue=? AND owner=? AND until>? AND host=?",(eid,now,QUEUE,PRINCIPAL,now,self.get("approved")))
                self.db.execute("COMMIT")
            except BaseException: self.db.execute("ROLLBACK"); raise
            return {"event_id":eid,"new":True}

    def propose(self,p):
        if set(p)!={"source","description","idempotency_key"}: invalid()
        source,text,key=proposal_input(p["source"],p["description"],p["idempotency_key"])
        tid=proposal_id(source,key)
        payload={"source_label":source,"untrusted_description":text}
        with self.lock:
            old=self.db.execute("SELECT * FROM proposals WHERE id=?",(tid,)).fetchone()
            if old:
                if json.loads(self.unseal(old["data"]))!=payload: raise Err(-32001,"idempotency_conflict")
                return {**self.proposal_status(tid),"new":False}
            if self.db.execute("SELECT count(*) FROM proposals").fetchone()[0]>=MAX_PROPOSALS: raise Err(-32002,"proposal_queue_full")
            eid="evt_"+uuid.uuid4().hex; now=self.now()
            self.db.execute("BEGIN IMMEDIATE")
            try:
                self.db.execute("INSERT INTO proposals VALUES(?,?,?,?,NULL)",(tid,eid,now,self.seal(blob(payload))))
                self.db.execute("INSERT INTO outbox SELECT ?,id,'pending',0,? FROM subs WHERE queue=? AND owner=? AND until>? AND host=?",(eid,now,PROPOSAL_QUEUE,PRINCIPAL,now,self.get("approved")))
                self.db.execute("COMMIT")
            except BaseException:
                self.db.execute("ROLLBACK"); raise
            return {**self.proposal_status(tid),"new":True}
    def _delivered_proposal(self,tid):
        return self.db.execute("""SELECT p.* FROM proposals p WHERE p.id=? AND EXISTS(
            SELECT 1 FROM outbox o JOIN subs s ON s.id=o.sid
            WHERE o.eid=p.eid AND o.tries>0 AND o.state IN ('attempting','received','pending','exhausted')
              AND s.owner=? AND s.queue=? AND s.host=? AND s.until>?)""",
            (tid,PRINCIPAL,PROPOSAL_QUEUE,self.get("approved"),self.now())).fetchone()
    def _read_report(self,tid,compact=False):
        row=self.db.execute("SELECT state,at,detail FROM proposal_reports WHERE id=?",(tid,)).fetchone()
        if not row: return None
        detail=json.loads(self.unseal(row["detail"]))
        out={"state":row["state"],"updated_at":stamp(row["at"]),"reason":detail.get("reason"),"model_used":detail.get("model_used")}
        if not compact:
            out["summary"]=detail.get("summary"); out["result_path"]=detail.get("result_path")
        return out
    def proposal_status(self,tid,*,compact_report=False):
        if not isinstance(tid,str) or not PTID.fullmatch(tid): invalid()
        with self.lock:
            row=self.db.execute("SELECT id,eid,at,read_at FROM proposals WHERE id=?",(tid,)).fetchone()
            if not row: raise Err(-32004,"proposal_not_found")
            counts=dict(self.db.execute("SELECT state,count(*) FROM outbox WHERE eid=? GROUP BY state",(row["eid"],)))
            return {"task_id":tid,"event_id":row["eid"],"local_received":True,"created_at":stamp(row["at"]),
                    "event_delivery":counts or {"not_scheduled_no_subscription":1},
                    "mcp_read_observed":row["read_at"] is not None,"mcp_first_read_at":stamp(row["read_at"]) if row["read_at"] is not None else None,
                    "reported_status":self._read_report(tid,compact=compact_report),
                    "authorization":"requires_owner_confirmation_or_existing_scoped_approval","completion":"not_tracked"}
    def list_proposals(self,limit):
        if type(limit) is not int or not 1<=limit<=50: invalid()
        with self.lock:
            rows=self.db.execute("SELECT id FROM proposals ORDER BY at DESC,id DESC LIMIT ?",(limit,)).fetchall()
            return {"tasks":[self.proposal_status(r[0],compact_report=True) for r in rows]}
    def read_proposal(self,tid):
        with self.lock:
            # A private user account must have explicitly created a matching, verified live subscription.
            # A task that was never delivered/attempted through it remains local-only.
            r=self._delivered_proposal(tid)
            if not r: return None
            payload=json.loads(self.unseal(r["data"]))
            self.db.execute("UPDATE proposals SET read_at=COALESCE(read_at,?) WHERE id=?",(self.now(),tid))
            return {"task_id":tid,"kind":"task_proposal","source_label_verified":False,
                    "authorization":"requires_owner_confirmation_or_existing_scoped_approval",
                    "completion":"not_tracked",**payload}
    def report_status(self,args):
        tid,state,detail=status_report_input(args)
        with self.lock:
            if not self._delivered_proposal(tid): return None
            now=self.now()
            self.db.execute("BEGIN IMMEDIATE")
            try:
                old=self.db.execute("SELECT state,at,detail FROM proposal_reports WHERE id=?",(tid,)).fetchone()
                if old and old["state"]==state and json.loads(self.unseal(old["detail"]))==detail:
                    self.db.execute("COMMIT")
                    return {"task_id":tid,"recorded":True,"state":state,"updated_at":stamp(old["at"])}
                self.db.execute("INSERT OR REPLACE INTO proposal_reports VALUES(?,?,?,?)",(tid,state,now,self.seal(blob(detail))))
                self.db.execute("COMMIT")
            except BaseException:
                self.db.execute("ROLLBACK"); raise
            return {"task_id":tid,"recorded":True,"state":state,"updated_at":stamp(now)}

    def step(self):
        with self.lock:
            now=self.now(); row=self.db.execute("SELECT * FROM outbox WHERE state='pending' AND due<=? ORDER BY due LIMIT 1",(now,)).fetchone()
            if not row: return False
            e,s,n=row["eid"],row["sid"],row["tries"]+1
            sub=self.db.execute("SELECT * FROM subs WHERE id=? AND owner=? AND host=? AND until>?",(s,PRINCIPAL,self.get("approved"),now)).fetchone()
            def done(state,due=0): self.db.execute("UPDATE outbox SET state=?,tries=?,due=? WHERE eid=? AND sid=?",(state,n,due,e,s))
            if not sub: done("cancelled"); return True
            bag=json.loads(self.unseal(sub["creds"]))
            if sub["queue"]==QUEUE:
                job=self.db.execute("SELECT id,at FROM jobs WHERE eid=?",(e,)).fetchone()
                event,queue,kind=EVENT,QUEUE,"connectivity_probe"
            elif sub["queue"]==PROPOSAL_QUEUE:
                job=self.db.execute("SELECT id,at FROM proposals WHERE eid=?",(e,)).fetchone()
                event,queue,kind=PROPOSAL_EVENT,PROPOSAL_QUEUE,"task_proposal"
            else:
                done("cancelled"); return True
            if not job:
                done("cancelled"); return True
            data={"eventId":e,"name":event,"timestamp":stamp(job["at"]),"cursor":None,"data":{"queue_id":queue,"task_id":job["id"],"kind":kind}}
            old=bag.get("previous"); keys=[bag["key"]]+([old[0]] if old and old[1]>now else [])
            b,h=signed(keys,e,s,data,now)
            # Reserve first. If the process dies between send and receipt, no blind resend on restart.
            done("attempting")
            try: status,_=self.sender(bag["url"],b,h)
            except Err: done("blocked"); return True
            except (OSError,http.client.HTTPException): status=0
            if 200<=status<300: done("received")
            elif status in (0,408,429) or 500<=status<600:
                if n<3: done("pending",self.now()+2**n)
                else: done("exhausted")
            else:
                done("rejected")
                if status==410: self.db.execute("DELETE FROM subs WHERE id=?",(s,))
            return True
    def status(self):
        with self.lock:
            now=self.now(); approved=self.get("approved")
            total_subs=self.db.execute("SELECT count(*) FROM subs WHERE until>? AND host=?",(now,approved)).fetchone()[0]
            prop_subs=self.db.execute("SELECT count(*) FROM subs WHERE until>? AND host=? AND queue=?",(now,approved,PROPOSAL_QUEUE)).fetchone()[0]
            return {"service_version":"0.2.0","status_reporting":True,"proposal_queue":PROPOSAL_QUEUE,"callback_transport":"trusted_openai_proxy" if self.callback_proxy_port else "direct","callback_proxy_host":self.callback_proxy_host if self.callback_proxy_port else None,"callback_proxy_port":self.callback_proxy_port or None,"callback_host":approved or None,"requested_host":self.get("requested_host") or None,"active_subscriptions":total_subs,"active_proposal_subscriptions":prop_subs,"webhook_status":dict(self.db.execute("SELECT state,count(*) FROM outbox GROUP BY state"))}
    def rpc(self,m,p):
        if not isinstance(p,dict): invalid()
        if m=="initialize": return {"protocolVersion":VERSION,"capabilities":{"tools":{},"events":{}},"serverInfo":{"name":"Dot Task Events (private owner proposals)","version":"0.2.0"}}
        if m=="ping": return {}
        if m in ("events/list","tools/list"):
            if p.get("cursor") is not None: invalid()
            return {"events":[CAT,PROPOSAL_CAT]} if m=="events/list" else {"tools":[TOOL,PROPOSAL_TOOL,STATUS_TOOL]}
        if m=="events/subscribe": return self.sub(p)
        if m=="events/unsubscribe": return self.unsub(p)
        if m=="tools/call":
            name=p.get("name"); a=p.get("arguments")
            if not isinstance(a,dict): invalid()
            if name=="report_task_status":
                result=self.report_status(a); found=result is not None
                record=result if found else {"status":"not_found_or_not_authorized"}
            else:
                tid=a.get("task_id")
                if not isinstance(tid,str) or set(a)!={"task_id"}: invalid()
                if name=="get_test_task" and TID.fullmatch(tid):
                    with self.lock: found=self.db.execute("SELECT 1 FROM jobs WHERE id=?",(tid,)).fetchone()
                    record={"task_id":tid,"kind":"connectivity_probe","state":"ready"} if found else {"status":"not_found"}
                elif name=="get_task_proposal" and PTID.fullmatch(tid):
                    result=self.read_proposal(tid); found=result is not None
                    record=result if found else {"status":"not_found_or_not_authorized"}
                else: invalid()
            return {"content":[{"type":"text","text":blob(record).decode()}],"isError":not bool(found)}
        raise Err(-32601,"method_not_found")

class LocalServer(ThreadingHTTPServer):
    daemon_threads=True
    allow_reuse_address=False
    def get_request(self):
        sock,addr=super().get_request(); sock.settimeout(8); return sock,addr
class Handler(BaseHTTPRequestHandler):
    server_version="DotProbe"
    def log_message(self,*args): pass
    def reply(self,status,value=None):
        body=b"" if value is None else blob(value)
        self.send_response(status); self.send_header("Content-Type","application/json"); self.send_header("Cache-Control","no-store"); self.send_header("Content-Length",str(len(body))); self.end_headers()
        if body: self.wfile.write(body)
    def gate(self):
        h="127.0.0.1:"+str(self.server.server_port)
        if self.headers.get_all("Host")!=[h] or (self.headers.get("Origin") and self.headers.get_all("Origin")!=["http://"+h]): self.reply(403); return False
        local=self.path in ("/local/status","/local/approve","/local/probe","/local/propose","/local/task-status","/local/list")
        if self.path!="/mcp" and not local: self.reply(404); return False
        k="X-Dot-Producer" if local else "X-Dot-Bridge"
        vals=self.headers.get_all(k) or []
        if len(vals)!=1 or not vals[0].isascii() or not hmac.compare_digest(vals[0],self.server.producer if local else self.server.bridge):
            self.reply(401); return False
        return True
    def do_GET(self):
        if self.gate(): self.reply(405)
    def do_POST(self):
        if self.headers.get("Transfer-Encoding") or len(self.headers.get_all("Content-Length") or [])!=1: self.reply(400); return
        try: n=int(self.headers["Content-Length"])
        except ValueError: self.reply(400); return
        if not 0<n<=32768: self.reply(413); return
        raw=self.rfile.read(n)
        if not self.gate(): return
        if self.headers.get_content_type()!="application/json": self.reply(415); return
        try: obj=json.loads(raw)
        except (ValueError,RecursionError): self.reply(400); return
        srv=self.server.engine
        if self.path!="/mcp":
            try:
                if not isinstance(obj,dict): invalid()
                if self.path=="/local/status" and not obj: out=srv.status()
                elif self.path=="/local/approve" and set(obj)=={"host"}:
                    if not isinstance(obj["host"],str): invalid()
                    srv.allow(obj["host"]); out=srv.status()
                elif self.path=="/local/probe" and set(obj)=={"task_id"}: out=srv.probe(obj["task_id"])
                elif self.path=="/local/propose": out=srv.propose(obj)
                elif self.path=="/local/task-status" and set(obj)=={"task_id"}: out=srv.proposal_status(obj["task_id"])
                elif self.path=="/local/list" and set(obj)=={"limit"}: out=srv.list_proposals(obj["limit"])
                else: invalid()
                self.reply(200,out)
            except Err as e:
                self.reply({-32001:409,-32002:429,-32004:404}.get(e.code,400),{"error":e.reason})
            except ValueError: self.reply(400,{"error":"invalid_parameters"})
            return
        def one(x):
            rid=x.get("id") if isinstance(x,dict) else None
            try:
                if not isinstance(x,dict) or x.get("jsonrpc")!="2.0" or not isinstance(x.get("method"),str) or ("id" in x and type(rid) not in (int,str)): raise Err(-32600,"invalid_request")
                if "id" not in x:
                    if x["method"].startswith("notifications/"): return None
                    raise Err(-32600,"invalid_request")
                result=srv.rpc(x["method"],x.get("params",{})); return {"jsonrpc":"2.0","id":rid,"result":result}
            except Err as e: return {"jsonrpc":"2.0","id":rid,"error":{"code":e.code,"message":"CallbackEndpointError" if e.code==-32015 else e.reason,"data":{"reason":e.reason}}}
            except Exception: return {"jsonrpc":"2.0","id":rid,"error":{"code":-32603,"message":"internal_error"}}
        if isinstance(obj,list) and 0<len(obj)<=8: result=[z for x in obj if (z:=one(x)) is not None] or None
        else: result=one(obj)
        self.reply(202 if result is None else 200,result)
def port_of(path):
    n=int((path/"port.txt").read_text("ascii").strip())
    if not 1<=n<=65535: raise ValueError("invalid service port")
    return n
def serve(path,port,callback_proxy_port=0,callback_proxy_host="127.0.0.1"):
    path.mkdir(mode=0o700,parents=True,exist_ok=True)
    if port is None: port=port_of(path) if (path/"port.txt").exists() else 0
    if callback_proxy_port and not 1<=callback_proxy_port<=65535: raise ValueError("invalid callback proxy port")
    if callback_proxy_port: callback_proxy_host=validate_proxy_host(callback_proxy_host)
    http=LocalServer(("127.0.0.1",port),Handler)
    srv=Service(path/"state.sqlite",sender=(lambda url,b,h: trusted_proxy_post(url,b,h,callback_proxy_port,proxy_host=callback_proxy_host)) if callback_proxy_port else direct_post); srv.callback_proxy_port=callback_proxy_port; srv.callback_proxy_host=callback_proxy_host; http.engine=srv; http.bridge=srv.access("bridge"); http.producer=srv.access("producer")
    (path/"port.txt").write_text(str(http.server_port),encoding="ascii")
    stop=threading.Event()
    def worker():
        while not stop.is_set():
            try:
                if not srv.step(): stop.wait(.4)
            except Exception: stop.wait(1)
    t=threading.Thread(target=worker,daemon=True); t.start()
    print("MCP ready: http://127.0.0.1:"+str(http.server_port)+"/mcp",flush=True)
    try: http.serve_forever()
    except KeyboardInterrupt: pass
    finally:
        stop.set(); http.server_close(); t.join(timeout=12)
def local(path,route,data):
    n=port_of(path); db=path/"state.sqlite"
    if not db.is_file(): raise ValueError("start the probe service first")
    # Do not migrate/create state from a CLI request to an older or stopped service.
    with sqlite3.connect(db.resolve().as_uri()+"?mode=ro",uri=True) as setup:
        row=setup.execute("SELECT v FROM cfg WHERE k='key.producer'").fetchone()
    setup.close()
    if not row: raise ValueError("start the service under your private Windows account")
    key=dpapi(row[0],True).decode()
    c=http.client.HTTPConnection("127.0.0.1",n,timeout=12)
    try:
        c.request("POST","/local/"+route,body=blob(data),headers={"Content-Type":"application/json","X-Dot-Producer":key})
        r=c.getresponse()
        raw=r.read(65537)
        if len(raw)>65536: raise ValueError("local response too large")
        if r.status!=200:
            try: code=json.loads(raw).get("error")
            except (ValueError,AttributeError): code=None
            allowed={"idempotency_conflict","proposal_queue_full","proposal_not_found","invalid_parameters"}
            raise ValueError(code if code in allowed else "local command rejected; verify service version and connectivity")
        return json.loads(raw)
    finally: c.close()
def main():
    cli=argparse.ArgumentParser(description=__doc__); cli.add_argument("--state",type=Path,default=Path(os.getenv("LOCALAPPDATA") or Path.home())/"DotTaskEvents-Probe")
    sub=cli.add_subparsers(dest="cmd",required=True)
    run=sub.add_parser("serve"); run.add_argument("--port",type=int); run.add_argument("--callback-proxy-port",type=int,default=0); run.add_argument("--callback-proxy-host",default="127.0.0.1")
    sub.add_parser("status")
    allow=sub.add_parser("allow-host"); allow.add_argument("host")
    sub.add_parser("disable")
    probe=sub.add_parser("emit"); probe.add_argument("task_id",nargs="?")
    # Explicit, operator-only foreground launch. Never stop, replace or register any process.
    tc=sub.add_parser("tunnel"); tc.add_argument("--client",type=Path,required=True); tc.add_argument("--id",required=True); tc.add_argument("--control-proxy"); tc.add_argument("--allow-non-loopback-proxy",action="store_true")
    a=cli.parse_args()
    if a.cmd=="serve": serve(a.state,a.port,a.callback_proxy_port,a.callback_proxy_host); return
    if a.cmd=="tunnel":
        if not a.client.is_absolute() or a.client.name.lower()!="tunnel-client.exe" or not a.client.is_file() or not re.fullmatch(r"tunnel_[a-zA-Z0-9_-]+",a.id): raise ValueError("invalid client path or tunnel ID")
        if not sys.stdin.isatty(): raise ValueError("a local interactive terminal is required")
        local(a.state,"status",{}); n=port_of(a.state)
        s=Service(a.state/"state.sqlite"); key=s.access("bridge"); s.db.close()
        env=os.environ.copy(); env["DOT_EVENT_BRIDGE_KEY"]=key
        if not env.get("CONTROL_PLANE_API_KEY"):
            runtime=getpass.getpass("Existing tunnel runtime key (input hidden; not saved): ")
            if not runtime: raise ValueError("empty runtime key")
            env["CONTROL_PLANE_API_KEY"]=runtime
        effective_proxy=a.control_proxy or env.get("CONTROL_PLANE_HTTP_PROXY")
        if effective_proxy:
            env["CONTROL_PLANE_HTTP_PROXY"]=validate_control_proxy(effective_proxy,allow_non_loopback=a.allow_non_loopback_proxy)
        args=[str(a.client),"run","--control-plane.tunnel-id="+a.id,"--control-plane.api-key=env:CONTROL_PLANE_API_KEY","--mcp.server-url=http://127.0.0.1:"+str(n)+"/mcp","--mcp.extra-headers=X-Dot-Bridge: env:DOT_EVENT_BRIDGE_KEY","--mcp.oauth-discovery=disabled"]
        print("Only proceed after stopping the original client for this tunnel. Type SWITCH to start the replacement:")
        if input().strip()!="SWITCH": return
        raise SystemExit(subprocess.run(args,env=env,check=False).returncode)
    if a.cmd=="status": answer=local(a.state,"status",{})
    elif a.cmd in ("allow-host","disable"): answer=local(a.state,"approve",{"host":a.host if a.cmd=="allow-host" else ""})
    else:
        tid=a.task_id or "probe-"+uuid.uuid4().hex[:16]; answer={"task_id":tid,**local(a.state,"probe",{"task_id":tid})}
    print(json.dumps(answer,ensure_ascii=False,indent=2))
if __name__=="__main__":
    try: main()
    except (OSError,ValueError,RuntimeError,sqlite3.Error) as e:
        print("Could not complete local action ("+type(e).__name__+"). Check Python, service status, port, current Windows user and input.",file=sys.stderr); sys.exit(1)
