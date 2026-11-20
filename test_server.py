"""Unit tests for Spond MCP server."""

import logging
import time
from datetime import UTC, datetime
from unittest.mock import AsyncMock

import httpx
import pytest
from spond import AuthenticationError

import server
from conftest import (
    MOCK_EVENT_CANCELLED,
    MOCK_EVENT_DETAIL,
    MOCK_EVENTS_FJORDVIK,
    MOCK_GROUPS,
    MOCK_POSTS,
    MOCK_PROFILE,
    make_pdf,
)
from server import (
    TOOLS,
    SpondService,
    SpondSessionError,
    format_event_detail,
    format_event_summary,
    format_group_summary,
    format_post_summary,
    fuzzy_match_group,
    handle_tool_call,
    norwegian_weekday,
    parse_timestamp,
)
from settings import Settings

# --- Utility functions ---


class TestParseTimestamp:
    def test_iso_format(self):
        dt = parse_timestamp("2026-02-23T17:00:00.000+00:00")
        assert dt is not None
        # UTC+1 in February (CET) → 18:00 local
        assert dt.hour == 18
        assert dt.day == 23

    def test_z_suffix(self):
        dt = parse_timestamp("2026-02-23T17:00:00Z")
        assert dt is not None
        # UTC+1 in February (CET) → 18:00 local
        assert dt.hour == 18

    def test_empty(self):
        assert parse_timestamp("") is None

    def test_invalid(self):
        assert parse_timestamp("not-a-date") is None

    def test_none(self):
        assert parse_timestamp(None) is None


class TestNorwegianWeekday:
    def test_monday(self):
        assert norwegian_weekday(0) == "mandag"

    def test_friday(self):
        assert norwegian_weekday(4) == "fredag"

    def test_sunday(self):
        assert norwegian_weekday(6) == "søndag"


class TestFuzzyMatchGroup:
    def test_exact_match(self):
        assert fuzzy_match_group("Fjordvik FK G2013", ["Fjordvik FK G2013"])

    def test_partial_match(self):
        assert fuzzy_match_group("Fjordvik FK G2013", ["Fjordvik"])

    def test_case_insensitive(self):
        assert fuzzy_match_group("fjordvik fk g2013", ["Fjordvik FK G2013"])

    def test_reverse_partial(self):
        assert fuzzy_match_group("Solvik", ["Solvik IL 2017"])

    def test_no_match(self):
        assert not fuzzy_match_group("Fjordvik FK G2013", ["Solvik IL 2017"])

    def test_empty_list(self):
        assert not fuzzy_match_group("Fjordvik", [])

    def test_norwegian_chars(self):
        assert fuzzy_match_group("Nordvik skole kull 2014", ["Nordvik skole"])


# --- Formatting ---


class TestFormatEventSummary:
    def test_basic_event(self):
        result = format_event_summary(MOCK_EVENTS_FJORDVIK[0])
        assert "Trening" in result
        assert "23.02" in result
        # UTC 17:00-18:30 → CET 18:00-19:30
        assert "18:00-19:30" in result
        assert "Fjordvik kunstgress" in result

    def test_with_family_rsvp(self):
        family = {"MEMBER_OLIVER": "Oliver"}
        result = format_event_summary(MOCK_EVENTS_FJORDVIK[0], family)
        assert "Oliver: bekreftet" in result

    def test_unanswered_rsvp(self):
        family = {"MEMBER_OLIVER": "Oliver"}
        result = format_event_summary(MOCK_EVENTS_FJORDVIK[1], family)
        assert "Oliver: ikke svart" in result

    def test_cancelled_event(self):
        result = format_event_summary(MOCK_EVENT_CANCELLED)
        assert "AVLYST" in result

    def test_no_location(self):
        event = {**MOCK_EVENTS_FJORDVIK[0], "location": {}}
        result = format_event_summary(event)
        assert "Sted:" not in result

    def test_no_timestamp(self):
        event = {**MOCK_EVENTS_FJORDVIK[0], "startTimestamp": "", "endTimestamp": ""}
        result = format_event_summary(event)
        assert result.startswith("Trening")

    def test_description_included(self):
        result = format_event_summary(MOCK_EVENTS_FJORDVIK[0])
        assert "Vanlig trening" in result

    def test_long_description_truncated(self):
        event = {**MOCK_EVENTS_FJORDVIK[0], "description": "x" * 300}
        result = format_event_summary(event)
        assert "..." in result
        assert len([line for line in result.split("\n") if "x" in line][0]) < 210

    def test_rsvp_date_shown(self):
        result = format_event_summary(MOCK_EVENTS_FJORDVIK[1])
        assert "Svarfrist:" in result
        assert "24.02" in result
        # UTC 12:00 → CET 13:00
        assert "13:00" in result

    def test_shows_event_id(self):
        # get_event_details and respond_to_event need it, also for answered events.
        assert "id: EVT_TRENING_1" in format_event_summary(MOCK_EVENTS_FJORDVIK[0])

    def test_no_rsvp_date(self):
        result = format_event_summary(MOCK_EVENTS_FJORDVIK[0])
        assert "Svarfrist:" not in result


class TestFormatEventDetail:
    def test_includes_address(self):
        result = format_event_detail(MOCK_EVENT_DETAIL)
        assert "Havnes" in result

    def test_includes_coordinates(self):
        result = format_event_detail(MOCK_EVENT_DETAIL)
        assert "59.8765" in result

    def test_includes_attendance_count(self):
        result = format_event_detail(MOCK_EVENT_DETAIL)
        assert "Påmelding:" in result
        assert "1 ikke svart" in result

    def test_includes_rsvp_date(self):
        result = format_event_detail(MOCK_EVENT_DETAIL)
        assert "Svarfrist:" in result
        assert "24.02" in result


class TestFormatGroupSummary:
    def test_group_with_members(self):
        result = format_group_summary({"name": "Fjordvik FK G2013", "member_count": 4, "kids": {}})
        assert result == "Fjordvik FK G2013 (4 medlemmer)"

    def test_group_with_kids(self):
        group = {"name": "Fjordvik FK G2013", "member_count": 4, "kids": {"M1": "Oliver"}}
        assert "dine barn: Oliver" in format_group_summary(group)

    def test_empty_group(self):
        result = format_group_summary({"name": "Tomgruppe", "member_count": 0, "kids": {}})
        assert "0 medlemmer" in result


# --- SpondService caching ---


