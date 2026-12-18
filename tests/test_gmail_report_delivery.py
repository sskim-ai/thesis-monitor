import asyncio
from pathlib import Path

import pytest
from pydantic import SecretStr

from app.config import Settings
from app.services import gmail_report_delivery as mail
from app.services.investor_report import write_report_bundle


@pytest.fixture
def report(tmp_path):
    generation = "local-kr-2026-12-18-consumer"
    messages = [dict(message_id=f"{name}_KR", text=name, NO_SEND=True, generation_id=generation)
                for name in ("MARKET", "SUMMARY")]
    bundle = tmp_path / "report"
    receipt = write_report_bundle(bundle, messages, report_context=dict(
        market="kr", kind="regular", generation=generation, completed="2026-12-18"))
    settings = Settings(notification_dry_run=False, unified_snapshot_live_delivery_authorized=True,
        notification_recipient_class="production", telegram_bot_token="synthetic-token",
        telegram_chat_id="100", telegram_test_chat_id="101", gmail_report_enabled=True,
        gmail_report_address="report@example.com", gmail_report_app_password=SecretStr("synthetic-password"))
    return dict(root=tmp_path/"mail", run_id=generation, generation_id=generation,
                bundle_root=bundle, receipt=receipt, canonical_messages=messages, settings=settings, live_report=True)


def run(args):
    return asyncio.run(mail.deliver_gmail_report(**args))


def test_exact_brief_html_and_dedup(report, monkeypatch):
    sent=[]
    monkeypatch.setattr(mail, "_send", lambda *args: sent.append(args))
    result = run(report)
    assert result["status"] == "SENT" and len(sent) == 1
    message = sent[0][2]
    brief = (report["bundle_root"]/report["receipt"]["files"]["brief"]["path"]).read_text()
    html = (report["bundle_root"]/report["receipt"]["files"]["html"]["path"]).read_bytes()
    assert message.get_body(preferencelist=("plain",)).get_content().rstrip() == brief.rstrip()
    assert next(message.iter_attachments()).get_payload(decode=True) == html
    assert message["To"] == message["From"] == "report@example.com"
    assert run(report) == result and len(sent) == 1
    assert len(list(report["root"].glob("*.intent.json"))) == 1
    assert len(list(report["root"].glob("*.result.json"))) == 1


@pytest.mark.parametrize("kind", ["no_send", "disabled", "unauthorized", "missing_secret"])
def test_disabled_and_authority_guards(report, monkeypatch, kind):
    sent=[]
    monkeypatch.setattr(mail, "_send", lambda *args: sent.append(args))
    if kind == "no_send":
        report["live_report"] = False
    elif kind == "disabled":
        report["settings"] = report["settings"].model_copy(update={"gmail_report_enabled": False})
    elif kind == "unauthorized":
        report["settings"] = report["settings"].model_copy(update={"notification_dry_run": True})
    else:
        report["settings"] = report["settings"].model_copy(update={"gmail_report_app_password": None})
    if kind in ("no_send", "disabled"):
        assert run(report)["status"] == "NOT_ENABLED_OR_NO_SEND"
    else:
        with pytest.raises(ValueError):
            run(report)
    assert not sent and not report["root"].exists()


def test_timeout_is_not_retried_and_does_not_report_success(report, monkeypatch):
    calls=[]
    def uncertain(*args):
        calls.append(1)
        raise TimeoutError()
    monkeypatch.setattr(mail, "_send", uncertain)
    with pytest.raises(TimeoutError):
        run(report)
    with pytest.raises(RuntimeError, match="uncertain_no_automatic_resend"):
        run(report)
    assert len(calls)==1 and len(list(report["root"].glob("*.intent.json")))==1
    assert not list(report["root"].glob("*.result.json"))
    assert asyncio.run(mail.optional_gmail_report(**report))["status"] == "GMAIL_FAILED_OR_UNCERTAIN_NO_AUTOMATIC_RETRY"


