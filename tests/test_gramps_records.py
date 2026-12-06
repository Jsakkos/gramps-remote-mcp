"""Tests for RecordsMixin: events, places, sources, citations, notes, privacy,
media and tags on EXISTING objects.

Like the blog tests, these mock client._request directly rather than the requests
layer (HTTP/login plumbing is covered by test_gramps_client.py). Instead of a
call-ordered side_effect list, a small in-memory FakeGramps answers the handful of
REST shapes the mixin uses and keeps live object counts, so each test asserts on
the resulting tree state and on the count guard rather than on call order.
"""

import copy
import re
from unittest.mock import MagicMock

import pytest
import requests

from gramps_client import GrampsClient
from gramps_records import (
    RecordCountMismatchError,
    RecordNotFoundError,
    _event_date,
    _event_type,
)

RESOURCES = [
    "people",
    "families",
    "events",
    "places",
    "sources",
    "citations",
    "notes",
    "media",
    "tags",
]
PREFIX = {
    "people": "I",
    "families": "F",
    "events": "E",
    "places": "P",
    "sources": "S",
    "citations": "C",
    "notes": "N",
    "media": "O",
    "tags": "T",
}


class FakeGramps:
    """Just enough of the Gramps Web REST surface for the mixin."""

    def __init__(self):
        self.db = {r: {} for r in RESOURCES}
        self.calls = []
        self.fail_put = None  # resource name whose PUT should 500
        self.phantom = None  # resource name that gains an extra object on next POST

    # -- seeding -----------------------------------------------------------
    def seed(self, resource, gramps_id, **fields):
        handle = f"h_{gramps_id}"
        obj = {"handle": handle, "gramps_id": gramps_id, **fields}
        self.db[resource][handle] = obj
        return obj

    def counts(self):
        return {r: len(objs) for r, objs in self.db.items()}

    def by_id(self, resource, gramps_id):
        for obj in self.db[resource].values():
            if obj.get("gramps_id") == gramps_id:
                return obj
        return None

    # -- dispatch ----------------------------------------------------------
    def __call__(self, method, path, json_body=None):
        self.calls.append((method, path, copy.deepcopy(json_body)))
        if path == "/api/metadata/":
            return {"object_counts": self.counts()}
        m = re.match(r"^/api/(\w+)/(\??.*)$", path)
        resource, rest = m.group(1), m.group(2)
        if method == "GET" and (rest == "" or rest.startswith("?")):
            query = dict(p.split("=", 1) for p in rest[1:].split("&") if "=" in p)
            objs = list(self.db[resource].values())
            if "gramps_id" in query:
                objs = [o for o in objs if o.get("gramps_id") == query["gramps_id"]]
                if not objs:
                    resp = MagicMock(status_code=404)
                    raise requests.HTTPError("404", response=resp)
            out = copy.deepcopy(objs)
            if query.get("extend"):
                for o in out:
                    self._extend(o)
            return out
        if method == "POST" and rest == "":
            return [self._add(resource, json_body)]
        handle = rest
        if method == "GET":
            return copy.deepcopy(self.db[resource][handle])
        if method == "PUT":
            if self.fail_put == resource:
                resp = MagicMock(status_code=500)
                raise requests.HTTPError("500", response=resp)
            assert "extended" not in json_body, "PUT must not send the read-only 'extended' key"
            self.db[resource][handle] = copy.deepcopy(json_body)
            return [{"type": "update", "_class": json_body.get("_class")}]
        if method == "DELETE":
            del self.db[resource][handle]
            return None
        raise AssertionError(f"unhandled {method} {path}")

    def _add(self, resource, obj):
        n = len(self.db[resource]) + 1
        gramps_id = f"{PREFIX[resource]}9{n:03d}"
        handle = f"new_{resource}_{n}"
        new = {**copy.deepcopy(obj), "handle": handle, "gramps_id": gramps_id}
        self.db[resource][handle] = new
        if self.phantom == resource:
            self.phantom = None
            self.db[resource]["phantom"] = {"handle": "phantom", "gramps_id": "X"}
        return {"type": "add", "_class": obj["_class"], "handle": handle, "new": new}

    def _extend(self, obj):
        ext = {}
        if "event_ref_list" in obj:
            ext["events"] = [
                copy.deepcopy(self.db["events"][r["ref"]]) for r in obj["event_ref_list"]
            ]
        if "note_list" in obj:
            ext["notes"] = [copy.deepcopy(self.db["notes"][h]) for h in obj["note_list"]]
        obj["extended"] = ext


