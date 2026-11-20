"""Spond MCP server — service layer, tool definitions, and formatting."""

import asyncio
import io
import logging
import re
import time
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import unquote, urlparse
from zoneinfo import ZoneInfo

import httpx
import pypdf
from opentelemetry.trace import SpanKind
from spond.spond import Spond

import telemetry

logger = logging.getLogger(__name__)

WEEKDAYS_NO = ["mandag", "tirsdag", "onsdag", "torsdag", "fredag", "lørdag", "søndag"]
LOCAL_TZ = ZoneInfo("Europe/Oslo")


RESPONSE_LISTS = ("acceptedIds", "declinedIds", "unansweredIds", "waitinglistIds", "unconfirmedIds")
EVENT_FIELDS = ("id", "heading", "startTimestamp", "endTimestamp", "rsvpDate", "cancelled", "description")
LOCATION_FIELDS = ("feature", "address", "latitude", "longitude")

# Attributes where the Spond library keeps a raw copy of the last response.
RAW_CLIENT_ATTRS = ("profile", "groups", "events", "posts", "messages")

# Spond answers an expired or missing session with HTTP 401. Depending on the call,
# the library either raises ValueError("Request failed with status 401: ...") or
# returns the error body, such as {"message": "Not authenticated"}.
UNAUTHENTICATED_MESSAGES = ("Not authenticated", "User is not logged in.")
UNAUTHENTICATED_ERROR_KEYS = ("notLoggedIn",)
SESSION_EXPIRED = object()


class SpondSessionError(Exception):
    """Spond kept rejecting the session after a fresh login."""


def is_unauthenticated_response(result: Any) -> bool:
    if not isinstance(result, dict) or "id" in result:
        return False
    return result.get("errorKey") in UNAUTHENTICATED_ERROR_KEYS or result.get("message") in UNAUTHENTICATED_MESSAGES


def is_unauthenticated_error(error: ValueError) -> bool:
    return "status 401" in str(error)


def kid_display_name(member: dict) -> str:
    """Spond stores names differently per group ("Astrid" vs "Astrid Olsen"); use the first word."""
    first = (member.get("firstName") or "").split()
    return first[0] if first else ""


def full_name(member: dict) -> str:
    """Some groups store the full name in firstName ("Astrid Olsen", lastName "Olsen")."""
    first = (member.get("firstName") or "").strip()
    last = (member.get("lastName") or "").strip()
    if not last or first.endswith(last):
        return first
    return f"{first} {last}".strip()


def kid_name_filter(kids_config: list | None) -> set[str]:
    """KIDS_CONFIG is optional: a list of first names (or {"name": ...} objects) to limit the kids."""
    names = set()
    for entry in kids_config or []:
        name = entry.get("name", "") if isinstance(entry, dict) else str(entry)
        if name.strip():
            names.add(name.split()[0].lower())
    return names


def is_guardian(member: dict, profile_id: str) -> bool:
    return any((g.get("profile") or {}).get("id") == profile_id for g in member.get("guardians") or [])


def slim_group(group: dict, profile_id: str, names: set[str]) -> dict:
    """Keep the group and the logged-in user's kids; drop everyone else's data."""
    kids = {}
    for m in group.get("members") or []:
        if not is_guardian(m, profile_id):
            continue
        name = kid_display_name(m)
        if name and (not names or name.lower() in names):
            kids[m["id"]] = name
    return {
        "id": group["id"],
        "name": group.get("name", ""),
        "member_count": len(group.get("members") or []),
        "kids": kids,
    }


def slim_event(event: dict, family_ids: set[str]) -> dict:
    """Keep what the tools show. Responses keep counts and only the user's kids' IDs."""
    slim = {k: event[k] for k in EVENT_FIELDS if k in event}
    location = event.get("location") or {}
    slim["location"] = {k: location[k] for k in LOCATION_FIELDS if k in location}
    responses = event.get("responses") or {}
    slim["responses"] = {k: [i for i in responses.get(k) or [] if i in family_ids] for k in RESPONSE_LISTS}
    slim["responseCounts"] = {k: len(responses.get(k) or []) for k in RESPONSE_LISTS}
    return slim