def test_private_config_is_owner_only_and_never_read_for_no_send(report, monkeypatch, tmp_path):
    from app.services.unified_run_artifacts import load_json
    private=tmp_path/"private.env"
    private.write_text("GMAIL_REPORT_ENABLED=true\nGMAIL_REPORT_ADDRESS=report@example.com\n"
                       "GMAIL_REPORT_APP_PASSWORD=synthetic-password\n")
    private.chmod(0o600)
    report["settings"]=report["settings"].model_copy(update={"gmail_report_enabled":False,
        "gmail_report_config_file":str(private)})
    calls=[]
    monkeypatch.setattr(mail,"_send",lambda *args:calls.append(1))
    assert run(report)["status"]=="SENT" and calls==[1]
    receipt=next(report["root"].glob("*.result.json"))
    assert "synthetic-password" not in receipt.read_text()
    assert "report@example.com" not in receipt.read_text()
    report["live_report"]=False
    private.unlink()
    assert run(report)["status"]=="NOT_ENABLED_OR_NO_SEND"
    report["live_report"]=True
    private.write_text("GMAIL_REPORT_ENABLED=true\nGMAIL_REPORT_ADDRESS=report@example.com\n"
                       "GMAIL_REPORT_APP_PASSWORD=synthetic-password\n")
    private.chmod(0o644)
    with pytest.raises(ValueError,match="permissions_invalid"):
        run(report)
    assert calls==[1] and load_json(receipt)["status"]=="SENT"


def test_tampering_and_destination_change_are_not_sent(report, monkeypatch):
    calls=[]
    monkeypatch.setattr(mail, "_send", lambda *args: calls.append(1))
    html=report["bundle_root"]/report["receipt"]["files"]["html"]["path"]
    old=html.read_bytes()
    html.write_bytes(b"changed")
    with pytest.raises(ValueError):
        run(report)
    html.write_bytes(old)
    run(report)
    report["settings"]=report["settings"].model_copy(update={"gmail_report_address": "other@example.com"})
    with pytest.raises(ValueError, match="prior_receipt_mismatch"):
        run(report)
    assert len(calls)==1


def test_natural_regular_delivery_keeps_telegram_and_gmail_independent(tmp_path, monkeypatch):
    import httpx
    from app.jobs import unified_market_snapshot as job
    from app.services.unified_run_artifacts import durable_json, load_json
    from tests.test_investor_report_delivery import authorized_mock_notifier
    from tests.test_regular_report_delivery import completed_cycle, SESSION

    directory = tmp_path/f"us-{SESSION}"
    completed_cycle(directory, "us")
    telegram, mails = [], []
    notifier, fingerprint = authorized_mock_notifier(lambda request: (
        telegram.append(request.url.path.rsplit("/",1)[-1]) or
        httpx.Response(200, json={"ok": True, "result": {"message_id": 100+len(telegram)}})))
    notifier.settings = notifier.settings.model_copy(update={
        "gmail_report_enabled": True, "gmail_report_address": "report@example.com",
        "gmail_report_app_password": SecretStr("synthetic-password")})
    monkeypatch.setattr(mail, "_send", lambda *args: mails.append(args))
    intent=directory/"intent.json"
    durable_json(intent, dict(load_json(intent), report_delivery_mode="LIVE_REPORT_SEND",
                              report_destination_fingerprint=fingerprint))
    result=asyncio.run(job._deliver_completed_local_report(directory,market="us",session=SESSION,notifier=notifier))
    assert result["gmail_delivery"]["status"]=="SENT"
    assert telegram==["sendMessage","sendDocument"] and len(mails)==1
    assert asyncio.run(job._deliver_completed_local_report(directory,market="us",session=SESSION,notifier=notifier))==result
    assert len(telegram)==2 and len(mails)==1


def test_gmail_timeout_does_not_erase_telegram_receipts(tmp_path, monkeypatch):
    import httpx
    from app.jobs import unified_market_snapshot as job
    from app.services.unified_run_artifacts import durable_json, load_json
    from tests.test_investor_report_delivery import authorized_mock_notifier
    from tests.test_regular_report_delivery import completed_cycle, SESSION
    directory=tmp_path/f"kr-{SESSION}"
    completed_cycle(directory,"kr")
    calls=[]
    notifier,fingerprint=authorized_mock_notifier(lambda request: (
        calls.append(request.url.path) or httpx.Response(200,json={"ok":True,"result":{"message_id":100+len(calls)}})))
    notifier.settings=notifier.settings.model_copy(update={"gmail_report_enabled":True,
        "gmail_report_address":"report@example.com","gmail_report_app_password":SecretStr("synthetic-password")})
    def fail(*args):
        raise TimeoutError()
    monkeypatch.setattr(mail,"_send",fail)
    intent=directory/"intent.json"
    durable_json(intent,dict(load_json(intent),report_delivery_mode="LIVE_REPORT_SEND",
                            report_destination_fingerprint=fingerprint))
    first=asyncio.run(job._deliver_completed_local_report(directory,market="kr",session=SESSION,notifier=notifier))
    assert first["gmail_delivery"]["status"]=="GMAIL_FAILED_OR_UNCERTAIN_NO_AUTOMATIC_RETRY"
    assert len(first["receipts"])==2 and len(calls)==2
    again=asyncio.run(job._deliver_completed_local_report(directory,market="kr",session=SESSION,notifier=notifier))
    assert again["gmail_delivery"]["status"]=="GMAIL_FAILED_OR_UNCERTAIN_NO_AUTOMATIC_RETRY"
    assert len(calls)==2 and len(list((directory/"gmail-delivery").glob("*.intent.json")))==1