@pytest.fixture
def fake():
    return FakeGramps()


@pytest.fixture
def client(fake):
    c = GrampsClient("https://example.test", "bot", "secret")
    c._access_token = "tok"
    c._request = MagicMock(side_effect=fake)
    return c


def seed_person(fake, gramps_id="I0001", **extra):
    fields = {
        "_class": "Person",
        "event_ref_list": [],
        "birth_ref_index": -1,
        "death_ref_index": -1,
        "citation_list": [],
        "note_list": [],
        "media_list": [],
        "private": False,
    }
    fields.update(extra)
    return fake.seed("people", gramps_id, **fields)


def seed_family(fake, gramps_id="F0001"):
    return fake.seed(
        "families",
        gramps_id,
        _class="Family",
        event_ref_list=[],
        citation_list=[],
        note_list=[],
        media_list=[],
    )


def seed_source(fake, gramps_id="S0001", title="Naturalization Index"):
    return fake.seed(
        "sources",
        gramps_id,
        _class="Source",
        title=title,
        author="",
        pubinfo="",
        note_list=[],
        media_list=[],
        tag_list=[],
    )


# --- pure helpers ---------------------------------------------------------


def test_event_type_known_names_map_to_gramps_values():
    assert _event_type("birth") == {"_class": "EventType", "value": 12, "string": ""}
    assert _event_type("Naturalization")["value"] == 34
    assert _event_type("immigration")["value"] == 30
    assert _event_type("marriage")["value"] == 1
    assert _event_type("residence")["value"] == 42
    assert _event_type("death")["value"] == 13


def test_event_type_unknown_name_becomes_custom_with_string():
    assert _event_type("Arrival in the US") == {
        "_class": "EventType",
        "value": 0,
        "string": "Arrival in the US",
    }


def test_event_type_rejects_blank():
    with pytest.raises(ValueError):
        _event_type("  ")


def test_event_date_full_day_month_year_exact():
    d = _event_date(1962, 9, 29)
    assert d["dateval"] == [29, 9, 1962, False]
    assert d["modifier"] == 0
    assert d["quality"] == 0
    # sortval is the Julian day number Gramps sorts by (29 Sep 1962 = 2437937)
    assert d["sortval"] == 2437937


def test_event_date_year_only_about():
    d = _event_date(1936, quality="about")
    assert d["dateval"] == [0, 0, 1936, False]
    assert d["modifier"] == 3
    assert d["sortval"] > 0


def test_event_date_between_requires_year_to():
    with pytest.raises(ValueError):
        _event_date(1960, quality="between")
    d = _event_date(1960, quality="between", year_to=1965)
    assert d["dateval"] == [0, 0, 1960, False, 0, 0, 1965, False]
    assert d["modifier"] == 4


def test_event_date_rejects_impossible_calendar_day():
    with pytest.raises(ValueError):
        _event_date(1962, 2, 30)


def test_event_date_rejects_day_without_month():
    with pytest.raises(ValueError):
        _event_date(1962, None, 5)


def test_event_date_none_when_no_year():
    assert _event_date(None) is None


# --- add_event ------------------------------------------------------------


def test_add_event_to_person_creates_event_and_links_it(client, fake):
    seed_person(fake)
    result = client.add_event(
        "person", "I0001", "naturalization", year=1984, month=4, day=13, description="Petition"
    )
    event = fake.by_id("events", result["event_id"])
    assert event["type"]["value"] == 34
    assert event["date"]["dateval"] == [13, 4, 1984, False]
    assert event["description"] == "Petition"
    person = fake.by_id("people", "I0001")
    assert person["event_ref_list"] == [
        {
            "_class": "EventRef",
            "ref": event["handle"],
            "role": {"_class": "EventRoleType", "value": 1, "string": ""},
        }
    ]
    assert result["delta"] == {"events": 1}


