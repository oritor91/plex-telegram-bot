"""The chat loop with a scripted fake Claude: reads go to tools, offers go to the bot, history stays append-only."""
from types import SimpleNamespace as NS

from tgscout.chat import Chat
from test_api import scout  # noqa: F401  (fixture)


def block(**kw):
    return NS(**kw)


class FakeMessages:
    def __init__(self, script):
        self.script, self.calls = list(script), []

    async def create(self, **kw):
        self.calls.append({**kw, "messages": list(kw["messages"])})  # snapshot: the loop keeps appending
        content, stop = self.script.pop(0)
        return NS(content=content, stop_reason=stop, usage=NS(input_tokens=1, cache_read_input_tokens=0, output_tokens=1))


async def test_chat_reads_then_offers(scout):  # noqa: F811
    chat = Chat(scout, "test-key")
    fake = FakeMessages([
        ([block(type="tool_use", id="t1", name="title_episodes", input={"title_key": "fauda"})], "tool_use"),
        ([block(type="text", text="Here:"), block(type="tool_use", id="t2", name="offer_downloads", input={"item_ids": [1, 2]})], "tool_use"),
        ([block(type="text", text="Posted Fauda S05E01–E02.")], "end_turn"),
    ])
    chat.client = NS(beta=NS(messages=fake))
    offered = []

    async def offer(name, i):
        offered.append((name, i))
        return "Posted 2 card(s)."

    reply = await chat.ask(42, "fauda?", offer)
    assert reply == "Posted Fauda S05E01–E02."
    assert offered == [("offer_downloads", {"item_ids": [1, 2]})]
    first_result = fake.calls[1]["messages"][2]["content"][0]
    assert first_result["tool_use_id"] == "t1" and '"title": "Fauda"' in first_result["content"]
    assert fake.calls[0]["model"] == "claude-opus-5-5" and fake.calls[0]["fallbacks"] == "default"
    # append-only: each request's messages extend the previous request's
    assert fake.calls[1]["messages"][:1] == fake.calls[0]["messages"][:1]
    assert len(chat.convos[42].messages) == 6  # question, 2 tool rounds (2 each), answer


async def test_unknown_title_is_an_error_result_not_a_crash(scout):  # noqa: F811
    chat = Chat(scout, "test-key")
    fake = FakeMessages([
        ([block(type="tool_use", id="t1", name="offer_follow", input={"title_key": "nope", "seasons": []})], "tool_use"),
        ([block(type="text", text="I couldn't find that show.")], "end_turn"),
    ])
    chat.client = NS(beta=NS(messages=fake))

    async def offer(name, i):
        raise ValueError("No show with that title_key")

    assert await chat.ask(1, "follow nope", offer) == "I couldn't find that show."
    res = fake.calls[1]["messages"][-1]["content"][0]
    assert res["is_error"] is True and "No show" in res["content"]