def test_smtp_tls_and_refused_recipient():
    class SMTP:
        def __init__(self, host, port, *, timeout, context):
            assert (host,port,timeout)==("smtp.gmail.com",465,30) and context is not None
        def __enter__(self):
            return self
        def __exit__(self,*args):
            pass
        def login(self,address,password):
            assert (address,password)==("report@example.com","synthetic-password")
        def send_message(self,message,*,from_addr,to_addrs):
            assert from_addr=="report@example.com" and to_addrs==[from_addr]
            return {"report@example.com": (550,b"refused")}
    from email.message import EmailMessage
    from unittest.mock import patch
    with patch.object(mail.smtplib,"SMTP_SSL",SMTP), pytest.raises(RuntimeError,match="outcome_uncertain"):
        mail._send("report@example.com","synthetic-password",EmailMessage())


@pytest.mark.parametrize("telegram_status,expected", [("COMPLETE","SENT"),("PARTIAL","NOT_ENABLED_OR_NO_SEND")])
def test_natural_preopen_delivery_bound_to_frozen_report(tmp_path, monkeypatch, telegram_status, expected):
    from contextlib import contextmanager
    from datetime import date, datetime, timedelta, timezone
    from types import SimpleNamespace
    from app.jobs import preopen_briefing as job
    from app.services.preopen_delivery import render_preopen_messages

    opening=tmp_path/"opening"
    opening.mkdir()
    now=datetime(2026,12,18,8,0,tzinfo=timezone.utc)
    clock=lambda: now
    monkeypatch.setattr(job,"utc_now",clock)
    monkeypatch.setattr(job,"preopen_window",lambda *args:SimpleNamespace(
        opening_session=date(2026,12,18),delivery_end=now+timedelta(minutes=20)))
    @contextmanager
    def guard(**kwargs):
        yield opening
    async def no_prior(**kwargs):
        return None
    generation="a"*64
    messages=render_preopen_messages([dict(message_id="MARKET_KR",text="market",NO_SEND=True)])
    receipt=write_report_bundle(opening/"investor-report",messages,report_context=dict(
        market="kr",kind="preopen",generation=generation,completed="2026-12-17",
        opening_session="2026-12-18"))
    manifest=dict(scope={"destination_fingerprint":"test-fingerprint"},session_sha256=generation,
                  messages=messages,metadata={"investor_report":receipt})
    async def prepare(*args,**kwargs):
        return {"status":"COMPLETE","investor_report":receipt}
    async def telegram(**kwargs):
        return {"status":telegram_status,"normal_messages_sent":True,"physical_count":2}
    from tests.test_investor_report_delivery import authorized_mock_notifier
    notifier,_=authorized_mock_notifier(lambda request:None)
    notifier.settings=notifier.settings.model_copy(update={"gmail_report_enabled":True,
        "gmail_report_address":"report@example.com","gmail_report_app_password":SecretStr("synthetic-password")})
    calls=[]
    monkeypatch.setattr(mail,"_send",lambda *args:calls.append(args))
    for name,value in (("opening_guard",guard),("reconcile_opening",no_prior),("_prepare_opening",prepare),
        ("_verify_local_code_pin",lambda *args:None),
        ("scheduled_report_destination",lambda *args:(None,"test-fingerprint")),
        ("scheduled_report_notifier",lambda *args,**kwargs:notifier),
        ("_completed_manifest",lambda *args:(manifest,None,None)),("deliver_preopen",telegram)):
        monkeypatch.setattr(job,name,value)
    config=SimpleNamespace(mode="LIVE_REPORT_SEND",enabled=True,one_shot=None,market="kr",
                           run_root=tmp_path,shared_lease_path=tmp_path/"lease")
    result=asyncio.run(job.run_preopen("kr",run_roots={"kr":tmp_path},preview_root=tmp_path,
        clock=clock,collect=True,shared_lease_path=config.shared_lease_path,configuration=config,
        recipient_fingerprint="test-fingerprint"))
    assert result["gmail_delivery"]["status"]==expected
    assert len(calls)==(1 if telegram_status=="COMPLETE" else 0)
