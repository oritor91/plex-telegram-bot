import asyncio
import importlib
import socket

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from tgscout.home import (Ack, Buttons, HomeOS, HomeOSError, Sessions, addressed, answer_parts, ask_turn, proposal_rows,
                         resolve_tap, split_text, voice_verdict)


def test_sessions_idle():
    s = Sessions()
    s.set(1, 2, "abc", 0)
    assert s.get(1, 2, 60) == "abc"
    assert s.get(1, 2, 45 * 60 + 1) is None


def test_sessions_reset():
    s = Sessions()
    s.set(1, 2, "abc", 0)
    s.reset(1, 2)
    assert s.get(1, 2, 1) is None


def test_claim_twice():
    b = Buttons()
    k = b.put({"k": "ask"})
    assert b.claim(k)
    assert b.claim(k) is None


def test_claim_release():
    b = Buttons()
    k = b.put({"k": "ask"})
    assert b.claim(k)
    b.release(k)
    assert b.claim(k)


def test_buttons_cap():
    b = Buttons(cap=2)
    k1 = b.put({"n": 1})
    b.put({"n": 2})
    b.put({"n": 3})
    assert b.claim(k1) is None


def test_split_long():
    text = "a\n" * 3000
    parts = split_text(text, 4000)
    assert all(len(p) <= 4000 for p in parts)
    assert sum(p.count("a") for p in parts) == 3000


def test_split_empty():
    assert split_text("  ") == ["(no answer)"]


def test_addressed_private():
    assert addressed("hi", "private", 5, -9, "scoutbot", False) == "hi"


def test_addressed_family_mention():
    assert addressed("@scoutbot תדליק אור", "supergroup", -9, -9, "scoutbot", False) == "תדליק אור"


def test_addressed_family_unmentioned():
    assert addressed("hi", "supergroup", -9, -9, "scoutbot", False) is None


def test_addressed_other_group():
    assert addressed("@scoutbot hi", "group", -7, -9, "scoutbot", False) is None


def _rows(proposals):
    b = Buttons()
    return b, proposal_rows(proposals, "ori", "s1", b.put)


def test_proposal_rows_one():
    b, rows = _rows([{"id": "p1", "summary": "Turn on the light"}])
    assert [[l for l, _ in r] for r in rows] == [["✅ Yes", "No"]]
    yes, no = (b.claim(k) for _, k in rows[0])
    assert yes["ids"] == ["p1"] and yes["owner"] == "ori" and yes["session"] == "s1" and yes["k"] == "ask"
    assert no["ids"] == []
    assert yes["group"] and no["group"] == yes["group"]


def test_proposal_rows_many():
    b, rows = _rows([{"id": "p1", "summary": "A" * 60}, {"id": "p2", "summary": "B"}])
    assert [r[0][0] for r in rows[:2]] == ["A" * 40, "B"]
    assert [l for l, _ in rows[2]] == ["All", "None"]
    p = [b.claim(r[0][1]) for r in rows[:2]]
    assert [x["ids"] for x in p] == [["p1"], ["p2"]]
    assert b.claim(rows[2][0][1])["ids"] == ["p1", "p2"]
    assert b.claim(rows[2][1][1])["ids"] == []


def test_users_legacy(tmp_path, monkeypatch):
    (tmp_path / "config.toml").write_text('allowed_users = [1]\n[users]\n"2" = "shir"\n')
    monkeypatch.setenv("TGSCOUT_HOME", str(tmp_path))
    import tgscout.config as c
    importlib.reload(c)
    try:
        assert c.load().users == {1: "ori", 2: "shir"}
    finally:
        monkeypatch.undo()
        importlib.reload(c)


def test_default_toml_users_example_uncommented(tmp_path, monkeypatch):
    import tgscout.config as c
    text = c.DEFAULT_TOML.replace('# [users]', '[users]').replace('# "195287821"', '"195287821"')
    (tmp_path / "config.toml").write_text(text)
    monkeypatch.setenv("TGSCOUT_HOME", str(tmp_path))
    importlib.reload(c)
    try:
        s = c.load()
        assert s.users == {195287821: "ori"}
        assert s.family_chat == 0
    finally:
        monkeypatch.undo()
        importlib.reload(c)