def test_add_birth_event_sets_birth_ref_index_when_unset(client, fake):
    seed_person(fake)
    client.add_event("person", "I0001", "birth", year=1962, month=9, day=29)
    assert fake.by_id("people", "I0001")["birth_ref_index"] == 0


def test_add_birth_event_keeps_existing_birth_ref_index(client, fake):
    seed_person(fake, birth_ref_index=0)
    fake.seed("events", "E0001", _class="Event")
    fake.by_id("people", "I0001")["event_ref_list"] = [{"_class": "EventRef", "ref": "h_E0001"}]
    result = client.add_event("person", "I0001", "birth", year=1963)
    assert fake.by_id("people", "I0001")["birth_ref_index"] == 0
    assert "existing birth" in result["warning"]


def test_add_death_event_sets_death_ref_index(client, fake):
    seed_person(fake)
    client.add_event("person", "I0001", "death", year=2001)
    assert fake.by_id("people", "I0001")["death_ref_index"] == 0


def test_add_event_to_family_uses_family_role(client, fake):
    seed_family(fake)
    client.add_event("family", "F0001", "marriage", year=1960)
    ref = fake.by_id("families", "F0001")["event_ref_list"][0]
    assert ref["role"]["value"] == 8  # EventRoleType.FAMILY


def test_add_event_creates_new_place_when_no_match(client, fake):
    seed_person(fake)
    result = client.add_event("person", "I0001", "birth", year=1936, place="Aegina, Greece")
    place = fake.by_id("places", result["place_id"])
    assert place["name"]["value"] == "Aegina, Greece"
    assert result["place_created"] is True
    event = fake.by_id("events", result["event_id"])
    assert event["place"] == place["handle"]
    assert result["delta"] == {"events": 1, "places": 1}


def test_add_event_reuses_existing_place_case_insensitively(client, fake):
    seed_person(fake)
    fake.seed("places", "P0005", _class="Place", name={"_class": "PlaceName", "value": "Pacifica"})
    result = client.add_event("person", "I0001", "residence", year=1971, place="pacifica")
    assert result["place_id"] == "P0005"
    assert result["place_created"] is False
    assert result["delta"] == {"events": 1}


def test_add_event_by_place_id(client, fake):
    seed_person(fake)
    fake.seed("places", "P0005", _class="Place", name={"_class": "PlaceName", "value": "Pacifica"})
    result = client.add_event("person", "I0001", "residence", place_id="P0005")
    assert fake.by_id("events", result["event_id"])["place"] == "h_P0005"


def test_add_event_rejects_both_place_and_place_id(client, fake):
    seed_person(fake)
    with pytest.raises(ValueError):
        client.add_event("person", "I0001", "residence", place="X", place_id="P0005")
    assert fake.counts()["events"] == 0


def test_add_event_with_citation_links_citation(client, fake):
    seed_person(fake)
    fake.seed("citations", "C0001", _class="Citation")
    result = client.add_event("person", "I0001", "immigration", year=1971, citation_id="C0001")
    assert fake.by_id("events", result["event_id"])["citation_list"] == ["h_C0001"]


def test_add_event_unknown_target_creates_nothing(client, fake):
    with pytest.raises(RecordNotFoundError):
        client.add_event("person", "I4040", "birth", year=1900)
    assert fake.counts()["events"] == 0


def test_add_event_unknown_citation_creates_nothing(client, fake):
    seed_person(fake)
    with pytest.raises(RecordNotFoundError):
        client.add_event("person", "I0001", "birth", year=1900, citation_id="C404")
    assert fake.counts()["events"] == 0


def test_add_event_rejects_unsupported_target_type(client, fake):
    with pytest.raises(ValueError):
        client.add_event("note", "N0001", "birth")


def test_add_event_guard_raises_on_unexpected_count_change(client, fake):
    seed_person(fake)
    fake.phantom = "events"
    with pytest.raises(RecordCountMismatchError):
        client.add_event("person", "I0001", "birth", year=1900)


