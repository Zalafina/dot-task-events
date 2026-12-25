"""Private local producer CLI. This registers proposals, never authorizes execution."""
import argparse
import json
import os
from pathlib import Path
import sqlite3
import sys
import uuid
import dot_events as d

def default_state():
    custom=os.environ.get("DOT_TASK_STATE")
    return Path(custom) if custom else Path(os.environ.get("LOCALAPPDATA") or Path.home())/"DotTaskEvents-Probe"

def main(argv=None):
    p=argparse.ArgumentParser(prog="dot-task",description=__doc__)
    p.add_argument("--version",action="version",version="dot-task 0.2.0")
    p.add_argument("--state",type=Path,default=default_state(),help="Private state directory; defaults to the local service profile")
    sub=p.add_subparsers(dest="cmd",required=True)
    send=sub.add_parser("send",help="register a bounded task proposal for owner review")
    send.add_argument("--source",choices=d.SOURCES,default="manual",help="self-reported label, not an identity")
    send.add_argument("--idempotency-key",help="a reusable non-secret unique key for the same source and proposal")
    send.add_argument("--stdin",action="store_true",help="read at most 4096 UTF-8 bytes from stdin instead of a shell argument")
    send.add_argument("description",nargs="?")
    status=sub.add_parser("status",help="show the local service or one proposal's observed states"); status.add_argument("task_id",nargs="?")
    ls=sub.add_parser("list",help="list local proposal metadata (not descriptions)");ls.add_argument("--limit",type=int,default=20)
    a=p.parse_args(argv); retry_key=None
    try:
        if a.cmd=="send":
            if a.stdin:
                if a.description is not None: p.error("use either a description or --stdin")
                raw=sys.stdin.buffer.read(d.MAX_DESCRIPTION_BYTES+1)
                if len(raw)>d.MAX_DESCRIPTION_BYTES: raise ValueError("description too long")
                text=raw.decode("utf-8")
            else:
                if a.description is None:p.error("a description or --stdin is required")
                text=a.description
            retry_key=a.idempotency_key or ("req-"+uuid.uuid4().hex)
            if not d.KEY.fullmatch(retry_key): raise ValueError("invalid idempotency key")
            d.proposal_input(a.source,text,retry_key)
            result=d.local(a.state,"propose",{"source":a.source,"description":text,"idempotency_key":retry_key})
            result["idempotency_key"]=retry_key
        elif a.cmd=="status":
            if a.task_id: result=d.local(a.state,"task-status",{"task_id":a.task_id})
            else: result=d.local(a.state,"status",{})
        else:
            if not 1<=a.limit<=50:p.error("limit must be 1 to 50")
            result=d.local(a.state,"list",{"limit":a.limit})
        print(json.dumps(result,ensure_ascii=True,indent=2))
        return 0
    except (OSError,ValueError,RuntimeError,d.Err,sqlite3.Error) as e:
        reason=str(e) if isinstance(e,ValueError) and str(e) in {"idempotency_conflict","proposal_queue_full","proposal_not_found","invalid_parameters","description too long","invalid idempotency key"} else "proposal rejected or local v0.2 service unavailable"
        print("dot-task: "+reason,file=sys.stderr)
        if retry_key and d.KEY.fullmatch(retry_key):
            print("If delivery is uncertain, retry the identical source and description with --idempotency-key "+retry_key+" (do not use a new key).",file=sys.stderr)
        return 1
if __name__=="__main__": raise SystemExit(main())
