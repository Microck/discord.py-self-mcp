import asyncio
import json
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import discord
import pytest
from discord.state import ConnectionState
from mcp.shared.memory import create_connected_server_and_client_session
from mcp.types import TextContent

from discord_py_self_mcp.main import _create_mcp_server
from discord_py_self_mcp.tools import lookups, registry


def member(number, name="Alice", *, bot=False):
    return NS(
        id=number,
        name=name,
        display_name="Żółw",
        global_name="Alice",
        nick="Żółw",
        created_at=discord.utils.snowflake_time(number << 22),
        joined_at=None,
        roles=[NS(id=55, name="Reader")],
        bot=bot,
    )


@pytest.fixture
def session(monkeypatch):
    guild = NS(
        id=1,
        unavailable=False,
        chunked=True,
        members=[],
        member_count=0,
        me=NS(guild_permissions=discord.Permissions.none()),
        fetch_members=AsyncMock(),
        query_members=AsyncMock(),
        get_member=Mock(return_value=None),
        fetch_member=AsyncMock(),
    )
    client = NS(
        is_ready=Mock(return_value=True),
        get_guild=Mock(return_value=guild),
        fetch_user_profile=AsyncMock(),
        get_channel=Mock(return_value=None),
        fetch_channel=AsyncMock(),
    )
    limiter = AsyncMock()
    monkeypatch.setattr(lookups, "client", client)
    monkeypatch.setattr(lookups, "apply_rate_limit", limiter)
    return NS(guild=guild, client=client, limiter=limiter)


async def call(name, **kwargs):
    (result,) = await registry.call_tool(name, kwargs)
    assert isinstance(result, TextContent)
    return json.loads(result.text)


@pytest.mark.parametrize(
    "name,extra", [("list_members", {}), ("search_members", {"query": "żÓ"})]
)
async def test_filter_sort_then_limit_without_network(session, name, extra):
    guild = session.guild
    guild.members = [member(4), member(1, bot=True), member(3), member(2)]
    guild.member_count = 4
    result = await call(name, guild_id="1", include_bots=False, limit=1, **extra)
    assert result["complete"] and result["truncated"]
    assert result["matched"] == 3
    assert result["members"] == [
        {
            "id": "2",
            "username": "Alice",
            "global_name": "Alice",
            "nickname": "Żółw",
            "display_name": "Żółw",
            "created_at": guild.members[-1].created_at.isoformat(),
            "joined_at": None,
            "roles": [{"id": "55", "name": "Reader"}],
            "bot": False,
        }
    ]
    newest = await call(name, guild_id="1", order="desc", limit=1, **extra)
    assert newest["members"][0]["id"] == "4"
    assert newest["matched"] == 4
    session.limiter.assert_not_awaited()


async def test_sidebar_is_partial_even_when_count_matches(session):
    guild = session.guild
    guild.chunked = False
    guild.member_count = 2
    guild.members = [member(2, "stale"), member(1)]
    guild.fetch_members.return_value = [member(2, "fresh"), member(2, "fresh")]
    result = await call("list_members", guild_id="1")
    assert not result["complete"] and "offline" in result["warning"]
    assert [m["username"] for m in result["members"]] == ["Alice", "fresh"]
    guild.fetch_members.assert_awaited_once_with(cache=False)
    guild.fetch_member.assert_not_awaited()
    session.limiter.assert_awaited_once_with("action")


@pytest.mark.parametrize("count", [None, 1, 5])
async def test_privileged_fetch_checks_count(session, count):
    guild = session.guild
    guild.chunked = False
    guild.me.guild_permissions.manage_roles = True
    guild.members = [member(9)]
    guild.member_count = count
    guild.fetch_members.return_value = [member(2)]
    result = await call("list_members", guild_id="1")
    assert result["complete"] == (count == 1)
    if count == 1:
        assert result["matched"] == 1


async def test_search_combines_cached_and_gateway_matches(session):
    guild = session.guild
    guild.chunked = False
    guild.members = [member(4, "Ben"), member(1, "other")]
    guild.query_members.return_value = [member(5, "Ben"), member(2, "bEN")]
    result = await call("search_members", guild_id="1", query=" Be ", limit=1)
    guild.query_members.assert_awaited_once_with(
        "Be", limit=100, presences=False, cache=False
    )
    guild.fetch_members.assert_not_awaited()
    assert result["members"][0]["id"] == "2"
    assert result["matched"] == 3 and not result["complete"]


