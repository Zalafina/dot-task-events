"""No external traffic. Challenge & webhook are simulated; an actual local HTTP process also runs."""
import base64, datetime, hashlib, hmac, http.client, json, os, pathlib, socket, ssl, subprocess, sys
import tempfile, time, unittest
from unittest.mock import patch, MagicMock
import dot_events as d
K = "whsec_"+base64.b64encode(bytes(range(32))).decode()  # public, deterministic test vector
K2 = "whsec_"+base64.b64encode(bytes(range(32,64))).decode()
HOST = "callback.example.com"  # mocked; not an actual OpenAI address
URL = "https://"+HOST+"/opaque-test"
def p(key=K,**extra):
    return {"name":"job.ready","arguments":{"queue_id":d.QUEUE},"delivery":{"mode":"webhook","url":URL,"secret":key},"cursor":None,**extra}
def seal(v): return base64.b64encode(v)
def unseal(v): return base64.b64decode(v)
class Receiver:
    def __init__(self): self.msg=[]; self.challenge="echo"; self.code=200; self.key=K
    def __call__(self,url,body,h):
        assert url==URL; packet=json.loads(body)
        raws=base64.b64decode(self.key[6:])
        want="v1,"+base64.b64encode(hmac.new(raws,h["webhook-id"].encode()+b"."+h["webhook-timestamp"].encode()+b"."+body,hashlib.sha256).digest()).decode()
        if want not in h["webhook-signature"].split(" "): raise AssertionError("signature mismatch")
        self.msg.append((packet,h,body))
        if packet.get("type")=="verification":
            assert h["webhook-id"].startswith("verify_")
            return 200, d.blob({"challenge":packet["challenge"] if self.challenge=="echo" else "wrong"})
        assert h["webhook-id"]==packet["eventId"]
        return self.code,b""
class EventTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(); self.db=pathlib.Path(self.tmp.name)/"test.sqlite"; self.rx=Receiver(); self.clock=1710000000
        self.seq=iter("safe-test-nonce-"+str(i) for i in range(100))
        self.s=self.open()
    def open(self): return d.Service(self.db,seal,unseal,self.rx,now=lambda:float(self.clock),nonce=lambda:next(self.seq))
    def tearDown(self): self.s.db.close(); self.tmp.cleanup()
    def subscribe(self): self.s.allow(HOST); return self.s.sub(p())
    def test_catalog_and_read_tool_only(self):
        c=self.s.rpc("initialize",{})
        self.assertEqual(c["protocolVersion"],"2025-03-26"); self.assertEqual(set(c["capabilities"]),{"tools","events"})
        self.assertEqual([e["name"] for e in self.s.rpc("events/list",{})["events"]],["job.ready"])
        self.assertEqual([t["name"] for t in self.s.rpc("tools/list",{})["tools"]],["get_test_task"])
        with self.assertRaises(d.Err): self.s.rpc("tools/call",{"name":"run_shell","arguments":{}})
    def test_fail_closed_and_do_not_echo_credentials(self):
        with self.assertRaises(d.Err) as ctx: self.s.sub(p())
        self.assertEqual(ctx.exception.code,-32015); self.assertEqual(self.rx.msg,[])
        self.assertEqual(self.s.status()["requested_host"],HOST)
        st=json.dumps(self.s.status()); self.assertNotIn(K,st); self.assertNotIn("opaque-test",st)
        self.assertEqual(self.s.status()["active_subscriptions"],0)
    def test_invalid_filter_and_signing_key(self):
        self.s.allow(HOST)
        for pp in (p(arguments={"queue_id":"other"}),p(arguments={"queue_id":d.QUEUE,"prompt":"secret"}),p(name="job.delete"),p("short"),p("whsec_YQ=="),p(ttlMs=False),p(ttlMs=0),p(cursor="unavailable")):
            with self.subTest(case=list(pp)): 
                with self.assertRaises(d.Err): self.s.sub(pp)
        self.assertEqual(self.rx.msg,[])
    def test_failed_challenge_never_activates(self):
        self.s.allow(HOST); self.rx.challenge="wrong"
        with self.assertRaises(d.Err) as c: self.s.sub(p())
        self.assertEqual(c.exception.reason,"challenge_failed"); self.assertEqual(self.s.status()["active_subscriptions"],0)
        self.s.probe("probe-12345678"); self.assertFalse(self.s.step()); self.assertEqual(len(self.rx.msg),1)
    def test_lifecycle_idempotence_refresh_lookup_and_no_instructions(self):
        a=self.subscribe(); b=self.s.sub(p()); self.assertEqual(a["id"],b["id"]); self.assertIsNone(b["cursor"])
        self.assertFalse(b["truncated"]); self.assertEqual(len(self.rx.msg),1)
        q=self.s.probe("probe-t0000001"); self.assertTrue(q["new"]); self.assertFalse(self.s.probe("probe-t0000001")["new"]); self.assertTrue(self.s.step()); self.assertFalse(self.s.step())
        evt=self.rx.msg[-1][0]; self.assertEqual(evt["data"],{"queue_id":d.QUEUE,"kind":"connectivity_probe","task_id":"probe-t0000001"})
        self.assertEqual(evt["eventId"],q["event_id"]); self.assertEqual(self.rx.msg[-1][1]["X-MCP-Subscription-Id"],a["id"])
        rr=self.s.rpc("tools/call",{"name":"get_test_task","arguments":{"task_id":"probe-t0000001"}}); self.assertEqual(json.loads(rr["content"][0]["text"])["state"],"ready")
        bad=self.s.rpc("tools/call",{"name":"get_test_task","arguments":{"task_id":"probe-m0000000"}}); self.assertTrue(bad["isError"])
        no=p(); no.pop("cursor"); no["delivery"].pop("secret"); self.assertEqual(self.s.unsub(no),{}); self.assertEqual(self.s.unsub(no),{})
        self.s.probe("probe-t0000002"); self.assertFalse(self.s.step())
    def test_restart_ttl_and_access_revocation(self):
        self.s.allow(HOST); a=self.s.sub(p(ttlMs=1250)); self.assertEqual(a["refreshBefore"],d.stamp(self.clock+1.25))
        self.s.db.close(); self.s=self.open(); self.assertEqual(self.s.status()["active_subscriptions"],1)
        self.s.probe("probe-00000001"); self.clock+=2; self.s.step(); self.assertEqual(len(self.rx.msg),1)
        self.s.sub(p()); self.s.probe("probe-00000002"); self.s.allow(""); self.assertFalse(self.s.step())
        self.assertEqual(self.s.status()["active_subscriptions"],0)
    def test_rotation_then_retirement(self):
        a=self.subscribe(); self.rx.key=K2; self.clock+=1; b=self.s.sub(p(K2)); self.assertEqual(a["id"],b["id"])
        self.s.probe("probe-t0000001"); self.s.step(); self.assertEqual(len(self.rx.msg[-1][1]["webhook-signature"].split(" ")),2)
        self.clock+=91; self.s.probe("probe-t0000002"); self.s.step(); self.assertEqual(len(self.rx.msg[-1][1]["webhook-signature"].split(" ")),1)
    def test_bounded_retries_stable_body_fresh_signatures(self):
        self.subscribe(); self.rx.code=503; self.s.probe("probe-12345678"); self.s.step(); self.assertFalse(self.s.step())
        self.clock+=2; self.s.step(); self.clock+=4; self.s.step(); self.clock+=100; self.assertFalse(self.s.step())
        sent=self.rx.msg[1:]; self.assertEqual(len(sent),3); self.assertEqual(len({x[2] for x in sent}),1)
        self.assertEqual(len({x[1]["webhook-signature"] for x in sent}),3); self.assertIn("exhausted",self.s.status()["webhook_status"])
    def test_410_and_413_not_retried(self):
        self.subscribe()
        for status,tid in [(413,"probe-e0000000"),(410,"probe-e0000001")]:
            self.rx.code=status; self.s.probe(tid); self.s.step(); self.clock+=100; self.assertFalse(self.s.step())
        self.assertEqual(len(self.rx.msg),3); self.assertEqual(self.s.status()["active_subscriptions"],0)
    def test_uncertain_crash_does_not_replay(self):
        self.subscribe(); e=self.s.probe("probe-h0000001")["event_id"]
        self.s.db.execute("UPDATE outbox SET state='attempting' WHERE eid=?",(e,))
        self.s.db.close(); self.s=self.open(); self.assertFalse(self.s.step()); self.assertEqual(len(self.rx.msg),1)
    def test_callback_urls_and_all_resolved_ips(self):
        for url in ["http://"+HOST,"https://localhost","https://127.0.0.1/x","https://u:p@"+HOST+"/","https://"+HOST+":444/","https://"+HOST+"/#redirect","https://"+HOST+"\\foo/"]:
            with self.subTest(url=url):
                with self.assertRaises(d.Err): d.address(url)
        def answer(*ips): return lambda *args:[(socket.AF_INET,socket.SOCK_STREAM,6,"",(x,443)) for x in ips]
        for ip in ["127.0.0.1","10.0.0.1","169.254.169.254","::1","::ffff:8.8.8.8","224.0.0.1"]:
            with self.subTest(ip=ip):
                with self.assertRaises(d.Err): d.public_ips(HOST,answer("8.8.8.8",ip))
        self.assertEqual(str(d.public_ips(HOST,answer("8.8.8.8"))[0]),"8.8.8.8")
    def test_flag_redirect_and_pin_tls_hostname(self):
        resp=MagicMock(); resp.status=302; resp.read.return_value=b""
        cx=MagicMock(); cx.getresponse.return_value=resp
        with patch.object(d,"public_ips",return_value=[d.ipaddress.ip_address("8.8.8.8")]),patch.object(d.socket,"socket") as socket_factory,patch.object(d.ssl,"create_default_context") as ssl_factory,patch.object(d.http.client,"HTTPSConnection",return_value=cx):
            with self.assertRaises(d.Err) as err: d.direct_post(URL,b"{}",{})
            self.assertEqual(err.exception.reason,"redirect_blocked")
            sock=socket_factory.return_value.__enter__.return_value; sock.connect.assert_called_once_with(("8.8.8.8",443))
            ssl_factory.return_value.wrap_socket.assert_called_once_with(sock,server_hostname=HOST); cx.request.assert_called_once(); cx.close.assert_called_once()
