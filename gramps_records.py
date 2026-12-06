"""Records on EXISTING objects: events, places, sources, citations, notes,
privacy, media and tags.

Mixed into GrampsClient like BlogMixin; uses its _request / _create_object /
_raw_post_bytes / _find_tag_handle / object_counts helpers.

Every write here runs under _counted(): one GET /api/metadata/ before and after,
and the per-type object counts must have moved by EXACTLY the expected delta
(every other type unchanged) or RecordCountMismatchError is raised. Writes that
create objects and then fail to link them roll the new objects back best-effort,
so a failed call does not leave orphans behind.
"""

import datetime
import unicodedata

import requests

# Date-quality keyword -> Gramps Date modifier. Shared with gramps_client's
# _build_date (it imports this), so both date builders accept the same words.
_DATE_MODIFIERS = {
    "exact": 0,
    "about": 3,
    "before": 1,
    "after": 2,
    "estimated": 0,
    "between": 4,
}


class RecordNotFoundError(Exception):
    pass


class RecordCountMismatchError(Exception):
    pass


# target_type -> REST resource. Which types each operation accepts is listed
# next to the operation; anything else is a ValueError before any request.
RESOURCE = {
    "person": "people",
    "family": "families",
    "event": "events",
    "place": "places",
    "source": "sources",
    "citation": "citations",
    "note": "notes",
    "media": "media",
}

EVENT_TARGETS = ("person", "family")
CITATION_TARGETS = ("person", "family", "event", "media", "place")
NOTE_TARGETS = ("person", "family", "event", "citation", "source", "media", "place")
PRIVATE_TARGETS = ("person", "family", "event", "citation", "source", "note", "media", "place")
MEDIA_TARGETS = ("person", "family", "event", "citation", "source")

# gramps.gen.lib.EventType values
EVENT_TYPES = {
    "marriage": 1,
    "marriage settlement": 2,
    "marriage license": 3,
    "marriage contract": 4,
    "marriage banns": 5,
    "engagement": 6,
    "divorce": 7,
    "divorce filing": 8,
    "annulment": 9,
    "alternate marriage": 10,
    "adopted": 11,
    "birth": 12,
    "death": 13,
    "adult christening": 14,
    "baptism": 15,
    "bar mitzvah": 16,
    "bat mitzvah": 17,
    "blessing": 18,
    "burial": 19,
    "cause of death": 20,
    "census": 21,
    "christening": 22,
    "confirmation": 23,
    "cremation": 24,
    "degree": 25,
    "education": 26,
    "elected": 27,
    "emigration": 28,
    "first communion": 29,
    "immigration": 30,
    "graduation": 31,
    "medical information": 32,
    "military service": 33,
    "naturalization": 34,
    "nobility title": 35,
    "number of marriages": 36,
    "occupation": 37,
    "ordination": 38,
    "probate": 39,
    "property": 40,
    "religion": 41,
    "residence": 42,
    "retirement": 43,
    "will": 44,
}
_EVENT_TYPE_NAMES = {v: k.title() for k, v in EVENT_TYPES.items()}

BIRTH, DEATH = 12, 13
ROLE_PRIMARY, ROLE_FAMILY = 1, 8  # gramps.gen.lib.EventRoleType

# gramps.gen.lib.Citation confidence levels
CONFIDENCE = {"very_low": 0, "low": 1, "normal": 2, "high": 3, "very_high": 4}

# gramps.gen.lib.NoteType values
NOTE_TYPES = {"general": 1, "research": 2, "transcript": 3}

_MODIFIER_WORDS = {1: "before ", 2: "after ", 3: "about "}

# Julian day number of 0001-01-01 minus its proleptic-Gregorian ordinal: Gramps
# sorts dates by JDN (Date.sortval), so a correct sortval keeps timelines ordered.
_JDN_OFFSET = 1721425


def _fold(text):
    return unicodedata.normalize("NFC", (text or "").strip()).casefold()