class TestSpondServiceCache:
    @pytest.mark.asyncio
    async def test_groups_cached(self, service):
        await service.get_groups()
        await service.get_groups()
        # Should only call the API once
        service._client.get_groups.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_groups_cache_expires(self, service):
        await service.get_groups()
        # Expire the cache
        service._cache["groups"] = (MOCK_GROUPS, time.monotonic() - 7200)
        await service.get_groups()
        assert service._client.get_groups.await_count == 2

    @pytest.mark.asyncio
    async def test_events_cached(self, service):
        await service.get_events(days=7)
        await service.get_events(days=7)
        service._client.get_events.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_events_different_params_not_cached(self, service):
        await service.get_events(days=7)
        await service.get_events(days=14)
        assert service._client.get_events.await_count == 2

    @pytest.mark.asyncio
    async def test_events_different_from_days_not_cached(self, service):
        await service.get_events(days=14)
        await service.get_events(days=14, from_days=7)
        assert service._client.get_events.await_count == 2

    @pytest.mark.asyncio
    async def test_from_days_shifts_min_start(self, service):
        await service.get_events(days=56, from_days=7)
        call_kwargs = service._client.get_events.call_args
        min_start = call_kwargs.kwargs["min_start"]
        max_end = call_kwargs.kwargs["max_end"]
        diff = (max_end - min_start).days
        assert diff == 56  # days is the window size

    @pytest.mark.asyncio
    async def test_clear_cache(self, service):
        await service.get_groups()
        await service.resolve_family_members()
        service.clear_cache()
        assert service._cache == {}
        assert service._family_members is None
        assert service._group_map is None


# --- SpondService family resolution ---


class TestFamilyResolution:
    @pytest.mark.asyncio
    async def test_resolves_oliver_in_every_group(self, service):
        # "Oliver Nordmann" in one group, "Oliver" in another, with separate member IDs.
        family = await service.resolve_family_members()
        assert family["MEMBER_OLIVER"] == "Oliver"
        assert family["MEMBER_OLIVER_SKOLE"] == "Oliver"

    @pytest.mark.asyncio
    async def test_resolves_emma(self, service):
        family = await service.resolve_family_members()
        assert "MEMBER_EMMA" in family
        assert family["MEMBER_EMMA"] == "Emma"

    @pytest.mark.asyncio
    async def test_only_own_kids(self, service):
        family = await service.resolve_family_members()
        assert set(family) == {"MEMBER_OLIVER", "MEMBER_OLIVER_SKOLE", "MEMBER_EMMA"}

    @pytest.mark.asyncio
    async def test_kids_config_limits_kids(self, service_only_emma):
        family = await service_only_emma.resolve_family_members()
        assert family == {"MEMBER_EMMA": "Emma"}

    @pytest.mark.asyncio
    async def test_old_kids_config_format(self, mock_spond_client):
        from server import SpondService

        service = SpondService(mock_spond_client, kids_config=[{"name": "Oliver Nordmann", "groups": ["x"]}])
        assert set((await service.resolve_family_members()).values()) == {"Oliver"}

    @pytest.mark.asyncio
    async def test_family_cached(self, service):
        await service.resolve_family_members()
        await service.resolve_family_members()
        service._client.get_groups.assert_awaited_once()
        service._client.get_profile.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_kid_member_ids(self, service):
        assert await service.kid_member_ids("Oliver") == {"MEMBER_OLIVER", "MEMBER_OLIVER_SKOLE"}

    @pytest.mark.asyncio
    async def test_kid_member_ids_case_and_full_name(self, service):
        assert await service.kid_member_ids("oliver nordmann") == {"MEMBER_OLIVER", "MEMBER_OLIVER_SKOLE"}

    @pytest.mark.asyncio
    async def test_kid_member_ids_unknown(self, service):
        assert await service.kid_member_ids("Ukjent") == set()

    @pytest.mark.asyncio
    async def test_kid_names(self, service):
        assert await service.kid_names() == ["Emma", "Oliver"]


# --- SpondService group matching ---


class TestGroupMatching:
    @pytest.mark.asyncio
    async def test_find_group_id_exact(self, service):
        groups = await service.get_groups()
        gid = service.find_group_id("Fjordvik FK G2013", groups)
        assert gid == "GROUP_FJORDVIK"

    @pytest.mark.asyncio
    async def test_find_group_id_partial(self, service):
        groups = await service.get_groups()
        gid = service.find_group_id("Solvik", groups)
        assert gid == "GROUP_SOLVIK"

    @pytest.mark.asyncio
    async def test_find_group_id_no_match(self, service):
        groups = await service.get_groups()
        gid = service.find_group_id("Nonexistent", groups)
        assert gid is None


# --- Tool handlers via handle_tool_call ---


class TestListGroups:
    @pytest.mark.asyncio
    async def test_lists_all_groups(self, service):
        result = await handle_tool_call(service, "list_groups", {})
        assert "3 stk" in result
        assert "Fjordvik FK G2013" in result
        assert "Solvik IL 2017" in result
        assert "Nordvik skole kull 2014" in result

    @pytest.mark.asyncio
    async def test_member_counts(self, service):
        result = await handle_tool_call(service, "list_groups", {})
        assert "4 medlemmer" in result  # Fjordvik
        assert "2 medlemmer" in result  # Solvik
        assert "1 medlemmer" in result  # Nordvik

    @pytest.mark.asyncio
    async def test_shows_kids_per_group(self, service):
        result = await handle_tool_call(service, "list_groups", {})
        assert "Fjordvik FK G2013 (4 medlemmer) — dine barn: Oliver" in result
        assert "Solvik IL 2017 (2 medlemmer) — dine barn: Emma" in result


class TestGetUpcomingEvents:
    @pytest.mark.asyncio
    async def test_all_events(self, service):
        result = await handle_tool_call(service, "get_upcoming_events", {"days": 7})
        assert "4 stk" in result
        assert "Trening" in result
        assert "Seriekamp" in result

    @pytest.mark.asyncio
    async def test_filter_by_kid(self, service):
        result = await handle_tool_call(service, "get_upcoming_events", {"kid_name": "Oliver"})
        assert "for Oliver (3 stk)" in result
        assert "Oliver: bekreftet" in result  # Trening
        assert "Oliver: ikke svart" in result  # Seriekamp
        assert "Oliver: venteliste" in result  # Foreldremøte, other group and member ID
        assert "Nordvik minibane" not in result  # Emma's event

    @pytest.mark.asyncio
    async def test_each_event_shows_which_kids(self, service):
        result = await handle_tool_call(service, "get_upcoming_events", {})
        assert "Svar: Emma: bekreftet" in result
        assert "Svar: Oliver: ikke svart" in result

    @pytest.mark.asyncio
    async def test_filter_by_group(self, service):
        result = await handle_tool_call(service, "get_upcoming_events", {"group_name": "Solvik"})
        assert "Nordvik minibane" in result

    @pytest.mark.asyncio
    async def test_unknown_kid(self, service):
        result = await handle_tool_call(service, "get_upcoming_events", {"kid_name": "Ukjent"})
        assert "Ukjent barn: Ukjent (kjente barn: Emma, Oliver)" in result

    @pytest.mark.asyncio
    async def test_unknown_group(self, service):
        result = await handle_tool_call(service, "get_upcoming_events", {"group_name": "Nonexistent"})
        assert "Fant ingen gruppe" in result

    @pytest.mark.asyncio
    async def test_includes_rsvp(self, service):
        result = await handle_tool_call(service, "get_upcoming_events", {"days": 7})
        assert "bekreftet" in result or "ikke svart" in result

    @pytest.mark.asyncio
    async def test_default_days(self, service):
        result = await handle_tool_call(service, "get_upcoming_events", {})
        assert "7 dager" in result