@unittest.skipUnless(os.name=="nt","entrypoint is intended for Windows")
class WindowsHTTP(unittest.TestCase):
    def test_real_entrypoint_auth_ports_no_outbound_dpapi_and_cli(self):
        with tempfile.TemporaryDirectory() as temp:
            state=pathlib.Path(temp)/"sandbox"; exe=[sys.executable,"-B",str(pathlib.Path(d.__file__).resolve()),"--state",str(state)]
            run=subprocess.Popen([*exe,"serve","--port","0"],stdout=subprocess.PIPE,stderr=subprocess.PIPE,creationflags=subprocess.CREATE_NO_WINDOW)
            try:
                deadline=time.monotonic()+8
                while not (state/"port.txt").is_file() and run.poll() is None and time.monotonic()<deadline: time.sleep(.05)
                self.assertIsNone(run.poll()); port=d.port_of(state); self.assertGreater(port,0)
                st=d.Service(state/"state.sqlite"); bridge=st.access("bridge"); producer=st.access("producer")
                self.assertNotEqual(bridge,producer); self.assertNotIn(bridge.encode(),st.get("key.bridge")); st.db.close()
                def post(url,obj,heads=None):
                    c=http.client.HTTPConnection("127.0.0.1",port,timeout=3); headers={"Content-Type":"application/json",**(heads or {})}
                    try:
                        c.request("POST",url,body=d.blob(obj),headers=headers); r=c.getresponse(); return r.status,r.read()
                    finally:c.close()
                def rpc(method,params):return {"jsonrpc":"2.0","id":7,"method":method,"params":params}
                auth={"X-Dot-Bridge":bridge}
                self.assertEqual(post("/mcp",rpc("events/list",{}))[0],401)
                self.assertEqual(post("/mcp",rpc("events/list",{}),{"X-Dot-Bridge":producer})[0],401)
                self.assertEqual(post("/local/probe",{"task_id":"probe-12345678"},auth)[0],401)
                self.assertEqual(post("/mcp",rpc("events/list",{}),{**auth,"Origin":"https://other.example"})[0],403)
                self.assertEqual(post("/mcp",rpc("events/list",{}),{**auth,"Host":"example.com"})[0],403)
                st,out=post("/mcp",rpc("initialize",{"protocolVersion":d.VERSION}),auth); self.assertEqual(st,200); self.assertIn("events",json.loads(out)["result"]["capabilities"])
                self.assertEqual(post("/mcp",{"jsonrpc":"2.0","method":"notifications/initialized"},auth),(202,b""))
                self.assertEqual(json.loads(post("/mcp",rpc("events/list",{}),auth)[1])["result"]["events"][0]["name"],"job.ready")
                status,body=post("/mcp",rpc("events/subscribe",p()),auth); self.assertEqual(status,200); self.assertEqual(json.loads(body)["error"]["data"]["reason"],"destination_not_approved"); self.assertNotIn(K.encode(),body)
                def local(*args):
                    r=subprocess.run([*exe,*args],capture_output=True,check=True,timeout=6,creationflags=subprocess.CREATE_NO_WINDOW)
                    self.assertNotIn(bridge.encode(),r.stdout+r.stderr); self.assertNotIn(producer.encode(),r.stdout+r.stderr); return json.loads(r.stdout)
                s=local("status"); self.assertIsNone(s["callback_host"]); self.assertEqual(s["requested_host"],HOST)
                self.assertTrue(local("emit","probe-12345678")["new"]); self.assertFalse(local("emit","probe-12345678")["new"])
                self.assertEqual(local("status")["webhook_status"],{})
                rec=json.loads(post("/mcp",rpc("tools/call",{"name":"get_test_task","arguments":{"task_id":"probe-12345678"}}),auth)[1]); self.assertFalse(rec["result"]["isError"])
                self.assertEqual(post("/local/probe",{"task_id":"probe-12345678","command":"hi"},{"X-Dot-Producer":producer})[0],400)
            finally:
                run.terminate(); out,err=run.communicate(timeout=5); self.assertNotIn(K.encode(),out+err)