@pytest.fixture
async def fake_home():
    seen: list[dict] = []

    async def chat(req):
        seen.append({"headers": dict(req.headers), "body": await req.json()})
        return web.json_response({"session": "s1", "text": "hello", "proposals": []})

    async def confirm(req):
        return web.json_response({"error": "That conversation is gone"}, status=400)

    async def stt(req):
        seen.append({"headers": dict(req.headers), "raw": await req.read()})
        return web.json_response({"text": "said this"})

    app = web.Application()
    app.router.add_post("/api/telegram/agent/chat", chat)
    app.router.add_post("/api/telegram/agent/confirm", confirm)
    app.router.add_post("/api/telegram/stt", stt)
    server = TestServer(app)
    await server.start_server()
    home = HomeOS(str(server.make_url("")).rstrip("/"), "tok")
    yield home, seen
    await home.close()
    await server.close()


async def test_homeos_chat_headers(fake_home):
    home, seen = fake_home
    r = await home.chat("ori", None, "hi")
    assert r == {"session": "s1", "text": "hello", "proposals": []}
    assert seen[0]["headers"]["Authorization"] == "Bearer tok"
    assert seen[0]["headers"]["x-profile"] == "ori"
    assert seen[0]["body"] == {"session": None, "text": "hi"}


async def test_homeos_error_field(fake_home):
    home, _ = fake_home
    with pytest.raises(HomeOSError, match="That conversation is gone"):
        await home.confirm("ori", "s1", [])


async def test_homeos_error_text():
    with socket.socket() as sk:
        sk.bind(("127.0.0.1", 0))
        port = sk.getsockname()[1]
    home = HomeOS(f"http://127.0.0.1:{port}", "tok")
    try:
        with pytest.raises(HomeOSError) as e:
            await home.call("GET", "/api/nightwatch", "ori")
        assert str(e.value).startswith("Home OS isn't answering")
    finally:
        await home.close()


async def test_homeos_stt_body(fake_home):
    home, seen = fake_home
    assert await home.stt("ori", b"OggS-bytes") == "said this"
    assert seen[0]["raw"] == b"OggS-bytes"
    assert seen[0]["headers"]["Content-Type"] == "audio/ogg"
    assert seen[0]["headers"]["x-profile"] == "ori"


def test_proposal_rows_empty_summary():
    _, rows = _rows([{"id": "p1"}, {"id": "p2", "summary": ""}])
    assert [r[0][0] for r in rows[:2]] == ["Do it", "Do it"]


def test_answer_parts_without_proposals():
    b = Buttons()
    assert answer_parts({}, "ori", "s1", b.put) == (["(no answer)"], None)
    assert answer_parts({"text": "hi", "proposals": []}, "ori", "s1", b.put) == (["hi"], None)


def test_answer_parts_with_proposals():
    b = Buttons()
    parts, rows = answer_parts({"text": "Shall I?", "proposals": [{"id": "p1", "summary": "Light on"}]}, "shir", "s9", b.put)
    assert parts == ["Shall I?"]
    payload = b.claim(rows[0][0][1])
    assert payload["owner"] == "shir" and payload["session"] == "s9" and payload["ids"] == ["p1"]


class FakeHome:
    """Stands in for HomeOS: confirms only for the owner, like Home OS does."""

    def __init__(self, owner="ori"):
        self.owner = owner
        self.calls: list[tuple] = []
        self.gate: asyncio.Event | None = None

    async def confirm(self, profile, session, approved):
        self.calls.append(("confirm", profile, session, approved))
        if self.gate:
            await self.gate.wait()
        if profile != self.owner:
            raise HomeOSError("That conversation is gone")
        return {"session": session, "text": "Done, the light is on.", "proposals": []}

    async def action(self, profile, action):
        self.calls.append(("action", profile, action))
        return "AC is off"


def _ask_buttons(n=2):
    b = Buttons()
    rows = proposal_rows([{"id": f"p{i}", "summary": f"S{i}"} for i in range(n)], "ori", "s1", b.put)
    return b, [k for row in rows for _, k in row]


async def test_tap_right_person_retires_whole_message():
    b, keys = _ask_buttons()
    home, sessions = FakeHome(), Sessions()
    tap = await resolve_tap(keys[0], b, home, sessions, "ori", -9, 1, 100)
    assert home.calls == [("confirm", "ori", "s1", ["p0"])]
    assert tap.drop_keyboard and tap.answer["text"] == "Done, the light is on." and not tap.alert
    assert sessions.get(-9, 1, 101) == "s1"
    for k in keys:  # every sibling is used up
        assert b.claim(k) is None and b.answered(k)
    assert (await resolve_tap(keys[-1], b, home, sessions, "ori", -9, 1, 102)).toast == "Already answered"