class SpondService:
    """Wraps the Spond library with TTL caching and family member resolution.

    Spond returns whole member lists, with other people's names and contact details,
    in groups and events. Everything is slimmed right after fetching, so the cache
    only holds what the tools show and the logged-in user's kids.
    """

    GROUPS_TTL = 3600.0  # 1 hour
    EVENTS_TTL = 300.0  # 5 minutes

    def __init__(self, client: Spond, kids_config: list | None = None, docling_url: str = ""):
        self._client = client
        self.docling_url = docling_url
        self._names = kid_name_filter(kids_config)
        self._cache: dict[str, tuple[Any, float]] = {}
        self._profile_id: str | None = None
        self._family_members: dict[str, str] | None = None
        self._group_map: dict[str, str] | None = None

    def _get_cached(self, key: str, ttl: float) -> Any | None:
        if key in self._cache:
            data, ts = self._cache[key]
            if time.monotonic() - ts < ttl:
                return data
        return None

    def _set_cached(self, key: str, data: Any) -> None:
        self._cache[key] = (data, time.monotonic())

    async def _call(self, operation: str, *args, **kwargs):
        """Call the Spond library, logging in again once if the session has expired."""
        return await self._with_relogin(operation, lambda: getattr(self._client, operation)(*args, **kwargs))

    async def _with_relogin(self, operation: str, request):
        """Run a Spond request, logging in again once if the session has expired.

        The library logs in only when it has no token and never renews it, so an
        expired token makes every later call fail until the token is cleared.
        """
        result = await self._call_once(operation, request)
        if result is not SESSION_EXPIRED:
            return result
        logger.info("Spond session expired; logging in again")
        self._client.token = None
        self._client._auth = None
        result = await self._call_once(operation, request)
        if result is SESSION_EXPIRED:
            raise SpondSessionError("Spond rejected the session after logging in again")
        return result

    async def _call_once(self, operation: str, request):
        """Run a Spond request inside a client span named after the operation only."""
        with telemetry.span(f"spond {operation}", kind=SpanKind.CLIENT, attributes={"spond.operation": operation}):
            try:
                result = await request()
            except ValueError as e:
                if is_unauthenticated_error(e):
                    return SESSION_EXPIRED
                raise
            return SESSION_EXPIRED if is_unauthenticated_response(result) else result

    def _forget_raw(self) -> None:
        """Drop the raw copies the Spond library keeps of its last responses."""
        for attr in RAW_CLIENT_ATTRS:
            if hasattr(self._client, attr):
                setattr(self._client, attr, None)

    def clear_cache(self) -> None:
        self._cache.clear()
        self._family_members = None
        self._group_map = None

    async def get_profile_id(self) -> str:
        if self._profile_id is None:
            try:
                profile = await self._call("get_profile")
            finally:
                self._forget_raw()
            self._profile_id = profile["id"]
        return self._profile_id

    async def get_groups(self) -> list[dict]:
        cached = self._get_cached("groups", self.GROUPS_TTL)
        if cached is not None:
            return cached
        profile_id = await self.get_profile_id()
        try:
            raw = await self._call("get_groups") or []
        finally:
            self._forget_raw()
        groups = [slim_group(g, profile_id, self._names) for g in raw]
        self._set_cached("groups", groups)
        return groups

    async def get_group_map(self) -> dict[str, str]:
        if self._group_map is not None:
            return self._group_map
        groups = await self.get_groups()
        self._group_map = {g["id"]: g["name"] for g in groups}
        return self._group_map

    async def resolve_family_members(self) -> dict[str, str]:
        """Map Spond member IDs to kid names. A kid has one member ID per group."""
        if self._family_members is not None:
            return self._family_members
        family: dict[str, str] = {}
        for group in await self.get_groups():
            family.update(group["kids"])
        self._family_members = family
        return family

    async def kid_member_ids(self, kid_name: str) -> set[str]:
        family = await self.resolve_family_members()
        wanted = kid_name.split()[0].lower() if kid_name.strip() else ""
        return {mid for mid, name in family.items() if name.lower() == wanted}

    async def kid_names(self) -> list[str]:
        return sorted(set((await self.resolve_family_members()).values()))

    def find_group_id(self, group_name: str, groups: list[dict]) -> str | None:
        name_lower = group_name.lower()
        for g in groups:
            if name_lower in g["name"].lower() or g["name"].lower() in name_lower:
                return g["id"]
        return None

    async def get_events(self, days: int = 7, group_id: str | None = None, from_days: int = 0) -> list[dict]:
        cache_key = f"events:{days}:{from_days}:{group_id or 'all'}"
        cached = self._get_cached(cache_key, self.EVENTS_TTL)
        if cached is not None:
            return cached

        family_ids = set(await self.resolve_family_members())
        now = datetime.now(UTC)
        min_start = now + timedelta(days=from_days) if from_days > 0 else now
        try:
            raw = await self._call(
                "get_events",
                min_start=min_start,
                max_end=now + timedelta(days=from_days + days),
                group_id=group_id,
            )
        finally:
            self._forget_raw()
        events = [slim_event(e, family_ids) for e in raw or []]
        self._set_cached(cache_key, events)
        return events

    async def get_event(self, event_id: str) -> dict:
        family_ids = set(await self.resolve_family_members())
        # The library looks the event up in its last event list; start from a fresh one.
        self._forget_raw()
        try:
            raw = await self._call("get_event", event_id)
        finally:
            self._forget_raw()
        return slim_event(raw, family_ids)

    async def get_event_participants(self, event_id: str) -> dict | None:
        """Names per response for one event, fetched fresh and never cached.

        Returns None when the organiser has hidden the participants.
        """
        self._forget_raw()
        try:
            raw = await self._call("get_event", event_id)
        finally:
            self._forget_raw()
        if raw.get("participantsHidden"):
            return None
        members = {m["id"]: m for m in ((raw.get("recipients") or {}).get("group") or {}).get("members") or []}
        responses = raw.get("responses") or {}
        return {
            "event": slim_event(raw, set(await self.resolve_family_members())),
            "names": {
                k: sorted(full_name(members[i]) if i in members else "(ukjent)" for i in responses.get(k) or [])
                for k in RESPONSE_LISTS
            },
        }

    async def change_response(self, event_id: str, member_id: str, accept: bool, decline_message: str = "") -> dict:
        payload = {"accepted": "true"} if accept else {"accepted": "false"}
        if not accept and decline_message:
            payload["declineMessage"] = decline_message
        result = await self._call("change_response", event_id, member_id, payload)
        self.clear_cache()
        if not isinstance(result, dict):
            raise ValueError(f"Unexpected API response type: {type(result).__name__}")
        logger.info("change_response on event %s: accept=%s result_keys=%s", event_id, accept, list(result.keys()))
        return result

    async def close(self) -> None:
        if hasattr(self._client, "clientsession") and self._client.clientsession:
            await self._client.clientsession.close()

    POSTS_TTL = 300.0  # 5 minutes
    CHATS_TTL = 60.0  # 1 minute

    async def _api_get(self, operation: str, path: str, params: dict | None = None, chat: bool = False) -> Any:
        """GET a Spond endpoint the library does not wrap. Read-only: GET never marks anything as read."""

        async def request():
            client = self._client
            if not client.token:
                await client.login()
            if chat:
                if not client._auth:
                    await client._login_chat()
                url, headers = f"{client._chat_url}/{path}", {"auth": client._auth}
            else:
                url, headers = f"{client.api_url}{path}", client.auth_headers
            async with client.clientsession.get(url, headers=headers, params=params) as r:
                if r.status == 401:
                    raise ValueError("Request failed with status 401")
                if r.status != 200:
                    raise RuntimeError(f"Spond svarte {r.status} på {operation}")
                return await r.json()

        return await self._with_relogin(operation, request)

    async def get_people_map(self) -> dict[str, str]:
        """Map member, profile and guardian ids to full names (posts, comments and chats use profile ids)."""
        cached = self._get_cached("people", self.GROUPS_TTL)
        if cached is not None:
            return cached
        try:
            raw = await self._call("get_groups") or []
        finally:
            self._forget_raw()
        people: dict[str, str] = {}
        for group in raw:
            for member in group.get("members") or []:
                for person in [member, *(member.get("guardians") or [])]:
                    name = full_name(person)
                    for pid in (person.get("id"), (person.get("profile") or {}).get("id")):
                        if pid and name:
                            people[pid] = name
        self._set_cached("people", people)
        return people

    async def get_posts(self, group_id: str | None = None, max_posts: int = 20) -> list[dict]:
        cache_key = f"posts:{group_id or 'all'}:{max_posts}"
        cached = self._get_cached(cache_key, self.POSTS_TTL)
        if cached is not None:
            return cached
        try:
            posts = await self._call("get_posts", group_id=group_id, max_posts=max_posts, include_comments=True)
        finally:
            self._forget_raw()
        result = posts or []
        self._set_cached(cache_key, result)
        return result

    async def get_post(self, post_id: str) -> dict | None:
        return next((p for p in await self.get_posts(max_posts=50) if p.get("id") == post_id), None)

    async def get_chats(self, max_chats: int = 20) -> list[dict]:
        cache_key = f"chats:{max_chats}"
        cached = self._get_cached(cache_key, self.CHATS_TTL)
        if cached is not None:
            return cached
        try:
            chats = await self._call("get_messages", max_chats=max_chats)
        finally:
            self._forget_raw()
        result = chats or []
        self._set_cached(cache_key, result)
        return result

    async def get_chat_messages(self, chat_id: str, limit: int = 20) -> list[dict]:
        # spond 1.2.x has no get_msg_history; the web app reads GET {chat_url}/chats/{id}/messages.
        # ponytail: the endpoint returns the newest 10 regardless of params; paging param unknown.
        path = f"chats/{chat_id}/messages"
        messages = await self._api_get("chat messages", path, {"max": str(limit)}, chat=True) or []
        return sorted(messages, key=lambda m: m.get("msgNum", 0))[-limit:]

    async def get_activities(self, limit: int = 50) -> list[dict]:
        """The app's notification tab (GET /activities), newest first."""
        return await self._api_get("activities", "activities", {"max": str(limit)}) or []


