"""HTTPS app: auth, CSRF, headers, origin checks, and PTT over the control WebSocket."""

import json
import time
from unittest.mock import patch

import pytest
from argon2 import PasswordHasher
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from radio_web_remote.audio import pcm
from radio_web_remote.audio.backend import SimAudioBackend
from radio_web_remote.config import Config, PttConfig, RadioConfig
from radio_web_remote.radios.icom import IC7300
from radio_web_remote.security import users as users_mod
from radio_web_remote.security.audit import AuditLog
from radio_web_remote.security.users import UserStore
from radio_web_remote.sim.icom import IcomSimulator, loopback_transport
from radio_web_remote.station.radio_station import RadioStation
from radio_web_remote.station.tx_controller import Role
from radio_web_remote.web.app import CSP, create_app

BASE = "https://testserver"
ORIGIN = {"origin": BASE}
PW = "correct horse battery"


@pytest.fixture
def env(tmp_path):
    store = UserStore(
        tmp_path / "users.db", hasher=PasswordHasher(time_cost=1, memory_cost=8, parallelism=1)
    )
    store.create_user("admin", PW, Role.ADMIN, "N0ADM")
    store.create_user("alice", PW, Role.OPERATOR, "N0CALL")
    store.create_user("bob", PW, Role.OPERATOR, "N1CALL")
    store.create_user("lee", PW, Role.LISTENER)
    sim = IcomSimulator(IC7300)
    ptt = PttConfig(heartbeat_interval_s=0.1, heartbeat_timeout_s=0.5)
    cfg = Config.model_validate({"ptt": ptt.model_dump()})
    audit = AuditLog(tmp_path / "audit.log")
    radio_audio, host_audio = SimAudioBackend(monitor=False), SimAudioBackend(monitor=False)
    station = RadioStation(
        RadioConfig(id="ic7300"),
        ptt,
        transport_factory=lambda: loopback_transport(sim),
        audit=audit,
        poll_interval_s=0.1,
        tx_watchdog_s=0.02,
        radio_audio=radio_audio,
        host_audio=host_audio,
    )
    ca = tmp_path / "ca.crt"
    ca.write_text("-----BEGIN CERTIFICATE-----\nTEST\n-----END CERTIFICATE-----\n")
    app = create_app(cfg, store, {"ic7300": station}, audit=audit, ca_cert_file=ca)
    with TestClient(app, base_url=BASE) as client:
        deadline = time.monotonic() + 3
        while not station.connected and time.monotonic() < deadline:
            time.sleep(0.02)
        yield {
            "client": client,
            "app": app,
            "sim": sim,
            "station": station,
            "store": store,
            "tmp": tmp_path,
            "radio_audio": radio_audio,
            "host_audio": host_audio,
        }
    audit.close()


def login(client, username="alice", password=PW):
    token = client.get("/api/login-csrf").json()["csrf"]
    return client.post(
        "/api/login",
        json={"username": username, "password": password},
        headers={"x-csrf-token": token},
    )


def cookie_header(client):
    return "; ".join(f"{c.name}={c.value}" for c in client.cookies.jar)


def login_as(client, username):
    """Log in and return that user's cookie header, leaving the client's jar empty.

    Lets one TestClient (one event loop, shared with the radio station) act as
    several users at once."""
    client.cookies.clear()
    assert login(client, username).status_code == 200
    jar = cookie_header(client)
    client.cookies.clear()
    return jar


def wsc(client, path="/ws", origin=BASE, cookies=None):
    """Open the control socket. The test transport is ws://, which withholds Secure
    cookies; a browser on wss:// sends them, so pass the session cookie explicitly."""
    headers = {} if origin is None else {"origin": origin}
    jar = cookie_header(client) if cookies is None else cookies
    if jar:
        headers["cookie"] = jar
    return client.websocket_connect(path, headers=headers)


def recv_until(ws, pred, limit=200):
    """Next JSON message matching pred. Binary frames (audio, scope) are skipped
    and do not count toward the limit, except as a guard against looping forever."""
    seen = 0
    for _ in range(limit * 50):
        m = ws.receive()
        if m.get("type") == "websocket.close":
            raise WebSocketDisconnect(m.get("code", 1000))
        if m.get("text") is None:
            continue
        msg = json.loads(m["text"])
        if pred(msg):
            return msg
        seen += 1
        if seen >= limit:
            break
    raise AssertionError("expected message never arrived")


def tx_state(msg):
    return msg["type"] == "state" and msg["state"]["tx"]


def keyed(msg):
    return tx_state(msg) and msg["state"]["tx"]["keyed"]


# -- headers and public pages ----------------------------------------------------


def test_security_headers(env):
    r = env["client"].get("/setup")
    assert r.status_code == 200
    assert r.headers["content-security-policy"] == CSP
    assert "unsafe-inline" not in CSP and "http:" not in CSP and "*" not in CSP
    assert r.headers["x-frame-options"] == "DENY"
    assert r.headers["x-content-type-options"] == "nosniff"
    assert r.headers["referrer-policy"] == "no-referrer"
    assert "microphone=(self)" in r.headers["permissions-policy"]