class TestGetEventDetails:
    @pytest.mark.asyncio
    async def test_returns_details(self, service):
        result = await handle_tool_call(service, "get_event_details", {"event_id": "EVT_KAMP_1"})
        assert "Seriekamp" in result
        assert "Havnes" in result
        assert "59.8765" in result

    @pytest.mark.asyncio
    async def test_missing_event_id(self, service):
        result = await handle_tool_call(service, "get_event_details", {})
        assert "påkrevd" in result

    @pytest.mark.asyncio
    async def test_includes_attendance_stats(self, service):
        result = await handle_tool_call(service, "get_event_details", {"event_id": "EVT_KAMP_1"})
        assert "Påmelding:" in result


class TestGetAttendance:
    @pytest.mark.asyncio
    async def test_shows_unanswered(self, service):
        result = await handle_tool_call(service, "get_attendance", {"kid_name": "Oliver"})
        assert "Seriekamp" in result
        assert "mangler svar" in result
        assert "Oliver" in result

    @pytest.mark.asyncio
    async def test_all_answered(self, service):
        result = await handle_tool_call(service, "get_attendance", {"kid_name": "Emma"})
        assert "besvart" in result

    @pytest.mark.asyncio
    async def test_unknown_kid(self, service):
        result = await handle_tool_call(service, "get_attendance", {"kid_name": "Ukjent"})
        assert "Ukjent barn" in result


class TestRespondToEvent:
    @pytest.mark.asyncio
    async def test_accept(self, service):
        result = await handle_tool_call(
            service,
            "respond_to_event",
            {"event_id": "EVT_KAMP_1", "kid_name": "Oliver", "accept": True},
        )
        assert "akseptert" in result
        assert "Oliver" in result
        service._client.change_response.assert_awaited_once_with("EVT_KAMP_1", "MEMBER_OLIVER", {"accepted": "true"})

    @pytest.mark.asyncio
    async def test_uses_member_id_of_events_group(self, service):
        service._client.change_response.return_value = {"acceptedIds": ["MEMBER_OLIVER_SKOLE"]}
        result = await handle_tool_call(
            service,
            "respond_to_event",
            {"event_id": "EVT_SKOLE_1", "kid_name": "Oliver", "accept": True},
        )
        assert "akseptert" in result
        service._client.change_response.assert_awaited_once_with(
            "EVT_SKOLE_1", "MEMBER_OLIVER_SKOLE", {"accepted": "true"}
        )

    @pytest.mark.asyncio
    async def test_kid_not_invited(self, service):
        result = await handle_tool_call(
            service,
            "respond_to_event",
            {"event_id": "EVT_KAMP_1", "kid_name": "Emma", "accept": True},
        )
        assert "ikke invitert" in result
        service._client.change_response.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_decline_with_message(self, service):
        service._client.change_response.return_value = {"acceptedIds": [], "declinedIds": ["MEMBER_OLIVER"]}
        result = await handle_tool_call(
            service,
            "respond_to_event",
            {
                "event_id": "EVT_KAMP_1",
                "kid_name": "Oliver",
                "accept": False,
                "decline_message": "Syk",
            },
        )
        assert "avslått" in result
        service._client.change_response.assert_awaited_once_with(
            "EVT_KAMP_1", "MEMBER_OLIVER", {"accepted": "false", "declineMessage": "Syk"}
        )

    @pytest.mark.asyncio
    async def test_unknown_kid(self, service):
        result = await handle_tool_call(
            service,
            "respond_to_event",
            {"event_id": "EVT_KAMP_1", "kid_name": "Ukjent", "accept": True},
        )
        assert "Fant ikke" in result

    @pytest.mark.asyncio
    async def test_missing_params(self, service):
        result = await handle_tool_call(service, "respond_to_event", {})
        assert "påkrevd" in result

    @pytest.mark.asyncio
    async def test_api_error(self, service):
        service._client.change_response.return_value = {"error": "Unauthorized"}
        result = await handle_tool_call(
            service,
            "respond_to_event",
            {"event_id": "EVT_KAMP_1", "kid_name": "Oliver", "accept": True},
        )
        assert "feil" in result.lower()

    @pytest.mark.asyncio
    async def test_response_not_confirmed(self, service):
        service._client.change_response.return_value = {"acceptedIds": [], "declinedIds": []}
        result = await handle_tool_call(
            service,
            "respond_to_event",
            {"event_id": "EVT_KAMP_1", "kid_name": "Oliver", "accept": True},
        )
        assert "ikke bekrefte" in result.lower() or "sjekk" in result.lower()

    @pytest.mark.asyncio
    async def test_decline_not_confirmed(self, service):
        """Phantom decline: API returns empty declinedIds — must NOT claim success."""
        service._client.change_response.return_value = {"acceptedIds": [], "declinedIds": []}
        result = await handle_tool_call(
            service,
            "respond_to_event",
            {"event_id": "EVT_KAMP_1", "kid_name": "Oliver", "accept": False},
        )
        assert "avslått" not in result.lower() or "ikke bekrefte" in result.lower()
        assert "sjekk" in result.lower()

    @pytest.mark.asyncio
    async def test_decline_without_message(self, service):
        """Decline without decline_message should still verify via declinedIds."""
        service._client.change_response.return_value = {"acceptedIds": [], "declinedIds": ["MEMBER_OLIVER"]}
        result = await handle_tool_call(
            service,
            "respond_to_event",
            {"event_id": "EVT_KAMP_1", "kid_name": "Oliver", "accept": False},
        )
        assert "avslått" in result.lower()
        assert "sjekk" not in result.lower()