def fuzzy_match_group(group_name: str, configured_names: list[str]) -> bool:
    name_lower = group_name.lower()
    for configured in configured_names:
        if configured.lower() in name_lower or name_lower in configured.lower():
            return True
    return False


def parse_timestamp(ts: str) -> datetime | None:
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        return dt.astimezone(LOCAL_TZ)
    except (ValueError, TypeError):
        return None


def norwegian_weekday(weekday: int) -> str:
    return WEEKDAYS_NO[weekday]


def format_event_summary(event: dict, family_members: dict[str, str] | None = None) -> str:
    heading = event.get("heading", "Ukjent")
    start_dt = parse_timestamp(event.get("startTimestamp", ""))
    end_dt = parse_timestamp(event.get("endTimestamp", ""))

    location = event.get("location", {})
    loc_name = location.get("feature", "")

    lines = []

    if start_dt:
        day_name = norwegian_weekday(start_dt.weekday())
        date_str = start_dt.strftime("%d.%m")
        time_str = start_dt.strftime("%H:%M")
        if end_dt:
            time_str += f"-{end_dt.strftime('%H:%M')}"
        lines.append(f"{heading} — {day_name} {date_str} kl. {time_str}")
    else:
        lines.append(heading)

    if loc_name:
        lines.append(f"Sted: {loc_name}")

    if event.get("description"):
        desc = event["description"].strip()
        if len(desc) > 200:
            desc = desc[:197] + "..."
        lines.append(desc)

    rsvp_dt = parse_timestamp(event.get("rsvpDate", ""))
    if rsvp_dt:
        deadline = rsvp_dt.strftime("%d.%m")
        time = rsvp_dt.strftime("%H:%M")
        lines.append(f"Svarfrist: {norwegian_weekday(rsvp_dt.weekday())} {deadline} kl. {time}")

    if family_members:
        responses = event.get("responses", {})
        accepted = set(responses.get("acceptedIds", []))
        declined = set(responses.get("declinedIds", []))
        unanswered = set(responses.get("unansweredIds", []))
        waiting = set(responses.get("waitinglistIds", []))

        rsvp_parts = []
        for member_id, name in sorted(family_members.items(), key=lambda x: x[1]):
            if member_id in accepted:
                rsvp_parts.append(f"{name}: bekreftet")
            elif member_id in declined:
                rsvp_parts.append(f"{name}: avslått")
            elif member_id in unanswered:
                rsvp_parts.append(f"{name}: ikke svart")
            elif member_id in waiting:
                rsvp_parts.append(f"{name}: venteliste")

        if rsvp_parts:
            lines.append("Svar: " + ", ".join(rsvp_parts))

    if event.get("cancelled"):
        lines.append("AVLYST")

    if event.get("id"):
        lines.append(f"id: {event['id']}")

    return "\n".join(lines)


def format_event_detail(event: dict, family_members: dict[str, str] | None = None) -> str:
    lines = [format_event_summary(event, family_members)]

    location = event.get("location", {})
    if location.get("address"):
        lines.append(f"Adresse: {location['address']}")
    if location.get("latitude") and location.get("longitude"):
        lines.append(f"Kart: {location['latitude']},{location['longitude']}")

    if event.get("description"):
        desc = event["description"].strip()
        if desc not in lines[0]:
            lines.append(f"\n{desc}")

    responses = event.get("responses", {})
    counts = event.get("responseCounts") or {k: len(responses.get(k, [])) for k in RESPONSE_LISTS}
    n_accepted = counts.get("acceptedIds", 0)
    n_declined = counts.get("declinedIds", 0)
    n_unanswered = counts.get("unansweredIds", 0)
    total = n_accepted + n_declined + n_unanswered
    if total > 0:
        lines.append(f"\nPåmelding: {n_accepted} ja, {n_declined} nei, {n_unanswered} ikke svart (av {total})")

    return "\n".join(lines)


def format_group_summary(group: dict) -> str:
    name = group.get("name", "Ukjent")
    line = f"{name} ({group.get('member_count', 0)} medlemmer)"
    kids = sorted(set(group.get("kids", {}).values()))
    if kids:
        line += f" — dine barn: {', '.join(kids)}"
    return line


def short_ts(ts: str) -> str:
    dt = parse_timestamp(ts)
    return dt.astimezone(LOCAL_TZ).strftime("%d.%m %H:%M") if dt else ""


def truncate(text: str | None, limit: int) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= limit else text[: limit - 3] + "..."


CHAT_TYPES = {"DM": "privat", "GROUP": "gruppe", "CLUB_MESSAGE": "klubb"}


def format_chat_summary(chat: dict, people: dict[str, str] | None = None) -> str:
    people = people or {}
    title = chat.get("name")
    if not title:
        names = [people.get(p, "?") for p in chat.get("participants", [])[:3]]
        title = ", ".join(names) or "Privat chat"
    kind = CHAT_TYPES.get(chat.get("type", ""), chat.get("type", "").lower())
    line = f"{title} ({kind}"
    msg = chat.get("message") or {}
    if ts := short_ts(msg.get("timestamp") or chat.get("newestTimestamp", "")):
        line += f", {ts}"
    line += ", ulest)" if chat.get("unread") else ")"
    if text := truncate(msg.get("text"), 60):
        line += f": {people.get(msg.get('user', ''), 'Ukjent')}: {text}"
    return line + f" [id: {chat['id']}]"


MEDIA_TYPES = {"IMAGE": "bilde", "VIDEO": "video"}


def _url_name(url: str) -> str:
    return unquote(urlparse(url).path.rsplit("/", 1)[-1]) or "vedlegg"


