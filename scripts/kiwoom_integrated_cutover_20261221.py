"""One dated cutover using the installed operator, launchd, and tunnel helpers."""
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
from getpass import GetPassWarning, getpass
from hashlib import sha256
import json
import os
from pathlib import Path
import plistlib
import re
import runpy
import signal
import subprocess
import sys
import time
import warnings
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from scripts import kiwoom_lane_host_startup as boot
from app.services.unified_run_artifacts import durable_bytes, durable_json

HOME = Path.home()
WORK = HOME / "Documents/ChatGPT/Thesis Monitor"
LIVE = WORK / "tm-gmail-delivery-cutover-20261218"
REGULATOR = WORK / "tm-integrated-release-20261203/regular_cutover.py"
DELIVERY = WORK / "tm-rpt-live-operating-20261213-mac/operate.py"
RESEARCH = HOME / ".codex/worktrees/kiwoom-p0-p3-20261221/research"
OUT = WORK / "outputs/TM_P0_P3_INTEGRATED_OPERATING_20261221_R4"
OPER = HOME / "Library/Application Support/ThesisMonitor/Operating"
DEST = OPER / "config/kiwoom-p0-p1-live-20261221-r4"
AGENTS = HOME / "Library/LaunchAgents"
SEED = WORK / "tm-plugin-09-p2-single-tunnel-20261116/private/START_PLAN.json"
READY = WORK / "tm-fundamental-standing-live-20261203/CONSUMER_ENABLED.json"
STOCK = "com.seungsoo.stock-screener"
OWNER = "com.seungsoo.ohlcv-analyst"
CONSUMER = "local.thesis-monitor.fundamental-research.consumer"
DOMAIN = f"gui/{os.getuid()}"
KST = ZoneInfo("Asia/Seoul")
PIN = "pin.json"


def read(path):
    return json.loads(Path(path).read_bytes())


def pin(path):
    path = Path(path)
    return dict(path=str(path),sha256=sha256(path.read_bytes()).hexdigest())


def checked(row):
    path = Path(row["path"])
    assert pin(path) == row
    return path


def put(parent, name, value):
    path = parent / name
    (durable_bytes if isinstance(value, bytes) else durable_json)(path, value, exclusive=True)
    return pin(path)


def run(*args, **kw):
    return subprocess.run(args,check=kw.pop("check",True),capture_output=True,text=True,timeout=kw.pop("timeout",20),**kw)


def git(path):
    parts = run("/usr/bin/git","-C",str(path),"log","-1","--format=%H %T %P").stdout.split()
    assert not run("/usr/bin/git","-C",str(path),"status","--porcelain").stdout.strip()
    return dict(zip(("commit","tree","parent"),parts,strict=True))


def launch(action,label_or_domain, *args, check=True):
    return run("/bin/launchctl",action,label_or_domain,*args,check=check)


def job(label):
    return launch("print",f"{DOMAIN}/{label}").stdout


def label_pid(label):
    m = re.search(r"(?m)^\s*pid = (\d+)$",job(label))
    return int(m[1]) if m else None


def now():
    return datetime.now(KST)


def authority_message():
    f, = (HOME / ".codex/sessions/2026/11/07").glob("*019f2bd6-93cc-7f32-b054-03ae39471eae*.jsonl")
    found = None
    with f.open("rb") as s:
        s.seek(max(0,f.stat().st_size-12_000_000))
        s.readline()
        for row in s:
            if "키움 API는 현재 이 Mac에서 Stock Screener와 Thesis Monitor만 사용하고 있어" not in row.decode():
                continue
            record = json.loads(row)
            if record["type"] == "response_item" and record["payload"].get("role") == "user":
                found = sha256(row).hexdigest()
    assert found, "KIWOOM_EXCLUSIVE_USE_DECLARATION_NOT_OBSERVED"
    return found


def runtime():
    old = read(LIVE/"operator-local/research-ready/STAGED.json")
    old_receipt = read(LIVE/"evidence/FINAL_OPERATING_READBACK.json")
    old_console = read(LIVE/"evidence/research-tunnel/CONSUMER_POLICY.json")
    marker = read(READY)
    assert old["policy"] == old_receipt["host_policy"] == marker["policy"] == pin(old["policy"]["path"])
    assert old_console["pid"] == label_pid(CONSUMER) and old_console["NO_SEND"]
    assert old_console["policy_sha256"] == marker["policy"]["sha256"]
    return old,old_receipt,marker,old_console


def attach_guard(argv, python, policy, mode):
    return [str(python),"-B",str(ROOT/"scripts/kiwoom_lane_host_startup.py"),mode,
            policy["path"],policy["sha256"],"--",*argv]