class TestSearchEvents:
    @pytest.mark.asyncio
    async def test_search_by_heading(self, service):
        result = await handle_tool_call(service, "search_events", {"query": "kamp"})
        assert "Seriekamp" in result
        assert "1 treff" in result

    @pytest.mark.asyncio
    async def test_search_by_description(self, service):
        result = await handle_tool_call(service, "search_events", {"query": "drikke"})
        assert "Trening" in result

    @pytest.mark.asyncio
    async def test_search_no_results(self, service):
        result = await handle_tool_call(service, "search_events", {"query": "dugnad"})
        assert "Ingen aktiviteter" in result

    @pytest.mark.asyncio
    async def test_case_insensitive_search(self, service):
        result = await handle_tool_call(service, "search_events", {"query": "KAMP"})
        assert "Seriekamp" in result

    @pytest.mark.asyncio
    async def test_missing_query(self, service):
        result = await handle_tool_call(service, "search_events", {})
        assert "påkrevd" in result


class TestUnknownTool:
    @pytest.mark.asyncio
    async def test_unknown_tool(self, service):
        result = await handle_tool_call(service, "nonexistent", {})
        assert "Ukjent verktøy" in result


# --- Posts ---


class TestFormatPostSummary:
    def test_basic_post(self):
        post = MOCK_POSTS[0]
        group_map = {"GROUP_FJORDVIK": "Fjordvik FK G2013"}
        result = format_post_summary(post, group_map, {"PROFILE_COACH": "Trener Hansen"})
        assert "Trener" in result
        assert "Drikkeflasker" in result
        assert "Fjordvik FK G2013" in result
        assert "drikkebokser" in result
        assert "1 kommentar" in result

    def test_post_without_comments(self):
        post = MOCK_POSTS[1]
        result = format_post_summary(post, {}, {"PROFILE_COACH": "Trener Hansen"})
        assert "Trener" in result
        assert "innendørs" in result
        assert "kommentar" not in result

    def test_post_with_multiple_comments(self):
        post = MOCK_POSTS[2]
        result = format_post_summary(post, {})
        assert "2 kommentarer" in result

    def test_long_body_truncated(self):
        post = {**MOCK_POSTS[0], "body": "x" * 400}
        result = format_post_summary(post, {})
        assert len([line for line in result.split("\n") if "x" in line][0]) <= 240

    def test_no_maps(self):
        result = format_post_summary(MOCK_POSTS[0], None)
        assert "Ukjent" in result
        assert "[id: POST_1]" in result


class TestGetPosts:
    @pytest.mark.asyncio
    async def test_all_posts(self, service):
        result = await handle_tool_call(service, "get_posts", {"since_days": 36500})
        assert "Innlegg (3 stk)" in result
        assert "drikkebokser" in result
        assert "innendørs" in result
        assert "Velkommen" in result

    @pytest.mark.asyncio
    async def test_filter_by_group(self, service):
        result = await handle_tool_call(service, "get_posts", {"group_name": "Fjordvik", "since_days": 36500})
        assert "drikkebokser" in result
        assert "Velkommen" not in result

    @pytest.mark.asyncio
    async def test_unknown_group_posts(self, service):
        result = await handle_tool_call(service, "get_posts", {"group_name": "Finnesikke"})
        assert "Fant ingen gruppe" in result

    @pytest.mark.asyncio
    async def test_max_posts(self, service):
        result = await handle_tool_call(service, "get_posts", {"max_posts": 1, "since_days": 36500})
        assert "Innlegg (1 stk)" in result

    @pytest.mark.asyncio
    async def test_posts_cached(self, service):
        await service.get_posts()
        await service.get_posts()
        assert service._client.get_posts.await_count == 1

    @pytest.mark.asyncio
    async def test_posts_include_group_name(self, service):
        result = await handle_tool_call(service, "get_posts", {"since_days": 36500})
        assert "Fjordvik FK G2013" in result

    @pytest.mark.asyncio
    async def test_since_days_default_drops_old(self, service):
        assert "Ingen innlegg siste 14 dager" in await handle_tool_call(service, "get_posts", {})

    @pytest.mark.asyncio
    async def test_since_days_keeps_recent(self, service):
        fresh = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        service._client.get_posts.side_effect = None
        service._client.get_posts.return_value = [{**MOCK_POSTS[0], "timestamp": fresh}, MOCK_POSTS[1]]
        result = await handle_tool_call(service, "get_posts", {})
        assert "Innlegg (1 stk)" in result


# --- Other people's data ---

ALL_TOOL_CALLS = [
    ("list_groups", {}),
    ("get_upcoming_events", {}),
    ("get_upcoming_events", {"kid_name": "Oliver"}),
    ("get_upcoming_events", {"group_name": "Fjordvik"}),
    ("get_event_details", {"event_id": "EVT_TRENING_1"}),
    ("get_event_details", {"event_id": "EVT_KAMP_1"}),
    ("get_attendance", {}),
    ("search_events", {"query": "trening"}),
    ("get_posts", {}),
    ("get_chats", {}),
    ("get_chat_messages", {"chat_id": "CHAT_DM"}),
    ("respond_to_event", {"event_id": "EVT_KAMP_1", "kid_name": "Oliver", "accept": True}),
]
CONTACT_DATA = ["@example.com", "+479"]


class TestOtherPeoplesData:
    @pytest.mark.asyncio
    async def test_no_contact_data_in_tool_answers(self, service):
        for name, args in ALL_TOOL_CALLS:
            result = await handle_tool_call(service, name, args)
            for needle in CONTACT_DATA:
                assert needle not in result, (name, needle)

    @pytest.mark.asyncio
    async def test_counts_survive_slimming(self, service):
        result = await handle_tool_call(service, "get_event_details", {"event_id": "EVT_TRENING_1"})
        assert "1 ja, 0 nei, 2 ikke svart (av 3)" in result

    @pytest.mark.asyncio
    async def test_library_copies_dropped(self, service):
        client = service._client
        for attr in ("profile", "groups", "events", "posts", "messages"):
            setattr(client, attr, ["raw"])
        for name, args in ALL_TOOL_CALLS[:-1]:
            await handle_tool_call(service, name, args)
        for attr in ("profile", "groups", "events", "posts", "messages"):
            assert getattr(client, attr) is None, attr

    @pytest.mark.asyncio
    async def test_logs_have_no_kid_names_or_api_answers(self, service, caplog):
        caplog.set_level(logging.DEBUG)
        service._client.change_response.return_value = {"acceptedIds": [], "unansweredIds": ["MEMBER_NOAH"]}
        await handle_tool_call(
            service, "respond_to_event", {"event_id": "EVT_KAMP_1", "kid_name": "Oliver", "accept": True}
        )
        service._client.change_response.side_effect = RuntimeError("boom")
        await handle_tool_call(
            service, "respond_to_event", {"event_id": "EVT_KAMP_1", "kid_name": "Oliver", "accept": True}
        )
        assert caplog.records
        for needle in ["Oliver", "MEMBER_", "boom"]:
            assert needle not in caplog.text, needle


