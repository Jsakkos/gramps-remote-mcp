import mimetypes
import os

from mcp.server.fastmcp import FastMCP

import backup_store
from gramps_client import GrampsClient


def create_server(client, enable_destructive=None, backup_dir=None, media_upload_dir=None):
    # Destructive tools (e.g. gramps_delete_person) are OFF by default and are not
    # even registered — clients don't see them — unless explicitly opted in via
    # GRAMPS_ENABLE_DESTRUCTIVE=1 (or enable_destructive=True). Keeps the default
    # public deployment non-destructive; owners turn it on deliberately.
    if enable_destructive is None:
        enable_destructive = os.environ.get("GRAMPS_ENABLE_DESTRUCTIVE") == "1"
    else:
        # An explicit arg is normalized the same strict way as the env var, so a
        # stray truthy string like "0" cannot fail *open* and expose the tool.
        enable_destructive = enable_destructive is True or enable_destructive == "1"

    if backup_dir is None:
        backup_dir = os.environ.get("GRAMPS_BACKUP_DIR")
    if media_upload_dir is None:
        media_upload_dir = os.environ.get("GRAMPS_MEDIA_UPLOAD_DIR")

    mcp = FastMCP("gramps-remote-mcp")
    tools = {}

    def register(fn):
        tools[fn.__name__] = mcp.tool()(fn)
        return tools[fn.__name__]

    @register
    def gramps_get_person(gramps_id: str) -> dict:
        """Fetch the current live record for a person by Gramps ID (e.g. 'I0024')."""
        return client.get_person(gramps_id)

    @register
    def gramps_set_gender(gramps_id: str, gender: int) -> dict:
        """Set a person's gender. 0=Female, 1=Male, 2=Unknown, 3=Other."""
        return client.set_gender(gramps_id, gender)

    @register
    def gramps_set_surname(gramps_id: str, surname: str, name_type: str | None = None) -> dict:
        """Set a person's primary surname, optionally also the name type (e.g. 'Married Name')."""
        return client.set_surname(gramps_id, surname, name_type)

    @register
    def gramps_set_first_name(gramps_id: str, first_name: str) -> dict:
        """Set a person's primary given (first) name. Non-destructive; returns before/after."""
        return client.set_first_name(gramps_id, first_name)

    @register
    def gramps_set_gender_bulk(items: list[dict]) -> dict:
        """Set gender for many people in one call, under a single count-guard.

        items: [{"gramps_id": "I0031", "gender": 0}, ...]
        gender: 0=Female, 1=Male, 2=Unknown, 3=Other.
        Best-effort (not atomic): a failing item is recorded in `errors` and does
        NOT abort the rest. Returns count_before/count_after/count_guard_ok, a
        `results` list (per-person before/after), and an `errors` list.
        """
        return client.set_gender_bulk(items)

    @register
    def gramps_set_surname_bulk(items: list[dict]) -> dict:
        """Set the primary surname for many people in one call, under a single count-guard.

        items: [{"gramps_id": "I0036", "surname": "Prentl", "name_type": "Married Name"}, ...]
        `name_type` is optional per item. Best-effort (not atomic): a failing item
        is recorded in `errors` and does NOT abort the rest. Returns
        count_before/count_after/count_guard_ok, `results`, and `errors`.
        """
        return client.set_surname_bulk(items)

    @register
    def gramps_add_birth_name(gramps_id: str, surname: str, first_name: str | None = None) -> dict:
        """Add a 'Birth Name' alternate name entry with the given surname."""
        return client.add_birth_name(gramps_id, surname, first_name)

    @register
    def gramps_add_alternate_name(
        gramps_id: str,
        surname: str,
        first_name: str | None = None,
        name_type: str = "Birth Name",
    ) -> dict:
        """Add an alternate name of a given type (e.g. 'Birth Name', 'Married Name').

        Surname content is taken from the argument; other subfields default. Use
        it to record a maiden or married name alongside the primary name.
        """
        return client.add_alternate_name(gramps_id, surname, first_name, name_type)

    @register
    def gramps_swap_primary_name(gramps_id: str, alt_index: int = 0) -> dict:
        """Swap a person's primary name with one of their alternate names.

        alt_index selects which alternate (default the first). Use it to promote
        e.g. a Birth Name to primary and demote the Married Name to an alternate.
        Errors if there is no alternate name at that index.
        """
        return client.swap_primary_name(gramps_id, alt_index)

    @register
    def gramps_search_person(query: str, limit: int | None = None) -> list:
        """Search people by name (case-insensitive substring match).

        Matches on first name, surname, the combined 'First Surname', the
        nickname, and any alternate/maiden names. `limit` optionally caps the
        number of results returned.
        """
        return client.search_person(query, limit)

    @register
    def gramps_add_person(
        first_name: str,
        surname: str,
        gender: int,
        birth_year: int | None = None,
        birth_quality: str | None = None,
        birth_year_to: int | None = None,
        note: str | None = None,
    ) -> str:
        """Create a new person, tagged with the unconfirmed tag. Returns the new Gramps ID.

        The unconfirmed tag is named by the server's GRAMPS_UNCONFIRMED_TAG setting
        (default 'Unbestätigt', German for "unconfirmed"); gramps_confirm_person
        removes it once the person is verified.

        gender: 0=Female, 1=Male, 2=Unknown, 3=Other.
        birth_quality: one of 'exact', 'about', 'before', 'after', 'estimated',
        'between' (the last requires birth_year_to). Omit birth_year for no birth event.
        """
        return client.add_person(
            first_name, surname, gender, birth_year, birth_quality, birth_year_to, note
        )

    @register
    def gramps_add_family(spouse_a_id: str, spouse_b_id: str | None = None) -> str:
        """Create a new Family linking one or two spouses. Returns the new family's Gramps ID.

        Parent-slot assignment: whichever spouse has gender Female (0) becomes the
        mother, the other the father. With a single spouse, they are the father
        unless female. If gender does not disambiguate (same gender, or neither is
        female), call order wins: spouse_a -> father, spouse_b -> mother.
        """
        return client.add_family(spouse_a_id, spouse_b_id)

    @register
    def gramps_add_child_to_family(family_id: str, child_id: str) -> dict:
        """Link an existing person as a child of an existing family."""
        return client.add_child_to_family(family_id, child_id)

    @register
    def gramps_set_family_parent(family_id: str, gramps_id: str, role: str) -> dict:
        """Set the father or mother of an EXISTING family to a person.

        role: 'father' or 'mother' — an explicit bloodline slot, NOT gender. A
        person of any sex may occupy either slot, so this never reorders by sex
        (unlike gramps_add_family). Use it to add a missing parent to a family or
        replace the wrong one; add_family only creates new families. Overwrites an
        already-filled slot and returns the displaced parent as `previous` (a
        person summary, or None); refuses to set the same person as both parents.
        """
        return client.set_family_parent(family_id, gramps_id, role)

    @register
    def gramps_remove_child_from_family(family_id: str, child_id: str) -> dict:
        """Remove a person from a family's children (inverse of add_child_to_family).

        Use it to detach a child that was wrongly linked (e.g. a spouse mistakenly
        recorded as a child) so they can be re-homed elsewhere. Refuses if the
        person is not actually a child of that family; siblings are left intact.
        """
        return client.remove_child_from_family(family_id, child_id)

    @register
    def gramps_confirm_person(gramps_id: str) -> dict:
        """Remove the unconfirmed tag from a person, marking them as confirmed.

        The tag's name comes from GRAMPS_UNCONFIRMED_TAG (default 'Unbestätigt').
        """
        return client.confirm_person(gramps_id)

    @register
    def gramps_get_descendants(gramps_id: str, grade: int = 1) -> dict:
        """Return the person and their descendants as a nested tree.

        Descends `grade` generations (grade=1 = only children, 2 = + grandchildren).
        The queried person is the root node; each node carries a `children` list.
        """
        return client.get_descendants(gramps_id, grade)

    @register
    def gramps_get_object_counts() -> dict:
        """Return the tree's object counts (people, families, events, notes, media, ...).

        Read-only overview, handy as a before/after guard around bulk operations.
        """
        return client.object_counts()

    @register
    def gramps_list_people(
        keys: list[str] | None = None,
        page: int | None = None,
        pagesize: int | None = None,
    ) -> list:
        """List people, optionally selecting fields and paginating.

        keys: field names to return (e.g. ['gramps_id','gender','family_list',
        'parent_family_list']); omit for full records. page is 1-based; pagesize
        caps rows per page (server default 20, no maximum). Omit both page and
        pagesize to return every person in one call.
        """
        return client.list_people(keys, page, pagesize)

    @register
    def gramps_get_ancestors(gramps_id: str, grade: int = 1) -> dict:
        """Return the person and their ancestors as a nested tree.

        Ascends `grade` generations (grade=1 = only parents, 2 = + grandparents).
        The queried person is the root node; each node carries a `parents` list.
        Note: father/mother are bloodline slots, not gender; each node reports its
        own `gender` separately, so do not infer sex from a parent's slot.
        """
        return client.get_ancestors(gramps_id, grade)

    @register
    def gramps_get_relations(gramps_id: str) -> dict:
        """Return a person's family context: parent families and own families.

        `parent_families`: families where the person is a child (father/mother
        slot + family_gramps_id). `families`: families where the person is a
        spouse/parent (partner + children). father/mother/partner are bloodline
        slots, NOT gender — every person carries its own `gender`, so never infer
        sex from which slot someone occupies.
        """
        return client.get_relations(gramps_id)

    @register
    def gramps_create_blog_post(title: str, body: str, author: str | None = None) -> str:
        """Create a blog post (a Source tagged 'Blog' + a body note). Returns its Gramps ID.

        `body` is stored per the server's GRAMPS_BLOG_BODY_FORMAT: plain text
        (default) or HTML. Returns the new source gramps_id (e.g. 'S0002').
        """
        return client.create_blog_post(title, body, author)

    @register
    def gramps_list_blog_posts(page: int | None = None, pagesize: int | None = None) -> list:
        """List blog posts (Sources tagged 'Blog'), newest first.

        Returns [{gramps_id, title, author, change}]. page is 1-based; pagesize
        caps rows. Omit both to return all posts.
        """
        return client.list_blog_posts(page, pagesize)

    @register
    def gramps_get_blog_post(gramps_id: str) -> dict:
        """Fetch one blog post by its Source Gramps ID (e.g. 'S0002').

        Returns title, author, change (unix ts), the body as rendered HTML
        (body_html) and raw string (body_text), and note_gramps_id.
        """
        return client.get_blog_post(gramps_id)

    @register
    def gramps_update_blog_post(
        gramps_id: str,
        title: str | None = None,
        body: str | None = None,
        author: str | None = None,
    ) -> dict:
        """Update a blog post's title, body, and/or author (only what you pass).

        body is stored per the server's GRAMPS_BLOG_BODY_FORMAT and replaces the
        existing note's text (keeping its type). Returns {gramps_id, updated}.
        """
        return client.update_blog_post(gramps_id, title, body, author)

    @register
    def gramps_export_tree(filename: str | None = None, extension: str = "gramps") -> dict:
        """Export the whole tree as a backup file in the server's backup directory.

        Writes a .gramps (gzip XML) backup and returns {path, bytes, counts}. `path`
        is the container path, which maps to the mounted host directory. Requires
        GRAMPS_BACKUP_DIR to be configured.
        """
        if not backup_dir:
            raise RuntimeError("GRAMPS_BACKUP_DIR is not configured; cannot export.")
        path = backup_store.resolve_export_path(backup_dir, filename, extension)
        data = client.export_tree(extension)
        backup_store.write_bytes(path, data)
        return {"path": path, "bytes": len(data), "counts": client.object_counts()}

    @register
    def gramps_import_file(filename: str, extension: str = "gramps") -> dict:
        """Import a file from the server's backup directory into the tree (additive).

        Reads `filename` from GRAMPS_BACKUP_DIR and imports it, confirming completion
        via object_counts. Returns {before, after, added}. An import that adds nothing —
        an empty file, or content the object counts do not track — is reported as a
        success with added=0 once the counts have held steady, not as a timeout. The
        account must have OWNER role. Requires GRAMPS_BACKUP_DIR to be configured.
        """
        if not backup_dir:
            raise RuntimeError("GRAMPS_BACKUP_DIR is not configured; cannot import.")
        path = backup_store.resolve_import_path(backup_dir, filename)
        data = backup_store.read_bytes(path)
        return client.import_file(data, extension)

    # --- records on existing objects -------------------------------------------
    # Every write below runs under a whole-tree count guard: object counts are
    # read before and after, and must have moved by exactly the stated delta
    # (all other types unchanged) or the call raises instead of reporting success.

    @register
    def gramps_add_event(
        target_type: str,
        target_id: str,
        event_type: str,
        year: int | None = None,
        month: int | None = None,
        day: int | None = None,
        quality: str | None = None,
        year_to: int | None = None,
        place: str | None = None,
        place_id: str | None = None,
        description: str | None = None,
        citation_id: str | None = None,
    ) -> dict:
        """Add a new event to an EXISTING person or family. Non-destructive.

        target_type: 'person' or 'family'; target_id: its Gramps ID.
        event_type: a standard name — birth, death, marriage, divorce, engagement,
        baptism, christening, burial, cremation, census, residence, immigration,
        emigration, naturalization, occupation, education, graduation, military
        service, religion, retirement, will, probate, property, ... — or any other
        text, which becomes a custom event type.
        Date: year with optional month and day; quality one of 'exact' (default),
        'about', 'before', 'after', 'estimated', 'between' (needs year_to). Omit year
        for an undated event. Impossible dates (e.g. 30 Feb) are rejected.
        Place: either `place`, a name matched case-insensitively against existing
        place names and created if none matches (check gramps_list_places first to
        reuse one), or `place_id` of an existing place — not both.
        citation_id: optional existing citation to attach to the new event.
        Birth/death on a person becomes their primary birth/death unless they
        already have one (then `warning` explains it was added as secondary).
        Guard: events +1 (places +1 when a place was created), nothing else moves.
        Returns {event_id, target_type, target_id, place_id, place_created, delta}.
        """
        return client.add_event(
            target_type,
            target_id,
            event_type,
            year,
            month,
            day,
            quality,
            year_to,
            place,
            place_id,
            description,
            citation_id,
        )

    @register
    def gramps_list_events(target_type: str, target_id: str) -> list:
        """List the events of a person or family (read-only).

        target_type: 'person' or 'family'. Returns [{event_id, type, date, place,
        description, citations, private}] with dates rendered like '1984-04-13' or
        'about 1936'. Use it to check what is already recorded before adding events.
        """
        return client.list_events(target_type, target_id)

    @register
    def gramps_update_event(
        event_id: str,
        year: int | None = None,
        month: int | None = None,
        day: int | None = None,
        quality: str | None = None,
        year_to: int | None = None,
        place: str | None = None,
        place_id: str | None = None,
        description: str | None = None,
    ) -> dict:
        """Change an EXISTING event's date, place and/or description. Non-destructive edit.

        event_id: the event's Gramps ID (find it with gramps_list_events).
        Only the fields you pass change; everything else (type, citations, other
        fields) stays as it is. At least one change is required.
        Date: passing `year` replaces the whole date, so give month and day too if they
        should stay. quality one of 'exact' (default), 'about', 'before', 'after',
        'estimated', 'between' (needs year_to). month/day without year is rejected,
        as are impossible dates (e.g. 30 Feb). The date cannot be removed here.
        Place: either `place`, a name matched case-insensitively against existing
        place names and created if none matches (check gramps_list_places first to
        reuse one), or `place_id` of an existing place, not both.
        description: new text; "" clears it.
        Guard: no object counts move (places +1 when a place was created).
        Returns {event_id, before, after, place_id, place_created, delta}, where
        before/after are summaries shaped like gramps_list_events entries
        ({event_id, type, date, place, description, citations, private}).
        """
        return client.update_event(
            event_id, year, month, day, quality, year_to, place, place_id, description
        )

    @register
    def gramps_list_places(query: str | None = None) -> list:
        """List places whose name contains `query` (case-insensitive; omit for all).

        Read-only. Returns [{place_id, name}]. Use before gramps_add_event to reuse
        an existing place rather than create a near-duplicate.
        """
        return client.list_places(query)

    @register
    def gramps_add_source(
        title: str,
        author: str | None = None,
        pubinfo: str | None = None,
        note: str | None = None,
    ) -> dict:
        """Create a new Source (a record collection, book, register, website ...).

        e.g. title='California, Northern U.S. District Court Naturalization Index,
        1852-1989', author='NARA', pubinfo='FamilySearch'. Check gramps_list_sources
        first to avoid duplicates. Optional `note` is attached to the source.
        Guard: sources +1 (notes +1 with a note). Returns {source_id, delta}.
        """
        return client.add_source(title, author, pubinfo, note)

    @register
    def gramps_list_sources(query: str | None = None) -> list:
        """List sources whose title contains `query` (case-insensitive; omit for all).

        Read-only. Blog posts (sources tagged 'Blog') are excluded.
        Returns [{source_id, title, author}].
        """
        return client.list_sources(query)

    @register
    def gramps_add_citation(
        source_id: str,
        page: str | None = None,
        confidence: str = "normal",
        year: int | None = None,
        month: int | None = None,
        day: int | None = None,
        quality: str | None = None,
        note: str | None = None,
        target_type: str | None = None,
        target_id: str | None = None,
    ) -> dict:
        """Create a Citation of an existing source, optionally attached to an object.

        page: where in the source (e.g. 'Petition no. 318648; FamilySearch ark:/...').
        confidence: 'very_low', 'low', 'normal' (default), 'high', 'very_high'.
        Date (year/month/day/quality) is the date of the record itself.
        note: optional transcription or comment, attached to the citation.
        target_type/target_id (together or neither): 'person', 'family', 'event',
        'media' or 'place' to cite it on. To cite the same citation on more
        objects, use gramps_attach_citation.
        Guard: citations +1 (notes +1 with a note).
        Returns {citation_id, source_id, attached_to, delta}.
        """
        return client.add_citation(
            source_id, page, confidence, year, month, day, quality, note, target_type, target_id
        )

    @register
    def gramps_attach_citation(citation_id: str, target_type: str, target_id: str) -> dict:
        """Attach an EXISTING citation to a person, family, event, media or place.

        Idempotent: if already attached, nothing is written and already_attached
        is true. Guard: no object count changes.
        Returns {citation_id, target_type, target_id, already_attached}.
        """
        return client.attach_citation(citation_id, target_type, target_id)

    @register
    def gramps_add_note(
        target_type: str, target_id: str, text: str, note_type: str = "general"
    ) -> dict:
        """Add a note to an EXISTING person, family, event, citation, source, media or place.

        note_type: 'general' (default), 'research' or 'transcript'.
        Guard: notes +1. Returns {note_id, target_type, target_id, delta}.
        """
        return client.add_note(target_type, target_id, text, note_type)

    @register
    def gramps_list_notes(target_type: str, target_id: str) -> list:
        """List the notes on a person, family, event, citation, source, media or place.

        Read-only. Returns [{note_id, text, private}] — use the note_id with
        gramps_update_note to correct a note.
        """
        return client.list_notes(target_type, target_id)

    @register
    def gramps_update_note(note_id: str, text: str) -> dict:
        """Replace the full text of an existing note. Overwrites the old text.

        The previous text is returned as `before`, so the change can be undone by
        calling this again with it. Text styling ranges are cleared. Guard: no
        object count changes. Returns {note_id, before, after}.
        """
        return client.update_note(note_id, text)

    @register
    def gramps_set_private(target_type: str, target_id: str, private: bool) -> dict:
        """Mark an object private (true) or public (false).

        target_type: 'person', 'family', 'event', 'citation', 'source', 'note',
        'media' or 'place'. Private records are hidden from guests and from exports
        that exclude private data — use it for living people. Guard: no object
        count changes. Returns {target_type, target_id, before, after}.
        """
        return client.set_private(target_type, target_id, private)

    @register
    def gramps_upload_media(
        filename: str,
        description: str | None = None,
        target_type: str | None = None,
        target_id: str | None = None,
    ) -> dict:
        """Upload a file from the server's media upload directory as a Media object.

        `filename` is relative to GRAMPS_MEDIA_UPLOAD_DIR (paths escaping it are
        refused); its MIME type is guessed from the extension. Gramps stores its
        own copy, so the original may be removed afterwards. Optionally attach it
        to a 'person', 'family', 'event', 'citation' or 'source' (target_type and
        target_id together). Guard: media +1.
        Returns {media_id, attached_to, delta}. Requires GRAMPS_MEDIA_UPLOAD_DIR.
        """
        if not media_upload_dir:
            raise RuntimeError("GRAMPS_MEDIA_UPLOAD_DIR is not configured; cannot upload.")
        path = backup_store.resolve_import_path(media_upload_dir, filename)
        mime = mimetypes.guess_type(path)[0] or "application/octet-stream"
        data = backup_store.read_bytes(path)
        return client.upload_media(data, mime, description, target_type, target_id)

    @register
    def gramps_rename_tag(old_name: str, new_name: str) -> dict:
        """Rename an existing tag everywhere it is used (it is one shared object).

        Refuses if a tag named new_name already exists. If you rename the
        unconfirmed tag, set GRAMPS_UNCONFIRMED_TAG to the new name too, or
        gramps_add_person will create the old name again. Returns {before, after}.
        """
        return client.rename_tag(old_name, new_name)

    if enable_destructive:

        @register
        def gramps_delete_person(gramps_id: str, confirm: bool = False) -> dict:
            """Delete a person. DESTRUCTIVE — requires confirm=True.

            For removing duplicates or erroneous entries. Guards the tree size:
            the people count must drop by exactly one, else it errors (surfacing
            e.g. an unexpected cascade). Also cleans up notes that were attached
            only to this person and are now orphaned (shared notes are kept);
            deleted note handles are returned as `deleted_notes`. This tool is only
            present when the server was started with GRAMPS_ENABLE_DESTRUCTIVE=1.
            """
            return client.delete_person(gramps_id, confirm)

        @register
        def gramps_delete_family(family_id: str, confirm: bool = False) -> dict:
            """Delete a family. DESTRUCTIVE — requires confirm=True.

            For cleaning up an orphaned/childless family left behind after
            re-homing its children (e.g. remove_child_from_family emptied a
            partnerless family). Refuses if the family still has children, and
            guards that the family count drops by exactly one. Only present when
            the server was started with GRAMPS_ENABLE_DESTRUCTIVE=1.
            """
            return client.delete_family(family_id, confirm)

        @register
        def gramps_delete_blog_post(gramps_id: str, confirm: bool = False) -> dict:
            """Delete a blog post. DESTRUCTIVE — requires confirm=True.

            Removes the Source and cleans up its body note if now orphaned
            (shared notes are kept); guards that the source count drops by one.
            Only present when the server was started with
            GRAMPS_ENABLE_DESTRUCTIVE=1.
            """
            return client.delete_blog_post(gramps_id, confirm)

        @register
        def gramps_delete_all_objects(
            confirm: bool = False, expected_count: int | None = None
        ) -> dict:
            """Delete EVERY object in the tree — people, families, events, places,
            sources, citations, repositories, media, notes and tags. DESTRUCTIVE AND
            IRREVERSIBLE: there is no undo and no partial mode.

            Requires confirm=True AND expected_count set to the tree's current total
            object count — call gramps_get_object_counts first and sum its values. If
            expected_count does not match the live total, nothing is deleted. Take a
            backup with gramps_export_tree before calling this; that file is the only
            way back. Returns {before, after, deleted}. Only present when the server
            was started with GRAMPS_ENABLE_DESTRUCTIVE=1; the account must have OWNER
            role.

            This call can run for several minutes — up to roughly 300s for the delete
            request itself (doubled if a session relogin retry fires), plus up to
            another 300s confirming the tree is empty. If your MCP client gives up
            before this returns, or a gateway error interrupts the connection, that is
            not proof the wipe failed or succeeded: call gramps_get_object_counts
            afterwards to find out what actually happened — the counts, not this
            response, are the authority on the tree's state.
            """
            if confirm is not True:
                raise ValueError("gramps_delete_all_objects requires confirm=True (destructive)")
            if expected_count is None:
                raise ValueError(
                    "gramps_delete_all_objects requires expected_count: the tree's current "
                    "total object count (sum gramps_get_object_counts)"
                )
            return client.delete_all_objects(expected_count=expected_count)

    return mcp, tools


def main():
    client = GrampsClient(
        base_url=os.environ["GRAMPS_BASE_URL"],
        username=os.environ["GRAMPS_USERNAME"],
        password=os.environ["GRAMPS_PASSWORD"],
        blog_body_format=os.environ.get("GRAMPS_BLOG_BODY_FORMAT"),
        unconfirmed_tag=os.environ.get("GRAMPS_UNCONFIRMED_TAG"),
    )
    mcp, _ = create_server(client)
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