def extract_attachments(obj: dict) -> list[dict]:
    """Attachments as [{name, url, type}] from a chat message, post or comment (live-verified shapes).

    Chat: clubMessage.attachments[] {title, type: 2 = PDF, media} and images[] {url}.
    Post: media[] {type: IMAGE|VIDEO, url}. Comment: image {url}.
    """
    out = []
    for a in (obj.get("clubMessage") or {}).get("attachments") or []:
        url = a.get("media") or ""
        is_pdf = a.get("type") == 2 or urlparse(url).path.lower().endswith(".pdf")
        out.append({"name": a.get("title") or _url_name(url), "url": url, "type": "PDF" if is_pdf else "fil"})
    for img in obj.get("images") or []:
        out.append({"name": _url_name(img.get("url", "")), "url": img.get("url", ""), "type": "bilde"})
    for m in obj.get("media") or []:
        kind = MEDIA_TYPES.get(m.get("type", ""), "fil")
        out.append({"name": _url_name(m.get("url", "")), "url": m.get("url", ""), "type": kind})
    if img := obj.get("image"):
        out.append({"name": _url_name(img.get("url", "")), "url": img.get("url", ""), "type": "bilde"})
    return out


def attachment_lines(obj: dict, id_prefix: str, indent: str = "") -> list[str]:
    return [f"{indent}📎 {a['name']} [vedlegg: {id_prefix}:{i}]" for i, a in enumerate(extract_attachments(obj))]


def format_message_summary(msg: dict, people: dict[str, str] | None = None, chat_id: str = "") -> str:
    sender = (people or {}).get(msg.get("user", ""), "Ukjent")
    text = truncate(msg.get("text"), 500) or f"({msg.get('type', 'melding').lower()})"
    ts = short_ts(msg.get("timestamp", ""))
    line = f"[{ts}] {sender}: {text}" if ts else f"{sender}: {text}"
    msg_key = msg.get("msgNum", msg.get("id", ""))
    return "\n".join([line, *attachment_lines(msg, f"chat:{chat_id}:{msg_key}", "  ")])


def count_comments(comments: list[dict]) -> int:
    return sum(1 + len(c.get("children", [])) for c in comments)


def format_post_summary(
    post: dict,
    group_map: dict[str, str] | None = None,
    people: dict[str, str] | None = None,
    full: bool = False,
) -> str:
    author = (people or {}).get(post.get("ownerId", ""), "Ukjent")
    group_name = (group_map or {}).get(post.get("groupId", ""), "")
    ts = parse_timestamp(post.get("timestamp", ""))

    header = f"Fra {author}"
    if group_name:
        header += f" i {group_name}"
    if ts:
        local = ts.astimezone(LOCAL_TZ)
        header += f" — {norwegian_weekday(local.weekday())} {local.strftime('%d.%m kl. %H:%M')}"
    lines = [header]
    if title := (post.get("title") or "").strip():
        lines.append(title)
    if full:
        if body := " ".join((post.get("body") or "").split()):
            lines.append(body)
    elif body := truncate(post.get("body"), 200):
        if body.endswith("..."):
            body += " … (avkortet, se get_post_comments)"
        lines.append(body)
    lines.extend(attachment_lines(post, f"post:{post.get('id', '')}"))
    if n := count_comments(post.get("comments", [])):
        lines.append(f"({n} kommentar{'er' if n != 1 else ''}) [id: {post['id']}]")
    else:
        lines.append(f"[id: {post['id']}]")
    return "\n".join(lines)


def format_comment(comment: dict, people: dict[str, str], indent: str = "", post_id: str = "") -> list[str]:
    who = people.get(comment.get("fromProfileId", ""), "Ukjent")
    lines = [f"{indent}[{short_ts(comment.get('timestamp', ''))}] {who}: {truncate(comment.get('text'), 300)}"]
    lines.extend(attachment_lines(comment, f"comment:{post_id}:{comment.get('id', '')}", " " * len(indent) + "  "))
    for child in comment.get("children", []):
        lines.extend(format_comment(child, people, indent + "  ↳ ", post_id))
    return lines


ACTIVITY_LABELS = {
    "new_post": "nytt innlegg",
    "comment": "ny kommentar",
    "post_comment": "ny kommentar",
    "chat_mention": "nevnt i chat",
    "schedule_event": "ny aktivitet",
    "update_event": "endret aktivitet",
    "cancel_event": "avlyst aktivitet",
    "update_spond_comment": "kommentar på aktivitet",
    "invite_event": "invitert til aktivitet",
    "nag": "purring på svar",
    "accept_spond": "svarte ja",
    "decline_spond": "svarte nei",
    "deleted_spond": "slettet aktivitet",
    "delete_series": "slettet serie",
    "task_taken": "tok en oppgave",
}
# Reactions and profile edits are noise for a "what's new" summary.
ACTIVITY_SKIP = ("reaction", "update_profile", "update_group", "muted")


def format_activity(act: dict, group_map: dict[str, str], people: dict[str, str]) -> str:
    kind = act.get("type", "")
    user = act.get("user") or {}
    who = user.get("name") or people.get(user.get("id", ""), "")
    group = (act.get("group") or {}).get("name") or group_map.get((act.get("group") or {}).get("id", ""), "")
    parts = [f"[{short_ts(act.get('timestamp', ''))}] {ACTIVITY_LABELS.get(kind, kind.replace('_', ' '))}"]
    if group:
        parts.append(f"i {group}")
    if who:
        parts.append(f"av {who}")
    line = " ".join(parts)
    if heading := (act.get("spond") or {}).get("heading"):
        line += f": {truncate(heading, 60)}"
    if text := (act.get("comment") or {}).get("text"):
        line += f": {truncate(text, 80)}"
    for key, ref in (("post", "post_id"), ("spond", "event_id"), ("chat", "chat_id")):
        if ref_id := (act.get(key) or {}).get("id"):
            line += f" [{ref}: {ref_id}]"
            break
    return line


# --- Tool definitions ---

# Tools that change data in Spond; hidden and refused when MCP_READ_ONLY is set.
WRITE_TOOLS = {"respond_to_event"}