def test_static_files_are_revalidated(env):
    r = env["client"].get("/static/js/app.js")
    assert r.status_code == 200
    assert r.headers["cache-control"] == "no-cache"
    again = env["client"].get("/static/js/app.js", headers={"if-none-match": r.headers["etag"]})
    assert again.status_code == 304


def test_public_routes(env):
    c = env["client"]
    assert c.get("/login").status_code == 200
    assert c.get("/static/css/app.css").status_code == 200
    r = c.get("/setup/ca.crt")
    assert r.status_code == 200 and r.headers["content-type"] == "application/x-x509-ca-cert"
    assert b"PRIVATE" not in r.content


def test_static_html_has_no_inline_script_or_style(env):
    from radio_web_remote.web.app import STATIC_DIR

    for page in STATIC_DIR.glob("*.html"):
        text = page.read_text()
        assert "<script>" not in text and "style=" not in text and "onclick" not in text, page.name


@pytest.mark.parametrize("path", ["/", "/api/me"])
def test_protected_routes_need_login(env, path):
    r = env["client"].get(path, follow_redirects=False)
    assert r.status_code in (303, 401)
    if r.status_code == 303:
        assert r.headers["location"] == "/login"


# -- login -------------------------------------------------------------------------


def test_login_requires_csrf(env):
    r = env["client"].post("/api/login", json={"username": "alice", "password": PW})
    assert r.status_code == 403


def test_login_sets_strict_cookie_and_me_works(env):
    c = env["client"]
    r = login(c)
    assert r.status_code == 200
    cookie = r.headers["set-cookie"].lower()
    assert "rwr_session=" in cookie and "secure" in cookie and "httponly" in cookie
    assert "samesite=strict" in cookie
    me = c.get("/api/me").json()
    assert me["username"] == "alice" and me["callsign"] == "N0CALL" and me["role"] == "operator"
    assert c.get("/", follow_redirects=False).status_code == 200


def test_wrong_password_then_lockout(env):
    c = env["client"]
    for _ in range(users_mod.LOCK_AFTER - 1):
        assert login(c, password="wrong password!").status_code == 401
    assert login(c, password="wrong password!").status_code == 423
    assert login(c).status_code == 423  # right password, still locked


def test_unknown_user_same_answer_as_wrong_password(env):
    a = login(env["client"], "nobody", "whatever12345")
    b = login(env["client"], "alice", "whatever12345")
    assert a.status_code == b.status_code == 401 and a.json() == b.json()


def test_rate_limit_per_address(env):
    c = env["client"]
    codes = [login(c, f"ghost{i}", "wrong password!").status_code for i in range(11)]
    assert codes[:10] == [401] * 10 and codes[10] == 429


def test_audit_log_has_logins_without_secrets(env):
    login(env["client"], password="wrong password!")
    login(env["client"])
    lines = [json.loads(x) for x in (env["tmp"] / "audit.log").read_text().splitlines()]
    events = [x["event"] for x in lines]
    assert "login_failed" in events and "login" in events
    assert PW not in (env["tmp"] / "audit.log").read_text()


# -- logout --------------------------------------------------------------------------


def test_logout_needs_session_csrf(env):
    c = env["client"]
    login(c)
    assert c.post("/api/logout").status_code == 403
    csrf = c.get("/api/me").json()["csrf"]
    assert c.post("/api/logout", headers={"x-csrf-token": csrf}).status_code == 200
    assert c.get("/api/me").status_code == 401


# -- control WebSocket -------------------------------------------------------------------


def test_ws_rejects_without_session(env):
    with (
        pytest.raises(WebSocketDisconnect),
        env["client"].websocket_connect("/ws", headers=ORIGIN) as ws,
    ):
        ws.receive_json()


@pytest.mark.parametrize(
    "origin", [None, "https://evil.example", "http://testserver", "https://testserver.evil"]
)
def test_ws_rejects_bad_origin(env, origin):
    c = env["client"]
    login(c)
    with pytest.raises(WebSocketDisconnect), wsc(c, origin=origin) as ws:
        ws.receive_json()


def test_ws_hello_and_state(env):
    c = env["client"]
    login(c)
    with wsc(c, "/ws?radio=ic7300") as ws:
        hello = ws.receive_json()
        assert (
            hello["type"] == "hello"
            and hello["user"]["callsign"] == "N0CALL"
            and hello["may_transmit"]
        )
        st = recv_until(ws, lambda m: m["type"] == "state" and m["state"]["connected"])
        assert st["state"]["frequency_hz"] == 14_074_000 and st["state"]["model"] == "IC-7300"


def test_ws_ptt_and_close_unkeys_server_side(env):
    c = env["client"]
    login(c)
    with wsc(c, "/ws") as ws:
        ws.receive_json()
        ws.send_json({"type": "ptt", "down": True})
        recv_until(ws, keyed)
        assert env["sim"].state.transmitting
        assert env["station"].state.tx.holder_callsign == "N0CALL"
    # Socket closed with PTT still down: the server must unkey on its own.
    deadline = time.monotonic() + 2
    while env["sim"].state.transmitting and time.monotonic() < deadline:
        time.sleep(0.02)
    assert not env["sim"].state.transmitting
    assert env["station"].state.tx.last_stop_reason.value == "connection_closed"