# --- Participants ---


class TestEventParticipants:
    @pytest.mark.asyncio
    async def test_full_names_per_response(self, service):
        result = await handle_tool_call(service, "get_event_participants", {"event_id": "EVT_TRENING_1"})
        assert result.startswith("Trening — mandag 23.02")
        assert "Kommer (1):\n  Oliver Nordmann" in result
        assert "Kommer ikke (0):" in result
        assert "Ikke svart (2):\n  Noah Hansen\n  Trener Hansen" in result

    @pytest.mark.asyncio
    async def test_no_contact_data(self, service):
        result = await handle_tool_call(service, "get_event_participants", {"event_id": "EVT_TRENING_1"})
        for needle in ["@example.com", "+479", "Kari", "GUARDIAN_", "MEMBER_"]:
            assert needle not in result, needle

    @pytest.mark.asyncio
    async def test_names_not_cached(self, service):
        await handle_tool_call(service, "get_event_participants", {"event_id": "EVT_TRENING_1"})
        cached = repr(service._cache)
        assert "Noah" not in cached and "Hansen" not in cached
        assert service._client.events is None

    @pytest.mark.asyncio
    async def test_hidden_participants(self, service):
        hidden = {**MOCK_EVENTS_FJORDVIK[0], "participantsHidden": True}
        service._client.get_event.side_effect = None
        service._client.get_event.return_value = hidden
        result = await handle_tool_call(service, "get_event_participants", {"event_id": "EVT_TRENING_1"})
        assert "skjult" in result
        assert "Oliver" not in result

    @pytest.mark.asyncio
    async def test_unknown_member_id(self, service):
        # Members missing from the event's group (e.g. recipients without members) still count.
        result = await handle_tool_call(service, "get_event_participants", {"event_id": "EVT_SKOLE_1"})
        assert "Venteliste (1):\n  (ukjent)" in result

    @pytest.mark.asyncio
    async def test_missing_event_id(self, service):
        assert "påkrevd" in await handle_tool_call(service, "get_event_participants", {})

    def test_full_name_not_doubled(self):
        from server import full_name

        assert full_name({"firstName": "Astrid Olsen", "lastName": "Olsen"}) == "Astrid Olsen"
        assert full_name({"firstName": "Arvid", "lastName": "Olsen"}) == "Arvid Olsen"
        assert full_name({"firstName": "Arvid"}) == "Arvid"


class TestPostComments:
    async def test_threaded_comments(self, service):
        result = await handle_tool_call(service, "get_post_comments", {"post_id": "POST_3"})
        assert "Hurra!" in result
        assert "↳" in result and "Trener Hansen: Gleder oss!" in result

    async def test_no_comments(self, service):
        result = await handle_tool_call(service, "get_post_comments", {"post_id": "POST_2"})
        assert "Ingen kommentarer" in result

    async def test_unknown_post(self, service):
        result = await handle_tool_call(service, "get_post_comments", {"post_id": "NOPE"})
        assert "Fant ikke innlegget" in result

    async def test_missing_id(self, service):
        assert "påkrevd" in await handle_tool_call(service, "get_post_comments", {})


class TestChats:
    async def test_chat_list(self, service):
        result = await handle_tool_call(service, "get_chats", {})
        assert "Trener Hansen, Ola Nordmann (privat" in result
        assert "ulest" in result
        assert "Trener Hansen: Kan du kjøre?" in result
        assert "Foreldre G2013 (gruppe" in result

    async def test_messages_oldest_first(self, service):
        result = await handle_tool_call(service, "get_chat_messages", {"chat_id": "CHAT_DM"})
        assert result.index("Hei!") < result.index("Kan du kjøre?")
        assert "Ola Nordmann: Hei!" in result

    async def test_limit_capped(self, service):
        await handle_tool_call(service, "get_chat_messages", {"chat_id": "CHAT_DM", "limit": 500})
        assert service._api_get.await_args.args[2] == {"max": "10"}

    async def test_limit_keeps_newest(self, service):
        result = await handle_tool_call(service, "get_chat_messages", {"chat_id": "CHAT_DM", "limit": 1})
        assert "Kan du kjøre?" in result and "Hei!" not in result

    async def test_api_error_propagates(self, service):
        with pytest.raises(RuntimeError, match="404"):
            await handle_tool_call(service, "get_chat_messages", {"chat_id": "NOPE"})


class TestUpdates:
    def test_labels_seen_in_spond(self):
        acts = [{"type": t, "timestamp": "2026-11-19T19:17:00Z"} for t in ("accept_spond", "task_taken")]
        lines = [server.format_activity(a, {}, {}) for a in acts]
        assert "svarte ja" in lines[0] and "tok en oppgave" in lines[1]

    async def test_skips_reactions_and_old(self, service):
        result = await handle_tool_call(service, "get_updates", {})
        assert "nytt innlegg i Fjordvik FK G2013 av Trener Hansen [post_id: POST_1]" in result
        assert "ny aktivitet i Solvik IL 2017 av Ola Nordmann [event_id: EVENT_1]" in result
        assert "reaction" not in result
        assert "CHAT_DM" not in result

    async def test_dedupes_same_kind_target_actor(self, service):
        result = await handle_tool_call(service, "get_updates", {})
        assert result.count("[post_id: POST_1]") == 1
        assert "[post_id: POST_1] (×2)" in result
        assert "(2 stk" in result

    async def test_since_hours(self, service):
        result = await handle_tool_call(service, "get_updates", {"since_hours": 200})
        assert "nevnt i chat" in result

    async def test_group_filter(self, service):
        result = await handle_tool_call(service, "get_updates", {"group_name": "Solvik"})
        assert "EVENT_1" in result and "POST_1" not in result

    async def test_nothing_new(self, service):
        result = await handle_tool_call(service, "get_updates", {"since_hours": 0})
        assert "Ingen nye hendelser" in result


# --- Tool definitions ---


