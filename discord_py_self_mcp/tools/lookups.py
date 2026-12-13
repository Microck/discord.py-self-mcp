"""Read-only lookups using the signed-in Discord session."""

import asyncio
import contextlib
import json
import re
from collections.abc import Awaitable, Callable
from functools import wraps

import discord
from mcp.types import TextContent

from ..bot import client
from ..tool_utils import NOT_READY_TEXT, apply_rate_limit
from .embed import format_embed, serialize_message
from .registry import registry

_TIMEOUT = 30
_MEMBER_TIMEOUT = 20
_ID = {"type": "string", "pattern": "^[1-9][0-9]{0,19}$"}
_LIMIT = {"type": "integer", "minimum": 1, "maximum": 100, "default": 50}
_MEMBER_OPTIONS = {
    "guild_id": _ID,
    "include_bots": {"type": "boolean", "default": True},
    "order": {
        "type": "string",
        "enum": ["asc", "desc"],
        "default": "asc",
        "description": "Discord account creation date, oldest first (asc) or newest first (desc).",
    },
    "limit": _LIMIT,
}


class LookupFailure(Exception):
    """Only for static, user-facing errors."""


def _error(exc: Exception) -> str:
    if isinstance(exc, LookupFailure):
        return str(exc)
    if isinstance(exc, asyncio.TimeoutError):
        return "Discord read timed out. Try again later."
    if isinstance(exc, discord.RateLimited) or (
        isinstance(exc, discord.HTTPException) and exc.status == 429
    ):
        return "Discord rate limit reached. Try again later."
    if isinstance(exc, discord.Forbidden):
        return "Missing permission to read this resource."
    if isinstance(exc, discord.NotFound):
        return "Discord resource not found."
    return "Discord read failed."


def _read(
    handler: Callable[[dict], Awaitable[dict]],
) -> Callable[[dict], Awaitable[list[TextContent]]]:
    @wraps(handler)
    async def wrapped(arguments: dict) -> list[TextContent]:
        if not client.is_ready():
            return [TextContent(type="text", text=NOT_READY_TEXT)]
        try:
            result = await asyncio.wait_for(handler(arguments), timeout=_TIMEOUT)
            text = json.dumps(result, ensure_ascii=False)
        except Exception as exc:  # noqa: BLE001 - never expose raw HTTP errors to MCP
            text = _error(exc)
        return [TextContent(type="text", text=text)]

    return wrapped


def _id(arguments: dict, key: str) -> int:
    value = arguments.get(key)
    if (
        not isinstance(value, str)
        or not re.fullmatch(_ID["pattern"], value)
        or int(value) >= 2**64
    ):
        raise LookupFailure("Expected a positive Discord ID as a decimal string.")
    return int(value)


def _limit(arguments: dict) -> int:
    limit = arguments.get("limit", 50)
    if type(limit) is not int or not 1 <= limit <= 100:
        raise LookupFailure("Limit must be an integer from 1 to 100.")
    return limit


def _guild(arguments: dict) -> discord.Guild:
    guild = client.get_guild(_id(arguments, "guild_id"))
    if not guild or guild.unavailable:
        raise LookupFailure("Guild not found or unavailable.")
    return guild


def _user_data(user: discord.Member | discord.UserProfile) -> dict:
    return {
        "id": str(user.id),
        "username": user.name,
        "display_name": user.display_name,
        "global_name": user.global_name,
        "created_at": user.created_at.isoformat(),
        "bot": user.bot,
    }


def _member_data(member: discord.Member) -> dict:
    return {
        **_user_data(member),
        "nickname": member.nick,
        "joined_at": member.joined_at.isoformat() if member.joined_at else None,
        "roles": [{"id": str(role.id), "name": role.name} for role in member.roles],
    }