def test_ws_heartbeat_loss_unkeys(env):
    c = env["client"]
    login(c)
    with wsc(c, "/ws") as ws:
        ws.receive_json()
        ws.send_json({"type": "ptt", "down": True})
        recv_until(ws, keyed)
        msg = recv_until(ws, lambda m: tx_state(m) and not m["state"]["tx"]["transmitting"])
        assert msg["state"]["tx"]["last_stop"] == "heartbeat_lost"


def test_ws_hidden_unkeys(env):
    c = env["client"]
    login(c)
    with wsc(c, "/ws") as ws:
        ws.receive_json()
        ws.send_json({"type": "ptt", "down": True})
        recv_until(ws, keyed)
        ws.send_json({"type": "visibility", "hidden": True})
        msg = recv_until(ws, lambda m: tx_state(m) and not m["state"]["tx"]["transmitting"])
        assert msg["state"]["tx"]["last_stop"] == "hidden"


def test_ws_listener_cannot_transmit_or_tune(env):
    c = env["client"]
    login(c, "lee")
    with wsc(c, "/ws") as ws:
        assert ws.receive_json()["may_transmit"] is False
        ws.send_json({"type": "ptt", "down": True})
        err = recv_until(ws, lambda m: m["type"] == "error")
        assert err["code"] == "not_permitted"
        ws.send_json({"type": "set_frequency", "hz": 7_000_000})
        err = recv_until(ws, lambda m: m["type"] == "error")
        assert err["code"] == "control_denied"
    assert not env["sim"].state.transmitting and env["sim"].state.frequency_hz == 14_074_000


def test_ws_second_operator_sees_tx_held(env):
    c = env["client"]
    alice, bob = login_as(c, "alice"), login_as(c, "bob")
    with (
        wsc(c, cookies=alice) as wa,
        wsc(c, cookies=bob) as wb,
    ):
        wa.receive_json()
        wb.receive_json()
        wa.send_json({"type": "ptt", "down": True})
        held = recv_until(wb, lambda m: tx_state(m) and m["state"]["tx"]["transmitting"])
        assert held["state"]["tx"]["holder"] == "N0CALL"
        wb.send_json({"type": "ptt", "down": True})
        err = recv_until(wb, lambda m: m["type"] == "error")
        assert err["code"] == "held_by_other" and "N0CALL" in err["message"]
        wa.send_json({"type": "ptt", "down": False})
        recv_until(wa, lambda m: tx_state(m) and not m["state"]["tx"]["transmitting"])


def test_ws_tune_and_mode(env):
    c = env["client"]
    login(c)
    with wsc(c, "/ws") as ws:
        ws.receive_json()
        ws.send_json({"type": "set_frequency", "hz": 7_074_000})
        recv_until(ws, lambda m: m["type"] == "state" and m["state"]["frequency_hz"] == 7_074_000)
        ws.send_json({"type": "set_mode", "mode": "LSB", "filter": 2})
        recv_until(ws, lambda m: m["type"] == "state" and m["state"]["mode"] == "LSB")
    assert env["sim"].state.frequency_hz == 7_074_000
    assert (env["sim"].state.mode_code, env["sim"].state.filter_code) == (0x00, 0x02)


@pytest.mark.parametrize(
    "msg",
    [
        {"type": "set_frequency", "hz": "14074000"},
        {"type": "set_frequency", "hz": -5},
        {"type": "set_frequency", "hz": True},
        {"type": "set_mode", "mode": "SSTV"},
        {"type": "set_mode", "mode": "USB", "filter": 9},
        {"type": "select_memory", "channel": "3"},
        {"type": "select_memory", "channel": 100},
        {"type": "save_memory", "channel": 99, "name": 7},
        {"type": "save_memory", "channel": 99, "name": "\u00e9"},
        {"type": "memories", "bank": "144"},
        {"type": "memories", "reload": "yes"},
        {"type": "create_memory", "channel": 9, "frequency_hz": "29620000"},
        {"type": "create_memory", "channel": 9, "frequency_hz": 29_620_000, "shift": "up"},
        {"type": "create_memory", "channel": 9, "frequency_hz": 29_620_000, "mode": "SSTV"},
        {"type": "create_memory", "channel": 9, "frequency_hz": 29_620_000, "tone_hz": "88.5"},
        {"type": "create_memory", "channel": 9, "frequency_hz": 29_620_000, "name": 5},
        {"type": "create_memory", "channel": 9, "frequency_hz": 146_520_000},  # above 7300 range
        {"type": "launch_missiles"},
    ],
)
def test_ws_rejects_bad_messages(env, msg):
    c = env["client"]
    login(c)
    with wsc(c, "/ws") as ws:
        ws.receive_json()
        ws.send_json(msg)
        assert recv_until(ws, lambda m: m["type"] == "error")["code"] == "bad_request"