TOOLS = [
    {
        "name": "list_groups",
        "description": "List alle Spond-grupper med navn og antall medlemmer.",
        "inputSchema": {
            "type": "object",
            "properties": {},
        },
    },
    {
        "name": "get_upcoming_events",
        "description": (
            "Hent kommende aktiviteter fra Spond. Kan filtreres på barn eller gruppe. Standard: 7 dager frem."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "days": {
                    "type": "integer",
                    "description": "Antall dager å inkludere (standard: 7). Vindu = [from_days, from_days+days].",
                    "default": 7,
                },
                "from_days": {
                    "type": "integer",
                    "description": (
                        "Start fra N dager frem i tid (standard: 0 = fra nå). F.eks. from_days=7, days=56 gir uke 2-9."
                    ),
                    "default": 0,
                },
                "group_name": {
                    "type": "string",
                    "description": "Filtrér på gruppenavn (delvis treff, f.eks. 'Fjordvik')",
                },
                "kid_name": {
                    "type": "string",
                    "description": "Filtrér på barnets fornavn (viser kun aktiviteter barnet er invitert til)",
                },
            },
        },
    },
    {
        "name": "get_event_details",
        "description": "Hent detaljer for en spesifikk aktivitet, inkludert beskrivelse, sted og påmeldingsstatus.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "event_id": {
                    "type": "string",
                    "description": "Aktivitetens ID (fra get_upcoming_events)",
                },
            },
            "required": ["event_id"],
        },
    },
    {
        "name": "get_event_participants",
        "description": (
            "Vis fullt navn på deltakerne i en aktivitet, gruppert etter svar (kommer, kommer ikke, ikke svart). "
            "Respekterer at arrangøren kan ha skjult deltakerlisten."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "event_id": {
                    "type": "string",
                    "description": "Aktivitetens ID (fra get_upcoming_events)",
                },
            },
            "required": ["event_id"],
        },
    },
    {
        "name": "get_attendance",
        "description": ("Vis påmeldingsstatus for kommende aktiviteter. Viser hvilke aktiviteter som mangler svar."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "kid_name": {
                    "type": "string",
                    "description": "Barnets navn (valgfritt — viser alle hvis ikke satt)",
                },
                "days": {
                    "type": "integer",
                    "description": "Antall dager å inkludere (standard: 14). Vindu = [from_days, from_days+days].",
                    "default": 14,
                },
                "from_days": {
                    "type": "integer",
                    "description": (
                        "Start fra N dager frem i tid (standard: 0 = fra nå). F.eks. from_days=7, days=56 gir uke 2-9."
                    ),
                    "default": 0,
                },
            },
        },
    },
    {
        "name": "respond_to_event",
        "description": "Svar på en aktivitet — aksepter eller avslå for et familiemedlem.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "event_id": {
                    "type": "string",
                    "description": "Aktivitetens ID",
                },
                "kid_name": {
                    "type": "string",
                    "description": "Barnets navn",
                },
                "accept": {
                    "type": "boolean",
                    "description": "true = aksepter, false = avslå",
                },
                "decline_message": {
                    "type": "string",
                    "description": "Melding ved avslag (valgfritt)",
                },
            },
            "required": ["event_id", "kid_name", "accept"],
        },
    },
    {
        "name": "search_events",
        "description": "Søk i kommende aktiviteter etter tekst i tittel eller beskrivelse.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Søketekst (f.eks. 'cup', 'dugnad', 'kamp')",
                },
                "days": {
                    "type": "integer",
                    "description": "Antall dager å søke i (standard: 30). Vindu = [from_days, from_days+days].",
                    "default": 30,
                },
                "from_days": {
                    "type": "integer",
                    "description": (
                        "Start fra N dager frem i tid (standard: 0 = fra nå). F.eks. from_days=7, days=56 gir uke 2-9."
                    ),
                    "default": 0,
                },
            },
            "required": ["query"],
        },
    },
    {
        "name": "get_updates",
        "description": (
            "Hva er nytt i Spond (samme som varslingsfanen i appen): nye innlegg, kommentarer, "
            "chat-omtaler og nye/endrede aktiviteter, nyeste først. Start her, og bruk id-ene med "
            "get_post_comments, get_chat_messages eller get_event_details. Markerer ingenting som lest."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "group_name": {"type": "string", "description": "Filtrér på gruppenavn (delvis treff)."},
                "since_hours": {
                    "type": "integer",
                    "description": "Bare hendelser fra de siste N timene (standard: 48).",
                    "default": 48,
                },
                "limit": {"type": "integer", "description": "Maks antall hendelser (standard: 20).", "default": 20},
            },
        },
    },
    {
        "name": "get_posts",
        "description": (
            "Hent innlegg fra gruppeveggen i Spond (beskjeder fra trenere/ledere), med antall kommentarer. "
            "Les kommentarene med get_post_comments."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "group_name": {
                    "type": "string",
                    "description": "Filtrér på gruppenavn (delvis treff). Viser alle grupper hvis tom.",
                },
                "max_posts": {
                    "type": "integer",
                    "description": "Maks antall innlegg å hente (standard: 10).",
                    "default": 10,
                },
                "since_days": {
                    "type": "integer",
                    "description": "Hopp over innlegg eldre enn så mange dager (standard: 14).",
                    "default": 14,
                },
            },
        },
    },
    {
        "name": "get_post_comments",
        "description": "Hent et innlegg med alle kommentarer og svar.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "post_id": {"type": "string", "description": "Innleggets ID (fra get_posts eller get_updates)."},
            },
            "required": ["post_id"],
        },
    },
    {
        "name": "get_chats",
        "description": (
            "Hent nylige chat-samtaler (privat, gruppe og klubb) med siste melding. "
            "Les en samtale med get_chat_messages."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "max_chats": {
                    "type": "integer",
                    "description": "Maks antall samtaler å hente (standard: 10).",
                    "default": 10,
                },
            },
        },
    },
    {
        "name": "get_chat_messages",
        "description": "Hent meldingshistorikken i en chat-samtale, eldste først. Markerer ikke som lest.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "chat_id": {
                    "type": "string",
                    "description": "ID for samtalen (fra get_chats).",
                },
                "limit": {
                    "type": "integer",
                    "description": "Maks antall meldinger (standard og maks: 10, de nyeste).",
                    "default": 10,
                },
            },
            "required": ["chat_id"],
        },
    },
    {
        "name": "get_attachment",
        "description": (
            "Hent et vedlegg (📎) fra en chatmelding, et innlegg eller en kommentar. "
            "PDF-er blir gjort om til tekst; for bilder og andre filer får du navn, type og lenke."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "id": {"type": "string", "description": "Vedleggs-ID fra [vedlegg: ...] i chat- eller innleggslisten."},
            },
            "required": ["id"],
        },
    },
]


def event_member_ids(event: dict) -> set[str]:
    responses = event.get("responses") or {}
    return {i for k in RESPONSE_LISTS for i in responses.get(k) or []}


async def unknown_kid(service: SpondService, kid_name: str) -> str:
    names = await service.kid_names()
    return f"Ukjent barn: {kid_name} (kjente barn: {', '.join(names) or 'ingen'})"


async def kid_events(service: SpondService, kid_ids: set[str], days: int, from_days: int) -> list[dict]:
    """Events the kid is invited to, in any group."""
    return [e for e in await service.get_events(days=days, from_days=from_days) if kid_ids & event_member_ids(e)]


async def handle_list_groups(service: SpondService) -> str:
    groups = await service.get_groups()
    if not groups:
        return "Ingen grupper funnet."
    lines = [f"Spond-grupper ({len(groups)} stk):"]
    for g in sorted(groups, key=lambda x: x.get("name", "")):
        lines.append(f"  {format_group_summary(g)}")
    return "\n".join(lines)