def test_add_event_rolls_back_event_when_link_fails(client, fake):
    seed_person(fake)
    fake.fail_put = "people"
    with pytest.raises(requests.HTTPError):
        client.add_event("person", "I0001", "birth", year=1900, place="Nowhere")
    assert fake.counts()["events"] == 0
    assert fake.counts()["places"] == 0


# --- list_events ------------------------------------------------------------


def test_list_events_returns_readable_summaries(client, fake):
    seed_person(fake)
    client.add_event("person", "I0001", "birth", year=1936, quality="about", place="Koumani")
    client.add_event("person", "I0001", "immigration", year=1971, month=6, description="LAX")
    events = client.list_events("person", "I0001")
    assert [e["type"] for e in events] == ["Birth", "Immigration"]
    assert events[0]["date"] == "about 1936"
    assert events[0]["place"] == "Koumani"
    assert events[1]["date"] == "1971-06"
    assert events[1]["description"] == "LAX"
    assert events[1]["event_id"].startswith("E")


# --- sources & citations -------------------------------------------------


def test_add_source_creates_source_with_optional_note(client, fake):
    result = client.add_source(
        "California, Northern U.S. District Court Naturalization Index",
        author="NARA",
        pubinfo="FamilySearch",
        note="Index only",
    )
    src = fake.by_id("sources", result["source_id"])
    assert src["title"].startswith("California")
    assert src["author"] == "NARA"
    assert len(src["note_list"]) == 1
    assert result["delta"] == {"sources": 1, "notes": 1}


def test_add_source_requires_title(client, fake):
    with pytest.raises(ValueError):
        client.add_source("   ")


def test_list_sources_filters_by_query_and_hides_blog_posts(client, fake):
    blog_tag = fake.seed("tags", "T0001", _class="Tag", name="Blog")
    seed_source(fake, "S0001", "Naturalization Index")
    seed_source(fake, "S0002", "Greek Census 1940")
    fake.seed(
        "sources",
        "S0003",
        _class="Source",
        title="Natural history blog",
        tag_list=[blog_tag["handle"]],
    )
    found = client.list_sources("natural")
    assert [s["source_id"] for s in found] == ["S0001"]
    assert len(client.list_sources()) == 2


def test_add_citation_attaches_to_target(client, fake):
    seed_source(fake)
    seed_person(fake)
    result = client.add_citation(
        "S0001",
        page="Petition 318648",
        confidence="high",
        target_type="person",
        target_id="I0001",
    )
    cit = fake.by_id("citations", result["citation_id"])
    assert cit["source_handle"] == "h_S0001"
    assert cit["page"] == "Petition 318648"
    assert cit["confidence"] == 3
    assert fake.by_id("people", "I0001")["citation_list"] == [cit["handle"]]
    assert result["delta"] == {"citations": 1}


def test_add_citation_with_date_and_note(client, fake):
    seed_source(fake)
    result = client.add_citation("S0001", year=1984, month=4, day=13, note="Image 1 of 4")
    cit = fake.by_id("citations", result["citation_id"])
    assert cit["date"]["dateval"] == [13, 4, 1984, False]
    assert len(cit["note_list"]) == 1
    assert result["delta"] == {"citations": 1, "notes": 1}


def test_add_citation_rejects_unknown_confidence(client, fake):
    seed_source(fake)
    with pytest.raises(ValueError):
        client.add_citation("S0001", confidence="certain")


def test_add_citation_unknown_source(client, fake):
    with pytest.raises(RecordNotFoundError):
        client.add_citation("S404")


def test_add_citation_requires_both_target_fields(client, fake):
    seed_source(fake)
    with pytest.raises(ValueError):
        client.add_citation("S0001", target_type="person")


def test_attach_citation_to_event(client, fake):
    seed_person(fake)
    fake.seed("citations", "C0001", _class="Citation")
    ev = client.add_event("person", "I0001", "birth", year=1936)
    result = client.attach_citation("C0001", "event", ev["event_id"])
    assert fake.by_id("events", ev["event_id"])["citation_list"] == ["h_C0001"]
    assert result["already_attached"] is False