def _event_type(name):
    """Map a human event-type name to a Gramps EventType dict.

    Known names (case/underscore-insensitive) map to their standard value; any
    other non-blank name becomes a CUSTOM (0) type carrying that string.
    """
    key = " ".join((name or "").replace("_", " ").split()).lower()
    if not key:
        raise ValueError("event_type must not be empty")
    if key in EVENT_TYPES:
        return {"_class": "EventType", "value": EVENT_TYPES[key], "string": ""}
    return {"_class": "EventType", "value": 0, "string": name.strip()}


def _event_date(year, month=None, day=None, quality=None, year_to=None):
    """Build a Gramps Date dict with optional month/day, or None if no year.

    quality: 'exact' (default), 'about', 'before', 'after', 'estimated',
    'between' (needs year_to). Rejects impossible calendar dates and a day
    without a month.
    """
    if year is None:
        if month or day:
            raise ValueError("month/day given without a year")
        return None
    quality = quality or "exact"
    if quality not in _DATE_MODIFIERS:
        raise ValueError(f"Unknown date quality: {quality!r}")
    month = month or 0
    day = day or 0
    if day and not month:
        raise ValueError("day given without a month")
    # validates month range and day-of-month (raises ValueError)
    sort_date = datetime.date(year, month or 1, day or 1)
    if quality == "between":
        if year_to is None:
            raise ValueError("year_to is required when quality='between'")
        dateval = [day, month, year, False, 0, 0, year_to, False]
    else:
        dateval = [day, month, year, False]
    return {
        "_class": "Date",
        "calendar": 0,
        "modifier": _DATE_MODIFIERS[quality],
        "quality": 1 if quality == "estimated" else 0,
        "dateval": dateval,
        "text": "",
        "sortval": sort_date.toordinal() + _JDN_OFFSET,
        "newyear": 0,
    }


def _format_date(date):
    """Render a Gramps Date dict as a short readable string ('about 1936', '1984-04-13')."""
    if not date or not date.get("dateval"):
        return ""
    day, month, year = date["dateval"][0], date["dateval"][1], date["dateval"][2]
    if not year:
        return date.get("text") or ""
    text = str(year)
    if month:
        text += f"-{month:02d}"
        if day:
            text += f"-{day:02d}"
    modifier = date.get("modifier", 0)
    if modifier == 4 and len(date["dateval"]) >= 7:
        return f"between {text} and {date['dateval'][6]}"
    prefix = _MODIFIER_WORDS.get(modifier, "")
    if date.get("quality") == 1:
        prefix = "estimated " + prefix
    return prefix + text


def _check_target(target_type, allowed):
    if target_type not in allowed:
        raise ValueError(f"target_type must be one of {', '.join(allowed)}; got {target_type!r}")


def _place_name(place):
    name = place.get("name") or {}
    return name.get("value") or place.get("title") or ""


def _event_summary(ev, place_names):
    """One event as the readable dict list_events/update_event return."""
    etype = ev.get("type") or ""
    # The live API returns GrampsType fields as plain strings on read
    # ("Birth"); the dict form only appears in objects we built ourselves.
    if isinstance(etype, dict):
        value = etype.get("value")
        etype = etype.get("string") or _EVENT_TYPE_NAMES.get(value, str(value))
    return {
        "event_id": ev.get("gramps_id"),
        "type": etype,
        "date": _format_date(ev.get("date")),
        "place": place_names.get(ev.get("place"), ""),
        "description": ev.get("description") or "",
        "citations": len(ev.get("citation_list") or []),
        "private": bool(ev.get("private")),
    }