@pytest.mark.parametrize(
    "error",
    [asyncio.TimeoutError(), discord.RateLimited(5), discord.ClientException("secret")],
)
async def test_partial_cache_fallback(session, error):
    session.guild.chunked = False
    session.guild.members = [member(1)]
    session.guild.fetch_members.side_effect = error
    result = await call("list_members", guild_id="1")
    assert not result["complete"] and result["matched"] == 1
    assert "cached" in result["warning"] and "secret" not in result["warning"]


@pytest.mark.parametrize("cached", [True, False])
async def test_single_member(session, cached):
    user = member(123)
    user.joined_at = user.created_at
    session.guild.get_member.return_value = user if cached else None
    session.guild.fetch_member.return_value = user
    result = await call("get_member_info", guild_id="1", user_id="123")
    assert result["joined_at"] == user.joined_at.isoformat()
    assert session.guild.fetch_member.await_count == int(not cached)
    assert session.limiter.await_count == int(not cached)


async def test_profile_only_requests_visible_fields(session):
    user = member(2)
    user.metadata = NS(pronouns="they")
    user.bio, user.display_avatar, user.banner = "Hi", "avatar", None
    user.token = "secret"
    session.client.fetch_user_profile.return_value = user
    result = await call("get_user_profile", user_id="2")
    assert result["pronouns"] == "they" and result["bio"] == "Hi"
    assert "secret" not in str(result) and "roles" not in result
    session.client.fetch_user_profile.assert_awaited_once_with(
        2, with_mutual_friends=False, with_mutual_guilds=False
    )


@pytest.mark.parametrize("cached", [True, False])
async def test_async_pins(session, cached):
    async def pins(*, limit):
        assert limit == 3
        yield NS(
            id=2**60,
            author=member(2),
            content="pin",
            created_at=member(2).created_at,
            pinned_at=member(3).created_at,
            attachments=[],
            embeds=[discord.Embed(title="News")],
        )

    channel = NS(pins=pins)
    session.client.get_channel.return_value = channel if cached else None
    session.client.fetch_channel.return_value = channel
    result = await call("get_pinned_messages", channel_id="3", limit=3)
    (pin,) = result["messages"]
    assert pin["id"] == str(2**60) and pin["content"] == "pin"
    assert pin["pinned_at"] and "News" in pin["embeds"][0]
    assert session.client.fetch_channel.await_count == int(not cached)


@pytest.mark.parametrize(
    "error,expected",
    [
        (discord.Forbidden(NS(status=403, reason="secret"), "secret"), "permission"),
        (discord.NotFound(NS(status=404, reason="secret"), "secret"), "not found"),
        (
            discord.HTTPException(NS(status=429, reason="secret"), "secret"),
            "rate limit",
        ),
        (RuntimeError("secret"), "failed"),
    ],
)
async def test_safe_errors(session, error, expected):
    session.client.fetch_user_profile.side_effect = error
    (result,) = await lookups.get_user_profile({"user_id": "2"})
    assert expected in result.text and "secret" not in result.text


async def test_deadline_and_not_ready(session, monkeypatch):
    monkeypatch.setattr(lookups, "_TIMEOUT", 0)
    (result,) = await lookups.get_user_profile({"user_id": "2"})
    assert "timed out" in result.text
    session.client.is_ready.return_value = False
    (result,) = await lookups.list_members({"guild_id": "1"})
    assert result.text == lookups.NOT_READY_TEXT


@pytest.mark.parametrize(
    "args",
    [
        {"limit": 0},
        {"limit": 101},
        {"include_bots": "false"},
        {"order": "random"},
        {"guild_id": "-1"},
        {"query": " "},
    ],
)
async def test_invalid_args_before_network(session, args):
    (result,) = await lookups.search_members({"guild_id": "1", "query": "abc", **args})
    assert not result.text.startswith("{")
    session.limiter.assert_not_awaited()