async def _retire_abandoned_chunk_request(
    task: asyncio.Task[list[discord.Member]],
    chunk_requests: object,
    guild_id: int,
    pre_existing: object,
) -> None:
    abandoned = (
        chunk_requests.get(guild_id) if isinstance(chunk_requests, dict) else None
    )
    raw_waiters = (
        getattr(abandoned, "waiters", None) if abandoned is not None else None
    )
    waiters_before = tuple(raw_waiters) if isinstance(raw_waiters, list) else None
    if not task.done():
        task.cancel()
    with contextlib.suppress(asyncio.CancelledError, Exception):
        await task
    if (
        abandoned is None
        or waiters_before is None
        or not isinstance(chunk_requests, dict)
        or chunk_requests.get(guild_id) is not abandoned
        or not getattr(abandoned, "oneshot", True)
    ):
        return
    current_waiters = getattr(abandoned, "waiters", None)
    if not isinstance(current_waiters, list):
        return
    if any(not waiter.done() for waiter in current_waiters):
        return
    remaining_ids = {id(waiter) for waiter in current_waiters}
    removed_waiter = any(id(waiter) not in remaining_ids for waiter in waiters_before)
    if removed_waiter or (abandoned is not pre_existing and not waiters_before):
        chunk_requests.pop(guild_id, None)


async def _fetch_guild_members(guild: discord.Guild) -> list[discord.Member]:
    # discord.py-self 2.1 registers privileged guild member requests under
    # ConnectionState._chunk_requests[guild.id] and only clears them when a
    # final chunk arrives. Retire an abandoned entry on timeout, cancel, or
    # send failure so retries can issue a fresh request while preserving any
    # entry still awaited by other callers.
    state = getattr(guild, "_state", None)
    chunk_requests = getattr(state, "_chunk_requests", None)
    pre_existing = (
        chunk_requests.get(guild.id) if isinstance(chunk_requests, dict) else None
    )
    task = asyncio.create_task(guild.fetch_members(cache=False))
    try:
        if _MEMBER_TIMEOUT <= 0:
            await _retire_abandoned_chunk_request(
                task, chunk_requests, guild.id, pre_existing
            )
            raise asyncio.TimeoutError
        done, _ = await asyncio.wait({task}, timeout=_MEMBER_TIMEOUT)
        if task in done:
            if task.cancelled() or task.exception() is not None:
                await _retire_abandoned_chunk_request(
                    task, chunk_requests, guild.id, pre_existing
                )
            return task.result()
        await _retire_abandoned_chunk_request(
            task, chunk_requests, guild.id, pre_existing
        )
        raise asyncio.TimeoutError
    except asyncio.CancelledError:
        await _retire_abandoned_chunk_request(
            task, chunk_requests, guild.id, pre_existing
        )
        raise


async def _snapshot(
    guild: discord.Guild, query: str
) -> tuple[dict[int, discord.Member], str, str | None]:
    members = {member.id: member for member in guild.members}
    if guild.chunked and guild.member_count == len(members):
        return members, "cache", None

    await apply_rate_limit("action")
    try:
        if query:
            # The gateway cap is independent of the requested output limit.
            fetched = await asyncio.wait_for(
                guild.query_members(query, limit=100, presences=False, cache=False),
                timeout=_MEMBER_TIMEOUT,
            )
            members.update((member.id, member) for member in fetched)
            return (
                members,
                "cache+query",
                "Discord prefix queries return at most 100 matches. Other members may be missing.",
            )

        fetched = await _fetch_guild_members(guild)
    except (discord.DiscordException, asyncio.TimeoutError) as exc:
        return members, "cache", f"{_error(exc)} Only cached members are available."

    # discord.py-self 2.1 selects a full gateway request only with these permissions;
    # inspect guild.me after fetch_members because scrape_guild hydrates it first.
    me = guild.me
    permissions = me.guild_permissions if me else None
    full_request = bool(
        permissions
        and (
            permissions.kick_members
            or permissions.ban_members
            or permissions.manage_roles
        )
    )

    fresh = {member.id: member for member in fetched}
    if full_request and len(fresh) == guild.member_count:
        # A stale cache entry must not reintroduce a departed member.
        return fresh, "fetch", None
    members.update(fresh)
    reason = (
        "Fetched member count could not be verified."
        if full_request
        else "The member sidebar may omit offline members."
    )
    return members, "cache+fetch", reason