class TestToolDefinitions:
    def test_all_tools_have_names(self):
        for tool in TOOLS:
            assert "name" in tool
            assert tool["name"]

    def test_all_tools_have_descriptions(self):
        for tool in TOOLS:
            assert "description" in tool
            assert tool["description"]

    def test_all_tools_have_schemas(self):
        for tool in TOOLS:
            assert "inputSchema" in tool
            assert tool["inputSchema"]["type"] == "object"

    def test_required_params_listed(self):
        event_detail = next(t for t in TOOLS if t["name"] == "get_event_details")
        assert "event_id" in event_detail["inputSchema"]["required"]

        respond = next(t for t in TOOLS if t["name"] == "respond_to_event")
        assert "event_id" in respond["inputSchema"]["required"]
        assert "kid_name" in respond["inputSchema"]["required"]
        assert "accept" in respond["inputSchema"]["required"]

    def test_expected_tool_count(self):
        assert len(TOOLS) == 13

    def test_tool_names(self):
        names = {t["name"] for t in TOOLS}
        assert names == {
            "list_groups",
            "get_upcoming_events",
            "get_event_details",
            "get_event_participants",
            "get_attendance",
            "respond_to_event",
            "search_events",
            "get_posts",
            "get_chats",
            "get_chat_messages",
            "get_post_comments",
            "get_updates",
            "get_attachment",
        }


# --- Service lifecycle ---


class TestServiceLifecycle:
    @pytest.mark.asyncio
    async def test_close(self, service):
        await service.close()
        service._client.clientsession.close.assert_awaited_once()


# --- HTTP app: auth, health and Streamable HTTP ---

INIT = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "test", "version": "1"}},
}
MCP_HEADERS = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
AUTH = {"Authorization": "Bearer test-secret-token"}


class TestBearerAuth:
    @pytest.fixture
    def client(self, make_client):
        with make_client("test-secret-token") as c:
            yield c

    def test_health_no_auth_required(self, client):
        resp = client.get("/health")
        assert resp.status_code == 200
        assert resp.text == "ok"

    def test_healthz_no_auth_required(self, client):
        resp = client.get("/healthz")
        assert resp.status_code == 200
        assert resp.text == "ok"

    def test_healthz_check_requires_auth(self, client):
        assert client.get("/healthz?check=1").status_code == 401

    def test_mcp_rejected_without_token(self, client):
        resp = client.post("/mcp", json=INIT, headers=MCP_HEADERS)
        assert resp.status_code == 401
        assert resp.text == "unauthorized"

    def test_mcp_rejected_with_wrong_token(self, client):
        resp = client.post("/mcp", json=INIT, headers={**MCP_HEADERS, "Authorization": "Bearer wrong-token"})
        assert resp.status_code == 401

    def test_mcp_rejected_with_malformed_header(self, client):
        resp = client.post("/mcp", json=INIT, headers={**MCP_HEADERS, "Authorization": "Basic dXNlcjpwYXNz"})
        assert resp.status_code == 401

    def test_initialize_with_valid_token(self, client):
        resp = client.post("/mcp", json=INIT, headers={**MCP_HEADERS, **AUTH})
        assert resp.status_code == 200
        assert resp.json()["result"]["serverInfo"]["name"] == "spond"

    def test_tools_list_without_session(self, client):
        # Stateless: a request needs no session from an earlier initialize.
        body = {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}
        resp = client.post("/mcp", json=body, headers={**MCP_HEADERS, **AUTH})
        assert resp.status_code == 200
        names = {t["name"] for t in resp.json()["result"]["tools"]}
        assert "get_upcoming_events" in names

    def test_old_sse_endpoint_is_gone(self, client):
        assert client.get("/sse", headers=AUTH).status_code == 404


class TestBearerAuthDisabled:
    """When MCP_AUTH_TOKEN is empty, all requests pass through."""

    @pytest.fixture
    def client(self, make_client):
        with make_client("") as c:
            yield c

    def test_mcp_allowed_without_token(self, client):
        resp = client.post("/mcp", json=INIT, headers=MCP_HEADERS)
        assert resp.status_code == 200

    def test_health_still_works(self, client):
        resp = client.get("/health")
        assert resp.status_code == 200


class TestReadOnly:
    @pytest.fixture
    def client(self, make_client):
        with make_client("", {"MCP_READ_ONLY": "true"}) as c:
            yield c

    def _call(self, client, body):
        return client.post("/mcp", json=body, headers=MCP_HEADERS).json()["result"]

    def test_write_tools_hidden(self, client):
        tools = self._call(client, {"jsonrpc": "2.0", "id": 1, "method": "tools/list"})["tools"]
        names = {t["name"] for t in tools}
        assert "respond_to_event" not in names
        assert "get_upcoming_events" in names

    def test_write_tools_refused(self, client, monkeypatch):
        called = []
        monkeypatch.setattr("main.handle_tool_call", lambda *a: called.append(a))
        body = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "respond_to_event", "arguments": {"event_id": "E", "kid_name": "K", "accept": True}},
        }
        result = self._call(client, body)
        assert "MCP_READ_ONLY" in result["content"][0]["text"]
        assert called == []

    @pytest.mark.parametrize("value,expected", [("", False), ("false", False), ("true", True), ("1", True)])
    def test_parse_bool(self, value, expected):
        from settings import parse_bool

        assert parse_bool("X", value) is expected

    def test_parse_bool_rejects_garbage(self):
        from settings import parse_bool

        with pytest.raises(ValueError, match="must be a boolean"):
            parse_bool("MCP_READ_ONLY", "kanskje")


CREDENTIALS = {"SPOND_USERNAME": "user@example.com", "SPOND_PASSWORD": "synthetic", "DATA_DIR": ""}


class TestHealthCheck:
    @pytest.fixture
    def client(self, make_client):
        with make_client("") as c:
            yield c

    def test_missing_credentials(self, client):
        resp = client.get("/healthz?check=1")
        assert resp.status_code == 503
        assert resp.json()["ok"] is False

    def test_login_ok(self, client, monkeypatch, service):
        monkeypatch.setattr("main.settings", Settings(CREDENTIALS))
        monkeypatch.setattr("main.service", service)
        resp = client.get("/healthz?check=1")
        assert resp.status_code == 200
        assert resp.json()["checks"][0] == {"name": "Login", "ok": True, "detail": "logged in, 3 groups"}

    def test_login_failure_hides_details(self, client, monkeypatch, service):
        monkeypatch.setattr("main.settings", Settings(CREDENTIALS))
        service._client.get_groups.side_effect = RuntimeError("Login failed. Response received: secret")
        monkeypatch.setattr("main.service", service)
        resp = client.get("/healthz?check=1")
        assert resp.status_code == 503
        assert "secret" not in resp.text

    def test_failed_login_starts_a_new_service(self, client, monkeypatch, service):
        import main

        monkeypatch.setattr("main.settings", Settings(CREDENTIALS))
        service._client.get_profile.side_effect = AuthenticationError("Login failed. Response received: secret")
        monkeypatch.setattr("main.service", service)
        assert client.get("/healthz?check=1").status_code == 503
        assert main.service is None
        service._client.clientsession.close.assert_awaited()