@pytest.mark.parametrize("local_uploads", [True, False])
async def test_mcp_discovery_and_dispatch(session, local_uploads):
    server = _create_mcp_server(allow_local_uploads=local_uploads)
    names = {
        "list_members",
        "search_members",
        "get_member_info",
        "get_user_profile",
        "get_pinned_messages",
    }
    async with create_connected_server_and_client_session(server) as mcp:
        tools = {tool.name: tool for tool in (await mcp.list_tools()).tools}
        assert names <= tools.keys()
        for name in names:
            assert "anyOf" not in json.dumps(tools[name].inputSchema)
        response = await mcp.call_tool("list_members", {"guild_id": "1"})
        assert not response.isError
        assert json.loads(response.content[0].text)["members"] == []


async def test_unsupported_channel_does_not_read_history(session):
    session.client.get_channel.return_value = NS()
    (result,) = await lookups.get_pinned_messages({"channel_id": "1"})
    assert "does not support" in result.text
    session.limiter.assert_not_awaited()


async def test_member_fetch_deadline_returns_cached_data(session, monkeypatch):
    session.guild.chunked = False
    session.guild.members = [member(2)]
    monkeypatch.setattr(lookups, "_MEMBER_TIMEOUT", 0)
    result = await call("list_members", guild_id="1")
    assert not result["complete"] and "timed out" in result["warning"]
    assert result["matched"] == 1


class _StatefulGuild:
    def __init__(self, state, *, guild_id=1, cached_members=None, member_count=2, me=None):
        self.id = guild_id
        self.unavailable = False
        self.chunked = False
        self.members = list(cached_members or [])
        self.member_count = member_count
        self.me = me
        self._state = state
        self._query_hook = None

    async def fetch_members(self, **kwargs):
        return await discord.Guild.fetch_members(self, **kwargs)

    async def query_members(self, **kwargs):
        if self._query_hook is not None:
            return await self._query_hook(**kwargs)
        return []


def _make_privileged_guild(loop, chunker, *, cached_members=None, member_count=2, me="default"):
    state = object.__new__(ConnectionState)
    state.loop = loop
    state.user = NS(id=999)
    state._chunk_requests = {}
    state._scrape_requests = {}
    state.is_guild_evicted = lambda _guild: False
    state.chunker = chunker
    resolved_me = (
        NS(guild_permissions=discord.Permissions(manage_roles=True))
        if me == "default"
        else me
    )
    guild = _StatefulGuild(
        state,
        cached_members=cached_members if cached_members is not None else [member(9, "Cached")],
        member_count=member_count,
        me=resolved_me,
    )
    state._get_guild = lambda gid: guild if gid == guild.id else None
    return guild, state


async def test_privileged_fetch_timeout_retires_abandoned_request_for_retry(
    session, monkeypatch
):
    loop = asyncio.get_running_loop()
    sent_nonces = []
    reply_members = [member(2, "Two"), member(3, "Three")]

    async def chunker(guild_ids, *, nonce, **_kwargs):
        sent_nonces.append(nonce)
        if len(sent_nonces) == 2:
            loop.call_soon(
                state.process_chunk_requests, guild.id, nonce, reply_members, True
            )

    guild, state = _make_privileged_guild(loop, chunker, member_count=2)
    session.client.get_guild = lambda gid: guild if gid == guild.id else None
    monkeypatch.setattr(lookups, "_MEMBER_TIMEOUT", 0.02)

    first = await call("list_members", guild_id="1")
    assert not first["complete"] and "timed out" in first["warning"]
    assert first["matched"] == 1
    assert guild.id not in state._chunk_requests

    second = await call("list_members", guild_id="1")
    assert len(sent_nonces) == 2 and sent_nonces[0] != sent_nonces[1]
    assert second["complete"] and second["source"] == "fetch"
    assert [m["id"] for m in second["members"]] == ["2", "3"]
    assert guild.id not in state._chunk_requests