@unittest.skipUnless(os.name=="nt","Windows background launcher")
class WindowsLauncher(unittest.TestCase):
    def test_isolated_background_start_status_and_stop(self):
        import re,shutil
        ps=shutil.which("powershell.exe")
        if not ps: self.skipTest("Windows PowerShell not found")
        with tempfile.TemporaryDirectory() as td:
            root=pathlib.Path(td); env=dict(os.environ,LOCALAPPDATA=str(root))
            script=pathlib.Path(d.__file__).resolve().parent/"Start-Local.ps1"
            # Require normal local execution policy; no policy bypass or change.
            args=[ps,"-NoLogo","-NoProfile","-NonInteractive","-File",str(script),"-CallbackProxyPort","32123"]
            run=subprocess.run(args,capture_output=True,env=env,timeout=18,creationflags=subprocess.CREATE_NO_WINDOW)
            pid=None
            try:
                match=re.search(rb"Local service PID (\d+); MCP http://127\.0\.0\.1:(\d+)/mcp",run.stdout)
                self.assertEqual(run.returncode,0,"starter rejected; check local script policy")
                self.assertIsNotNone(match); pid=int(match[1]); port=int(match[2])
                self.assertEqual(port,d.port_of(root/"DotTaskEvents-Probe"))
                second=subprocess.run(args,capture_output=True,env=env,check=True,timeout=12,creationflags=subprocess.CREATE_NO_WINDOW)
                self.assertEqual(json.loads(second.stdout)["active_subscriptions"],0); self.assertEqual(json.loads(second.stdout)["callback_proxy_port"],32123)
            finally:
                if pid is not None:
                    import ctypes
                    kernel=ctypes.WinDLL("kernel32",use_last_error=True)
                    kernel.OpenProcess.argtypes=[ctypes.c_ulong,ctypes.c_int,ctypes.c_ulong]; kernel.OpenProcess.restype=ctypes.c_void_p
                    kernel.TerminateProcess.argtypes=[ctypes.c_void_p,ctypes.c_uint]
                    kernel.WaitForSingleObject.argtypes=[ctypes.c_void_p,ctypes.c_ulong]
                    kernel.CloseHandle.argtypes=[ctypes.c_void_p]
                    handle=kernel.OpenProcess(0x100001,False,pid)
                    if handle:
                        kernel.TerminateProcess(handle,0); kernel.WaitForSingleObject(handle,3000); kernel.CloseHandle(handle)