def test_attach_citation_is_idempotent(client, fake):
    seed_person(fake, citation_list=["h_C0001"])
    fake.seed("citations", "C0001", _class="Citation")
    result = client.attach_citation("C0001", "person", "I0001")
    assert fake.by_id("people", "I0001")["citation_list"] == ["h_C0001"]
    assert result["already_attached"] is True


# --- notes ----------------------------------------------------------------


def test_add_note_to_existing_person(client, fake):
    seed_person(fake)
    result = client.add_note(
        "person", "I0001", "Born 29 Sep 1962 per family.", note_type="research"
    )
    note = fake.by_id("notes", result["note_id"])
    assert note["text"]["string"] == "Born 29 Sep 1962 per family."
    assert note["type"] == {"_class": "NoteType", "value": 2, "string": ""}
    assert fake.by_id("people", "I0001")["note_list"] == [note["handle"]]
    assert result["delta"] == {"notes": 1}


def test_add_note_rejects_empty_text(client, fake):
    seed_person(fake)
    with pytest.raises(ValueError):
        client.add_note("person", "I0001", "  ")


def test_add_note_rejects_unknown_note_type(client, fake):
    seed_person(fake)
    with pytest.raises(ValueError):
        client.add_note("person", "I0001", "x", note_type="gossip")


def test_list_notes_returns_ids_and_text(client, fake):
    seed_person(fake)
    client.add_note("person", "I0001", "first")
    client.add_note("person", "I0001", "second")
    notes = client.list_notes("person", "I0001")
    assert [n["text"] for n in notes] == ["first", "second"]
    assert all(n["note_id"].startswith("N") for n in notes)


def test_update_note_replaces_text_and_returns_before_after(client, fake):
    seed_person(fake)
    added = client.add_note("person", "I0001", "Immigrated 1969")
    result = client.update_note(added["note_id"], "Naturalized 1969")
    assert fake.by_id("notes", added["note_id"])["text"]["string"] == "Naturalized 1969"
    assert result["before"] == "Immigrated 1969"
    assert result["after"] == "Naturalized 1969"


def test_update_note_unknown_id(client, fake):
    with pytest.raises(RecordNotFoundError):
        client.update_note("N404", "x")


# --- privacy --------------------------------------------------------------


def test_set_private_flips_flag(client, fake):
    seed_person(fake)
    result = client.set_private("person", "I0001", True)
    assert fake.by_id("people", "I0001")["private"] is True
    assert result == {
        "target_type": "person",
        "target_id": "I0001",
        "before": False,
        "after": True,
    }


def test_set_private_requires_real_bool(client, fake):
    seed_person(fake)
    with pytest.raises(ValueError):
        client.set_private("person", "I0001", "yes")


# --- media ----------------------------------------------------------------


def test_upload_media_posts_bytes_sets_description_and_links(client, fake):
    seed_person(fake)

    def raw_post(path, data, content_type):
        assert path == "/api/media/"
        assert content_type == "application/pdf"
        assert data == b"%PDF-1.4"
        return 201, [fake._add("media", {"_class": "Media", "desc": "", "path": "abc.pdf"})]

    client._raw_post_bytes = MagicMock(side_effect=raw_post)
    result = client.upload_media(
        b"%PDF-1.4",
        "application/pdf",
        description="Naturalization petition 318648",
        target_type="person",
        target_id="I0001",
    )
    media = fake.by_id("media", result["media_id"])
    assert media["desc"] == "Naturalization petition 318648"
    assert fake.by_id("people", "I0001")["media_list"] == [
        {"_class": "MediaRef", "ref": media["handle"]}
    ]
    assert result["delta"] == {"media": 1}


def test_upload_media_unknown_target_uploads_nothing(client, fake):
    client._raw_post_bytes = MagicMock()
    with pytest.raises(RecordNotFoundError):
        client.upload_media(b"x", "application/pdf", target_type="person", target_id="I404")
    client._raw_post_bytes.assert_not_called()