def test_ws_invalid_json_and_oversize(env):
    c = env["client"]
    login(c)
    with wsc(c, "/ws") as ws:
        ws.receive_json()
        ws.send_text("{not json")
        assert recv_until(ws, lambda m: m["type"] == "error")["code"] == "bad_json"
        ws.send_text("x" * 5000)
        assert recv_until(ws, lambda m: m["type"] == "error")["code"] == "too_big"


def test_logout_unkeys_and_closes_socket(env):
    c = env["client"]
    login(c)
    csrf = c.get("/api/me").json()["csrf"]
    with wsc(c, "/ws") as ws:
        ws.receive_json()
        ws.send_json({"type": "ptt", "down": True})
        recv_until(ws, keyed)
        assert c.post("/api/logout", headers={"x-csrf-token": csrf}).status_code == 200
        with pytest.raises(WebSocketDisconnect):
            recv_until(ws, lambda m: False)
    assert not env["sim"].state.transmitting
    assert env["station"].state.tx.last_stop_reason.value == "logged_out"


def test_tx_audit_entries(env):
    c = env["client"]
    login(c)
    with wsc(c, "/ws") as ws:
        ws.receive_json()
        ws.send_json({"type": "ptt", "down": True})
        recv_until(ws, keyed)
        ws.send_json({"type": "ptt", "down": False})
        recv_until(ws, lambda m: tx_state(m) and not m["state"]["tx"]["transmitting"])
    lines = [json.loads(x) for x in (env["tmp"] / "audit.log").read_text().splitlines()]
    start = next(x for x in lines if x["event"] == "tx_start")
    stop = next(x for x in lines if x["event"] == "tx_stop")
    assert (
        start["callsign"] == "N0CALL"
        and start["radio"] == "ic7300"
        and start["frequency_hz"] == 14_074_000
    )
    assert stop["reason"] == "released" and stop["duration_s"] >= 0


def test_ws_levels_and_data_mode(env):
    c = env["client"]
    login(c)
    with wsc(c) as ws:
        ws.receive_json()
        ws.send_json({"type": "set_level", "level": "af", "value": 77})
        recv_until(ws, lambda m: m["type"] == "state" and m["state"]["levels"].get("af") == 77)
        ws.send_json({"type": "set_data_mode", "on": True})
        recv_until(ws, lambda m: m["type"] == "state" and m["state"]["data_mode"] is True)
        for bad in (
            {"type": "set_level", "level": "volume", "value": 1},
            {"type": "set_level", "level": "af", "value": 300},
            {"type": "set_data_mode", "on": "yes"},
        ):
            ws.send_json(bad)
            assert recv_until(ws, lambda m: m["type"] == "error")["code"] == "bad_request"
    assert env["sim"].state.levels[0x01] == 77 and env["sim"].state.data_mode


def test_successful_logins_do_not_count_toward_rate_limit(env):
    c = env["client"]
    for _ in range(15):
        assert login(c).status_code == 200


def test_clients_warned_while_tx_off_unconfirmed(env):
    # H7300-7 (2026-11-13): with USB pulled, the radio stayed keyed for about 43 s
    # while the server could not reach it. Every client must see that.
    c = env["client"]
    login(c)
    with wsc(c) as ws:
        ws.receive_json()
        ws.send_json({"type": "ptt", "down": True})
        recv_until(ws, keyed)
        env["sim"].silent = True  # radio unreachable
        ws.send_json({"type": "ptt", "down": False})
        warn = recv_until(ws, lambda m: tx_state(m) and m["state"]["tx"]["unconfirmed"], limit=400)
        assert warn["state"]["tx"]["transmitting"] is False
        env["sim"].silent = False
        recv_until(ws, lambda m: tx_state(m) and not m["state"]["tx"]["unconfirmed"], limit=800)
    events = [json.loads(x)["event"] for x in (env["tmp"] / "audit.log").read_text().splitlines()]
    assert "tx_off_unconfirmed" in events and "tx_off_confirmed" in events


def test_ws_scope_subscription_and_settings(env):
    from radio_web_remote.web.scope_wire import decode_scope_line

    env["sim"].scope_interval_s = 0.05
    c = env["client"]
    lee, alice = login_as(c, "lee"), login_as(c, "alice")
    with wsc(c, cookies=lee) as ws:  # listeners may watch the scope
        ws.receive_json()
        ws.send_json({"type": "scope", "on": True})
        for _ in range(400):
            msg = ws.receive()
            if msg.get("bytes"):
                break
        line = decode_scope_line(msg["bytes"])
        assert len(line.points) == 475 and line.max_value == 160
        assert env["sim"].state.scope_output
        ws.send_json({"type": "set_scope", "setting": "span", "value": 25_000})
        assert recv_until(ws, lambda m: m.get("type") == "error")["code"] == "control_denied"
    # Last viewer gone: scope data output is turned off again.
    deadline = time.monotonic() + 2
    while env["sim"].state.scope_output and time.monotonic() < deadline:
        time.sleep(0.02)
    assert not env["sim"].state.scope_output
    with wsc(c, cookies=alice) as ws:
        ws.receive_json()
        ws.send_json({"type": "set_scope", "setting": "span", "value": 25_000})
        recv_until(
            ws, lambda m: m.get("type") == "state" and m["state"]["scope"].get("span") == 25_000
        )
        ws.send_json({"type": "set_scope", "setting": "span", "value": 12_345})
        assert recv_until(ws, lambda m: m.get("type") == "error")["code"] in (
            "bad_request",
            "radio",
        )