async def handle_get_upcoming_events(
    service: SpondService, days: int = 7, group_name: str = "", kid_name: str = "", from_days: int = 0
) -> str:
    group_id = None

    if kid_name:
        kid_ids = await service.kid_member_ids(kid_name)
        if not kid_ids:
            return await unknown_kid(service, kid_name)
        events = await kid_events(service, kid_ids, days, from_days)
    elif group_name:
        groups = await service.get_groups()
        group_id = service.find_group_id(group_name, groups)
        if not group_id:
            return f"Fant ingen gruppe som matcher '{group_name}'"
        events = await service.get_events(days=days, group_id=group_id, from_days=from_days)
    else:
        events = await service.get_events(days=days, from_days=from_days)

    if not events:
        scope = f" for {kid_name}" if kid_name else (f" i {group_name}" if group_name else "")
        return f"Ingen aktiviteter de neste {days} dagene{scope}."

    family = await service.resolve_family_members()
    lines = []
    for event in sorted(events, key=lambda e: e.get("startTimestamp", "")):
        lines.append(format_event_summary(event, family))
        lines.append("")

    header = f"Aktiviteter neste {days} dager"
    if kid_name:
        header += f" for {kid_name}"
    elif group_name:
        header += f" i {group_name}"
    header += f" ({len(events)} stk):"

    return header + "\n\n" + "\n".join(lines).strip()


PARTICIPANT_LABELS = {
    "acceptedIds": "Kommer",
    "waitinglistIds": "Venteliste",
    "unconfirmedIds": "Ikke bekreftet",
    "declinedIds": "Kommer ikke",
    "unansweredIds": "Ikke svart",
}


async def handle_get_event_participants(service: SpondService, event_id: str) -> str:
    result = await service.get_event_participants(event_id)
    if result is None:
        return "Arrangøren har skjult deltakerlisten for denne aktiviteten."
    lines = [format_event_summary(result["event"]).split("\n")[0], ""]
    for key, label in PARTICIPANT_LABELS.items():
        names = result["names"][key]
        if names or key in ("acceptedIds", "declinedIds", "unansweredIds"):
            lines.append(f"{label} ({len(names)}):")
            lines.extend(f"  {n}" for n in names)
    return "\n".join(lines)


async def handle_get_event_details(service: SpondService, event_id: str) -> str:
    event = await service.get_event(event_id)
    family = await service.resolve_family_members()
    return format_event_detail(event, family)


async def handle_get_attendance(service: SpondService, kid_name: str = "", days: int = 14, from_days: int = 0) -> str:
    if kid_name:
        kid_ids = await service.kid_member_ids(kid_name)
        if not kid_ids:
            return await unknown_kid(service, kid_name)
        events = await kid_events(service, kid_ids, days, from_days)
    else:
        events = await service.get_events(days=days, from_days=from_days)

    if not events:
        return "Ingen kommende aktiviteter."

    family = await service.resolve_family_members()
    if not family:
        return "Fant ingen barn der du er foresatt i Spond-gruppene."

    unanswered_events = []
    for event in sorted(events, key=lambda e: e.get("startTimestamp", "")):
        responses = event.get("responses", {})
        unanswered_ids = set(responses.get("unansweredIds", []))
        missing = []
        for mid, name in sorted(family.items(), key=lambda x: x[1]):
            if kid_name and name.lower() != kid_name.lower():
                continue
            if mid in unanswered_ids:
                missing.append(name)
        if missing:
            heading = event.get("heading", "Ukjent")
            start_dt = parse_timestamp(event.get("startTimestamp", ""))
            date_str = ""
            if start_dt:
                day_name = norwegian_weekday(start_dt.weekday())
                date_str = f" — {day_name} {start_dt.strftime('%d.%m')}"
            unanswered_events.append(
                f"{heading}{date_str}: mangler svar fra {', '.join(missing)} (id: {event.get('id', '')})"
            )

    if not unanswered_events:
        scope = f" for {kid_name}" if kid_name else ""
        return f"Alle aktiviteter{scope} er besvart de neste {days} dagene."

    header = f"Ubesvarte aktiviteter ({len(unanswered_events)} stk):"
    return header + "\n" + "\n".join(f"  {e}" for e in unanswered_events)


async def handle_respond_to_event(
    service: SpondService,
    event_id: str,
    kid_name: str,
    accept: bool,
    decline_message: str = "",
) -> str:
    kid_ids = await service.kid_member_ids(kid_name)
    if not kid_ids:
        return f"Fant ikke {kid_name} blant barna dine i Spond."

    # A kid has a separate member ID in each group; answer with the one invited to this event.
    event = await service.get_event(event_id)
    invited = sorted(kid_ids & event_member_ids(event))
    if not invited:
        return f"{kid_name} er ikke invitert til denne aktiviteten."
    member_id = invited[0]

    try:
        result = await service.change_response(event_id, member_id, accept, decline_message)
    except Exception as e:
        logger.error("change_response failed for event %s: %s", event_id, type(e).__name__)
        return f"Feil ved svar for {kid_name}: {e}"

    if isinstance(result, dict) and "error" in result:
        logger.error("Spond API error for event %s", event_id)
        return f"Spond returnerte feil for {kid_name}: {result.get('error', result)}"

    accepted_ids = set()
    declined_ids = set()
    if isinstance(result, dict):
        accepted_ids = set(result.get("acceptedIds", []))
        declined_ids = set(result.get("declinedIds", []))

    if accept and member_id in accepted_ids:
        return f"Aktivitet akseptert for {kid_name}."
    elif not accept and member_id in declined_ids:
        return f"Aktivitet avslått for {kid_name}."
    else:
        action = "akseptert" if accept else "avslått"
        logger.warning(
            "Response may not have been saved on event %s. API returned keys: %s",
            event_id,
            list(result.keys()) if isinstance(result, dict) else type(result).__name__,
        )
        return f"Svar sendt for {kid_name}, men kunne ikke bekrefte at det ble {action}. Sjekk Spond-appen."


async def handle_search_events(service: SpondService, query: str, days: int = 30, from_days: int = 0) -> str:
    events = await service.get_events(days=days, from_days=from_days)
    query_lower = query.lower()

    matches = []
    for event in events:
        heading = event.get("heading", "").lower()
        description = event.get("description", "").lower()
        if query_lower in heading or query_lower in description:
            matches.append(event)

    if not matches:
        return f"Ingen aktiviteter matcher '{query}' de neste {days} dagene."

    family = await service.resolve_family_members()
    lines = []
    for event in sorted(matches, key=lambda e: e.get("startTimestamp", "")):
        lines.append(format_event_summary(event, family))
        lines.append("")

    header = f"Søkeresultat for '{query}' ({len(matches)} treff):"
    return header + "\n\n" + "\n".join(lines).strip()