class ProxyTests(unittest.TestCase):
    def test_proxy_requires_exact_openai_event_path_before_dns(self):
        resolve=MagicMock()
        connect=MagicMock()
        for url in ("https://callback.example.com/webhook/mcp-events/"+"a"*32,"https://connectors.api.openai.com/other","https://connectors.api.openai.com/webhook/mcp-events/"+"a"*32+"?redirect=1","https://connectors.api.openai.com.evil.example/webhook/mcp-events/"+"a"*32):
            with self.assertRaises(d.Err):d.trusted_proxy_post(url,b"{}",{},8888,resolve,connect)
        resolve.assert_not_called(); connect.assert_not_called()
    def test_doh_answers_and_dns_question(self):
        query="connectors.api.openai.com"
        sockets=[]
        def conn(ip,host,port):
            self.assertEqual((ip,host,port),("1.1.1.1","cloudflare-dns.com",8888))
            typ=1 if not sockets else 28
            obj=MagicMock(); sockets.append(obj)
            response=obj.getresponse.return_value; response.status=200
            response.read.return_value=d.blob({"Status":0,"Question":[{"name":query+".","type":typ}],"Answer":[{"type":typ,"data":"8.8.8.8" if typ==1 else "2606:4700:4700::1111"}]})
            return obj
        result=d.openai_public_dns(8888,conn)
        self.assertEqual(len(result),2)
        self.assertEqual(sockets[0].request.call_args.args[1],"/dns-query?name="+query+"&type=A")
        self.assertEqual(sockets[1].request.call_args.args[1],"/dns-query?name="+query+"&type=AAAA")
        for s in sockets:s.close.assert_called_once()
        for payload,status in [
            ({"Status":0,"Question":[{"name":query,"type":1}],"Answer":[{"type":1,"data":"8.8.8.8"},{"type":1,"data":"198.18.0.1"}]},200),
            ({"Status":0,"Question":[{"name":"other.example","type":1}],"Answer":[{"type":1,"data":"8.8.8.8"}]},200),
            ({},302)]:
            cx=MagicMock(); rr=cx.getresponse.return_value; rr.status=status; rr.read.return_value=d.blob(payload)
            with self.assertRaises(d.Err):d.openai_public_dns(8888,lambda *args:cx)
            cx.close.assert_called_once()
    def test_numeric_connect_and_tls_name(self):
        with patch.object(d.http.client,"HTTPConnection") as maker,patch.object(d.ssl,"create_default_context") as tls:
            conn=maker.return_value
            oldsock=conn.sock
            d.proxy_socket("8.8.8.8","connectors.api.openai.com",8888)
            maker.assert_called_once_with("127.0.0.1",8888,timeout=6)
            conn.set_tunnel.assert_called_once_with("8.8.8.8",443)
            tls.return_value.wrap_socket.assert_called_once_with(oldsock,server_hostname="connectors.api.openai.com")
            with self.assertRaises(d.Err):d.proxy_socket("198.18.0.2","connectors.api.openai.com",8888)
            self.assertEqual(maker.call_count,1)
    def test_send_once_after_tls_and_public_checks_no_redirect(self):
        h="connectors.api.openai.com"; path="/webhook/mcp-events/"+"a"*32; url="https://"+h+path
        c=MagicMock(); r=c.getresponse.return_value; r.status=302; r.read.return_value=b""
        connect=MagicMock(return_value=c)
        with self.assertRaises(d.Err) as ex:d.trusted_proxy_post(url,b"{}",{"test":"header"},8888,lambda _:["8.8.8.8"],connect)
        self.assertEqual(ex.exception.reason,"redirect_blocked"); connect.assert_called_once_with("8.8.8.8",h,8888)
        c.request.assert_called_once_with("POST",path,body=b"{}",headers={"test":"header","Host":h})
        c.close.assert_called_once()
        connect.reset_mock()
        with self.assertRaises(d.Err):d.trusted_proxy_post(url,b"{}",{},8888,lambda _:["8.8.8.8","198.18.0.2"],connect)
        connect.assert_not_called()

if __name__=="__main__": unittest.main(verbosity=2)