# -- audio routing (requirement 5) --------------------------------------------


def recv_binary(ws, kind, limit=400):
    for _ in range(limit):
        m = ws.receive()
        if m.get("bytes") and m["bytes"][0] == kind:
            return m["bytes"]
    raise AssertionError("no binary frame of that type arrived")


def wait(cond, timeout=3.0):
    end = time.monotonic() + timeout
    while not cond():
        assert time.monotonic() < end, "condition not met"
        time.sleep(0.02)


MIC = pcm.tone(1000, 20, amplitude=0.5)


def mic_frame(seq=1):
    return pcm.encode_frame(pcm.TYPE_TX_AUDIO, seq, MIC)


def test_remote_mode_rx_audio_and_tx_only_while_holding(env):
    c = env["client"]
    login(c)
    radio = env["radio_audio"]
    with wsc(c) as ws:
        ws.receive_json()
        ws.send_json({"type": "audio", "mode": "remote"})
        _seq, rate, body = pcm.decode_frame(recv_binary(ws, pcm.TYPE_RX_AUDIO), pcm.TYPE_RX_AUDIO)
        assert rate == 16_000 and len(body) == 640
        for i in range(5):  # not holding TX: ignored
            ws.send_bytes(mic_frame(i))
        time.sleep(0.2)
        assert radio.tx_frames == []
        ws.send_json({"type": "ptt", "down": True})
        recv_until(ws, keyed)
        for i in range(10):
            ws.send_bytes(mic_frame(i))
        wait(lambda: len(radio.tx_frames) >= 3)
        assert radio.tx_frames[0] == MIC
        level = recv_until(ws, lambda m: m.get("type") == "tx_level")
        assert level["peak_dbfs"] == pytest.approx(-6.0, abs=0.3)
        ws.send_json({"type": "ptt", "down": False})
        recv_until(ws, lambda m: tx_state(m) and not m["state"]["tx"]["transmitting"])
        n = len(radio.tx_frames)
        for i in range(10):
            ws.send_bytes(mic_frame(i))
        time.sleep(0.3)
        assert (
            len(radio.tx_frames) <= n + 1
        )  # nothing new after TX ended (one frame may be in flight)


def test_monitor_mode_never_transmits_audio(env):
    c = env["client"]
    login(c)
    with wsc(c) as ws:
        ws.receive_json()
        ws.send_json({"type": "audio", "mode": "monitor"})
        recv_binary(ws, pcm.TYPE_RX_AUDIO)
        ws.send_json({"type": "ptt", "down": True})
        recv_until(ws, keyed)
        for i in range(10):
            ws.send_bytes(mic_frame(i))
        time.sleep(0.3)
        ws.send_json({"type": "ptt", "down": False})
    assert env["radio_audio"].tx_frames == []


def test_host_mode_bridges_host_devices(env):
    c = env["client"]
    login(c)
    radio, host = env["radio_audio"], env["host_audio"]
    with wsc(c) as ws:
        ws.receive_json()
        ws.send_json({"type": "audio", "mode": "host"})
        wait(lambda: len(host.tx_frames) >= 3)  # radio receive audio plays on host speakers
        (conn,) = env["app"].state.ctx.hub._conns.values()
        pushed = []
        conn.push_audio = pushed.append  # count receive audio handed to this browser
        ws.send_json({"type": "ptt", "down": True})
        recv_until(ws, keyed)
        wait(lambda: len(radio.tx_frames) >= 3)  # host mic goes to the radio while keyed
        ws.send_bytes(mic_frame())  # browser mic is not used in host mode
        ws.send_json({"type": "ptt", "down": False})
        recv_until(ws, lambda m: tx_state(m) and not m["state"]["tx"]["transmitting"])
    assert pushed == []  # no receive audio to a host-mode browser
    assert MIC not in radio.tx_frames


def test_listener_hears_but_cannot_send_audio(env):
    c = env["client"]
    login(c, "lee")
    with wsc(c) as ws:
        ws.receive_json()
        ws.send_json({"type": "audio", "mode": "remote"})
        recv_binary(ws, pcm.TYPE_RX_AUDIO)
        for i in range(10):
            ws.send_bytes(mic_frame(i))
        time.sleep(0.2)
    assert env["radio_audio"].tx_frames == []


def test_bad_audio_frame_and_bad_mode(env):
    c = env["client"]
    login(c)
    with wsc(c) as ws:
        ws.receive_json()
        ws.send_bytes(b"\x03\x01garbage")
        assert recv_until(ws, lambda m: m.get("type") == "error")["code"] == "bad_audio"
        ws.send_json({"type": "audio", "mode": "loudspeaker"})
        assert recv_until(ws, lambda m: m.get("type") == "error")["code"] == "bad_request"


