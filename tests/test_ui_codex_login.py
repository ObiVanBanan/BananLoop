"""Tests for the isolated, official Codex app-server login ceremony (no real network)."""
from __future__ import annotations

import subprocess
import sys
import tempfile
import textwrap
import time
from pathlib import Path

from bananloop.ui_codex_login import CodexDeviceLogin, LoginUnavailable


def fake_binary(root: Path, monkeypatch, *, invalid_url: bool = False, auto_complete: bool = False,
                fail_first_completion: bool = False) -> str:
    binary = root / "fake-codex"
    counter = root / "login-starts"
    binary.write_text(textwrap.dedent(f'''\
        #!/usr/bin/env python3
        import json,sys,time,threading
        counter={str(counter)!r}
        try: starts=int(open(counter).read())
        except (FileNotFoundError,ValueError): starts=0
        with open(counter,'w') as f: f.write(str(starts+1))
        assert sys.argv[1:] == ['app-server']
        def send(o):
            sys.stdout.write(json.dumps(o) + '\\n')
            sys.stdout.flush()
        for line in sys.stdin:
            msg=json.loads(line)
            if 'id' not in msg: continue
            if msg['method']=='initialize':
                send({{'id':msg['id'],'result':{{'userAgent':'fake'}}}})
            elif msg['method']=='account/login/start':
                assert msg['params']=={{'type':'chatgptDeviceCode'}}
                send({{'id':msg['id'],'result':{{'type':'chatgptDeviceCode',
                    'loginId':'test-123','verificationUrl':{'"https://evil.example/device"' if invalid_url else '"https://auth.openai.com/codex/device"'},
                    'userCode':'ABCD-1234'}}}})
                if {auto_complete} or ({fail_first_completion} and starts == 0):
                    time.sleep(.1)
                    send({{'method':'account/login/completed','params':{{'loginId':'test-123','success':{auto_complete},'error':None}}}})
            elif msg['method']=='account/login/cancel':
                assert msg['params']=={{'loginId':'test-123'}}
                send({{'id':msg['id'],'result':{{}}}})
            else: raise AssertionError(msg['method'])
    '''))
    # CreateProcess cannot execute a Unix shebang. Keep the production argv
    # assertion, but run this test-only fake using the current interpreter.
    real_popen = subprocess.Popen

    def start_fake(argv, **kwargs):
        assert argv == [str(binary), "app-server"]
        return real_popen([sys.executable, str(binary), "app-server"], **kwargs)

    monkeypatch.setattr(subprocess, "Popen", start_fake)
    return str(binary)


def test_device_login_and_completion(monkeypatch):
    with tempfile.TemporaryDirectory() as tmp:
        login = CodexDeviceLogin(codex_path=fake_binary(Path(tmp), monkeypatch, auto_complete=True), timeout=3)
        try:
            state = login.start()
            assert state['phase'] in ('pending','completed')
            if state['phase']=='pending':
                assert state['verification_url'] == 'https://auth.openai.com/codex/device'
                assert state['user_code'] == 'ABCD-1234'
            for _ in range(80):
                if login.status()['phase']=='completed': break
                time.sleep(.02)
            assert login.status()=={'phase':'completed','verification_url':None,'user_code':None}
        finally: login.close()


def test_device_login_cancel(monkeypatch):
    with tempfile.TemporaryDirectory() as tmp:
        login = CodexDeviceLogin(codex_path=fake_binary(Path(tmp), monkeypatch), timeout=3)
        try:
            assert login.start()['phase']=='pending'
            assert login.cancel()['phase']=='cancelled'
            assert login.status()['user_code'] is None
        finally: login.close()


def test_device_login_rejects_untrusted_url(monkeypatch):
    with tempfile.TemporaryDirectory() as tmp:
        login = CodexDeviceLogin(codex_path=fake_binary(Path(tmp), monkeypatch, invalid_url=True), timeout=3)
        try:
            try: login.start()
            except LoginUnavailable: pass
            else: raise AssertionError('Untrusted verification URL accepted')
            assert login.status()['phase']=='failed'
        finally: login.close()


def test_device_login_can_retry_after_provider_failure(monkeypatch):
    with tempfile.TemporaryDirectory() as tmp:
        login = CodexDeviceLogin(
            codex_path=fake_binary(Path(tmp), monkeypatch, fail_first_completion=True), timeout=3)
        try:
            assert login.start()['phase'] == 'pending'
            for _ in range(80):
                if login.status()['phase'] == 'failed':
                    break
                time.sleep(.02)
            assert login.status() == {'phase': 'failed', 'verification_url': None, 'user_code': None}
            assert login.start()['phase'] == 'pending'
            assert login.status()['user_code'] == 'ABCD-1234'
        finally:
            login.close()


def test_missing_binary():
    login = CodexDeviceLogin(codex_path='')
    try:
        try: login.start()
        except LoginUnavailable: pass
        else: raise AssertionError('No binary should not start')
    finally: login.close()