async def test_tap_wrong_person_releases():
    b, keys = _ask_buttons()
    home, sessions = FakeHome(), Sessions()
    tap = await resolve_tap(keys[0], b, home, sessions, "shir", -9, 2, 100)
    assert tap.alert and tap.toast == "Only Ori can answer this"
    assert not tap.drop_keyboard and tap.answer is None
    assert sessions.get(-9, 2, 101) is None
    # the owner can still use it
    tap = await resolve_tap(keys[0], b, home, sessions, "ori", -9, 1, 102)
    assert tap.drop_keyboard and not tap.alert


async def test_tap_double_tap_while_in_flight():
    b, keys = _ask_buttons(1)
    home = FakeHome()
    home.gate = asyncio.Event()
    first = asyncio.create_task(resolve_tap(keys[0], b, home, Sessions(), "ori", 5, 1, 100))
    await asyncio.sleep(0)
    second = await resolve_tap(keys[0], b, home, Sessions(), "ori", 5, 1, 100)
    assert second.toast == "Already answered" and second.answer is None
    home.gate.set()
    assert (await first).drop_keyboard
    assert len(home.calls) == 1


async def test_tap_expired_key():
    b = Buttons(cap=1)
    old = b.put({"k": "ask", "session": "s1", "ids": []})
    b.put({"k": "ask", "session": "s2", "ids": []})  # pushes the first out
    home = FakeHome()
    for key in (old, "nosuchky"):
        tap = await resolve_tap(key, b, home, Sessions(), "ori", 5, 1, 100)
        assert tap.toast == "That button expired" and tap.answer is None
    assert home.calls == []


async def test_tap_act_appends_name():
    b = Buttons()
    k = b.put({"k": "act", "action": "ac_off"})
    home = FakeHome()
    tap = await resolve_tap(k, b, home, Sessions(), "shir", -9, 2, 100)
    assert home.calls == [("action", "shir", "ac_off")]
    assert tap.append == "\n— Shir: AC is off"
    assert b.claim(k) is None


async def test_tap_discuss_stays_open():
    b = Buttons()
    k = b.put({"k": "discuss", "session": "s7"})
    sessions = Sessions()
    for user in (1, 2):
        tap = await resolve_tap(k, b, FakeHome(), sessions, "ori", -9, user, 100)
        assert tap.say == "Go ahead, I'm listening."
        assert sessions.get(-9, user, 101) == "s7"


class Answers:
    def __init__(self, fail=False):
        self.got: list[tuple] = []
        self.fail = fail

    async def __call__(self, text, alert):
        if self.fail:
            raise RuntimeError("Query is too old")
        self.got.append((text, alert))


async def test_ack_fast_outcome_is_the_toast():
    a = Answers()
    ack = Ack(a, after=0.05)
    ack.start()
    assert await ack.finish("That conversation is gone", True)
    await asyncio.sleep(0.1)  # the early "Working…" never fires
    assert a.got == [("That conversation is gone", True)]


async def test_ack_slow_outcome_answers_early_then_needs_a_message():
    a = Answers()
    home = FakeHome()
    home.gate = asyncio.Event()
    b, keys = _ask_buttons(1)
    ack = Ack(a, after=0.01)
    ack.start()
    task = asyncio.create_task(resolve_tap(keys[0], b, home, Sessions(), "shir", 5, 2, 100))
    await asyncio.sleep(0.05)
    assert a.got == [("Working…", False)]  # answered while Home OS is still thinking
    home.gate.set()
    tap = await task
    assert tap.alert and tap.toast == "Only Ori can answer this"
    assert not await ack.finish(tap.toast, tap.alert)  # the bot must send it as a message
    assert a.got == [("Working…", False)]


async def test_ack_failed_answer_reports_false():
    ack = Ack(Answers(fail=True), after=10)
    ack.start()
    assert not await ack.finish("x")


class ChatHome:
    """Fake Home OS chat: a new session when none is given; each call waits for its own gate."""

    def __init__(self):
        self.calls: list[tuple] = []
        self.gates: list[asyncio.Event] = []
        self.n = 0

    async def chat(self, profile, session, text):
        self.calls.append((session, text))
        gate = asyncio.Event()
        self.gates.append(gate)
        await gate.wait()
        if session is None:
            self.n += 1
            session = f"s{self.n}"
        return {"session": session, "text": f"re: {text}", "proposals": []}


async def _until(cond):
    for _ in range(100):
        if cond():
            return
        await asyncio.sleep(0)
    raise AssertionError("never happened")