class RecordsMixin:
    # --- plumbing ---------------------------------------------------------

    def _get_by_id(self, target_type, gramps_id, extend=None):
        """Fetch one object by gramps_id (full object), or raise RecordNotFoundError."""
        resource = RESOURCE[target_type]
        path = f"/api/{resource}/?gramps_id={gramps_id}"
        if extend:
            path += f"&extend={extend}"
        try:
            objs = self._request("GET", path)
        except requests.HTTPError as exc:
            if exc.response is not None and exc.response.status_code == 404:
                raise RecordNotFoundError(f"{target_type} {gramps_id}") from exc
            raise
        if not objs:
            raise RecordNotFoundError(f"{target_type} {gramps_id}")
        return objs[0]

    def _put_obj(self, target_type, obj):
        obj = {k: v for k, v in obj.items() if k not in ("extended", "profile", "backlinks")}
        return self._request("PUT", f"/api/{RESOURCE[target_type]}/{obj['handle']}", json_body=obj)

    def _delete_best_effort(self, resource, handle):
        try:
            self._request("DELETE", f"/api/{resource}/{handle}")
        except requests.HTTPError:
            pass

    def _counted(self, expected, write):
        """Run `write()` under a whole-tree count guard.

        `expected` maps resource -> exact delta (e.g. {"events": 1}); every other
        resource must not change. Returns (write_result, delta) where delta holds
        only the non-zero changes.
        """
        before = self.object_counts()
        result = write()
        after = self.object_counts()
        delta = {k: after.get(k, 0) - before.get(k, 0) for k in set(before) | set(after)}
        delta = {k: v for k, v in delta.items() if v}
        wanted = {k: v for k, v in expected.items() if v}
        if delta != wanted:
            raise RecordCountMismatchError(
                f"Object counts moved unexpectedly: expected {wanted}, got {delta} "
                f"(before={before}, after={after})"
            )
        return result, delta

    def _create_with_rollback(self, created, resource, obj):
        """POST a new object and remember it for rollback; returns the new object."""
        new = self._create_object(resource, obj)
        created.append((resource, new["handle"]))
        return new

    def _rollback(self, created):
        for resource, handle in reversed(created):
            self._delete_best_effort(resource, handle)

    def _new_note_dict(self, text, note_type="general"):
        if note_type not in NOTE_TYPES:
            raise ValueError(f"note_type must be one of {', '.join(NOTE_TYPES)}; got {note_type!r}")
        return {
            "_class": "Note",
            "text": {"_class": "StyledText", "tags": [], "string": text},
            "type": {"_class": "NoteType", "value": NOTE_TYPES[note_type], "string": ""},
        }

    # --- places -----------------------------------------------------------

    def _list_places_raw(self):
        return self._request("GET", "/api/places/?keys=handle,gramps_id,name,title")

    def list_places(self, query=None):
        """Places whose name contains `query` (case-insensitive): [{place_id, name}]."""
        q = _fold(query)
        return [
            {"place_id": p["gramps_id"], "name": _place_name(p)}
            for p in self._list_places_raw()
            if q in _fold(_place_name(p))
        ]

    def _find_place_by_name(self, name):
        target = _fold(name)
        for place in self._list_places_raw():
            if _fold(_place_name(place)) == target:
                return place
        return None

    # --- events -----------------------------------------------------------

    def add_event(
        self,
        target_type,
        target_id,
        event_type,
        year=None,
        month=None,
        day=None,
        quality=None,
        year_to=None,
        place=None,
        place_id=None,
        description=None,
        citation_id=None,
    ):
        _check_target(target_type, EVENT_TARGETS)
        if place and place_id:
            raise ValueError("give either place (a name) or place_id, not both")
        etype = _event_type(event_type)
        date = _event_date(year, month, day, quality, year_to)

        # Resolve everything that can fail BEFORE creating anything.
        target = self._get_by_id(target_type, target_id)
        citation = self._get_by_id("citation", citation_id) if citation_id else None
        place_obj = None
        place_created = False
        if place_id:
            place_obj = self._get_by_id("place", place_id)
        elif place and place.strip():
            place_obj = self._find_place_by_name(place)
            place_created = place_obj is None

        expected = {"events": 1, "places": 1 if place_created else 0}
        warning = None

        def write():
            nonlocal place_obj, warning
            created = []
            try:
                if place_created:
                    place_obj = self._create_with_rollback(
                        created,
                        "places",
                        {
                            "_class": "Place",
                            "name": {"_class": "PlaceName", "value": place.strip()},
                            "title": place.strip(),
                        },
                    )
                event = {"_class": "Event", "type": etype, "description": description or ""}
                if date:
                    event["date"] = date
                if place_obj:
                    event["place"] = place_obj["handle"]
                if citation:
                    event["citation_list"] = [citation["handle"]]
                new_event = self._create_with_rollback(created, "events", event)

                role = ROLE_PRIMARY if target_type == "person" else ROLE_FAMILY
                refs = target.setdefault("event_ref_list", [])
                refs.append(
                    {
                        "_class": "EventRef",
                        "ref": new_event["handle"],
                        "role": {"_class": "EventRoleType", "value": role, "string": ""},
                    }
                )
                if target_type == "person" and etype["value"] in (BIRTH, DEATH):
                    key = "birth_ref_index" if etype["value"] == BIRTH else "death_ref_index"
                    if target.get(key, -1) in (-1, None):
                        target[key] = len(refs) - 1
                    else:
                        kind = "birth" if etype["value"] == BIRTH else "death"
                        warning = (
                            f"{target_id} already has a primary {kind} event; the new one was "
                            f"added but the existing {kind} stays the one shown as primary"
                        )
                self._put_obj(target_type, target)
                return new_event
            except Exception:
                self._rollback(created)
                raise

        new_event, delta = self._counted(expected, write)
        result = {
            "event_id": new_event["gramps_id"],
            "target_type": target_type,
            "target_id": target_id,
            "place_id": place_obj["gramps_id"] if place_obj else None,
            "place_created": place_created,
            "delta": delta,
        }
        if warning:
            result["warning"] = warning
        return result

    def list_events(self, target_type, target_id):
        """Events of a person/family as readable summaries."""
        _check_target(target_type, EVENT_TARGETS)
        obj = self._get_by_id(target_type, target_id, extend="event_ref_list")
        events = (obj.get("extended") or {}).get("events") or []
        place_names = {}
        if any(e.get("place") for e in events):
            place_names = {p["handle"]: _place_name(p) for p in self._list_places_raw()}
        return [_event_summary(ev, place_names) for ev in events]

    def update_event(
        self,
        event_id,
        year=None,
        month=None,
        day=None,
        quality=None,
        year_to=None,
        place=None,
        place_id=None,
        description=None,
    ):
        """Change an existing event's date, place and/or description.

        Only what is passed changes. A date change needs `year` (month/day/
        quality/year_to refine it) and replaces the whole date. `place` is a
        name, matched case-insensitively or created; `place_id` names an
        existing place. `description=""` clears the description.
        """
        if place and place_id:
            raise ValueError("give either place (a name) or place_id, not both")
        place = place.strip() if place else None
        changes_date = any(v is not None for v in (year, month, day, quality, year_to))
        if not (changes_date or place or place_id or description is not None):
            raise ValueError("nothing to change: pass a date, place, place_id or description")
        date = _event_date(year, month, day, quality, year_to) if changes_date else None

        # Resolve everything that can fail BEFORE writing anything.
        event = self._get_by_id("event", event_id)
        place_obj = None
        place_created = False
        if place_id:
            place_obj = self._get_by_id("place", place_id)
        elif place:
            place_obj = self._find_place_by_name(place)
            place_created = place_obj is None

        places = {p["handle"]: _place_name(p) for p in self._list_places_raw()}
        before = _event_summary(event, places)

        # The live API reads GrampsType fields as plain strings ("Birth") but
        # expects the dict form on write.
        if isinstance(event.get("type"), str):
            event["type"] = _event_type(event["type"])

        def write():
            nonlocal place_obj
            created = []
            try:
                if place_created:
                    place_obj = self._create_with_rollback(
                        created,
                        "places",
                        {
                            "_class": "Place",
                            "name": {"_class": "PlaceName", "value": place},
                            "title": place,
                        },
                    )
                if date:
                    event["date"] = date
                if place_obj:
                    event["place"] = place_obj["handle"]
                if description is not None:
                    event["description"] = description
                self._put_obj("event", event)
            except Exception:
                self._rollback(created)
                raise

        _, delta = self._counted({"places": 1 if place_created else 0}, write)
        if place_obj:
            places[place_obj["handle"]] = _place_name(place_obj)
        return {
            "event_id": event_id,
            "before": before,
            "after": _event_summary(event, places),
            "place_id": place_obj["gramps_id"] if place_obj else None,
            "place_created": place_created,
            "delta": delta,
        }

    # --- sources & citations ------------------------------------------------

    def add_source(self, title, author=None, pubinfo=None, note=None):
        if not (title or "").strip():
            raise ValueError("add_source requires a non-empty title")
        has_note = bool(note and note.strip())

        def write():
            created = []
            try:
                note_list = []
                if has_note:
                    n = self._create_with_rollback(created, "notes", self._new_note_dict(note))
                    note_list.append(n["handle"])
                return self._create_with_rollback(
                    created,
                    "sources",
                    {
                        "_class": "Source",
                        "title": title.strip(),
                        "author": author or "",
                        "pubinfo": pubinfo or "",
                        "note_list": note_list,
                    },
                )
            except Exception:
                self._rollback(created)
                raise

        new, delta = self._counted({"sources": 1, "notes": 1 if has_note else 0}, write)
        return {"source_id": new["gramps_id"], "delta": delta}

    def list_sources(self, query=None):
        """Sources whose title contains `query`; blog posts (tag 'Blog') are excluded."""
        blog = self._find_tag_handle("Blog")
        q = _fold(query)
        sources = self._request("GET", "/api/sources/?keys=handle,gramps_id,title,author,tag_list")
        return [
            {
                "source_id": s["gramps_id"],
                "title": s.get("title", ""),
                "author": s.get("author", ""),
            }
            for s in sources
            if blog not in (s.get("tag_list") or []) and q in _fold(s.get("title"))
        ]

    def add_citation(
        self,
        source_id,
        page=None,
        confidence="normal",
        year=None,
        month=None,
        day=None,
        quality=None,
        note=None,
        target_type=None,
        target_id=None,
    ):
        if confidence not in CONFIDENCE:
            raise ValueError(
                f"confidence must be one of {', '.join(CONFIDENCE)}; got {confidence!r}"
            )
        if bool(target_type) != bool(target_id):
            raise ValueError("give target_type and target_id together, or neither")
        if target_type:
            _check_target(target_type, CITATION_TARGETS)
        date = _event_date(year, month, day, quality)
        source = self._get_by_id("source", source_id)
        target = self._get_by_id(target_type, target_id) if target_type else None
        has_note = bool(note and note.strip())

        def write():
            created = []
            try:
                note_list = []
                if has_note:
                    n = self._create_with_rollback(created, "notes", self._new_note_dict(note))
                    note_list.append(n["handle"])
                citation = {
                    "_class": "Citation",
                    "source_handle": source["handle"],
                    "page": page or "",
                    "confidence": CONFIDENCE[confidence],
                    "note_list": note_list,
                }
                if date:
                    citation["date"] = date
                new = self._create_with_rollback(created, "citations", citation)
                if target is not None:
                    target.setdefault("citation_list", []).append(new["handle"])
                    self._put_obj(target_type, target)
                return new
            except Exception:
                self._rollback(created)
                raise

        new, delta = self._counted({"citations": 1, "notes": 1 if has_note else 0}, write)
        return {
            "citation_id": new["gramps_id"],
            "source_id": source_id,
            "attached_to": {"type": target_type, "id": target_id} if target_type else None,
            "delta": delta,
        }

    def attach_citation(self, citation_id, target_type, target_id):
        _check_target(target_type, CITATION_TARGETS)
        citation = self._get_by_id("citation", citation_id)
        target = self._get_by_id(target_type, target_id)
        cites = target.setdefault("citation_list", [])
        already = citation["handle"] in cites

        def write():
            if not already:
                cites.append(citation["handle"])
                self._put_obj(target_type, target)

        self._counted({}, write)
        return {
            "citation_id": citation_id,
            "target_type": target_type,
            "target_id": target_id,
            "already_attached": already,
        }

    # --- notes --------------------------------------------------------------

    def add_note(self, target_type, target_id, text, note_type="general"):
        _check_target(target_type, NOTE_TARGETS)
        if not (text or "").strip():
            raise ValueError("note text must not be empty")
        note_dict = self._new_note_dict(text, note_type)
        target = self._get_by_id(target_type, target_id)

        def write():
            created = []
            try:
                new = self._create_with_rollback(created, "notes", note_dict)
                target.setdefault("note_list", []).append(new["handle"])
                self._put_obj(target_type, target)
                return new
            except Exception:
                self._rollback(created)
                raise

        new, delta = self._counted({"notes": 1}, write)
        return {
            "note_id": new["gramps_id"],
            "target_type": target_type,
            "target_id": target_id,
            "delta": delta,
        }

    def list_notes(self, target_type, target_id):
        _check_target(target_type, NOTE_TARGETS)
        obj = self._get_by_id(target_type, target_id, extend="note_list")
        notes = (obj.get("extended") or {}).get("notes") or []
        return [
            {
                "note_id": n.get("gramps_id"),
                "text": (n.get("text") or {}).get("string", ""),
                "private": bool(n.get("private")),
            }
            for n in notes
        ]

    def update_note(self, note_id, text):
        if not (text or "").strip():
            raise ValueError("note text must not be empty")
        note = self._get_by_id("note", note_id)
        text_obj = note.setdefault("text", {"_class": "StyledText", "tags": [], "string": ""})
        before = text_obj.get("string", "")

        def write():
            text_obj["string"] = text
            # styling ranges index into the old string; drop them rather than misapply
            text_obj["tags"] = []
            self._put_obj("note", note)

        self._counted({}, write)
        return {"note_id": note_id, "before": before, "after": text}

    # --- privacy -------------------------------------------------------------

    def set_private(self, target_type, target_id, private):
        _check_target(target_type, PRIVATE_TARGETS)
        if not isinstance(private, bool):
            raise ValueError("private must be true or false")
        obj = self._get_by_id(target_type, target_id)
        before = bool(obj.get("private"))

        def write():
            obj["private"] = private
            self._put_obj(target_type, obj)

        self._counted({}, write)
        return {
            "target_type": target_type,
            "target_id": target_id,
            "before": before,
            "after": private,
        }

    # --- media ---------------------------------------------------------------

    def upload_media(self, data, mime, description=None, target_type=None, target_id=None):
        if not data:
            raise ValueError("refusing to upload an empty file")
        if bool(target_type) != bool(target_id):
            raise ValueError("give target_type and target_id together, or neither")
        if target_type:
            _check_target(target_type, MEDIA_TARGETS)
        target = self._get_by_id(target_type, target_id) if target_type else None

        def write():
            _, trans = self._raw_post_bytes("/api/media/", data, content_type=mime)
            media = next(
                (
                    t["new"]
                    for t in trans or []
                    if t.get("type") == "add" and t.get("_class") == "Media"
                ),
                None,
            )
            if media is None:
                raise ValueError("media upload returned no 'add' transaction for Media")
            try:
                if description:
                    media = self._request("GET", f"/api/media/{media['handle']}")
                    media["desc"] = description
                    self._put_obj("media", media)
                if target is not None:
                    target.setdefault("media_list", []).append(
                        {"_class": "MediaRef", "ref": media["handle"]}
                    )
                    self._put_obj(target_type, target)
            except Exception:
                self._delete_best_effort("media", media["handle"])
                raise
            return media

        media, delta = self._counted({"media": 1}, write)
        return {
            "media_id": media["gramps_id"],
            "attached_to": {"type": target_type, "id": target_id} if target_type else None,
            "delta": delta,
        }

    # --- tags ----------------------------------------------------------------

    def rename_tag(self, old_name, new_name):
        if not (new_name or "").strip():
            raise ValueError("new tag name must not be empty")
        handle = self._find_tag_handle(old_name)
        if handle is None:
            raise RecordNotFoundError(f"tag {old_name!r}")
        if self._find_tag_handle(new_name) is not None:
            raise ValueError(f"a tag named {new_name!r} already exists")
        tag = self._request("GET", f"/api/tags/{handle}")
        before = tag.get("name")

        def write():
            tag["name"] = new_name.strip()
            self._request("PUT", f"/api/tags/{handle}", json_body=tag)

        self._counted({}, write)
        return {"before": before, "after": new_name.strip()}