def test_upload_media_rejects_empty_file(client, fake):
    client._raw_post_bytes = MagicMock()
    with pytest.raises(ValueError):
        client.upload_media(b"", "application/pdf")
    client._raw_post_bytes.assert_not_called()


# --- tags -----------------------------------------------------------------


def test_rename_tag(client, fake):
    fake.seed("tags", "T0001", _class="Tag", name="Unbestätigt")
    result = client.rename_tag("Unbestätigt", "Unconfirmed")
    assert fake.by_id("tags", "T0001")["name"] == "Unconfirmed"
    assert result == {"before": "Unbestätigt", "after": "Unconfirmed"}


def test_rename_tag_refuses_existing_target_name(client, fake):
    fake.seed("tags", "T0001", _class="Tag", name="Unbestätigt")
    fake.seed("tags", "T0002", _class="Tag", name="Unconfirmed")
    with pytest.raises(ValueError):
        client.rename_tag("Unbestätigt", "Unconfirmed")


def test_rename_tag_unknown(client, fake):
    with pytest.raises(RecordNotFoundError):
        client.rename_tag("Nope", "Other")


# --- configurable unconfirmed tag ----------------------------------------


def test_unconfirmed_tag_defaults_to_upstream_value():
    c = GrampsClient("https://example.test", "bot", "secret")
    assert c.unconfirmed_tag == "Unbestätigt"


def test_unconfirmed_tag_is_configurable_and_used_by_add_person(fake):
    c = GrampsClient("https://example.test", "bot", "secret", unconfirmed_tag="Unconfirmed")
    c._access_token = "tok"
    c._request = MagicMock(side_effect=fake)
    c.add_person("Nikolea", "Kanakis", 0)
    tag = next(iter(fake.db["tags"].values()))
    assert tag["name"] == "Unconfirmed"


def test_blank_unconfirmed_tag_falls_back_to_default():
    c = GrampsClient("https://example.test", "bot", "secret", unconfirmed_tag="  ")
    assert c.unconfirmed_tag == "Unbestätigt"


def test_list_events_handles_string_types_as_the_live_api_returns_them(client, fake):
    # The live API serializes GrampsType fields as plain strings on read
    # ("Birth"), even though it accepts the {"_class": "EventType", ...} form on write.
    seed_person(fake)
    fake.seed(
        "events",
        "E0048",
        _class="Event",
        type="Birth",
        date={"dateval": [0, 0, 0, False], "modifier": 6, "text": "29 Sept 1962"},
    )
    fake.by_id("people", "I0001")["event_ref_list"] = [{"_class": "EventRef", "ref": "h_E0048"}]
    events = client.list_events("person", "I0001")
    assert events[0]["type"] == "Birth"
    assert events[0]["date"] == "29 Sept 1962"


# --- update_event -----------------------------------------------------------


def seed_birth(fake, client):
    seed_person(fake)
    result = client.add_event("person", "I0001", "birth", year=1936, quality="about")
    return result["event_id"]


def test_update_event_changes_date_and_returns_before_after(client, fake):
    event_id = seed_birth(fake, client)
    result = client.update_event(event_id, year=1937, month=3, day=14)
    assert result["event_id"] == event_id
    assert result["before"]["date"] == "about 1936"
    assert result["after"]["date"] == "1937-03-14"
    assert result["after"]["type"] == "Birth"
    assert result["delta"] == {}
    stored = fake.by_id("events", event_id)
    assert stored["date"]["dateval"] == [14, 3, 1937, False]
    assert stored["date"]["modifier"] == 0


def test_update_event_between_date(client, fake):
    event_id = seed_birth(fake, client)
    result = client.update_event(event_id, year=1930, quality="between", year_to=1935)
    assert result["after"]["date"] == "between 1930 and 1935"


def test_update_event_leaves_unpassed_fields_alone(client, fake):
    seed_person(fake)
    event_id = client.add_event(
        "person", "I0001", "residence", year=1971, place="Pacifica", description="house"
    )["event_id"]
    result = client.update_event(event_id, description="apartment")
    assert result["after"]["date"] == "1971"
    assert result["after"]["place"] == "Pacifica"
    assert result["after"]["description"] == "apartment"
    assert result["before"]["description"] == "house"


