import importlib

from tgscout.home import Buttons, Sessions, addressed, proposal_rows, split_text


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