def test_state_reports_audio(env):
    c = env["client"]
    login(c)
    with wsc(c) as ws:
        ws.receive_json()
        st = recv_until(
            ws, lambda m: m.get("type") == "state" and m["state"]["audio"].get("available")
        )
        assert st["state"]["audio"]["host_mode"] is True


def barrier(ws):
    """Messages are handled in order: once this error comes back, earlier ones were handled."""
    ws.send_json({"type": "launch_missiles"})
    recv_until(ws, lambda m: m["type"] == "error")


DIAG = {
    "frames": 250,
    "lost": 0,
    "late": 0,
    "max_gap_ms": 40,
    "max_lag_ms": 12,
    "gaps": 0,
    "skips": 0,
    "target_ms": 80,
}


def test_audio_diag_logged_only_when_unhealthy(env, caplog):
    c = env["client"]
    login(c)
    caplog.set_level("INFO", logger="radio_web_remote.web.hub")
    with wsc(c, "/ws") as ws:
        ws.receive_json()
        ws.send_json({"type": "audio_diag", **DIAG})
        barrier(ws)
        assert "audio receive" not in caplog.text
        with patch("radio_web_remote.web.hub._now", return_value=1e9):
            ws.send_json({"type": "audio_diag", **DIAG, "late": 3, "max_gap_ms": 420})
            barrier(ws)
    assert "late 3" in caplog.text and "max_gap_ms 420" in caplog.text


@pytest.mark.parametrize(
    "bad", [{"late": -1}, {"late": "3"}, {"gaps": True}, {"frames": None}, {"lost": 10**8}]
)
def test_audio_diag_rejects_bad_fields(env, bad):
    c = env["client"]
    login(c)
    with wsc(c, "/ws") as ws:
        ws.receive_json()
        with patch("radio_web_remote.web.hub._now", return_value=1e9):
            ws.send_json({"type": "audio_diag", **DIAG, **bad})
            assert recv_until(ws, lambda m: m["type"] == "error")["code"] == "bad_request"


@pytest.mark.parametrize(
    "msg",
    [
        {"type": "set_scope", "setting": "edge", "value": 2.0},  # float passed `in (1, 2, 3, 4)`
        {"type": "set_scope", "setting": "span", "value": True},
        {"type": "set_mode", "mode": "USB", "filter": True},  # bool passed `in (1, 2, 3)`
    ],
)
def test_ws_rejects_float_and_bool_where_int_is_needed(env, msg):
    """Review C7: these used to drop the connection or broadcast a bogus filter."""
    c = env["client"]
    login(c)
    with wsc(c, "/ws") as ws:
        ws.receive_json()
        ws.send_json(msg)
        assert recv_until(ws, lambda m: m["type"] == "error")["code"] == "bad_request"


def test_rate_limit_keys():
    """Review C2-1: IPv4 on a dual-stack bind is its own key; only global IPv6 is grouped."""
    from radio_web_remote.web.app import _limit_key

    assert _limit_key("::ffff:192.168.1.5") == "192.168.1.5"
    assert _limit_key("::ffff:192.168.1.5") != _limit_key("::ffff:10.0.0.9")
    assert _limit_key("fd00::5") != _limit_key("fd00::6")  # one ULA /64 is often the LAN
    assert _limit_key("2600:1f18::1") == _limit_key("2600:1f18::2") == "2600:1f18::/64"


async def test_controls_coalesce_keeping_the_newest():
    """Review C2-3: a spun VFO queues one frequency (the latest), not every step."""
    from radio_web_remote.web.hub import MAX_PENDING_CONTROLS, _Controls

    c = _Controls()
    for hz in range(1, 100):
        assert c.put({"type": "set_frequency", "hz": hz})
    c.put({"type": "set_level", "level": "af", "value": 1})
    c.put({"type": "set_level", "level": "af", "value": 2})
    assert list(c.pending.values()) == [
        {"type": "set_frequency", "hz": 99},
        {"type": "set_level", "level": "af", "value": 2},
    ]
    for n in range(MAX_PENDING_CONTROLS - 2):  # review C3-7: every distinct entry counts
        assert c.put({"type": "set_level", "level": f"bogus{n}", "value": 1})
    assert not c.put({"type": "set_level", "level": "bogus-more", "value": 1})
    assert c.put({"type": "set_frequency", "hz": 7})  # a repeat still coalesces
    assert not c.put({"type": "swap_bands"})


async def test_band_changes_are_barriers_for_coalescing():
    """Review C3-2: a frequency for the new band must not overwrite one for the
    old band and so run before the band change."""
    from radio_web_remote.web.hub import _Controls

    c = _Controls()
    for msg in (
        {"type": "set_frequency", "hz": 1},
        {"type": "set_band", "band": "sub"},
        {"type": "set_frequency", "hz": 2},
        {"type": "set_frequency", "hz": 3},
        {"type": "swap_bands"},
        {"type": "set_frequency", "hz": 4},
    ):
        assert c.put(msg)
    assert [m.get("hz", m["type"]) for m in c.pending.values()] == [
        1,
        "set_band",
        3,
        "swap_bands",
        4,
    ]