async def test_ask_turns_in_a_row_share_the_session():
    home, sessions = ChatHome(), Sessions()
    first = asyncio.create_task(ask_turn(sessions, home, "ori", 5, 1, "one", clock=lambda: 100))
    second = asyncio.create_task(ask_turn(sessions, home, "ori", 5, 1, "two", clock=lambda: 100))
    await _until(lambda: home.gates)
    assert home.calls == [(None, "one")]  # the second waits for the first
    home.gates[0].set()
    await _until(lambda: len(home.gates) == 2)
    assert home.calls[1] == ("s1", "two")
    home.gates[1].set()
    assert (await first)[1] == "s1" and (await second)[1] == "s1"
    assert sessions.get(5, 1, 101) == "s1"


async def test_reset_during_a_turn_wins():
    home, sessions = ChatHome(), Sessions()
    sessions.set(5, 1, "old", 100)
    turn = asyncio.create_task(ask_turn(sessions, home, "ori", 5, 1, "hi", clock=lambda: 100))
    await _until(lambda: home.gates)
    sessions.reset(5, 1)  # /reset while Home OS is still answering
    home.gates[0].set()
    await turn
    assert sessions.get(5, 1, 101) is None


async def test_other_people_are_not_held_up():
    home, sessions = ChatHome(), Sessions()
    turns = [asyncio.create_task(ask_turn(sessions, home, "ori", 5, 1, "slow", clock=lambda: 100)),
             asyncio.create_task(ask_turn(sessions, home, "shir", 5, 2, "quick", clock=lambda: 100))]
    await _until(lambda: len(home.gates) == 2)  # both in flight at once
    for g in home.gates:
        g.set()
    await asyncio.gather(*turns)


async def test_reset_during_a_confirm_wins():
    b, keys = _ask_buttons(1)
    home, sessions = FakeHome(), Sessions()
    home.gate = asyncio.Event()
    tap = asyncio.create_task(resolve_tap(keys[0], b, home, sessions, "ori", 5, 1, 100))
    await _until(lambda: home.calls)
    sessions.reset(5, 1)
    home.gate.set()
    assert (await tap).drop_keyboard
    assert sessions.get(5, 1, 101) is None


def test_alert_rows_build_payloads():
    from tgscout.home import alert_rows
    b = Buttons()
    rows = alert_rows([[{"label": "Fix", "action": "fix:s1:p1"}, {"label": "Talk", "action": "discuss:s1"}],
                       [{"label": "Stop", "action": "nw:off"}]], b.put)
    assert [[l for l, _ in r] for r in rows] == [["Fix", "Talk"], ["Stop"]]
    assert b.claim(rows[0][0][1]) == {"k": "act", "action": "fix:s1:p1"}
    assert b.claim(rows[0][1][1]) == {"k": "discuss", "session": "s1"}
    assert b.claim(rows[1][0][1]) == {"k": "act", "action": "nw:off"}


def test_alert_rows_none_is_no_buttons():
    from tgscout.home import alert_rows
    assert alert_rows(None, Buttons().put) is None


@pytest.mark.parametrize("bad", ["x", {"a": 1}, [["x"]], [[{"action": "nw:off"}]], [[{"label": "A"}]],
                                 [[{"label": "", "action": "nw:off"}]], [{"label": "A", "action": "a"}]])
def test_alert_rows_rejects_malformed(bad):
    from tgscout.home import alert_rows
    with pytest.raises(ValueError):
        alert_rows(bad, Buttons().put)


def test_voice_verdict():
    fam = -100
    assert voice_verdict(10, "private", 5, fam, False) == "transcribe"
    assert voice_verdict(10, "supergroup", fam, fam, True) == "transcribe"
    assert voice_verdict(10, "supergroup", fam, fam, False) == "ignore"
    assert voice_verdict(10, "supergroup", -999, fam, True) == "ignore"
    assert voice_verdict(121, "private", 5, fam, False) == "too_long"
    assert voice_verdict(120, "private", 5, fam, False) == "transcribe"
    assert voice_verdict(500, "supergroup", fam, fam, False) == "ignore"


async def test_homeos_action_waits_up_to_two_minutes():
    seen = {}

    async def fake_request(self, method, path, profile, **kw):
        seen.update(kw)
        return {"text": "ok"}

    h = HomeOS("http://x", "t")
    h._request = fake_request.__get__(h)
    assert await h.action("ori", "fix:1") == "ok"
    assert seen["timeout"] == 120