async def resolve_group(service: SpondService, group_name: str) -> str | None:
    for g in await service.get_groups():
        if group_name.lower() in g.get("name", "").lower():
            return g["id"]
    return None


async def handle_get_posts(
    service: SpondService, group_name: str = "", max_posts: int = 10, since_days: int = 14
) -> str:
    group_id = None
    if group_name:
        group_id = await resolve_group(service, group_name)
        if not group_id:
            return f"Fant ingen gruppe som matcher '{group_name}'."

    posts = await service.get_posts(group_id=group_id, max_posts=min(max_posts, 50))
    cutoff = datetime.now(UTC) - timedelta(days=since_days)
    posts = [p for p in posts if (ts := parse_timestamp(p.get("timestamp", ""))) is None or ts >= cutoff]
    if not posts:
        return f"Ingen innlegg siste {since_days} dager."

    group_map = await service.get_group_map()
    people = await service.get_people_map()
    lines = [f"Innlegg ({len(posts)} stk):"]
    for post in posts:
        lines.append("")
        lines.append(format_post_summary(post, group_map, people))
    return "\n".join(lines)


async def handle_get_post_comments(service: SpondService, post_id: str) -> str:
    post = await service.get_post(post_id)
    if not post:
        return f"Fant ikke innlegget {post_id} blant de 50 nyeste innleggene."
    people = await service.get_people_map()
    lines = [format_post_summary(post, await service.get_group_map(), people, full=True)]
    comments = post.get("comments", [])
    if not comments:
        lines.append("Ingen kommentarer.")
    for comment in comments:
        lines.extend(format_comment(comment, people, post_id=post_id))
    return "\n".join(lines)


async def handle_get_chats(service: SpondService, max_chats: int = 10) -> str:
    chats = await service.get_chats(max_chats=min(max_chats, 50))
    if not chats:
        return "Ingen chat-samtaler funnet."

    people = await service.get_people_map()
    lines = [f"Nylige samtaler ({len(chats)} stk):"]
    for chat in chats:
        lines.append(f"  • {format_chat_summary(chat, people)}")
    return "\n".join(lines)


async def handle_get_chat_messages(service: SpondService, chat_id: str, limit: int = 10) -> str:
    messages = await service.get_chat_messages(chat_id, limit=max(1, min(limit, 10)))
    if not messages:
        return "Ingen meldinger funnet i denne samtalen."

    people = await service.get_people_map()
    lines = [f"Meldinger i samtalen ({len(messages)} stk, eldste først):"]
    lines.extend(format_message_summary(msg, people, chat_id) for msg in messages)
    return "\n".join(lines)


async def handle_get_updates(
    service: SpondService, group_name: str = "", since_hours: int = 48, limit: int = 20
) -> str:
    group_id = None
    if group_name:
        group_id = await resolve_group(service, group_name)
        if not group_id:
            return f"Fant ingen gruppe som matcher '{group_name}'."

    cutoff = datetime.now(UTC) - timedelta(hours=since_hours)
    group_map = await service.get_group_map()
    people = await service.get_people_map()
    # ponytail: /activities ignores paging params, so 100 is the reach; older items need get_posts/get_chats.
    lines: list[str] = []
    seen: dict[tuple, int] = {}
    counts: dict[tuple, int] = {}
    for act in await service.get_activities(100):
        ts = parse_timestamp(act.get("timestamp", ""))
        if ts and ts < cutoff:
            break
        if any(skip in act.get("type", "") for skip in ACTIVITY_SKIP):
            continue
        if group_id and (act.get("group") or {}).get("id") != group_id:
            continue
        key = (
            act.get("type"),
            next(filter(None, ((act.get(k) or {}).get("id") for k in ("post", "spond", "chat"))), None),
            (act.get("user") or {}).get("id") or (act.get("user") or {}).get("name"),
        )
        counts[key] = counts.get(key, 0) + 1
        if key in seen:
            continue
        if len(lines) >= limit:
            break
        seen[key] = len(lines)
        lines.append(format_activity(act, group_map, people))
    for key, i in seen.items():
        if counts[key] > 1:
            lines[i] += f" (×{counts[key]})"
    if not lines:
        return f"Ingen nye hendelser de siste {since_hours} timene."
    return f"Nytt i Spond siste {since_hours} t ({len(lines)} stk, nyeste først):\n" + "\n".join(lines)


ATTACHMENT_TEXT_LIMIT = 15000
ATTACHMENT_MAX_BYTES = 20 * 1024 * 1024


def http_client() -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=120, follow_redirects=True)


ATTACHMENT_HOST = "spond.com"


class AttachmentRejected(Exception):
    pass


def allowed_attachment_url(url: str) -> bool:
    try:
        u = httpx.URL(url)
    except (httpx.InvalidURL, TypeError):
        return False
    return u.scheme == "https" and u.host == ATTACHMENT_HOST and not u.userinfo and u.port in (None, 443)


async def fetch_attachment(http: httpx.AsyncClient, url: str) -> bytes:
    """Download a Spond file: https://spond.com only, same-host redirects, size capped while streaming."""
    for _ in range(4):
        if not allowed_attachment_url(url):
            raise AttachmentRejected("ikke en Spond-fil")
        async with http.stream("GET", url, follow_redirects=False) as r:
            if r.is_redirect:
                url = str(r.url.join(r.headers.get("location", "")))
                continue
            r.raise_for_status()
            data = bytearray()
            async for chunk in r.aiter_bytes():
                data += chunk
                if len(data) > ATTACHMENT_MAX_BYTES:
                    raise AttachmentRejected("for stor")
            return bytes(data)
    raise AttachmentRejected("for mange omdirigeringer")


async def find_attachment(service: SpondService, attachment_id: str) -> dict | str:
    """Resolve chat:<chat>:<msg>:<n>, post:<post>:<n> or comment:<post>:<comment>:<n>."""
    kind, _, rest = attachment_id.partition(":")
    parts = rest.split(":")
    try:
        index = int(parts[-1])
    except ValueError:
        return f"Ugyldig vedleggs-ID: {attachment_id}"
    if kind == "chat" and len(parts) == 3:
        msgs = await service.get_chat_messages(parts[0], limit=10)
        item = next((m for m in msgs if str(m.get("msgNum", m.get("id", ""))) == parts[1]), None)
        missing = "Fant ikke meldingen blant de 10 nyeste i samtalen."
    elif kind in ("post", "comment") and len(parts) == (2 if kind == "post" else 3):
        item = await service.get_post(parts[0])
        if item and kind == "comment":
            flat = [c for top in item.get("comments", []) for c in (top, *top.get("children", []))]
            item = next((c for c in flat if c.get("id") == parts[1]), None)
        missing = "Fant ikke innlegget eller kommentaren blant de 50 nyeste innleggene."
    else:
        return f"Ugyldig vedleggs-ID: {attachment_id}"
    if not item:
        return missing
    attachments = extract_attachments(item)
    if not 0 <= index < len(attachments):
        return f"Fant ikke vedlegg nr. {index} her."
    return attachments[index]