def test_release_during_a_press_waiting_for_controls_never_keys(env, monkeypatch):
    """Review C3-1: a press waiting for earlier controls must not block reading
    the socket; a release sent meanwhile cancels it, so the radio never keys."""
    import asyncio

    station, sim = env["station"], env["sim"]

    async def slow_level(op, level, value):
        await asyncio.sleep(0.6)  # a radio command that times out and retries

    monkeypatch.setattr(station, "set_level", slow_level)
    c = env["client"]
    login(c)
    with wsc(c, "/ws") as ws:
        ws.receive_json()
        before = list(sim.tx_history)
        ws.send_json({"type": "set_level", "level": "af", "value": 9})
        ws.send_json({"type": "ptt", "down": True})
        ws.send_json({"type": "ptt", "down": False})
        ws.send_json({"type": "heartbeat"})
        time.sleep(1.0)  # past the slow control: a waiting press would have keyed by now
        assert True not in sim.tx_history[len(before) :]
        # Without a release, the press keys once the control is done.
        ws.send_json({"type": "set_level", "level": "af", "value": 9})
        ws.send_json({"type": "ptt", "down": True})
        recv_until(ws, keyed)
        ws.send_json({"type": "ptt", "down": False})


def test_release_during_a_press_waiting_for_another_users_retune(env, monkeypatch):
    """Review B4-2: a press waiting for the key lock (another user's slow retune)
    must not block reading this connection's release."""
    import asyncio

    station, sim = env["station"], env["sim"]

    async def slow_level(op, level, value):
        async with station.tx._key_lock:  # stands in for a retune that times out
            await asyncio.sleep(0.6)

    monkeypatch.setattr(station, "set_level", slow_level)
    c = env["client"]
    bob, alice = login_as(c, "bob"), login_as(c, "alice")
    with wsc(c, "/ws", cookies=bob) as other, wsc(c, "/ws", cookies=alice) as ws:
        other.receive_json()
        ws.receive_json()
        before = list(sim.tx_history)
        other.send_json({"type": "set_level", "level": "af", "value": 9})
        time.sleep(0.1)  # bob's control holds the key lock
        ws.send_json({"type": "ptt", "down": True, "press": 1})
        ws.send_json({"type": "ptt", "down": False})
        ws.send_json({"type": "heartbeat"})
        time.sleep(1.0)
        assert True not in sim.tx_history[len(before) :]


def test_refusal_names_its_press_and_bad_types_are_refused(env):
    """Review D4-1: a refusal carries the press it answers. Review C4-2: values
    of the wrong type are refused without closing the connection."""
    c = env["client"]
    login(c, "lee")
    with wsc(c, "/ws") as ws:
        ws.receive_json()
        ws.send_json({"type": "ptt", "down": True, "press": 7})
        err = recv_until(ws, lambda m: m["type"] == "error")
        assert err["code"] == "not_permitted" and err["press"] == 7
    login(c, "alice")
    with wsc(c, "/ws") as ws:
        ws.receive_json()
        for bad in (
            {"type": []},
            {"type": "set_scope", "setting": [], "value": 1},
            {"type": "set_scope", "setting": "ref", "value": 10**400},
        ):
            ws.send_json(bad)
            assert recv_until(ws, lambda m: m["type"] == "error")["code"] == "bad_request"
        ws.send_json({"type": "heartbeat"})  # still open


def test_release_during_the_transmit_frequency_read_never_keys(env):
    """Review C5-1: every press waits as a task, so a release sent during a slow
    transmit-frequency read cancels it."""
    import asyncio

    station, sim = env["station"], env["sim"]

    async def slow_hz():
        await asyncio.sleep(0.6)  # a lost answer and its retry
        return 14_074_000

    station.tx._tx_frequency = slow_hz
    c = env["client"]
    login(c)
    with wsc(c, "/ws") as ws:
        ws.receive_json()
        before = list(sim.tx_history)
        ws.send_json({"type": "ptt", "down": True, "press": 1})
        ws.send_json({"type": "ptt", "down": False})
        ws.send_json({"type": "heartbeat"})
        time.sleep(1.0)
        assert True not in sim.tx_history[len(before) :]