class TestToolLoginFailure:
    @pytest.mark.asyncio
    async def test_failed_login_starts_a_new_service(self, monkeypatch, service):
        import main

        service._client.get_profile.side_effect = AuthenticationError("Login failed. Response received: secret")
        monkeypatch.setattr("main.service", service)
        result = await main.call_tool("list_groups", {})
        assert "secret" not in result[0].text
        assert main.service is None


# --- Expired Spond session ---


class TestExpiredSession:
    @pytest.mark.asyncio
    async def test_error_body_logs_in_again(self, service):
        service._client.token = "expired"
        service._client.get_groups = AsyncMock(side_effect=[{"message": "Not authenticated"}, MOCK_GROUPS])
        groups = await service.get_groups()
        assert [g["id"] for g in groups] == [g["id"] for g in MOCK_GROUPS]
        assert service._client.token is None
        assert service._client.get_groups.await_count == 2

    @pytest.mark.asyncio
    async def test_not_logged_in_profile_logs_in_again(self, service):
        service._client.get_profile = AsyncMock(
            side_effect=[{"message": "User is not logged in.", "errorKey": "notLoggedIn"}, MOCK_PROFILE]
        )
        assert await service.get_profile_id() == MOCK_PROFILE["id"]

    @pytest.mark.asyncio
    async def test_401_error_logs_in_again(self, service):
        service._client.get_posts = AsyncMock(
            side_effect=[ValueError('Request failed with status 401: {"message":"Not authenticated"}'), []]
        )
        assert await service._call("get_posts", group_id="G") == []
        assert service._client.get_posts.await_count == 2

    @pytest.mark.asyncio
    async def test_other_errors_are_not_retried(self, service):
        service._client.get_posts = AsyncMock(side_effect=ValueError("Request failed with status 500: oops"))
        with pytest.raises(ValueError, match="status 500"):
            await service._call("get_posts", group_id="G")
        service._client.get_posts.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_gives_up_after_one_new_login(self, service):
        service._client.get_groups = AsyncMock(return_value={"message": "Not authenticated"})
        with pytest.raises(SpondSessionError):
            await service._call("get_groups")
        assert service._client.get_groups.await_count == 2

    @pytest.mark.asyncio
    async def test_api_get_401_logs_in_again(self, mock_spond_client):
        class Response:
            def __init__(self, status):
                self.status = status

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

            async def json(self):
                return [{"id": "A1"}]

        statuses = iter([401, 200])
        client = mock_spond_client
        client.token, client._auth, client._chat_url = "expired", "chat-auth", "https://chat.example"
        client.api_url = "https://api.example/"
        client.auth_headers = {}
        client.login = AsyncMock(side_effect=lambda: setattr(client, "token", "fresh"))
        client._login_chat = AsyncMock(side_effect=lambda: setattr(client, "_auth", "fresh-chat"))
        client.clientsession = type("S", (), {"get": lambda self, *a, **k: Response(next(statuses))})()
        service = SpondService(client=client)
        assert await service._api_get("chat messages", "chats/C/messages", chat=True) == [{"id": "A1"}]
        client.login.assert_awaited_once()
        client._login_chat.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_normal_dict_results_pass_through(self, service):
        result = {"acceptedIds": ["MEMBER_OLIVER"], "declinedIds": []}
        service._client.change_response = AsyncMock(return_value=result)
        assert await service._call("change_response", "E", "M", {}) == result
        service._client.change_response.assert_awaited_once()


class TestPostBodyTruncation:
    LONG = "Husk " + "ord " * 100 + "SLUTT"

    def test_list_marks_truncated(self):
        out = format_post_summary({"id": "p", "body": self.LONG})
        assert "(avkortet, se get_post_comments)" in out
        assert "SLUTT" not in out

    def test_short_body_unmarked(self):
        assert "avkortet" not in format_post_summary({"id": "p", "body": "kort"})

    def test_full_body(self):
        out = format_post_summary({"id": "p", "body": self.LONG}, full=True)
        assert "SLUTT" in out
        assert "avkortet" not in out