def stage():
    old,before,marker,old_console = runtime()
    assert (21,0) < (now().hour,now().minute) < (22,5), "NO_SAFE_CUTOVER_WINDOW"
    reg,authority = runpy.run_path(str(REGULATOR)),runpy.run_path(str(DELIVERY))
    reg["assert_quiet"]()
    r,e,m = git(ROOT),git(RESEARCH),git(Path(old["mcp_path"]))
    assert old["engine_commit"] == e["parent"] and old["mcp_commit"] == m["commit"]
    assert run("/usr/bin/git","-C",str(ROOT),"merge-base","--is-ancestor",before["pins"]["regular"]["commit"],r["commit"]).returncode == 0
    declaration_hash = authority_message()
    opdir = DEST / "operator"
    opdir.mkdir(parents=True,mode=0o700)
    OUT.mkdir(mode=0o700)
    before_dir,after_dir = DEST/"before",DEST/"after"
    before_dir.mkdir(mode=0o700)
    after_dir.mkdir(mode=0o700)
    host = read(checked(old["policy"]))
    previous_engine = read(checked(old["engine"]))
    original_engine = host["common_research"]
    engine = put(DEST,"ENGINE_POLICY.json", {**previous_engine,"source":{
        **previous_engine["source"],"code_sha":e["commit"]}})
    new_host = {**host,"common_research":{**original_engine,"root":str(RESEARCH),"commit":e["commit"],"tree":e["tree"],
                "entry":pin(RESEARCH/"app/jobs/exact_research.py"),"engine_policy":engine}}
    hp = put(DEST,"HOST_POLICY.json",new_host)
    base = read(checked(old["base_deploy"]))
    stock_policy, = [x["stock_runtime"] for x in host["protected_calendar"] if x["kind"]=="stock_screener"]
    normal_rows = {x["label"]: x for x in before["schedules"]}
    provider = "com.seungsoo.ohlcv-us-provider-refresh"
    master = "com.seungsoo.ohlcv-us-listing-master"
    labels = [*normal_rows,STOCK,provider,master,STOCK+"-market-cap-top100"]
    ledger_manual = HOME/"Documents/Codex/2026-07-04/new-chat-2/outputs/SS_STOCK_R15_OPERATOR_CONFIRMED_ACTIVATION_20261125/release/manual.sqlite"
    regular_config = {x["market"] if "market" in x else ("kr" if ".kr" in x["label"] else "us"):
        read(x["config"]) for x in normal_rows.values()}
    env_roles = dict(regular=regular_config["kr"]["settings_env_file"],research=previous_engine["source"]["settings_env_file"],
                     stock_daily=str(HOME/"Codex/stock_screener/.env"), stock_manual=str(HOME/"Codex/ohlcv-analyst/.env"))
    env_pins = [hp["path"],engine["path"], stock_policy["calendar"]["path"],
                str(HOME/"Codex/stock_screener/scripts/run_stock_screener_week_20261130.sh")]
    declaration = dict(contract=boot.SCHEMA,enabled=True,participants=list(boot.PARTICIPANTS),
        operator_message_sha256=declaration_hash, credential_paths=env_roles,
        ledgers=dict(daily=stock_policy["ledger"],manual=str(ledger_manual)),
        locks=dict(worker=str(Path(base["job_root"])/"worker.lock"),stock=str(HOME/"Codex/stock_screener/logs/.stock_screener_global.lock"),
                   pair=old["lease"]["path"]),
        mcp=dict(source=old["mcp_path"],python=plistlib.loads((AGENTS/(CONSUMER+".plist")).read_bytes())["ProgramArguments"][0],
                 commit=m["commit"],policy=hp["path"],job_root=base["job_root"],
                 job_args=dict(base_catalog=base["catalog"],receipt_dir=base["receipt_dir"])),
        scheduled_labels=labels, campaign_roots=[str(OPER/"runs/regular"), str(Path(base["job_root"])/"runs")],
        pins={path:pin(path)["sha256"] for path in env_pins})
    declaration["binding"] = dict(host=boot._host(),lane_root=str(boot.lane.DEFAULT_ROOT),
        lane_lock_inode=boot._identity(boot.lane.DEFAULT_ROOT/"lane.lock"),account_fingerprint=boot._credentials(env_roles),
        ledger_inodes={k:boot._identity(path) for k,path in declaration["ledgers"].items()})
    boot._admission_binding(declaration)
    local = put(DEST,"KIWOOM_LOCAL_OPERATOR_SCOPE.json",declaration)
    current = boot.start("owner",Path(local["path"]),local["sha256"])
    assert current == {"status":"CURRENT_BOOT_NO_OP","HTTP":0}
    with boot.owner_admission(Path(local["path"]),local["sha256"])(boot.lane.DEFAULT_ROOT,{}):
        pass  # Exercise the installed read-only admission now, without an epoch or provider call.
    copied = put(opdir,"consumer_launcher.py",(LIVE/"consumer_launcher.py").read_bytes())
    launcher=Path(old["live_launcher"]["path"])
    lt=launcher.read_text()
    for k in ("path","sha256"):
        assert lt.count(old["policy"][k])==1
        lt=lt.replace(old["policy"][k],hp[k])
    current_launcher=put(before_dir,"mcp.command",launcher.read_bytes())
    clean_launcher=put(after_dir,"mcp.command",lt.encode())
    # Reuse the Consumer launcher's own verified plan contract and checker.
    (opdir/"operator-local/research-ready").mkdir(parents=True,mode=0o700)
    new_stage=dict(old,old_marker=marker,consumer_pid=old_console["pid"],policy=hp,engine=engine,
                   engine_commit=e["commit"],engine_tree=e["tree"],launcher_code=copied,
                   live_launcher=pin(launcher),clean=clean_launcher,before_launcher=current_launcher)
    rows = {}
    configs = {}
    for label in (*normal_rows, STOCK, OWNER, CONSUMER):
        path = AGENTS/(label+".plist")
        raw=path.read_bytes()
        spec=plistlib.loads(raw)
        argv=list(spec["ProgramArguments"])
        expected=plistlib.loads(raw)
        row=normal_rows.get(label)
        if row is not None:
            assert pin(path)["sha256"]==row["plist_sha256"]
            old_cfg=Path(row["config"])
            assert pin(old_cfg)["sha256"]==row["config_sha256"]
            config=read(old_cfg)
            market=config["market"]
            if market not in configs:
                configs[market]=put(DEST/"data/local-launchd",old_cfg.name,{**config,"code_commit":r["commit"]})
            argv[argv.index(str(old_cfg))]=configs[market]["path"]
            spec["WorkingDirectory"]=str(ROOT)
            prefix=argv[argv.index("-m")-2]
            spec["ProgramArguments"]=attach_guard(argv,prefix,local,"check")
            env=authority["base_environment"]()
            before_probe=authority["probe"](expected,market,old_cfg,env)
            after_probe=authority["probe"](spec,market,Path(configs[market]["path"]),env)
            assert before_probe==row["authority"] and after_probe=={**before_probe,"code_commit":r["commit"]}
        elif label==STOCK:
            # Keep the original wrapper and 17:00 calendar; check before the
            # wrapper can reserve or STOP an existing Daily slot.
            spec["ProgramArguments"]=attach_guard(argv,stock_policy["python"],local,"check")
        elif label==OWNER:
            spec["ProgramArguments"]=attach_guard(argv,str(Path(spec["WorkingDirectory"])/".venv/bin/python"),local,"owner")
        else:
            assert argv[2]==old["launcher_code"]["path"] and argv[8]==old["policy"]["path"]
            argv[2],argv[8],argv[10]=copied["path"],hp["path"],hp["sha256"]
            spec["ProgramArguments"]=attach_guard(argv,argv[0],local,"check")
        assert spec.get("StartCalendarInterval")==expected.get("StartCalendarInterval")
        assert spec.get("EnvironmentVariables")==expected.get("EnvironmentVariables")
        original=put(before_dir,path.name,raw)
        revised=put(after_dir,path.name,plistlib.dumps(spec,sort_keys=False))
        run("/usr/bin/plutil","-lint","--",revised["path"])
        rows[label]=dict(path=str(path),before=original,after=revised)
        if row is not None:
            rows[label].update(market=market,authority=after_probe)
    new_stage["consumer"]=rows[CONSUMER]["after"]
    new_stage["before_consumer"]=rows[CONSUMER]["before"]
    put(opdir/"operator-local/research-ready","STAGED.json",new_stage)
    rawc=plistlib.loads(Path(new_stage["consumer"]["path"]).read_bytes())["ProgramArguments"]
    argv=rawc[rawc.index("--")+1:]
    cmd=[argv[0],"-B",argv[2],"consumer-check",*argv[4:]]
    proof=json.loads(run(*cmd,cwd=old["mcp_path"],timeout=35).stdout)
    assert proof["status"]=="CANDIDATE_CONSUMER_RUNTIME_PASS_NOT_STARTED" and proof["NO_SEND"]
    assert proof["loaded_modules"]==old_console["loaded_modules"] and proof["monitoring_binding_pass"]
    put(DEST,PIN,dict(before=old,pins=dict(regular=r,research=e,mcp=m),rows=rows,old_marker=marker,old_console=old_console,
        candidate_proof=proof,new_stage=new_stage,local_policy=local,configs=configs,cutover_driver=pin(__file__),
        active_launcher=str(launcher),operator_message_sha256=declaration_hash))
    print(json.dumps(dict(status="STAGED",pins=dict(regular=r,research=e,mcp=m),preflight="CURRENT_BOOT_NO_OP",
        existing_admission_bounded_no_http=True,operator_exclusive_scope=list(boot.PARTICIPANTS),scheduled_delivery_authority_pass=4)))


if __name__=="__main__":
    os.umask(0o077)
    stage()