@pytest.mark.parametrize("wait_mode", ["wait", "future"])
async def test_privileged_fetch_timeout_preserves_other_callers_request_state(
    session, monkeypatch, wait_mode
):
    loop = asyncio.get_running_loop()
    sent_nonces = []
    chunker_called = asyncio.Event()

    async def chunker(guild_ids, *, nonce, **_kwargs):
        sent_nonces.append(nonce)
        chunker_called.set()

    guild, state = _make_privileged_guild(loop, chunker, member_count=2)
    session.client.get_guild = lambda gid: guild if gid == guild.id else None
    monkeypatch.setattr(lookups, "_MEMBER_TIMEOUT", 0.02)

    if wait_mode == "wait":
        other = asyncio.create_task(guild.fetch_members(cache=False))
        await chunker_called.wait()
        await asyncio.sleep(0)
    else:
        other = await state.scrape_guild(guild, wait=False, cache=False)

    active_request = state._chunk_requests[guild.id]
    timed_out = await call("list_members", guild_id="1")
    assert not timed_out["complete"] and "timed out" in timed_out["warning"]
    assert state._chunk_requests.get(guild.id) is active_request
    assert len(sent_nonces) == 1
    assert not other.done()

    delivered = [member(2, "Two"), member(3, "Three")]
    state.process_chunk_requests(guild.id, sent_nonces[0], delivered, True)
    assert [m.id for m in await other] == [2, 3]
    assert guild.id not in state._chunk_requests


async def test_outer_timeout_retires_abandoned_chunk_request(session, monkeypatch):
    loop = asyncio.get_running_loop()
    sent_nonces = []

    async def chunker(guild_ids, *, nonce, **_kwargs):
        sent_nonces.append(nonce)
        if len(sent_nonces) == 2:
            loop.call_soon(
                state.process_chunk_requests, guild.id, nonce, [member(2, "Two")], True
            )

    guild, state = _make_privileged_guild(loop, chunker, member_count=1)
    session.client.get_guild = lambda gid: guild if gid == guild.id else None
    monkeypatch.setattr(lookups, "_TIMEOUT", 0.02)
    monkeypatch.setattr(lookups, "_MEMBER_TIMEOUT", 10)

    (first,) = await lookups.list_members({"guild_id": "1"})
    assert "timed out" in first.text
    assert guild.id not in state._chunk_requests

    monkeypatch.setattr(lookups, "_TIMEOUT", 30)
    second = await call("list_members", guild_id="1")
    assert len(sent_nonces) == 2
    assert second["complete"] and second["source"] == "fetch"


async def test_chunker_send_error_retires_abandoned_chunk_request(session):
    loop = asyncio.get_running_loop()
    sent_nonces = []

    async def chunker(guild_ids, *, nonce, **_kwargs):
        sent_nonces.append(nonce)
        if len(sent_nonces) == 1:
            raise discord.ClientException("secret send failure")
        loop.call_soon(
            state.process_chunk_requests, guild.id, nonce, [member(2, "Two")], True
        )

    guild, state = _make_privileged_guild(loop, chunker, member_count=1)
    session.client.get_guild = lambda gid: guild if gid == guild.id else None

    first = await call("list_members", guild_id="1")
    assert not first["complete"] and "secret" not in first["warning"]
    assert guild.id not in state._chunk_requests

    second = await call("list_members", guild_id="1")
    assert len(sent_nonces) == 2
    assert second["complete"] and second["source"] == "fetch"


async def test_privileged_fetch_checks_permissions_after_hydrating_guild_me(session):
    loop = asyncio.get_running_loop()

    async def chunker(guild_ids, *, nonce, **_kwargs):
        loop.call_soon(
            state.process_chunk_requests, guild.id, nonce, [member(2, "Two")], True
        )

    guild, state = _make_privileged_guild(loop, chunker, member_count=1, me=None)

    async def hydrate_me(**_kwargs):
        guild.me = NS(guild_permissions=discord.Permissions(manage_roles=True))
        return [guild.me]

    guild._query_hook = hydrate_me
    session.client.get_guild = lambda gid: guild if gid == guild.id else None

    result = await call("list_members", guild_id="1")
    assert result["complete"] and result["source"] == "fetch"
    assert [m["id"] for m in result["members"]] == ["2"]


async def test_pinned_message_without_author_serializes_cleanly(session):
    async def pins(*, limit):
        yield NS(
            id=10,
            author=None,
            content="system pin",
            created_at=member(2).created_at,
            pinned_at=None,
            attachments=[],
            embeds=[],
        )

    session.client.get_channel = lambda _cid: NS(pins=pins)
    result = await call("get_pinned_messages", channel_id="3", limit=5)
    (pin,) = result["messages"]
    assert pin["author"] == "Unknown"
    assert pin["author_id"] is None
    assert pin["pinned_at"] is None