async def _directory(arguments: dict, query: str = "") -> dict:
    limit = _limit(arguments)
    order = arguments.get("order", "asc")
    include_bots = arguments.get("include_bots", True)
    if order not in ("asc", "desc") or not isinstance(include_bots, bool):
        raise LookupFailure("Invalid order or include_bots option.")
    guild = _guild(arguments)
    members, source, warning = await _snapshot(guild, query)
    prefix = query.casefold()
    matches = [
        m
        for m in members.values()
        if (include_bots or not m.bot)
        and (
            not prefix
            or any(
                name and name.casefold().startswith(prefix)
                for name in (m.name, m.display_name, m.global_name)
            )
        )
    ]
    matches.sort(key=lambda m: (m.created_at, m.id), reverse=order == "desc")
    return {
        "guild_id": str(guild.id),
        "source": source,
        "complete": warning is None,
        "warning": warning,
        "guild_member_count": guild.member_count,
        "matched": len(matches),
        "truncated": len(matches) > limit,
        "members": [_member_data(member) for member in matches[:limit]],
    }


@registry.register(
    name="list_members",
    description="List guild members by account creation date. Check complete and warning for missing offline members.",
    input_schema={
        "type": "object",
        "properties": _MEMBER_OPTIONS,
        "required": ["guild_id"],
    },
)
@_read
async def list_members(arguments: dict) -> dict:
    return await _directory(arguments)


@registry.register(
    name="search_members",
    description="Search guild members by username or display name prefix, sorted by account creation date. Results may be partial.",
    input_schema={
        "type": "object",
        "properties": {
            **_MEMBER_OPTIONS,
            "query": {"type": "string", "minLength": 1, "maxLength": 100},
        },
        "required": ["guild_id", "query"],
    },
)
@_read
async def search_members(arguments: dict) -> dict:
    query = arguments.get("query")
    if not isinstance(query, str) or not query.strip() or len(query) > 100:
        raise LookupFailure("Provide a non-empty prefix of at most 100 characters.")
    return await _directory(arguments, query.strip())


@registry.register(
    name="get_member_info",
    description="Read a guild member's account, join date, nickname and roles by ID.",
    input_schema={
        "type": "object",
        "properties": {"guild_id": _ID, "user_id": _ID},
        "required": ["guild_id", "user_id"],
    },
)
@_read
async def get_member_info(arguments: dict) -> dict:
    guild = _guild(arguments)
    user_id = _id(arguments, "user_id")
    member = guild.get_member(user_id)
    if member is None:
        await apply_rate_limit("action")
        member = await guild.fetch_member(user_id)
    return {"guild_id": str(guild.id), **_member_data(member)}


@registry.register(
    name="get_user_profile",
    description="Read a user's visible Discord profile, bio, pronouns and avatar by ID.",
    input_schema={
        "type": "object",
        "properties": {"user_id": _ID},
        "required": ["user_id"],
    },
)
@_read
async def get_user_profile(arguments: dict) -> dict:
    user_id = _id(arguments, "user_id")
    await apply_rate_limit("action")
    profile = await client.fetch_user_profile(
        user_id, with_mutual_guilds=False, with_mutual_friends=False
    )
    return {
        **_user_data(profile),
        "bio": profile.bio,
        "pronouns": profile.metadata.pronouns,
        "avatar_url": str(profile.display_avatar),
        "banner_url": str(profile.banner) if profile.banner else None,
    }


@registry.register(
    name="get_pinned_messages",
    description="Read pinned messages in a channel or thread, most recently pinned first.",
    input_schema={
        "type": "object",
        "properties": {"channel_id": _ID, "limit": _LIMIT},
        "required": ["channel_id"],
    },
)
@_read
async def get_pinned_messages(arguments: dict) -> dict:
    channel_id = _id(arguments, "channel_id")
    limit = _limit(arguments)
    channel = client.get_channel(channel_id)
    if channel is None:
        await apply_rate_limit("action")
        channel = await client.fetch_channel(channel_id)
    if not hasattr(channel, "pins"):
        raise LookupFailure("Channel does not support pinned messages.")
    await apply_rate_limit("action")
    messages = []
    async for message in channel.pins(limit=limit):
        data = serialize_message(message)
        data["id"] = str(message.id)
        data["author_id"] = str(message.author.id) if message.author else None
        data["pinned_at"] = message.pinned_at.isoformat() if message.pinned_at else None
        data["embeds"] = [format_embed(embed) for embed in message.embeds]
        if data["reply_to"] is not None:
            data["reply_to"] = str(data["reply_to"])
        for attachment in data["attachments"]:
            attachment["id"] = str(attachment["id"])
        messages.append(data)
    return {"channel_id": str(channel_id), "messages": messages}