def test_update_event_can_clear_description(client, fake):
    seed_person(fake)
    event_id = client.add_event("person", "I0001", "residence", description="x")["event_id"]
    assert client.update_event(event_id, description="")["after"]["description"] == ""


def test_update_event_reuses_existing_place_by_name(client, fake):
    event_id = seed_birth(fake, client)
    fake.seed("places", "P0005", _class="Place", name={"_class": "PlaceName", "value": "Aegina"})
    result = client.update_event(event_id, place="aegina")
    assert result["after"]["place"] == "Aegina"
    assert result["place_id"] == "P0005"
    assert result["place_created"] is False
    assert result["delta"] == {}
    assert fake.by_id("events", event_id)["place"] == "h_P0005"


def test_update_event_creates_place_when_no_match(client, fake):
    event_id = seed_birth(fake, client)
    result = client.update_event(event_id, place="Koumani, Greece")
    assert result["place_created"] is True
    assert result["delta"] == {"places": 1}
    place = fake.by_id("places", result["place_id"])
    assert place["name"]["value"] == "Koumani, Greece"
    assert result["after"]["place"] == "Koumani, Greece"


def test_update_event_by_place_id(client, fake):
    event_id = seed_birth(fake, client)
    fake.seed("places", "P0005", _class="Place", name={"_class": "PlaceName", "value": "Pacifica"})
    result = client.update_event(event_id, place_id="P0005")
    assert fake.by_id("events", event_id)["place"] == "h_P0005"
    assert result["after"]["place"] == "Pacifica"


def test_update_event_rejects_both_place_and_place_id(client, fake):
    event_id = seed_birth(fake, client)
    with pytest.raises(ValueError):
        client.update_event(event_id, place="X", place_id="P0005")


def test_update_event_requires_some_change(client, fake):
    event_id = seed_birth(fake, client)
    with pytest.raises(ValueError):
        client.update_event(event_id)


def test_update_event_rejects_month_without_year(client, fake):
    event_id = seed_birth(fake, client)
    with pytest.raises(ValueError):
        client.update_event(event_id, month=3)
    assert fake.by_id("events", event_id)["date"]["dateval"][2] == 1936


def test_update_event_rejects_bad_date_before_writing(client, fake):
    event_id = seed_birth(fake, client)
    puts_before = sum(1 for c in fake.calls if c[0] == "PUT")
    with pytest.raises(ValueError):
        client.update_event(event_id, year=1937, month=2, day=30)
    assert sum(1 for c in fake.calls if c[0] == "PUT") == puts_before


def test_update_event_unknown_id(client, fake):
    with pytest.raises(RecordNotFoundError):
        client.update_event("E4040", year=1900)


def test_update_event_unknown_place_id_changes_nothing(client, fake):
    event_id = seed_birth(fake, client)
    with pytest.raises(RecordNotFoundError):
        client.update_event(event_id, place_id="P404")
    assert "place" not in fake.by_id("events", event_id)


def test_update_event_rolls_back_created_place_when_put_fails(client, fake):
    event_id = seed_birth(fake, client)
    fake.fail_put = "events"
    with pytest.raises(requests.HTTPError):
        client.update_event(event_id, place="Nowhere")
    assert fake.counts()["places"] == 0


def test_update_event_guard_raises_on_unexpected_count_change(client, fake):
    event_id = seed_birth(fake, client)
    fake.phantom = "places"
    with pytest.raises(RecordCountMismatchError):
        client.update_event(event_id, place="Somewhere")


def test_update_event_sends_string_type_back_in_dict_form(client, fake):
    # The live API reads type as "Birth"; the PUT should carry the EventType dict.
    seed_person(fake)
    fake.seed("events", "E0048", _class="Event", type="Birth", description="")
    result = client.update_event("E0048", year=1962, month=9, day=29)
    assert result["before"]["type"] == "Birth"
    assert result["after"]["type"] == "Birth"
    put = [c for c in fake.calls if c[0] == "PUT"][-1][2]
    assert put["type"] == {"_class": "EventType", "value": 12, "string": ""}