class TestAttachments:
    PDF_URL = "https://spond.com/storage/upload/ABC/Terminliste.pdf"
    POST = {
        "id": "POST_M",
        "title": "Kampbilder",
        "timestamp": "2026-02-22T10:30:00.000Z",
        "media": [
            {"type": "IMAGE", "url": "https://spond.com/storage/upload/X/kamp.jpg", "width": 800, "height": 600},
            {"type": "VIDEO", "url": "https://spond.com/storage/upload/Y/maal.m3u8", "thumbnailUrl": "t"},
        ],
        "comments": [{"id": "C1", "text": "Se bilde", "image": {"url": "https://spond.com/storage/b/bilde.jpg"}}],
    }
    MSG = {
        "msgNum": 7,
        "user": "X",
        "text": "Terminliste",
        "clubMessage": {
            "clubImage": "https://spond.com/storage/logo.png",
            "attachments": [{"id": "A1", "title": "Terminliste.pdf", "type": 2, "media": PDF_URL}],
        },
        "images": [{"url": "https://spond.com/storage/c/foto.jpg", "width": 1, "height": 1}],
    }

    @pytest.fixture
    def att_service(self, service):
        service.get_post = AsyncMock(side_effect=lambda pid: self.POST if pid == "POST_M" else None)
        service.get_chat_messages = AsyncMock(return_value=[self.MSG])
        return service

    PDF = make_pdf([["Terminliste Fjordvik FK G2013"], ["Dato", "Bortelag"], ["01.03.2027", "Solvik IL"]])

    @pytest.fixture
    def docling(self):
        """How the fake docling-serve answers: a status code and the text it returns."""
        return {"status": 200, "text": "x" * 15010}

    @pytest.fixture
    def mock_http(self, monkeypatch, docling):
        calls = []

        def handler(request):
            calls.append(request)
            if request.url.path == "/v1/convert/file":
                return httpx.Response(docling["status"], json={"document": {"text_content": docling["text"]}})
            return httpx.Response(200, content=self.PDF)

        monkeypatch.setattr(server, "http_client", lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler)))
        return calls

    def test_formatting_lines(self):
        post = format_post_summary(self.POST)
        assert "📎 kamp.jpg [vedlegg: post:POST_M:0]" in post
        assert "📎 maal.m3u8 [vedlegg: post:POST_M:1]" in post
        lines = server.format_comment(self.POST["comments"][0], {}, post_id="POST_M")
        assert lines[1] == "  📎 bilde.jpg [vedlegg: comment:POST_M:C1:0]"
        msg = server.format_message_summary(self.MSG, {}, "CH")
        assert "  📎 Terminliste.pdf [vedlegg: chat:CH:7:0]" in msg
        assert "  📎 foto.jpg [vedlegg: chat:CH:7:1]" in msg
        assert "logo" not in msg
        assert "📎" not in server.format_message_summary({"text": "hei"}, {}, "CH")

    async def test_chat_pdf_converted_and_capped(self, att_service, mock_http, monkeypatch):
        att_service.docling_url = "https://docling.test"
        result = await handle_tool_call(att_service, "get_attachment", {"id": "chat:CH:7:0"})
        assert result.startswith("📎 Terminliste.pdf (PDF)")
        assert result.endswith("… (avkortet, 10 tegn til)")
        assert [c.url.host for c in mock_http] == ["spond.com", "docling.test"]

    async def test_pypdf_without_docling(self, att_service, mock_http):
        att_service.docling_url = ""
        result = await handle_tool_call(att_service, "get_attachment", {"id": "chat:CH:7:0"})
        assert result.startswith("📎 Terminliste.pdf (PDF)\n\nTerminliste Fjordvik FK G2013")
        assert "\nDato  Bortelag\n01.03.2027  Solvik IL" in result
        assert [c.url.host for c in mock_http] == ["spond.com"]

    @pytest.mark.parametrize("status", [500, 504])
    async def test_falls_back_to_pypdf_when_docling_fails(self, att_service, mock_http, docling, status):
        att_service.docling_url = "https://docling.test"
        docling["status"] = status
        result = await handle_tool_call(att_service, "get_attachment", {"id": "chat:CH:7:0"})
        assert "Solvik IL" in result
        assert [c.url.host for c in mock_http] == ["spond.com", "docling.test"]

    async def test_falls_back_when_docling_unreachable(self, att_service, monkeypatch):
        def handler(request):
            if request.url.host == "docling.test":
                raise httpx.ConnectError("refused")
            return httpx.Response(200, content=self.PDF)

        monkeypatch.setattr(server, "http_client", lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler)))
        att_service.docling_url = "https://docling.test"
        assert "Solvik IL" in await handle_tool_call(att_service, "get_attachment", {"id": "chat:CH:7:0"})

    async def test_scanned_pdf_hint(self, att_service, monkeypatch):
        att_service.docling_url = ""
        transport = httpx.MockTransport(lambda r: httpx.Response(200, content=make_pdf([])))
        monkeypatch.setattr(server, "http_client", lambda: httpx.AsyncClient(transport=transport))
        result = await handle_tool_call(att_service, "get_attachment", {"id": "chat:CH:7:0"})
        assert "trolig skannet" in result and "DOCLING_URL" in result
        assert f"Lenke: {self.PDF_URL}" in result

    async def test_broken_pdf(self, att_service, monkeypatch):
        transport = httpx.MockTransport(lambda r: httpx.Response(200, content=b"not a pdf"))
        monkeypatch.setattr(server, "http_client", lambda: httpx.AsyncClient(transport=transport))
        att_service.docling_url = ""
        result = await handle_tool_call(att_service, "get_attachment", {"id": "chat:CH:7:0"})
        assert "Klarte ikke å lese PDF-en" in result and f"Lenke: {self.PDF_URL}" in result

    async def test_images_and_video_link_only(self, att_service, mock_http):
        result = await handle_tool_call(att_service, "get_attachment", {"id": "comment:POST_M:C1:0"})
        assert result == "📎 bilde.jpg (bilde)\nLenke: https://spond.com/storage/b/bilde.jpg"
        assert "(video)" in await handle_tool_call(att_service, "get_attachment", {"id": "post:POST_M:1"})
        assert "(bilde)" in await handle_tool_call(att_service, "get_attachment", {"id": "chat:CH:7:1"})
        assert not mock_http

    @pytest.mark.parametrize(
        "url",
        [
            "https://evil.com/x.pdf",
            "http://spond.com/storage/x.pdf",
            "https://spond.com@evil/x.pdf",
            "https://evil/spond.com",
            "https://spond.com.evil/x.pdf",
            "https://spond.com:8443/x.pdf",
            "file:///etc/passwd",
        ],
    )
    async def test_fetch_denies_foreign_urls(self, url):
        calls = []
        transport = httpx.MockTransport(lambda r: calls.append(r) or httpx.Response(200, content=b"x"))
        async with httpx.AsyncClient(transport=transport) as http:
            with pytest.raises(server.AttachmentRejected):
                await server.fetch_attachment(http, url)
        assert not calls

    async def test_fetch_redirects(self):
        def handler(r):
            if r.url.path == "/storage/a.pdf":
                return httpx.Response(302, headers={"location": "/storage/ok.pdf"})
            if r.url.path == "/storage/b.pdf":
                return httpx.Response(302, headers={"location": "https://evil.com/c.pdf"})
            return httpx.Response(200, content=b"secret")

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            assert await server.fetch_attachment(http, "https://spond.com/storage/a.pdf") == b"secret"
            with pytest.raises(server.AttachmentRejected):
                await server.fetch_attachment(http, "https://spond.com/storage/b.pdf")

    async def test_fetch_size_cap_and_ok(self, monkeypatch):
        monkeypatch.setattr(server, "ATTACHMENT_MAX_BYTES", 10)
        body = {"/storage/big.pdf": b"x" * 11, "/storage/x.pdf": b"%PDF-1.4"}
        transport = httpx.MockTransport(lambda r: httpx.Response(200, content=body[r.url.path]))
        async with httpx.AsyncClient(transport=transport) as http:
            assert await server.fetch_attachment(http, "https://spond.com/storage/x.pdf") == b"%PDF-1.4"
            with pytest.raises(server.AttachmentRejected):
                await server.fetch_attachment(http, "https://spond.com/storage/big.pdf")

    async def test_foreign_pdf_link_not_fetched(self, att_service, mock_http, monkeypatch):
        att_service.docling_url = "https://docling.test"
        msg = {
            **self.MSG,
            "clubMessage": {"attachments": [{"title": "a.pdf", "type": 2, "media": "https://evil.com/a.pdf"}]},
        }
        att_service.get_chat_messages = AsyncMock(return_value=[msg])
        result = await handle_tool_call(att_service, "get_attachment", {"id": "chat:CH:7:0"})
        assert "Kan ikke lese filen" in result and "Lenke: https://evil.com/a.pdf" in result
        assert not mock_http

    async def test_bad_ids(self, att_service):
        assert "Ugyldig" in await handle_tool_call(att_service, "get_attachment", {"id": "foo"})
        assert "Fant ikke vedlegg" in await handle_tool_call(att_service, "get_attachment", {"id": "post:POST_M:5"})
        assert "påkrevd" in await handle_tool_call(att_service, "get_attachment", {})