async def test_control_sent_after_a_press_does_not_delay_its_key():
    """Review C6-1: only controls sent before a press are waited for. uvicorn's
    receive() does not yield while messages are buffered, so a whole burst is
    read before the press task first runs (the test client yields, so a queue
    stands in for the socket here)."""
    import asyncio

    from starlette.websockets import WebSocketState

    from radio_web_remote.config import PttConfig
    from radio_web_remote.station.tx_controller import TxLimits
    from radio_web_remote.web.hub import Hub

    order: list[str] = []

    class FakeWS:
        def __init__(self) -> None:
            self.q: asyncio.Queue = asyncio.Queue()
            self.client_state = self.application_state = WebSocketState.CONNECTED

        async def receive(self):
            return await self.q.get()

        async def send_text(self, _t):
            pass

        async def send_bytes(self, _b):
            pass

        async def close(self, code=1000):
            self.client_state = WebSocketState.DISCONNECTED

    class FakeTx:
        status = type("S", (), {"transmitting": False, "holder_session": None})()

        async def ptt_down(self, op, on_commit=None):
            order.append("key")

        async def ptt_up(self, op):
            pass

        def heartbeat(self, op):
            pass

        async def client_gone(self, sid, reason):
            pass

    class FakeStation:
        tx = FakeTx()
        audio = type("A", (), {"remove": lambda self, s: None})()
        state = type("St", (), {"to_json": lambda self: {}})()

        async def set_level(self, op, level, value):
            order.append("level")
            await asyncio.sleep(0.3)

        async def set_scope_demand(self, w):
            pass

    user = type(
        "U",
        (),
        {"username": "a", "callsign": "N0CALL", "role": Role.OPERATOR, "limits": TxLimits()},
    )()
    sess = type("S", (), {"user": user, "public_id": "p1"})()
    ws = FakeWS()

    async def revalidate(_ws):
        return sess

    hub = Hub({"r": FakeStation()}, PttConfig())
    task = asyncio.create_task(hub.serve(ws, sess, "r", revalidate))
    await asyncio.sleep(0.05)  # connected and idle
    for m in (  # one burst
        {"type": "ptt", "down": True, "press": 1},
        {"type": "set_level", "level": "af", "value": 9},
    ):
        ws.q.put_nowait({"type": "websocket.receive", "text": json.dumps(m)})
    await asyncio.sleep(0.1)
    ws.q.put_nowait({"type": "websocket.disconnect", "code": 1000})
    await task
    assert order[:2] == ["key", "level"]


def test_ws_memories_select_and_save(env):
    c = env["client"]
    sim = env["sim"]
    sim.state.memories[(None, 3)] = sim.memory_body(7_200_000, 0x00, 0x01, "NET 40M")
    alice, lee = login_as(c, "alice"), login_as(c, "lee")
    with wsc(c, cookies=alice) as wa, wsc(c, cookies=lee) as wl:
        wa.receive_json()
        wl.receive_json()
        wl.send_json({"type": "memories", "bank": None})  # listeners may read the list
        got = recv_until(wl, lambda m: m["type"] == "memories")
        assert len(got["channels"]) == 99 and got["channels"][2]["name"] == "NET 40M"
        wl.send_json({"type": "select_memory", "bank": None, "channel": 3})
        assert recv_until(wl, lambda m: m["type"] == "error")["code"] == "control_denied"

        wa.send_json({"type": "select_memory", "bank": None, "channel": 3})
        st = recv_until(wa, lambda m: m["type"] == "state" and m["state"]["memory"])
        assert st["state"]["memory"]["name"] == "NET 40M"
        assert st["state"]["frequency_hz"] == 7_200_000
        wa.send_json({"type": "save_memory", "channel": 99, "name": "SAVED"})
        for ws in (wa, wl):  # every connection on the radio hears of it
            saved = recv_until(ws, lambda m: m["type"] == "memory_saved")
            assert saved["channel"]["number"] == 99 and saved["channel"]["name"] == "SAVED"
        state = recv_until(wa, lambda m: m["type"] == "state" and not m["state"]["memory"])
        assert state["state"]["frequency_hz"] == 14_074_000  # saved from the VFO
        assert "memory" in state["state"]["features"] and "split" in state["state"]["features"]
    assert not sim.state.memory_mode


def test_ws_create_memory(env):
    c = env["client"]
    sim = env["sim"]
    alice, lee = login_as(c, "alice"), login_as(c, "lee")
    new = {
        "type": "create_memory",
        "bank": None,
        "channel": 7,
        "frequency_hz": 29_620_000,
        "mode": "FM",
        "shift": "dup-",
        "offset_hz": 100_000,
        "tone": "tsql",
        "tone_hz": 127.3,
        "name": "RPT",
    }
    with wsc(c, cookies=alice) as wa, wsc(c, cookies=lee) as wl:
        wa.receive_json()
        wl.receive_json()
        st = recv_until(wa, lambda m: m["type"] == "state" and m["state"]["memory_options"])
        assert st["state"]["memory_options"]["stores"] == "split"
        wl.send_json(new)
        assert recv_until(wl, lambda m: m["type"] == "error")["code"] == "control_denied"
        wa.send_json(new)
        for ws in (wa, wl):
            ch = recv_until(ws, lambda m: m["type"] == "memory_saved")["channel"]
            assert (ch["number"], ch["tx_frequency_hz"], ch["tone"], ch["tone_hz"]) == (
                7,
                29_520_000,
                "tsql",
                127.3,
            )
        wa.send_json(new)  # channel 7 is no longer empty
        err = recv_until(wa, lambda m: m["type"] == "error")
        assert err["code"] == "control_denied" and "not empty" in err["message"]
    assert (None, 7) in sim.state.memories