async def convert_pdf(docling_url: str, data: bytes, filename: str) -> str:
    """PDF text through docling-serve: tables as Markdown, OCR for scanned pages."""
    with telemetry.span("docling convert", kind=SpanKind.CLIENT) as current:
        try:
            async with http_client() as http:
                r = await http.post(
                    f"{docling_url.rstrip('/')}/v1/convert/file",
                    files={"files": (filename, data, "application/pdf")},
                    data={"to_formats": "text"},
                )
                r.raise_for_status()
                return (r.json().get("document") or {}).get("text_content") or ""
        except Exception as e:
            telemetry.mark_error(current, e)
            raise


COLUMN_GAP = re.compile(r" {2,}")


def pdf_text(data: bytes) -> str:
    """PDF text with pypdf. No OCR: scanned pages give no text.

    Layout mode keeps each table row on one line; the padding between columns
    shrinks to two spaces so the text stays short.
    """
    reader = pypdf.PdfReader(io.BytesIO(data))
    pages = []
    for page in reader.pages:
        lines = (
            COLUMN_GAP.sub("  ", line.strip()) for line in page.extract_text(extraction_mode="layout").splitlines()
        )
        pages.append("\n".join(lines).strip("\n"))
    return "\n\n".join(p for p in pages if p)


async def read_pdf(service: SpondService, data: bytes, filename: str) -> str:
    """Docling when DOCLING_URL is set, otherwise or if docling fails, pypdf."""
    if service.docling_url:
        try:
            return await convert_pdf(service.docling_url, data, filename)
        except (httpx.HTTPError, ValueError) as e:
            logger.warning("docling failed (%s); falling back to pypdf", type(e).__name__)
    with telemetry.span("pypdf extract") as current:
        try:
            return await asyncio.to_thread(pdf_text, data)
        except Exception as e:
            telemetry.mark_error(current, e)
            raise


async def handle_get_attachment(service: SpondService, attachment_id: str) -> str:
    found = await find_attachment(service, attachment_id)
    if isinstance(found, str):
        return found
    name, url, ftype = found["name"], found["url"], found["type"]
    header = f"📎 {name}" + (f" ({ftype})" if ftype else "")
    link = f"Lenke: {url}" if url else "Ingen lenke til filen."
    is_pdf = "pdf" in ftype.lower() or name.lower().endswith(".pdf") or urlparse(url).path.lower().endswith(".pdf")
    if not is_pdf or not url:
        return f"{header}\n{link}"
    try:
        with telemetry.span("spond attachment download", kind=SpanKind.CLIENT):
            async with http_client() as http:
                data = await fetch_attachment(http, url)
    except AttachmentRejected as e:
        return f"{header}\nKan ikke lese filen ({e}).\n{link}"
    except httpx.HTTPError as e:
        logger.warning("get_attachment download failed: %s", type(e).__name__)
        return f"{header}\nKlarte ikke å laste ned PDF-en ({type(e).__name__}).\n{link}"
    try:
        text = (await read_pdf(service, data, name)).strip()
    except Exception as e:
        logger.warning("get_attachment could not read the PDF: %s", type(e).__name__)
        return f"{header}\nKlarte ikke å lese PDF-en ({type(e).__name__}).\n{link}"
    if not text:
        hint = "" if service.docling_url else " Sett DOCLING_URL for å lese skannede PDF-er."
        return f"{header}\nFant ingen tekst i PDF-en; den er trolig skannet.{hint}\n{link}"
    if len(text) > ATTACHMENT_TEXT_LIMIT:
        rest = len(text) - ATTACHMENT_TEXT_LIMIT
        text = text[:ATTACHMENT_TEXT_LIMIT] + f"… (avkortet, {rest} tegn til)"
    return f"{header}\n\n{text}"


async def handle_tool_call(service: SpondService, name: str, arguments: dict | None) -> str:
    args = arguments or {}

    if name == "list_groups":
        return await handle_list_groups(service)
    elif name == "get_upcoming_events":
        return await handle_get_upcoming_events(
            service,
            days=args.get("days", 7),
            group_name=args.get("group_name", ""),
            kid_name=args.get("kid_name", ""),
            from_days=args.get("from_days", 0),
        )
    elif name == "get_event_details":
        event_id = args.get("event_id", "")
        if not event_id:
            return "event_id er påkrevd."
        return await handle_get_event_details(service, event_id)
    elif name == "get_event_participants":
        event_id = args.get("event_id", "")
        if not event_id:
            return "event_id er påkrevd."
        return await handle_get_event_participants(service, event_id)
    elif name == "get_attendance":
        return await handle_get_attendance(
            service,
            kid_name=args.get("kid_name", ""),
            days=args.get("days", 14),
            from_days=args.get("from_days", 0),
        )
    elif name == "respond_to_event":
        event_id = args.get("event_id", "")
        kid_name = args.get("kid_name", "")
        accept = args.get("accept")
        if not event_id or not kid_name or accept is None:
            return "event_id, kid_name og accept er påkrevd."
        return await handle_respond_to_event(
            service,
            event_id=event_id,
            kid_name=kid_name,
            accept=accept,
            decline_message=args.get("decline_message", ""),
        )
    elif name == "search_events":
        query = args.get("query", "")
        if not query:
            return "query er påkrevd."
        return await handle_search_events(
            service,
            query=query,
            days=args.get("days", 30),
            from_days=args.get("from_days", 0),
        )
    elif name == "get_posts":
        return await handle_get_posts(
            service,
            group_name=args.get("group_name", ""),
            max_posts=args.get("max_posts", 10),
            since_days=args.get("since_days", 14),
        )
    elif name == "get_post_comments":
        post_id = args.get("post_id", "")
        if not post_id:
            return "post_id er påkrevd."
        return await handle_get_post_comments(service, post_id)
    elif name == "get_updates":
        return await handle_get_updates(
            service,
            group_name=args.get("group_name", ""),
            since_hours=args.get("since_hours", 48),
            limit=args.get("limit", 20),
        )
    elif name == "get_chats":
        return await handle_get_chats(
            service,
            max_chats=args.get("max_chats", 10),
        )
    elif name == "get_chat_messages":
        chat_id = args.get("chat_id", "")
        if not chat_id:
            return "chat_id er påkrevd."
        return await handle_get_chat_messages(
            service,
            chat_id=chat_id,
            limit=args.get("limit", 10),
        )
    elif name == "get_attachment":
        attachment_id = args.get("id", "")
        if not attachment_id:
            return "id er påkrevd."
        return await handle_get_attachment(service, attachment_id)
    else:
        return f"Ukjent verktøy: {name}"
