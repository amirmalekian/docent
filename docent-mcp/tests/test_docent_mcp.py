"""Self-check for the rules, the GitLab fence and the auth guard. Run: python -m tests.test_docent_mcp"""

import asyncio
import os
import urllib.error
from contextlib import contextmanager
from datetime import datetime

os.environ["DOCENT_ACCESS"] = (
    '{"alice": ["demo/review-test", "demo/other"],'
    ' "bob.mm": {"gitlab": "bob", "telegram": 111, "bale": "222", "projects": ["demo/other"]},'
    ' "@scheduler": ["demo/review-test"]}'
)
os.environ["DOCENT_MCP_TOKEN"] = "t" * 40
# A non-default working calendar on purpose: proves it is configurable and exercises a half-hour UTC offset.
os.environ["DOCENT_TIMEZONE"] = "Asia/Tehran"
os.environ["DOCENT_WORKDAYS"] = "sat,sun,mon,tue,wed"

from docent_mcp import gitlab, people, policy  # noqa: E402

T = policy.TIMEZONE


def _test_database_url(name):
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        if os.environ.get("CI"):
            raise AssertionError(f"{name}: TEST_DATABASE_URL is required in CI")
        print(f"skip {name}: set TEST_DATABASE_URL to run Postgres tests", flush=True)
    return url


@contextmanager
def _test_database(name):
    """A clean notifier schema for one Postgres test, dropped again even when an assertion fails."""
    url = _test_database_url(name)
    if not url:
        yield None
        return
    import psycopg

    from docent_mcp import notify
    with psycopg.connect(url, autocommit=False) as db:
        try:
            db.execute("DROP TABLE IF EXISTS docent_notifications, docent_notifier_cursor, docent_notifier_runs")
            db.execute(notify.SCHEMA)
            db.commit()
            yield db
        finally:
            db.rollback()
            db.execute("DROP TABLE IF EXISTS docent_notifications, docent_notifier_cursor, docent_notifier_runs")
            db.commit()


class _FakeCursor:
    def __init__(self, row=None, rows=None):
        self._row, self._rows = row, rows or []

    def fetchone(self):
        return self._row

    def fetchall(self):
        return self._rows


class _FakeDB:
    """In-memory stand-in for the notifier's SQL, used to test transaction boundaries without Postgres."""
    def __init__(self):
        self.cursor_since = None
        self.outbox = {}  # id -> dict
        self.runs = set()
        self.pending = []
        self.updated = []
        self.deleted = False
        self.in_transaction = False

    @contextmanager
    def transaction(self):
        snapshot = (self.cursor_since, {k: dict(v) for k, v in self.outbox.items()}, set(self.runs))
        self.in_transaction = True
        try:
            yield
        except Exception:
            self.cursor_since, self.outbox, self.runs = snapshot
            raise
        finally:
            self.in_transaction = False

    def commit(self):
        self.in_transaction = False

    def rollback(self):
        self.in_transaction = False

    def execute(self, sql, params=()):
        self.in_transaction = True
        if sql.startswith("SELECT since FROM docent_notifier_cursor"):
            return _FakeCursor(row=(self.cursor_since,) if self.cursor_since is not None else None)
        if sql.startswith("SELECT id FROM docent_notifications WHERE id = ANY"):
            return _FakeCursor(rows=[(id_,) for id_ in params[0] if id_ in self.outbox])
        if sql.startswith("SELECT 1 FROM docent_notifications WHERE id = %s"):
            return _FakeCursor(row=(1,) if params[0] in self.outbox else None)
        if sql.startswith("SELECT 1 FROM docent_notifications WHERE recipient = %s"):
            return _FakeCursor()
        if sql.startswith("SELECT slot FROM docent_notifier_runs"):
            return _FakeCursor(rows=[(slot,) for slot in self.runs])
        if sql.startswith("SELECT id, recipient, message FROM docent_notifications"):
            return _FakeCursor(rows=list(self.pending))
        if sql.startswith("INSERT INTO docent_notifier_cursor"):
            if "DO UPDATE" in sql or self.cursor_since is None:
                self.cursor_since = params[0]
            return _FakeCursor()
        if sql.startswith("INSERT INTO docent_notifications"):
            id_, kind, recipient, ref, message, actor = params
            self.outbox.setdefault(id_, {"kind": kind, "recipient": recipient, "ref": ref,
                                         "message": message, "actor": actor})
            return _FakeCursor()
        if sql.startswith("INSERT INTO docent_notifier_runs"):
            self.runs.add(params[0])
            return _FakeCursor()
        if sql.startswith("UPDATE docent_notifications"):
            self.updated.append((sql, params))
            return _FakeCursor()
        if sql.startswith("DELETE FROM docent_notifications"):
            self.deleted = True
            return _FakeCursor()
        raise AssertionError(f"unexpected SQL in fake DB: {sql}")


def test_working_hours():
    # Saturday 10:00 -> Saturday 15:30 = 5.5h
    assert policy.working_hours_between(datetime(2026, 10, 10, 10, tzinfo=T), datetime(2026, 10, 10, 15, 30, tzinfo=T)) == 5.5
    # Wednesday 16:00 -> Saturday 10:00 skips Thu/Fri: 1h + 1h
    assert policy.working_hours_between(datetime(2026, 10, 14, 16, tzinfo=T), datetime(2026, 10, 17, 10, tzinfo=T)) == 2.0
    # Outside work hours only
    assert policy.working_hours_between(datetime(2026, 10, 10, 18, tzinfo=T), datetime(2026, 10, 11, 8, tzinfo=T)) == 0.0


def test_lanes():
    assert policy.sla_hours([]) == policy.LANES[policy.DEFAULT_LANE]["sla_hours"]
    assert policy.sla_hours(["lane::light", "bug"]) == 4
    s = policy.suggest_lane(["lane::light"], ["app/db/migrations/001_add.py"], 10)
    assert s["suggested"] == "lane::sensitive" and s["mismatch"]
    s = policy.suggest_lane(["lane::sensitive"], ["README.md"], 3)
    assert s["suggested"] == "lane::light" and not s["mismatch"]  # stricter than needed is fine
    s = policy.suggest_lane([], ["src/a.py"], 120)
    assert s["suggested"] == "lane::standard" and s["mismatch"]  # missing lane label
    assert not policy.suggest_lane(["lane::hotfix"], ["src/a.py"], 500)["mismatch"]


def test_estimate_and_bots():
    def f(path, added, removed=0):
        return {"path": path, "added": added, "removed": removed}
    assert policy.estimated_review_minutes([]) == policy.MIN_REVIEW_MINUTES
    assert policy.estimated_review_minutes([f("src/a.py", 301)]) == 16
    assert policy.estimated_review_minutes([f("src/a.py", 100, 400)]) == 10  # removed lines are skimmed
    assert policy.estimated_review_minutes([f("src/a.py", 20), f("package-lock.json", 5000),
                                            f("uv.lock", 900), f("web/app.min.js", 3000)]) == 2
    assert policy.is_bot("project_42_bot_abc") and not policy.is_bot("alice")


def _raises(fn, *args):
    try:
        fn(*args)
    except PermissionError:
        return True
    return False


def test_usernames():
    assert people.PLATFORM == "mattermost"  # the default
    assert people.GITLAB_USERNAME == {"alice": "alice", "bob.mm": "bob"}
    assert people.person_of("bob") == people.person_of("BOB") == "bob.mm"
    assert people.person_of("mallory") is None
    assert people.ACCESS["bob.mm"] == ["demo/other"]


def test_platform_identities():
    # Mattermost: the name unless "mattermost" says otherwise; Telegram/Bale: only an explicit numeric ID.
    assert people.chat_id("alice", "mattermost") == "alice" and people.chat_id("bob.mm", "mattermost") == "bob.mm"
    assert people.chat_id("bob.mm", "telegram") == "111" and people.chat_id("bob.mm", "bale") == "222"
    assert people.chat_id("alice", "telegram") is None and people.chat_id("@scheduler") is None
    assert people.chat_id("mallory") is None
    assert people.mention("bob.mm") == "@bob.mm" and people.mention(None) is None
    assert people.recipients() == {"alice", "bob.mm"}
    real = people.PLATFORM
    try:
        people.PLATFORM = "telegram"  # no usernames known on Telegram: mention by name, DM only people with an ID
        assert people.mention("bob.mm") == "bob.mm" and people.recipients() == {"bob.mm"}
    finally:
        people.PLATFORM = real


def test_chat_formatting():
    from docent_mcp.notify import TelegramBot, to_html, to_plain

    text = ("👀 **@alice** wants your eyes on this one\n**[Fix <b> & co](https://git/x?a=1&b=2)** · `g/r!1`\n\n"
            "> 🤖 Adds x.\n💬 _Want the 30-second version? Just say “summarize g/my_repo!1”_")
    assert to_html(text) == (
        "👀 <b>@alice</b> wants your eyes on this one\n"
        '<b><a href="https://git/x?a=1&amp;b=2">Fix &lt;b&gt; &amp; co</a></b> · <code>g/r!1</code>\n\n'
        "<blockquote>🤖 Adds x.</blockquote>\n"
        "💬 _Want the 30-second version? Just say “summarize g/my_repo!1”_")  # inner "_": left as text, not broken
    assert to_html("_plus 3 more_ · **9.5h**") == "<i>plus 3 more</i> · <b>9.5h</b>"
    assert to_plain(text).splitlines()[:2] == ["👀 @alice wants your eyes on this one",
                                               "Fix <b> & co (https://git/x?a=1&b=2) · g/r!1"]

    sent = []

    def bot(platform, formatted, fail_formatted=False):
        b = TelegramBot("https://api.example", "TOKEN", platform, formatted)

        def send(body):
            sent.append(body)
            if fail_formatted and "parse_mode" in body:
                raise RuntimeError(f"{platform} 400: Bad Request: can't parse entities")
        b._send = send
        return b

    bot("telegram", True).dm("bob.mm", "**hi**")
    assert sent[-1] == {"chat_id": "111", "text": "<b>hi</b>", "parse_mode": "HTML",
                        "link_preview_options": {"is_disabled": True}}
    bot("bale", False).dm("bob.mm", "**hi** [x](u)")
    assert sent[-1] == {"chat_id": "222", "text": "hi x (u)"}  # Bale: plain text
    bot("telegram", True, fail_formatted=True).dm("bob.mm", "**hi**")
    assert sent[-1] == {"chat_id": "111", "text": "hi"}  # formatting rejected: falls back to plain text
    try:
        bot("telegram", True).dm("alice", "x")  # no Telegram ID in access
        raise AssertionError("expected LookupError")
    except LookupError:
        pass


def test_project_fence():
    assert people.PROJECTS == ["demo/other", "demo/review-test"]
    assert gitlab.mr_path("demo/other", "7", ["demo/other"]) == "projects/demo%2Fother/merge_requests/7"
    for bad in ("demo/review-test", "demo/other/../x", ""):
        assert _raises(gitlab.check_project, bad, ["demo/other"]), f"{bad!r} passed the project fence"


def test_caller_access():
    from docent_mcp.server import authorize, sign

    assert authorize("bob.mm", sign("bob.mm")) == ["demo/other"]
    assert authorize("@scheduler", sign("@scheduler")) == ["demo/review-test"]
    assert _raises(authorize, "alice", sign("bob.mm"))   # someone else's proof
    assert _raises(authorize, "alice", "")             # model-supplied caller, no proof
    assert _raises(authorize, "mallory", sign("mallory"))  # signed but not granted anything
    assert _raises(authorize, "", sign(""))
    assert _raises(authorize, "alice", None)  # non-string proof must not crash with TypeError
    assert _raises(authorize, "alice", "é" * 64)  # non-ASCII proof must compare safely


def test_token_guard():
    from docent_mcp.server import require_token

    async def app(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b""})

    def status(path, headers):
        sent = []

        async def send(message):
            sent.append(message)

        async def receive():
            return {"type": "http.request", "body": b""}

        scope = {"type": "http", "path": path, "headers": headers, "method": "POST"}
        asyncio.run(require_token(app, "s" * 40)(scope, receive, send))
        return sent[0]["status"]

    assert status("/mcp", []) == 401
    assert status("/mcp", [(b"authorization", b"Bearer wrong")]) == 401
    assert status("/mcp", [(b"authorization", b"Bearer " + b"s" * 40)]) == 200
    assert status("/healthz", []) == 200


def test_note_events():
    from docent_mcp.server import note_event

    assert note_event("requested review from @bob", "alice") == ("review_requested", ["bob"])
    assert note_event("requested review from @bob, @b.c, and @d-e", "z") == ("review_requested", ["bob", "b.c", "d-e"])
    assert note_event("requested review from @bob and removed review request for @bob", "z") == ("review_requested", ["bob"])
    assert note_event("assigned to @bob and unassigned @bob", "z") == ("assigned", ["bob"])
    assert note_event("reassigned to @bob.", "z") == ("assigned", ["bob"])
    assert note_event("approved this merge request", "alice") == ("approved", ["alice"])
    assert note_event("reset approvals from @bob and @b.c by pushing to the branch", "alice") == \
        ("approval_reset", ["bob", "b.c"])
    assert note_event("reset approvals from @bob, @b, and @c by pushing to the branch", "z") == \
        ("approval_reset", ["bob", "b", "c"])
    assert note_event("unassigned @bob", "z") == (None, [])
    assert note_event("added 1 commit", "z") == (None, [])
    assert note_event("marked this merge request as **ready**", "z") == ("ready", [])
    assert note_event("unmarked as a **Work In Progress**", "z") == ("ready", [])
    assert note_event("marked this merge request as **draft**", "z") == (None, [])


def test_draft_events():
    from datetime import timedelta, timezone

    from docent_mcp import server

    now = datetime.now(timezone.utc)
    new = (now - timedelta(minutes=1)).isoformat()

    def mr(iid, draft):
        return {"iid": iid, "title": "T", "web_url": f"https://git/demo/other/{iid}", "state": "opened", "draft": draft,
                "author": {"username": "alice"}, "references": {"full": f"demo/other!{iid}"}, "labels": [],
                "created_at": new, "description": "", "source_branch": "f", "target_branch": "main",
                "assignees": [{"username": "bob"}, {"username": "alice"}]}
    mrs = {1: mr(1, True), 2: mr(2, False)}
    notes = {  # !1 is still a draft; !2 was just marked ready (and bob was also made reviewer and assignee)
        1: [{"id": 11, "system": True, "created_at": new, "author": {"username": "alice"}, "body": "requested review from @bob"}],
        2: [{"id": 23, "system": True, "created_at": new, "author": {"username": "alice"},
             "body": "marked this merge request as **ready**"},
            {"id": 22, "system": True, "created_at": new, "author": {"username": "alice"}, "body": "assigned to @bob"},
            {"id": 21, "system": True, "created_at": new, "author": {"username": "alice"}, "body": "requested review from @bob"}],
    }
    real = gitlab.get_all, gitlab.get

    def get_all(path, **q):
        if path.startswith("projects/") and path.endswith("/merge_requests"):
            project = path.split("/")[1].replace("%2F", "/")
            return [m for m in mrs.values() if m["references"]["full"].startswith(project + "!")]
        return []

    def get(path, **q):
        iid = int(path.split("/")[3])
        if path.endswith("/notes"):
            return notes[iid], {}
        if path.endswith("/reviewers"):
            return [{"user": {"username": "bob"}, "state": "unreviewed"}], {}
        return mrs[iid], {}

    gitlab.get_all, gitlab.get = get_all, get
    try:
        result = server.mr_events(now - timedelta(minutes=10))
    finally:
        gitlab.get_all, gitlab.get = real
    events = result["events"]
    assert result["incomplete"] == []
    # Draft: nothing. Ready: one DM to bob (reviewer + assignee, merged), none to alice (the author).
    assert [(e["ref"], e["kind"], e["to"]) for e in events] == [("demo/other!2", "ready", "bob.mm")], events
    from docent_mcp.notify import message
    assert message(events[0]).startswith("🚀 **@alice** took this out of draft, it's ready for your review\n"
                                          "**[T](https://git/demo/other/2)** · `demo/other!2`")


def test_strip_template():
    from docent_mcp.notify import clean
    from docent_mcp.server import strip_template

    template = (  # a typical MR template, left unfilled
        "## What does this MR do?\n<!-- Briefly describe what this MR is about. Adding screenshots are appreciated -->\n\n"
        "## Jira Task Link(s)\n<!-- Include the link(s) in Jira this MR is related to -->\n\n"
        "## Checklist\n<!--- Put an `x` in all the boxes that apply. -->\n- [ ] Tests added\n- [ ] Docs updated\n"
        "<!--- If your change requires a migration, mention it"
    )
    assert strip_template(template) == ""
    filled = template.replace("<!-- Briefly", "Adds a price lookup.\n<!-- Briefly").replace("- [ ] Tests", "- [x] Tests")
    assert strip_template(filled) == "## What does this MR do?\nAdds a price lookup.\n\n## Checklist\n- [x] Tests added"
    assert strip_template(None) == ""

    assert clean("# What does this MR do?\n<b>", 50) == "What does this MR do? <b>"  # no giant heading
    for text in ("> quoted", "- item", "* item", "## deep"):
        assert clean(text, 50)[0] not in "#>-*", text


def test_mr_events():
    from datetime import timedelta, timezone

    from docent_mcp import server

    now = datetime.now(timezone.utc)
    old, new = (now - timedelta(minutes=30)).isoformat(), (now - timedelta(minutes=1)).isoformat()
    def mr(project):
        return {"iid": 3, "title": "Add [x](evil)", "web_url": f"https://git/{project}/3", "state": "opened",
                "author": {"username": "alice"}, "references": {"full": f"{project}!3"}, "labels": ["lane::light"],
                "created_at": old, "description": "Adds x.\n\n![img](http://t) see [docs](http://d)",
                "source_branch": "f", "target_branch": "main", "head_pipeline": {"status": "success"}}
    calls = []
    notes = [  # newest first, like the API with sort=desc
        {"id": 10, "system": True, "created_at": new, "author": {"username": "alice"},
         "body": "reset approvals from @bob by pushing to the branch"},
        {"id": 9, "system": True, "created_at": new, "author": {"username": "alice"},
         "body": "requested review from @bob and @mallory"},
        {"id": 8, "system": True, "created_at": new, "author": {"username": "bob"}, "body": "approved this merge request"},
        {"id": 7, "system": False, "created_at": new, "author": {"username": "bob"}, "body": "assigned to @alice"},
        {"id": 6, "system": True, "created_at": new, "author": {"username": "alice"}, "body": "assigned to @alice"},
        {"id": 5, "system": True, "created_at": old, "author": {"username": "alice"}, "body": "requested review from @bob"},
    ]
    real = gitlab.get_all, gitlab.get
    # One listing per allowed project; a project nobody was granted is never queried or fetched.
    diffs = [{"new_path": "app/db/migrations/001.py", "old_path": "app/db/migrations/001.py", "diff": "+a\n+b\n-c"}]

    def get_all(path, **q):
        calls.append(path)
        if path.startswith("projects/") and path.endswith("/merge_requests"):
            project = path.split("/")[1].replace("%2F", "/")
            return [mr(project)] if project in ("demo/other", "demo/review-test") else []
        return diffs if path.endswith("/diffs") else []  # first-review notes: none yet

    def get(path, **q):
        calls.append(path)
        if path.endswith("/notes"):
            return notes, {}
        return ([], {}) if path.endswith("/reviewers") else (mr(path.split("/")[1].replace("%2F", "/")), {})

    gitlab.get_all, gitlab.get = get_all, get
    try:
        result = server.mr_events(now - timedelta(minutes=10))
    finally:
        gitlab.get_all, gitlab.get = real
    events = result["events"]
    assert result["incomplete"] == []
    got = sorted((e["ref"], e["kind"], e["to"], e["by"]) for e in events)
    # GitLab "bob" is Mattermost "bob.mm" and only sees demo/other; mallory has no access;
    # bob's human comment tells the author; self-actions and old notes are skipped
    assert got == [
        ("demo/other!3", "approval_reset", "bob.mm", "@alice"),
        ("demo/other!3", "approved", "alice", "@bob.mm"),
        ("demo/other!3", "commented", "alice", "@bob.mm"),
        ("demo/other!3", "review_requested", "bob.mm", "@alice"),
        ("demo/review-test!3", "approved", "alice", "@bob.mm"),
        ("demo/review-test!3", "commented", "alice", "@bob.mm"),
    ], got
    assert not any("secret" in c for c in calls), calls  # nobody has access: not even its notes are read
    # Only the review request carries a brief (approvals don't); it's computed once per MR.
    request = next(e for e in events if e["kind"] == "review_requested")
    assert all(e["brief"] is None for e in events if e["kind"] in ("approved", "approval_reset"))
    reset = next(e for e in events if e["kind"] == "approval_reset")
    from docent_mcp.notify import message
    assert message(reset).startswith("🔄 **@alice** pushed new commits after your approval, so it was reset")
    b = request["brief"]
    assert (b["added"], b["removed"], b["files"], b["pipeline_status"]) == (2, 1, 1, "success")
    assert b["lane_check"]["suggested"] == "lane::sensitive" and b["lane_check"]["mismatch"]
    assert calls.count("projects/demo%2Fother/merge_requests/3") == 1

    # NOTIFY_SELF_USERS (testing): only listed people hear about their own actions.
    def own_events(users):
        gitlab.get_all, gitlab.get = get_all, get
        server.NOTIFY_SELF_USERS = users
        try:
            return sorted((e["ref"], e["kind"]) for e in server.mr_events(now - timedelta(minutes=10))["events"]
                          if e["to"] == "alice" and e["by"] == "@alice")
        finally:
            server.NOTIFY_SELF_USERS = set()
            gitlab.get_all, gitlab.get = real
    assert own_events({"alice"}) == [("demo/other!3", "assigned"), ("demo/review-test!3", "assigned")]
    assert own_events({"bob.mm"}) == []  # someone else listed: alice still isn't told about herself

    from docent_mcp.notify import message
    text = message(request)
    assert text.startswith("👀 **@alice** wants your eyes on this one\n**[Add (x)(evil)](https://git/demo/other/3)** · `demo/other!3`")
    assert "📏 **+2 −1** in 1 file · ⏱️ ~2 min review · 🟢 pipeline success" in text
    assert "maybe `lane::sensitive`?" in text and "summarize demo/other!3" in text
    assert text.count("](") == 1  # only the MR link: description/title can't inject links or images
    assert "Adds x" not in text and "\n>" not in text  # no description quote: the 🤖 summary reads it instead
    assert b["summary_input"]["description"].startswith("Adds x.")
    assert b["summary_input"]["files"] == ["app/db/migrations/001.py (+2 -1)"] and "+a" in b["summary_input"]["diff"]

    from docent_mcp import notify
    os.environ.pop("LLM_API_KEY", None)
    assert notify.summarize(b) is None  # no LLM configured: the DM still goes out, without a summary
    lines = message(request, "Adds x. Risk: the migration.").split("\n")
    assert lines[1].startswith("**[Add") and lines[3] == "> 🤖 Adds x. Risk: the migration." and lines[4] == ""

    from docent_mcp.notify import message
    from docent_mcp.notify import database_url
    assert database_url("postgresql+asyncpg://u:p@h/db") == "postgresql://u:p@h/db"
    assert database_url("postgres://u:p@h/db") == "postgres://u:p@h/db"

    assert message({**events[0], "title": "Add [x](evil)\n@channel"}).count("](") == 1


def test_due_and_slots():
    from datetime import timezone

    from docent_mcp.notify import due_slots

    # Wednesday 16:00 + 2 working hours -> Saturday 10:00 (Thu/Fri off)
    assert policy.add_working_hours(datetime(2026, 10, 14, 16, tzinfo=T), 2) == datetime(2026, 10, 17, 10, tzinfo=T)
    assert policy.add_working_hours(datetime(2026, 10, 10, 7, tzinfo=T), 4) == datetime(2026, 10, 10, 13, tzinfo=T)
    sat = lambda h: datetime(2026, 10, 10, h, 30, tzinfo=T).astimezone(timezone.utc)
    assert due_slots(sat(8)) == []
    assert due_slots(sat(9)) == [("digest", "digest:2026-10-10:9")]
    assert [s for _, s in due_slots(sat(15))] == ["digest:2026-10-10:9", "sla:2026-10-10:11", "sla:2026-10-10:15"]
    assert due_slots(sat(17)) == [] and due_slots(datetime(2026, 10, 15, 10, tzinfo=T)) == []  # after hours, Thursday


def test_digest_text():
    from docent_mcp.notify import digest, sla_nudge

    item = {"ref": "g/r!1", "url": "u", "title": "T", "roles": ["review"], "working_hours_waiting": 9.5,
            "sla_working_hours": 8, "sla_breached": True, "first_review_due_at": "2026-10-10T13:00:00+03:30",
            "estimated_review_minutes": 12}
    assert digest([]) is None  # nothing waiting: no message at all
    text = digest([item, {**item, "ref": "g/r!2", "sla_breached": False, "roles": ["assigned"]}])
    assert text.splitlines()[0] == "☀️ **Morning!** You've got **2 MRs** waiting · ⏱️ ~24 min in total"
    assert "- **[T](u)** · `g/r!1`\n  👀 to review · waiting 9.5h · 🔴 past 8h SLA · ⏱️ ~12 min" in text
    assert "📌 assigned · waiting 9.5h · ⏳ due Sat 13:00" in text
    assert sla_nudge(item) == ("⏰ **Friendly nudge**, this one's still waiting for a first review\n**[T](u)** · `g/r!1`\n"
                              "⏳ waiting **9.5h** (SLA 8h) · ⏱️ ~12 min")


def note(who, at, body="hm", system=False, **extra):
    return {"id": hash((who, at, body)) & 0xFFFF, "author": {"username": who}, "created_at": at, "updated_at": at,
            "body": body, "system": system, **extra}


def test_comment_events():
    from datetime import timedelta, timezone

    from docent_mcp import server
    from docent_mcp.notify import message

    now = datetime.now(timezone.utc)
    old, new = (now - timedelta(minutes=30)).isoformat(), (now - timedelta(minutes=1)).isoformat()
    mr = {"iid": 4, "title": "T", "web_url": "https://git/demo/other/4", "state": "opened", "author": {"username": "alice"},
          "references": {"full": "demo/other!4"}, "labels": [], "created_at": old}
    thread_start = note("bob", old, "SECRET why is this here?", type="DiscussionNote")
    alice_reply = note("alice", new, "SECRET because", type="DiscussionNote")
    resolved = note("bob", old, "SECRET nit", type="DiffNote", resolvable=True, resolved=True,
                    resolved_by={"username": "alice"}, resolved_at=new)
    resolved["updated_at"] = new  # resolving touches the note
    comment = note("bob", new, "SECRET looks good overall")
    bot = note("project_4_bot_x", new, "SECRET coverage 80%")
    notes = [comment, bot, resolved, alice_reply, thread_start]  # newest updated first; thread_start is too old
    discussions = [{"notes": [thread_start, alice_reply]}, {"notes": [resolved]}, {"notes": [comment]}, {"notes": [bot]}]
    calls = []
    real = gitlab.get_all, gitlab.get

    def get_all(path, **q):
        calls.append(path)
        if path.startswith("projects/") and path.endswith("/merge_requests"):
            return [mr] if path.startswith("projects/demo%2Fother/") else []
        return discussions if path.endswith("/discussions") else []

    def get(path, **q):
        assert q["order_by"] == "updated_at"
        return notes, {}

    gitlab.get_all, gitlab.get = get_all, get
    try:
        events = server.mr_events(now - timedelta(minutes=10))["events"]
    finally:
        gitlab.get_all, gitlab.get = real
    got = sorted((e["kind"], e["to"], e["by"]) for e in events)
    # alice replied in bob's thread and resolved bob's other one; bob commented on alice's MR.
    # Bots are ignored, nobody hears about their own comment, and the old thread start isn't re-sent.
    assert got == [("commented", "alice", "@bob.mm"), ("replied", "bob.mm", "@alice"), ("resolved", "bob.mm", "@alice")], got
    assert calls.count("projects/demo%2Fother/merge_requests/4/discussions") == 1  # read once, only because needed
    assert all(e["brief"] is None and e["actor"] in ("bob", "alice") for e in events)
    for e in events:  # comment text never reaches a DM
        text = message(e)
        assert "SECRET" not in text and text.count("](") == 1, text


def test_throttle():
    """Postgres-backed throttle behaviour (needs TEST_DATABASE_URL; CI supplies it)."""
    from datetime import timezone

    from docent_mcp import notify

    with _test_database("test_throttle") as db:
        if db is None:
            return

        def event(id_, kind="commented", actor="bob"):
            return {"id": f"{id_}:alice", "kind": kind, "to": "alice", "by": f"@{actor}", "actor": actor, "brief": None,
                    "at": "", "ref": "demo/other!4", "title": "T", "url": "u"}

        def poll(*events):
            until = datetime.now(timezone.utc).isoformat()
            notify.call = lambda *a, **k: {"events": list(events), "until": until}
            notify.collect(db, "http://events", "t", {"alice"})
            return [r[0] for r in db.execute("SELECT id FROM docent_notifications WHERE message <> 'throttled' ORDER BY id")]

        real = notify.call
        try:
            # A review session: three comments and a reply by bob within minutes -> one DM.
            assert poll(event(1), event(2), event(3, "replied")) == ["1:alice"]
            assert poll(event(2), event(4)) == ["1:alice"]  # next poll overlaps: still quiet
            assert poll(event(5, actor="carol")) == ["1:alice", "5:alice"]  # someone else: own window
            assert poll(event(6, "resolved")) == ["1:alice", "5:alice", "6:alice"]  # resolves: own window
            # 16 minutes after the DM: the next comment is told again.
            db.execute("UPDATE docent_notifications SET created_at = now() - interval '16 minutes'")
            db.commit()
            assert poll(event(7)) == ["1:alice", "5:alice", "6:alice", "7:alice"]
        finally:
            notify.call = real


def test_ball_with_author():
    from docent_mcp.server import ball_with_author

    t = lambda m: f"2026-10-18T10:{m:02d}:00Z"  # noqa: E731
    assert not ball_with_author([], "alice", "bob")  # bob hasn't looked yet: waiting for bob
    assert ball_with_author([note("bob", t(1))], "alice", "BOB")  # bob commented, alice silent
    assert ball_with_author([note("bob", t(1), "requested changes", system=True)], "alice", "bob")
    assert not ball_with_author([note("bob", t(1)), note("alice", t(2), "fixed")], "alice", "bob")  # alice answered
    assert not ball_with_author([note("bob", t(1)), note("alice", t(2), "added 2 commits", system=True)], "alice", "bob")
    resolved = note("bob", t(1), resolvable=True, resolved=True, resolved_by={"username": "alice"}, resolved_at=t(3))
    assert not ball_with_author([resolved], "alice", "bob")  # alice resolved bob's thread
    assert ball_with_author([note("alice", t(1)), note("bob", t(2))], "alice", "bob")  # bob commented after
    assert ball_with_author([note("bob", t(1)), note("project_7_bot_x", t(2))], "alice", "bob")  # bots don't answer
    assert not ball_with_author([note("bob", t(1), "assigned to @bob", system=True)], "alice", "bob")  # not a review
    assert not ball_with_author([note("alice", t(1))], "alice", "alice")


def test_waiting():
    from datetime import timedelta, timezone

    from docent_mcp import server

    created = datetime.now(timezone.utc).isoformat()
    later = (datetime.now(timezone.utc) + timedelta(minutes=1)).isoformat()

    def mr(project, iid, author="alice"):
        return {"iid": iid, "title": "t", "web_url": "u", "author": {"username": author}, "labels": [],
                "created_at": created, "references": {"full": f"{project}!{iid}"}}

    calls = []

    def get_all(path, **q):
        calls.append(path)
        if path.endswith("/notes"):  # bob commented, alice hasn't answered: not waiting for bob
            if path.endswith("/6/notes"):
                return [note("bob", created, "nit: rename this")]
            if path.endswith("/7/notes"):  # bob commented, alice answered: waiting for bob again
                return [note("bob", created, "nit"), note("alice", later, "done")]
            return []
        if path.startswith("projects/") and path.endswith("/merge_requests"):
            project = path.split("/")[1].replace("%2F", "/")
            if project != "demo/other":
                return []
            if q.get("reviewer_username") == "bob":
                return [mr("demo/other", 1), mr("demo/other", 2), mr("demo/other", 6), mr("demo/other", 7)]
            if q.get("assignee_username") == "bob":
                return [mr("demo/other", 4), mr("demo/other", 5, author="bob")]  # own MR: not "waiting for you"
        return []

    def get(path, **q):  # bob already reviewed !2
        return [{"user": {"username": "bob"}, "state": "reviewed" if "/2/" in path else "unreviewed"}], {}

    real = gitlab.get_all, gitlab.get
    gitlab.get_all, gitlab.get = get_all, get
    try:
        waiting, incomplete = server.waiting()
    finally:
        gitlab.get_all, gitlab.get = real
    assert incomplete == []
    assert sorted(i["ref"] for i in waiting["bob.mm"]) == ["demo/other!1", "demo/other!4", "demo/other!7"]
    assert waiting["alice"] == []
    # Only the caller's / people's allowed projects are listed, never an instance-wide list.
    assert not any("secret" in path for path in calls)
    assert all(path == "merge_requests" or path.startswith("projects/demo%2F") for path in calls)


def test_pending():
    from datetime import timezone

    from docent_mcp import server

    created = datetime.now(timezone.utc).isoformat()

    def mr(project, iid, draft=False):
        return {"iid": iid, "title": "t", "web_url": "u", "author": {"username": "alice"}, "labels": [],
                "created_at": created, "draft": draft, "references": {"full": f"{project}!{iid}"}}

    calls = []

    def get_all(path, **q):
        calls.append(path)
        if path.startswith("projects/") and path.endswith("/merge_requests"):
            project = path.split("/")[1].replace("%2F", "/")
            if q.get("reviewer_username"):  # "my reviews": one listing per allowed project
                assert q["reviewer_username"] == "bob"
                return [mr("demo/other", 1), mr("demo/other", 8)] if project == "demo/other" else []
            if q.get("assignee_username"):
                return []
            if project == "demo/other":  # digest: one call per project
                return [mr("demo/other", 1), mr("demo/other", 5, draft=True)]
            return [mr(project, 1)] if project == "demo/review-test" else []
        if path.endswith("/8/notes"):  # bob commented on !8 and alice hasn't answered: not in bob's list
            return [note("bob", created, "why?")]
        return []  # diffs, notes

    def get(path, **q):
        return [{"user": {"username": "bob"}, "state": "unreviewed"}], {}

    real = gitlab.get_all, gitlab.get
    gitlab.get_all, gitlab.get = get_all, get
    try:
        mine, incomplete = server._pending(["demo/other"], people.GITLAB_USERNAME["bob.mm"])
        assert incomplete == []
        assert [f["ref"] for f in mine] == ["demo/other!1"]
        assert mine[0]["reviewers"] == [{"username": "bob", "person": "bob.mm", "mention": "@bob.mm",
                                         "state": "unreviewed"}]
        assert mine[0]["author"] == {"username": "alice", "person": "alice", "mention": "@alice"}
        all_items, incomplete = server._pending(["demo/other", "demo/review-test"])
        assert incomplete == []
        assert [f["ref"] for f in all_items] == ["demo/other!1", "demo/review-test!1"]  # drafts skipped
        assert not any("secret" in path for path in calls)
        assert not any(path == "merge_requests" for path in calls)  # never an instance-wide list
    finally:
        gitlab.get_all, gitlab.get = real


_READINESS_PATH = "projects/demo%2Freview-test/merge_requests/42"
_USE_DEFAULT = object()


def _ready_mr(**updates):
    mr = {
        "iid": 42, "title": "Add search", "state": "opened", "draft": False,
        "web_url": "https://gitlab.example/demo/review-test/-/merge_requests/42",
        "source_branch": "feat/search", "target_branch": "main",
        "has_conflicts": False, "merge_status": "can_be_merged", "detailed_merge_status": "mergeable",
        "head_pipeline": {"id": 7, "status": "success", "web_url": "https://gitlab.example/pipelines/7"},
    }
    mr.update(updates)
    return mr


_READY_APPROVALS = {"approvals_required": 1, "approvals_left": 0,
                    "approved_by": [{"user": {"username": "bob"}}]}
_READY_REVIEWERS = [{"user": {"username": "bob"}, "state": "approved"}]
_READY_DISCUSSIONS = [{"notes": [
    {"body": "nit", "resolvable": True, "resolved": True},
    {"body": "thanks", "resolvable": False, "resolved": False},
]}]
_READY_DIFFS = [{"old_path": "src/app.py", "new_path": "src/app.py",
                 "new_file": False, "deleted_file": False, "renamed_file": False, "diff": "+x"}]


def _readiness(mr=None, approvals=_USE_DEFAULT, discussions=_USE_DEFAULT, diffs=_USE_DEFAULT,
               reviewers=_USE_DEFAULT):
    from docent_mcp import server

    mr = _ready_mr() if mr is None else mr
    approvals = _READY_APPROVALS if approvals is _USE_DEFAULT else approvals
    discussions = _READY_DISCUSSIONS if discussions is _USE_DEFAULT else discussions
    diffs = _READY_DIFFS if diffs is _USE_DEFAULT else diffs
    reviewers = _READY_REVIEWERS if reviewers is _USE_DEFAULT else reviewers

    def get(path, **q):
        if path == _READINESS_PATH:
            if isinstance(mr, Exception):
                raise mr
            return mr, {}
        if path == f"{_READINESS_PATH}/approvals":
            if isinstance(approvals, Exception):
                raise approvals
            return approvals, {}
        if path == f"{_READINESS_PATH}/reviewers":
            if isinstance(reviewers, Exception):
                raise reviewers
            return reviewers, {}
        if path == f"{_READINESS_PATH}/discussions":
            if isinstance(discussions, Exception):
                raise discussions
            return discussions, {}
        if path == f"{_READINESS_PATH}/diffs":
            if isinstance(diffs, Exception):
                raise diffs
            return diffs, {}
        raise AssertionError(f"unexpected GET {path}")

    real = gitlab.get
    gitlab.get = get  # readiness paginates through the shared gitlab.get_all implementation
    try:
        return server.mr_readiness(project="demo/review-test", iid=42, caller="alice",
                                   caller_proof=server.sign("alice"))
    finally:
        gitlab.get = real


def _codes(items):
    return [item["code"] for item in items]


def _tool_raises(**kwargs):
    from mcp.server.mcpserver.exceptions import ToolError

    from docent_mcp import server
    try:
        server.mr_readiness(**kwargs)
    except ToolError as exc:
        return str(exc)
    return None


def test_readiness_ready_and_review_vs_merge():
    report = _readiness()
    assert report["merge_request"] == {
        "ref": "demo/review-test!42", "project": "demo/review-test", "iid": 42, "title": "Add search",
        "state": "opened", "draft": False, "url": "https://gitlab.example/demo/review-test/-/merge_requests/42",
        "source_branch": "feat/search", "target_branch": "main",
    }
    assert report["review_readiness"] == {"status": "ready", "reasons": []}
    assert report["merge_readiness"] == {"status": "ready", "reasons": []}
    assert report["blockers"] == [] and report["warnings"] == [] and report["notes"] == []
    assert report["pipeline"]["status"] == "passed" and report["pipeline"]["raw_status"] == "success"
    assert report["mergeability"]["conflicts"] is False and report["mergeability"]["state"] == "available"
    assert report["approvals"] == {"state": "available", "required": 1, "received": 1, "remaining": 0,
                                   "satisfied": True, "reason": None}
    assert report["reviewers"] == {"state": "available", "total": 1, "requested_changes": [],
                                   "items": [{"username": "bob", "state": "approved"}], "reason": None}
    assert report["discussions"]["state"] == "available"
    assert report["discussions"]["unresolved"] == 0 and report["discussions"]["all_resolved"] is True
    assert report["changes"]["total_files"] == 1 and report["changes"]["modified"] == 1
    assert report["data_completeness"]["state"] == "complete"
    assert report["data_completeness"]["complete"] is True
    assert "computed_at" in report

    # Ready for review while blocked from merging: failed pipeline only blocks merge readiness.
    report = _readiness(mr=_ready_mr(head_pipeline={"id": 8, "status": "failed"}))
    assert report["review_readiness"]["status"] == "ready"
    assert report["merge_readiness"]["status"] == "not_ready"
    assert _codes(report["blockers"]) == ["pipeline_failed"]

    # Draft blocks both; review and merge readiness stay separate fields.
    report = _readiness(mr=_ready_mr(draft=True))
    assert report["review_readiness"]["status"] == "not_ready"
    assert report["merge_readiness"]["status"] == "not_ready"
    assert _codes(report["review_readiness"]["reasons"]) == ["draft_mr"]
    assert _codes(report["blockers"]) == ["draft_mr"]

    # Closed MRs are ready for neither.
    report = _readiness(mr=_ready_mr(state="closed"))
    assert report["review_readiness"]["status"] == "not_ready"
    assert report["merge_readiness"]["status"] == "not_ready"
    assert _codes(report["blockers"]) == ["mr_not_open"]

    # Unknown draft metadata never becomes ready; legacy work_in_progress is accepted as draft evidence.
    mr = _ready_mr()
    del mr["draft"]
    report = _readiness(mr=mr)
    assert report["review_readiness"]["status"] == "unknown"
    assert report["merge_readiness"]["status"] == "unknown"
    assert _codes(report["warnings"]) == ["draft_status_unknown"]
    assert report["data_completeness"]["incomplete_sources"] == ["merge_request"]
    legacy = _ready_mr(work_in_progress=True)
    del legacy["draft"]
    report = _readiness(mr=legacy)
    assert _codes(report["blockers"]) == ["draft_mr"]


def test_readiness_pipeline_states():
    cases = {
        "failed": ("not_ready", "pipeline_failed", False),
        "canceled": ("not_ready", "pipeline_canceled", False),
        "running": ("not_ready", "pipeline_running", False),
        "pending": ("not_ready", "pipeline_pending", False),
        "created": ("not_ready", "pipeline_pending", False),
        "waiting_for_resource": ("not_ready", "pipeline_pending", False),
        "skipped": ("unknown", "pipeline_not_passed", False),
        "manual": ("unknown", "pipeline_not_passed", False),
        "unrecognized": ("unknown", "pipeline_unknown", True),
    }
    for raw, (status, code, incomplete) in cases.items():
        report = _readiness(mr=_ready_mr(head_pipeline={"id": 9, "status": raw}))
        assert report["review_readiness"]["status"] == "ready", raw
        assert report["merge_readiness"]["status"] == status, raw
        if status == "not_ready":
            assert _codes(report["blockers"]) == [code], raw
        else:
            assert report["blockers"] == [] and _codes(report["warnings"]) == [code], raw
        assert ("pipeline" in report["data_completeness"]["incomplete_sources"]) is incomplete, raw

    # A project without CI: when GitLab positively reports mergeable, a missing pipeline is only a note.
    report = _readiness(mr=_ready_mr(head_pipeline=None))
    assert report["pipeline"]["status"] == "no_pipeline"
    assert report["review_readiness"]["status"] == "ready"
    assert report["merge_readiness"]["status"] == "ready"
    assert report["blockers"] == [] and report["warnings"] == []
    assert _codes(report["notes"]) == ["pipeline_missing"]
    assert report["data_completeness"]["complete"] is True

    # ...but a missing pipeline is still a warning (unknown) when GitLab does not say mergeable.
    for update in ({"detailed_merge_status": "checking"}, {"detailed_merge_status": "ci_must_pass"}):
        report = _readiness(mr=_ready_mr(head_pipeline=None, **update))
        assert report["merge_readiness"]["status"] != "ready", update
        assert "pipeline_missing" in _codes(report["warnings"]), update
        assert "pipeline_missing" not in _codes(report["notes"]), update
    mr = _ready_mr(head_pipeline=None)
    for key in ("has_conflicts", "merge_status", "detailed_merge_status"):
        del mr[key]
    report = _readiness(mr=mr)
    assert report["merge_readiness"]["status"] == "unknown"
    assert "pipeline_missing" in _codes(report["warnings"])

    report = _readiness(mr=_ready_mr(head_pipeline="broken"))
    assert report["pipeline"]["status"] == "unknown" and report["pipeline"]["reason"] == "invalid_response"
    assert report["merge_readiness"]["status"] == "unknown"
    assert _codes(report["warnings"]) == ["pipeline_unknown"]


def test_readiness_conflicts_and_mergeability():
    report = _readiness(mr=_ready_mr(has_conflicts=True, detailed_merge_status="conflict"))
    assert report["review_readiness"]["status"] == "ready"
    assert report["merge_readiness"]["status"] == "not_ready"
    assert _codes(report["blockers"]) == ["merge_conflicts"]
    assert report["blockers"][0]["evidence"]["conflicts"] is True

    mr = _ready_mr(merge_status="cannot_be_merged")
    del mr["has_conflicts"]
    del mr["detailed_merge_status"]
    report = _readiness(mr=mr)
    assert report["mergeability"]["conflicts"] is True
    assert _codes(report["blockers"]) == ["merge_conflicts"]

    # Older GitLab without detailed_merge_status can still establish that there are no conflicts.
    mr = _ready_mr(merge_status="can_be_merged")
    del mr["has_conflicts"]
    del mr["detailed_merge_status"]
    report = _readiness(mr=mr)
    assert report["mergeability"]["conflicts"] is False
    assert report["merge_readiness"]["status"] == "ready"

    report = _readiness(mr=_ready_mr(detailed_merge_status="checking"))
    assert report["mergeability"]["pending_check"] is True
    assert report["merge_readiness"]["status"] == "unknown"
    assert _codes(report["warnings"]) == ["mergeability_checking"]
    assert "mergeability" in report["data_completeness"]["incomplete_sources"]

    # Temporary GitLab merge states belong with "checking", not as blockers.
    for temporary in ("preparing", "approvals_syncing", "unchecked"):
        report = _readiness(mr=_ready_mr(detailed_merge_status=temporary))
        assert report["mergeability"]["pending_check"] is True, temporary
        assert report["mergeability"]["state"] == "partial", temporary
        assert report["merge_readiness"]["status"] == "unknown", temporary
        assert report["blockers"] == [] and _codes(report["warnings"]) == ["mergeability_checking"], temporary
        assert "mergeability" in report["data_completeness"]["incomplete_sources"], temporary

    mr = _ready_mr()
    for key in ("has_conflicts", "merge_status", "detailed_merge_status"):
        del mr[key]
    report = _readiness(mr=mr)
    assert report["mergeability"]["state"] == "unknown"
    assert report["merge_readiness"]["status"] == "unknown"
    assert _codes(report["warnings"]) == ["mergeability_unknown"]

    report = _readiness(mr=_ready_mr(detailed_merge_status="need_rebase"))
    assert report["mergeability"]["rebase_required"] is True
    assert report["merge_readiness"]["status"] == "not_ready"
    assert _codes(report["blockers"]) == ["mergeability_blocked"]
    assert report["blockers"][0]["evidence"] == {"detailed_merge_status": "need_rebase"}


def test_readiness_approvals():
    report = _readiness(approvals={"approvals_required": 2, "approved_by": [{"user": {"username": "bob"}}]})
    assert report["review_readiness"]["status"] == "ready"
    assert report["merge_readiness"]["status"] == "not_ready"
    assert _codes(report["blockers"]) == ["approvals_insufficient"]
    assert report["approvals"] == {"state": "available", "required": 2, "received": 1, "remaining": 1,
                                   "satisfied": False, "reason": None}
    assert report["blockers"][0]["evidence"] == {"received": 1, "required": 2}

    report = _readiness(approvals={"approvals_required": 2, "approved_by": [
        {"user": {"username": "bob"}}, {"user": {"username": "carol"}}, {"user": {"username": "bob"}},
    ]})
    assert report["approvals"]["received"] == 2 and report["approvals"]["satisfied"] is True
    assert report["merge_readiness"]["status"] == "ready"

    report = _readiness(approvals={"approvals_required": 0, "approved_by": []})
    assert report["approvals"]["satisfied"] is True and report["approvals"]["remaining"] == 0
    assert report["merge_readiness"]["status"] == "ready"

    not_found = urllib.error.HTTPError("https://gitlab.example", 404, "Not Found", None, None)
    report = _readiness(approvals=not_found)
    assert report["approvals"] == {"state": "not_configured", "required": None, "received": None,
                                   "remaining": None, "satisfied": None, "reason": "http_404"}
    assert report["merge_readiness"]["status"] == "unknown"
    assert report["blockers"] == [] and _codes(report["warnings"]) == ["approvals_not_configured"]
    assert report["data_completeness"]["incomplete_sources"] == ["approvals"]

    server_error = urllib.error.HTTPError("https://gitlab.example", 500, "Error", None, None)
    report = _readiness(approvals=server_error)
    assert report["approvals"]["state"] == "unavailable" and report["approvals"]["reason"] == "http_500"
    assert report["merge_readiness"]["status"] == "unknown"
    assert _codes(report["warnings"]) == ["approvals_unavailable"]

    for malformed in ({"approved_by": []}, {"approvals_required": 1}, [], None,
                      {"approvals_required": 1, "approved_by": [{"user": {}}]}):
        report = _readiness(approvals=malformed)
        assert report["approvals"]["state"] == "partial", malformed
        assert report["approvals"]["satisfied"] is None, malformed
        assert report["merge_readiness"]["status"] == "unknown", malformed
        assert _codes(report["warnings"]) == ["approvals_partial"], malformed
        assert "approvals" in report["data_completeness"]["incomplete_sources"], malformed


def test_readiness_reviewers_requested_changes():
    # GitLab Free-like: detailed_merge_status stays mergeable while a reviewer requested changes.
    reviewers = [
        {"user": {"username": "alice"}, "state": "approved"},
        {"user": {"username": "carol"}, "state": "requested_changes"},
        {"user": {"username": "dave"}, "state": "reviewed"},
    ]
    report = _readiness(reviewers=reviewers)
    assert report["review_readiness"]["status"] == "ready"  # review happened; merge is what is blocked
    assert report["merge_readiness"]["status"] == "not_ready"
    assert _codes(report["blockers"]) == ["changes_requested"]
    blocker = report["blockers"][0]
    assert blocker["evidence"] == {"reviewers": ["carol"]}
    assert "carol" in blocker["message"]
    assert report["reviewers"]["state"] == "available"
    assert report["reviewers"]["requested_changes"] == ["carol"]
    assert report["reviewers"]["total"] == 3
    assert report["warnings"] == [] and report["notes"] == []
    assert report["data_completeness"]["complete"] is True
    assert report["mergeability"]["detailed_merge_status"] == "mergeable"

    # Multiple reviewers requesting changes are all identified.
    report = _readiness(reviewers=[
        {"user": {"username": "zed"}, "state": "requested_changes"},
        {"user": {"username": "carol"}, "state": "requested_changes"},
        {"user": {"username": "bob"}, "state": "approved"},
    ])
    assert report["reviewers"]["requested_changes"] == ["carol", "zed"]
    assert report["blockers"][0]["evidence"] == {"reviewers": ["carol", "zed"]}

    # Other reviewer states do not block by themselves.
    report = _readiness(reviewers=[
        {"user": {"username": "bob"}, "state": "approved"},
        {"user": {"username": "carol"}, "state": "review_started"},
        {"user": {"username": "dave"}, "state": "reviewed"},
    ])
    assert report["reviewers"]["requested_changes"] == []
    assert report["merge_readiness"]["status"] == "ready"

    # Partial/malformed reviewer data is explicit and never a silent pass.
    report = _readiness(reviewers=[{"user": {"username": "carol"}, "state": "requested_changes"},
                                   {"user": {}}, None, {"user": {"username": "x"}}])
    assert report["reviewers"]["state"] == "partial" and report["reviewers"]["reason"] == "malformed_entries"
    assert report["reviewers"]["requested_changes"] == ["carol"]  # known feedback is not suppressed
    assert _codes(report["blockers"]) == ["changes_requested"]
    assert _codes(report["warnings"]) == ["reviewers_partial"]
    assert report["merge_readiness"]["status"] == "not_ready"
    assert report["data_completeness"]["incomplete_sources"] == ["reviewers"]

    report = _readiness(reviewers=[{"user": {"username": "bob"}}, None])
    assert report["reviewers"]["state"] == "partial" and report["reviewers"]["requested_changes"] == []
    assert report["blockers"] == [] and _codes(report["warnings"]) == ["reviewers_partial"]
    assert report["merge_readiness"]["status"] == "unknown"

    # Unavailable reviewer information: explicit warning, merge readiness cannot be confirmed.
    for failure, reason in (
        (urllib.error.HTTPError("https://gitlab.example", 500, "Error", None, None), "http_500"),
        (urllib.error.HTTPError("https://gitlab.example", 404, "Not Found", None, None), "http_404"),
        (urllib.error.URLError("reviewers down"), "connection_error"),
        ({}, "invalid_response"),
    ):
        report = _readiness(reviewers=failure)
        assert report["reviewers"]["state"] == "unavailable", failure
        assert report["reviewers"]["reason"] == reason, failure
        assert report["reviewers"]["requested_changes"] is None, failure
        assert report["merge_readiness"]["status"] == "unknown", failure
        assert _codes(report["warnings"]) == ["reviewers_unavailable"], failure
        assert report["data_completeness"]["incomplete_sources"] == ["reviewers"], failure

    # Even when /reviewers fails, GitLab's own requested_changes reason is not hidden.
    report = _readiness(mr=_ready_mr(detailed_merge_status="requested_changes"), reviewers={})
    assert _codes(report["blockers"]) == ["mergeability_blocked"]
    assert report["blockers"][0]["evidence"] == {"detailed_merge_status": "requested_changes"}


def test_readiness_community_edition_approvals():
    ce = {"approved": False, "approved_by": [], "user_can_approve": True, "user_has_approved": False}
    report = _readiness(approvals=ce)
    assert report["approvals"] == {"state": "not_configured", "required": None, "received": 0,
                                   "remaining": None, "satisfied": None, "reason": "not_supported"}
    assert report["review_readiness"]["status"] == "ready"
    assert report["merge_readiness"]["status"] == "ready"  # GitLab mergeable stays authoritative
    assert report["blockers"] == [] and report["warnings"] == []
    assert _codes(report["notes"]) == ["approvals_not_configured"]
    assert report["data_completeness"]["complete"] is True
    assert report["data_completeness"]["sources"]["approvals"] == "not_configured"

    # CE with an existing approval still reports the count, but invents no required count.
    ce_approved = {"approved": True, "approved_by": [{"user": {"username": "bob"}}],
                   "user_can_approve": True, "user_has_approved": False}
    report = _readiness(approvals=ce_approved)
    assert report["approvals"]["state"] == "not_configured" and report["approvals"]["received"] == 1
    assert report["approvals"]["required"] is None and report["approvals"]["satisfied"] is None
    assert report["merge_readiness"]["status"] == "ready"

    # CE on an MR GitLab does not report mergeable: other evidence still decides.
    report = _readiness(mr=_ready_mr(detailed_merge_status="not_approved"), approvals=ce)
    assert report["merge_readiness"]["status"] == "not_ready"
    assert _codes(report["blockers"]) == ["mergeability_blocked"]

    # Configured approvals still block when insufficient.
    report = _readiness(approvals={"approvals_required": 2, "approved_by": [{"user": {"username": "bob"}}]})
    assert report["approvals"]["state"] == "available" and report["approvals"]["satisfied"] is False
    assert _codes(report["blockers"]) == ["approvals_insufficient"]

    # Malformed responses are still partial/unavailable, not not_configured.
    for malformed in ({"approved_by": []}, {"approvals_required": 1}, {"approved": "yes", "approved_by": []},
                      {"approved": False, "approved_by": "bad"}, []):
        report = _readiness(approvals=malformed)
        assert report["approvals"]["state"] == "partial", malformed
        assert report["merge_readiness"]["status"] == "unknown", malformed
        assert "approvals" in report["data_completeness"]["incomplete_sources"], malformed

    report = _readiness(approvals=urllib.error.HTTPError("https://gitlab.example", 500, "Error", None, None))
    assert report["approvals"]["state"] == "unavailable" and report["merge_readiness"]["status"] == "unknown"
    report = _readiness(approvals=urllib.error.HTTPError("https://gitlab.example", 404, "Not Found", None, None))
    assert report["approvals"]["state"] == "not_configured" and report["approvals"]["reason"] == "http_404"
    assert report["merge_readiness"]["status"] == "unknown"
    assert _codes(report["warnings"]) == ["approvals_not_configured"]
    assert report["data_completeness"]["incomplete_sources"] == ["approvals"]


def test_readiness_surfaces_gitlab_reasons():
    # Pipeline failure carries GitLab's own YAML error / status detail when provided.
    mr = _ready_mr(head_pipeline={"id": 8, "status": "failed",
                                  "yaml_errors": "jobs:test: needs 'jobs:build'",
                                  "detailed_status": {"text": "Failed"}})
    report = _readiness(mr=mr)
    assert report["pipeline"]["yaml_errors"] == "jobs:test: needs 'jobs:build'"
    assert report["pipeline"]["detail"] == "Failed"
    assert _codes(report["blockers"]) == ["pipeline_failed"]
    assert "jobs:test" in report["blockers"][0]["message"]
    assert report["blockers"][0]["evidence"]["yaml_errors"] == "jobs:test: needs 'jobs:build'"

    # When GitLab provides no extra reason, none is invented.
    report = _readiness(mr=_ready_mr(head_pipeline={"id": 8, "status": "failed"}))
    assert report["pipeline"]["detail"] is None and report["pipeline"]["yaml_errors"] is None
    assert report["blockers"][0]["message"] == "The latest pipeline failed."
    assert "yaml_errors" not in report["blockers"][0]["evidence"]

    # Pipeline failed + GitLab says changes were requested: GitLab's reason is shown too, not hidden.
    report = _readiness(mr=_ready_mr(head_pipeline={"id": 8, "status": "failed"},
                                     detailed_merge_status="requested_changes"), reviewers=[])
    assert _codes(report["blockers"]) == ["pipeline_failed", "mergeability_blocked"]
    assert report["blockers"][1]["evidence"] == {"detailed_merge_status": "requested_changes"}
    assert report["mergeability"]["detailed_merge_status"] == "requested_changes"

    # When the reviewer blocker already explains it, GitLab's reason is attached as evidence there.
    report = _readiness(mr=_ready_mr(head_pipeline={"id": 8, "status": "failed"},
                                     detailed_merge_status="requested_changes"),
                        reviewers=[{"user": {"username": "carol"}, "state": "requested_changes"}])
    assert _codes(report["blockers"]) == ["pipeline_failed", "changes_requested"]
    assert report["blockers"][1]["evidence"] == {"reviewers": ["carol"],
                                                 "detailed_merge_status": "requested_changes"}

    # A blocking status not covered by another signal is still a blocker alongside existing ones.
    report = _readiness(mr=_ready_mr(head_pipeline={"id": 8, "status": "failed"},
                                     detailed_merge_status="need_rebase"))
    assert _codes(report["blockers"]) == ["pipeline_failed", "mergeability_blocked"]
    assert report["blockers"][1]["evidence"] == {"detailed_merge_status": "need_rebase"}

    # A covered status does not duplicate the same cause as a second blocker.
    report = _readiness(mr=_ready_mr(head_pipeline={"id": 8, "status": "failed"},
                                     detailed_merge_status="ci_must_pass"))
    assert _codes(report["blockers"]) == ["pipeline_failed"]
    assert report["blockers"][0]["evidence"]["detailed_merge_status"] == "ci_must_pass"


def test_readiness_discussions():
    discussions = [
        {"notes": [{"resolvable": True, "resolved": False}, {"resolvable": True, "resolved": False}]},
        {"notes": [{"resolvable": True, "resolved": True}]},
        {"notes": [{"resolvable": False, "resolved": False, "body": "looks good"}]},
        {"notes": [{"system": True, "body": "assigned to @alice"}]},
    ]
    report = _readiness(discussions=discussions)
    assert report["discussions"] == {"state": "available", "total": 4, "unresolved": 1,
                                     "all_resolved": False, "reason": None}
    assert report["review_readiness"]["status"] == "ready"
    assert report["merge_readiness"]["status"] == "not_ready"
    assert _codes(report["blockers"]) == ["unresolved_discussions"]
    assert report["blockers"][0]["evidence"] == {"unresolved": 1, "total": 4}

    # Ordinary comments and resolved threads are not unresolved discussions.
    report = _readiness(discussions=[{"notes": [{"resolvable": False, "resolved": False},
                                                 {"resolvable": True, "resolved": True}]}])
    assert report["discussions"]["unresolved"] == 0 and report["discussions"]["all_resolved"] is True
    assert report["merge_readiness"]["status"] == "ready"

    report = _readiness(discussions=[])
    assert report["discussions"] == {"state": "available", "total": 0, "unresolved": 0,
                                     "all_resolved": True, "reason": None}
    assert report["merge_readiness"]["status"] == "ready"

    for malformed in ([None], [{"notes": "bad"}], [{"notes": [None]}]):
        report = _readiness(discussions=malformed)
        assert report["discussions"]["state"] == "partial", malformed
        assert report["discussions"]["all_resolved"] is None, malformed
        assert report["merge_readiness"]["status"] == "unknown", malformed
        assert _codes(report["warnings"]) == ["discussions_partial"], malformed
        assert "discussions" in report["data_completeness"]["incomplete_sources"], malformed

    report = _readiness(discussions={})
    assert report["discussions"]["state"] == "unavailable"
    assert report["discussions"]["reason"] == "invalid_response"
    assert report["merge_readiness"]["status"] == "unknown"
    assert _codes(report["warnings"]) == ["discussions_unavailable"]


def test_readiness_changes_and_partial_api_failures():
    diffs = [
        {"old_path": "db/migrations/001_init.sql", "new_path": "db/migrations/001_init.sql", "new_file": True},
        {"old_path": "src/auth/login.py", "new_path": "src/auth/login.py", "new_file": False},
        {"old_path": "tests/test_old.py", "new_path": "tests/test_old.py", "deleted_file": True},
        {"old_path": "src/payment.py", "new_path": "src/billing/payment.py", "renamed_file": True},
    ]
    report = _readiness(diffs=diffs)
    changes = report["changes"]
    assert changes["state"] == "available"
    assert (changes["total_files"], changes["added"], changes["modified"], changes["deleted"]) == (4, 1, 2, 1)
    assert changes["sensitive_paths"] == policy.sensitive_paths(
        ["db/migrations/001_init.sql", "src/auth/login.py", "tests/test_old.py",
         "src/payment.py", "src/billing/payment.py"])
    assert changes["migration_paths"] == ["db/migrations/001_init.sql"]
    assert changes["test_paths"] == ["tests/test_old.py"]
    assert report["merge_readiness"]["status"] == "ready"  # change signals are informational, not gates

    report = _readiness(diffs=[])
    assert report["changes"]["state"] == "empty" and report["changes"]["total_files"] == 0
    assert report["changes"]["test_paths"] == [] and report["warnings"] == []
    assert report["data_completeness"]["state"] == "complete"
    assert report["merge_readiness"]["status"] == "ready"

    # A malformed diff entry makes the change summary partial instead of silently claiming completeness.
    report = _readiness(diffs=[None, {"old_path": None, "new_path": None}, {"new_path": "src/ok.py"}])
    assert report["changes"]["state"] == "partial"
    assert report["changes"]["total_files"] == 1 and report["changes"]["reason"] == "malformed_entries"
    assert report["merge_readiness"]["status"] == "unknown"
    assert _codes(report["warnings"]) == ["changes_partial"]
    assert "changes" in report["data_completeness"]["incomplete_sources"]

    report = _readiness(
        discussions=urllib.error.URLError("discussions down"),
        diffs=urllib.error.HTTPError("https://gitlab.example", 500, "Error", None, None),
    )
    assert report["discussions"]["state"] == "unavailable" and report["discussions"]["reason"] == "connection_error"
    assert report["changes"]["state"] == "unavailable" and report["changes"]["reason"] == "http_500"
    assert report["blockers"] == []
    assert _codes(report["warnings"]) == ["discussions_unavailable", "changes_unavailable"]
    assert report["merge_readiness"]["status"] == "unknown"
    assert report["data_completeness"]["incomplete_sources"] == ["discussions", "changes"]

    report = _readiness(diffs={})
    assert report["changes"]["state"] == "unavailable"
    assert report["changes"]["reason"] == "invalid_response"
    assert report["merge_readiness"]["status"] == "unknown"


def test_readiness_auth_identifiers_and_bad_responses():
    from docent_mcp import server

    calls = []

    def fail_get(*args, **kwargs):
        calls.append("get")
        raise AssertionError("GitLab must not be called")

    def fail_get_all(*args, **kwargs):
        calls.append("get_all")
        raise AssertionError("GitLab must not be called")

    real = gitlab.get, gitlab.get_all
    gitlab.get, gitlab.get_all = fail_get, fail_get_all
    try:
        proof = server.sign("alice")
        error = _tool_raises(project="secret/repo", iid=42, caller="alice", caller_proof=proof)
        assert error and "not available to you" in error
        error = _tool_raises(project="demo/review-test", iid=42, caller="alice", caller_proof="wrong")
        assert error == "unverified caller"
        error = _tool_raises(project="demo/review-test", iid=42, caller="alice", caller_proof="")
        assert error == "unverified caller"
        for project in ("", "   ", 123, None):
            error = _tool_raises(project=project, iid=42, caller="alice", caller_proof=proof)
            assert error and "project must be" in error, project
        for iid in (0, -1, True, "42", None):
            error = _tool_raises(project="demo/review-test", iid=iid, caller="alice", caller_proof=proof)
            assert error and "iid must be" in error, iid
        assert calls == []
    finally:
        gitlab.get, gitlab.get_all = real

    # Malformed or missing MR responses fail closed rather than producing a readiness report.
    for payload, expected in (({}, "missing state"), ({"state": ""}, "missing state"),
                              (None, "invalid merge request response"), ([], "invalid merge request response")):
        def get(path, **q):
            return payload, {}
        real = gitlab.get, gitlab.get_all
        gitlab.get, gitlab.get_all = get, lambda *a, **k: []
        try:
            from docent_mcp import readiness
            try:
                readiness.analyze("demo/review-test", 42, ["demo/review-test"])
                raise AssertionError("invalid MR response accepted")
            except ValueError as exc:
                assert expected in str(exc)
        finally:
            gitlab.get, gitlab.get_all = real


def test_readiness_read_only_endpoints():
    from docent_mcp import server

    requested = []

    def get(path, **q):
        if path.endswith("/discussions") or path.endswith("/diffs"):
            assert q == {"per_page": 100, "page": 1}  # shared paginated helper
        else:
            assert not q
        requested.append(path)
        if path == _READINESS_PATH:
            return _ready_mr(), {}
        if path == f"{_READINESS_PATH}/approvals":
            return _READY_APPROVALS, {}
        if path == f"{_READINESS_PATH}/reviewers":
            return _READY_REVIEWERS, {}
        if path == f"{_READINESS_PATH}/discussions":
            return _READY_DISCUSSIONS, {}
        assert path == f"{_READINESS_PATH}/diffs"
        return _READY_DIFFS, {}

    real = gitlab.get
    gitlab.get = get  # gitlab.get_all stays real and paginates through this mock
    try:
        server.mr_readiness(project="demo/review-test", iid=42, caller="alice",
                            caller_proof=server.sign("alice"))
    finally:
        gitlab.get = real
    assert sorted(requested) == sorted([
        _READINESS_PATH, f"{_READINESS_PATH}/approvals", f"{_READINESS_PATH}/reviewers",
        f"{_READINESS_PATH}/discussions", f"{_READINESS_PATH}/diffs",
    ])


def test_readiness_pagination_completeness():
    from docent_mcp import server

    # Multiple pages are joined; an empty final page is fine.
    pages = {
        1: ([{"notes": [{"resolvable": True, "resolved": False}]}], {"X-Next-Page": "2"}),
        2: ([{"notes": [{"resolvable": True, "resolved": True}]}], {"X-Next-Page": ""}),
    }
    calls = []
    def get_multi(path, **q):
        if path == _READINESS_PATH:
            return _ready_mr(), {}
        if path == f"{_READINESS_PATH}/approvals":
            return _READY_APPROVALS, {}
        if path == f"{_READINESS_PATH}/reviewers":
            return _READY_REVIEWERS, {}
        if path == f"{_READINESS_PATH}/diffs":
            return _READY_DIFFS, {}
        if path == f"{_READINESS_PATH}/discussions":
            calls.append(q["page"])
            return pages[q["page"]]
        raise AssertionError(path)

    real = gitlab.get
    gitlab.get = get_multi  # real get_all reuses the shared bounded pagination
    try:
        report = server.mr_readiness(project="demo/review-test", iid=42, caller="alice",
                                     caller_proof=server.sign("alice"))
    finally:
        gitlab.get = real
    assert calls == [1, 2]
    assert report["discussions"]["state"] == "available"
    assert report["discussions"]["total"] == 2 and report["discussions"]["unresolved"] == 1
    assert report["merge_readiness"]["status"] == "not_ready"
    assert _codes(report["blockers"]) == ["unresolved_discussions"]

    # Hitting the page cap with another page pending must never look complete.
    def get_truncated(path, **q):
        if path == _READINESS_PATH:
            return _ready_mr(), {}
        if path == f"{_READINESS_PATH}/approvals":
            return _READY_APPROVALS, {}
        if path == f"{_READINESS_PATH}/reviewers":
            return _READY_REVIEWERS, {}
        if path == f"{_READINESS_PATH}/discussions":
            return [], {"X-Next-Page": str(q["page"] + 1)}
        if path == f"{_READINESS_PATH}/diffs":
            return _READY_DIFFS, {}
        raise AssertionError(path)

    gitlab.get = get_truncated
    try:
        report = server.mr_readiness(project="demo/review-test", iid=42, caller="alice",
                                     caller_proof=server.sign("alice"))
    finally:
        gitlab.get = real
    assert report["discussions"] == {
        "state": "partial", "total": None, "unresolved": None, "all_resolved": None,
        "reason": "truncated_pagination",
    }
    assert report["merge_readiness"]["status"] == "unknown"
    assert _codes(report["warnings"]) == ["discussions_partial"]
    assert report["data_completeness"]["incomplete_sources"] == ["discussions"]

    # At the page cap exactly with no next page, the result is complete.
    pages_ok = 0
    def get_exact_cap(path, **q):
        nonlocal pages_ok
        if path == _READINESS_PATH:
            return _ready_mr(), {}
        if path == f"{_READINESS_PATH}/approvals":
            return _READY_APPROVALS, {}
        if path == f"{_READINESS_PATH}/reviewers":
            return _READY_REVIEWERS, {}
        if path == f"{_READINESS_PATH}/discussions":
            pages_ok += 1
            if q["page"] < gitlab.MAX_PAGES:
                return [{"notes": []}], {"X-Next-Page": str(q["page"] + 1)}
            return [{"notes": []}], {"X-Next-Page": "0"}
        if path == f"{_READINESS_PATH}/diffs":
            return _READY_DIFFS, {}
        raise AssertionError(path)

    gitlab.get = get_exact_cap
    try:
        report = server.mr_readiness(project="demo/review-test", iid=42, caller="alice",
                                     caller_proof=server.sign("alice"))
    finally:
        gitlab.get = real
    assert pages_ok == gitlab.MAX_PAGES
    assert report["discussions"]["state"] == "available"
    assert report["discussions"]["total"] == gitlab.MAX_PAGES

    # A failed later page makes the source unavailable instead of keeping the partial prefix as final.
    def get_failed_page(path, **q):
        if path == _READINESS_PATH:
            return _ready_mr(), {}
        if path == f"{_READINESS_PATH}/approvals":
            return _READY_APPROVALS, {}
        if path == f"{_READINESS_PATH}/reviewers":
            return _READY_REVIEWERS, {}
        if path == f"{_READINESS_PATH}/discussions":
            if q["page"] == 1:
                return [{"notes": []}], {"X-Next-Page": "2"}
            raise urllib.error.HTTPError("https://gitlab.example", 500, "Error", None, None)
        if path == f"{_READINESS_PATH}/diffs":
            return _READY_DIFFS, {}
        raise AssertionError(path)

    gitlab.get = get_failed_page
    try:
        report = server.mr_readiness(project="demo/review-test", iid=42, caller="alice",
                                     caller_proof=server.sign("alice"))
    finally:
        gitlab.get = real
    assert report["discussions"]["state"] == "unavailable"
    assert report["discussions"]["reason"] == "http_500"
    assert report["merge_readiness"]["status"] == "unknown"
    assert _codes(report["warnings"]) == ["discussions_unavailable"]

    # Diffs pagination is covered by the same completeness rule.
    def get_truncated_diffs(path, **q):
        if path == _READINESS_PATH:
            return _ready_mr(), {}
        if path == f"{_READINESS_PATH}/approvals":
            return _READY_APPROVALS, {}
        if path == f"{_READINESS_PATH}/reviewers":
            return _READY_REVIEWERS, {}
        if path == f"{_READINESS_PATH}/discussions":
            return _READY_DISCUSSIONS, {}
        if path == f"{_READINESS_PATH}/diffs":
            return _READY_DIFFS, {"X-Next-Page": str(q["page"] + 1)}
        raise AssertionError(path)

    gitlab.get = get_truncated_diffs
    try:
        report = server.mr_readiness(project="demo/review-test", iid=42, caller="alice",
                                     caller_proof=server.sign("alice"))
    finally:
        gitlab.get = real
    assert report["changes"]["state"] == "partial"
    assert report["changes"]["reason"] == "truncated_pagination"
    assert report["changes"]["total_files"] is None
    assert report["merge_readiness"]["status"] == "unknown"
    assert report["data_completeness"]["incomplete_sources"] == ["changes"]

    # Invalid pagination headers and non-list pages are not trusted as complete.
    for header in ("not-a-number", "-1", "1"):
        def get_bad_header(path, header=header, **q):
            if path == _READINESS_PATH:
                return _ready_mr(), {}
            if path == f"{_READINESS_PATH}/approvals":
                return _READY_APPROVALS, {}
            if path == f"{_READINESS_PATH}/reviewers":
                return _READY_REVIEWERS, {}
            if path == f"{_READINESS_PATH}/discussions":
                return [{"notes": []}], {"X-Next-Page": header}
            if path == f"{_READINESS_PATH}/diffs":
                return _READY_DIFFS, {}
            raise AssertionError(path)

        gitlab.get = get_bad_header
        try:
            report = server.mr_readiness(project="demo/review-test", iid=42, caller="alice",
                                         caller_proof=server.sign("alice"))
        finally:
            gitlab.get = real
        assert report["discussions"]["reason"] == "invalid_pagination", header
        assert report["discussions"]["state"] == "unavailable", header
        assert report["merge_readiness"]["status"] == "unknown", header

    def get_bad_page(path, **q):
        if path == _READINESS_PATH:
            return _ready_mr(), {}
        if path == f"{_READINESS_PATH}/approvals":
            return _READY_APPROVALS, {}
        if path == f"{_READINESS_PATH}/reviewers":
            return _READY_REVIEWERS, {}
        if path == f"{_READINESS_PATH}/discussions":
            return {"not": "a list"}, {}
        if path == f"{_READINESS_PATH}/diffs":
            return _READY_DIFFS, {}
        raise AssertionError(path)

    gitlab.get = get_bad_page
    try:
        report = server.mr_readiness(project="demo/review-test", iid=42, caller="alice",
                                     caller_proof=server.sign("alice"))
    finally:
        gitlab.get = real
    assert report["discussions"]["state"] == "unavailable"
    assert report["discussions"]["reason"] == "invalid_response"


def test_pagination():
    import urllib.error

    path = "merge_requests"
    pages = {}
    calls = []

    def get(p, **q):
        calls.append((p, q))
        value = pages[(p, q.get("page"))]
        if isinstance(value, Exception):
            raise value
        return value

    def set_pages(p, *data):
        for page, items in enumerate(data, 1):
            pages[(p, page)] = (items, {"X-Next-Page": str(page + 1) if page < len(data) else ""})

    real = gitlab.get
    gitlab.get = get
    try:
        # one page, multiple pages, and an empty page in the middle
        set_pages("one", [1, 2])
        assert gitlab.get_all("one") == [1, 2]
        set_pages("many", [1], [], [2, 3])
        assert gitlab.get_all("many") == [1, 2, 3]
        assert [q["page"] for p, q in calls if p == "many"] == [1, 2, 3]
        assert all(q["per_page"] == 100 for _, q in calls)

        # exactly MAX_PAGES pages that end normally are complete
        set_pages("full", *([[i] for i in range(gitlab.MAX_PAGES)]))
        assert gitlab.get_all("full") == list(range(gitlab.MAX_PAGES))
        assert len([1 for p, _ in calls if p == "full"]) == gitlab.MAX_PAGES

        # one more page exists: refuse to return the partial prefix and don't fetch page 11
        set_pages("too-many", *([[i] for i in range(gitlab.MAX_PAGES + 1)]))
        before = len(calls)
        try:
            gitlab.get_all("too-many")
            raise AssertionError("expected IncompletePaginationError")
        except gitlab.IncompletePaginationError as exc:
            assert (exc.path, exc.fetched, exc.next_page) == ("too-many", gitlab.MAX_PAGES, gitlab.MAX_PAGES + 1)
        assert len(calls) - before == gitlab.MAX_PAGES

        # a failed page never yields a partial result
        pages[("fail", 1)] = ([1], {"X-Next-Page": "2"})
        pages[("fail", 2)] = urllib.error.URLError("page failed")
        try:
            gitlab.get_all("fail")
            raise AssertionError("expected URLError")
        except urllib.error.URLError:
            pass

        # get_recent stops after the page containing the boundary; it never fetches later pages
        set_pages("recent", [3, 2], [1, 0], [-1])
        assert gitlab.get_recent("recent", stop=lambda n: n <= 1) == [3, 2, 1, 0]
        assert [q["page"] for p, q in calls if p == "recent"] == [1, 2]
        set_pages("recent-too-many", *([[3 - i] for i in range(gitlab.MAX_PAGES + 1)]))
        try:
            gitlab.get_recent("recent-too-many", stop=lambda n: False)
            raise AssertionError("expected IncompletePaginationError")
        except gitlab.IncompletePaginationError as exc:
            assert exc.fetched == gitlab.MAX_PAGES and exc.reason == "truncated_pagination"

        # invalid headers never loop or look complete
        for bad in ("not-a-number", "-1", "1", "0x2"):
            pages[("bad-header", 1)] = ([1], {"X-Next-Page": bad})
            try:
                gitlab.get_all("bad-header")
                raise AssertionError(f"expected IncompletePaginationError for {bad!r}")
            except gitlab.IncompletePaginationError as exc:
                assert exc.reason == "invalid_pagination" and exc.fetched == 1, bad

        # "0" is GitLab's way of saying there is no next page
        pages[("zero-next", 1)] = ([1], {"X-Next-Page": "0"})
        assert gitlab.get_all("zero-next") == [1]

        # a non-list page is rejected instead of being treated as items
        pages[("bad-page", 1)] = ({"not": "a list"}, {"X-Next-Page": ""})
        try:
            gitlab.get_all("bad-page")
            raise AssertionError("expected ValueError")
        except ValueError as exc:
            assert "invalid page" in str(exc)
    finally:
        gitlab.get = real


def test_note_pagination_and_event_windows():
    import urllib.error
    from datetime import timedelta, timezone

    from docent_mcp import server

    now = datetime.now(timezone.utc)
    since = now - timedelta(hours=3)  # older than the removed 1-hour clamp: served in bounded windows
    mr = {"iid": 3, "title": "T", "web_url": "https://git/demo/other/3", "state": "opened", "draft": False,
          "author": {"username": "alice"}, "references": {"full": "demo/other!3"}, "labels": [],
          "created_at": (now - timedelta(hours=4)).isoformat()}
    harmless = note("alice", (now - timedelta(minutes=1)).isoformat(), "added 1 commit", system=True)
    approved = note("bob", (now - timedelta(hours=2, minutes=30)).isoformat(),
                    "approved this merge request", system=True)
    pages = {
        1: ([harmless], {"X-Next-Page": "2"}),
        2: ([approved], {"X-Next-Page": ""}),
    }
    notes_calls = []
    merge_queries = []
    real_get, real_get_all = gitlab.get, gitlab.get_all

    def get_all(path, **q):
        if path.startswith("projects/") and path.endswith("/merge_requests"):
            merge_queries.append((path, q))
            return [mr] if path.startswith("projects/demo%2Fother/") else []
        if path.endswith("/diffs") or path.endswith("/notes"):
            return []
        raise AssertionError(f"unexpected get_all {path}")

    def get(path, **q):
        if path.endswith("/notes"):
            notes_calls.append(q["page"])
            value = pages[q["page"]]
            if isinstance(value, Exception):
                raise value
            return value
        raise AssertionError(f"unexpected get {path}")

    gitlab.get, gitlab.get_all = get, get_all
    try:
        result = server.mr_events(since)
        # `since` is honoured, not clamped, and one request covers at most MAX_EVENTS_WINDOW.
        assert merge_queries[0][1]["updated_after"] == since.isoformat()
        assert result["until"] == since + server.MAX_EVENTS_WINDOW
        assert notes_calls == [1, 2]
        assert [(e["kind"], e["to"], e["by"]) for e in result["events"]] == [("approved", "alice", "@bob.mm")]
        assert result["incomplete"] == []

        # Explicit `until` bounds the window; the next call continues from the returned boundary.
        short = server.mr_events(since, until=since + timedelta(minutes=20))
        assert short["until"] == since + timedelta(minutes=20) and short["events"] == []
        second = server.mr_events(short["until"], until=since + timedelta(minutes=40))
        assert second["until"] == since + timedelta(minutes=40)
        assert [(e["kind"], e["to"], e["by"]) for e in second["events"]] == [("approved", "alice", "@bob.mm")]
    finally:
        gitlab.get, gitlab.get_all = real_get, real_get_all

    # A failed note page must fail the whole collection instead of returning partial events.
    pages = {1: ([harmless], {"X-Next-Page": "2"}), 2: urllib.error.URLError("notes failed")}
    notes_calls = []
    gitlab.get, gitlab.get_all = get, get_all
    try:
        try:
            server.mr_events(since)
            raise AssertionError("expected URLError")
        except urllib.error.URLError:
            pass
    finally:
        gitlab.get, gitlab.get_all = real_get, real_get_all

    # A project whose MR listing exceeds MAX_PAGES is skipped and reported; it no longer raises 503.
    def too_many_mrs(path, **q):
        page = int(q["page"])
        data = [{"references": {"full": f"demo/other!{i}"}} for i in range(100)]
        return data, {"X-Next-Page": str(page + 1)}

    gitlab.get = too_many_mrs
    try:
        result = server.mr_events(since)
        assert result["events"] == []
        assert sorted(i["project"] for i in result["incomplete"]) == ["demo/other", "demo/review-test"]
        assert all(i["endpoint"] == "merge_requests" and i["reason"] == "truncated_pagination"
                   and i["fetched"] == 1000 and i["ref"] is None for i in result["incomplete"])
    finally:
        gitlab.get, gitlab.get_all = real_get, real_get_all


def test_events_route_retryable_error():
    import json
    from datetime import timedelta, timezone

    from docent_mcp import server

    since = datetime.now(timezone.utc).isoformat()

    class Request:
        query_params = {"since": since}

    real = server.mr_events
    try:
        def incomplete(_since, _until=None):
            raise gitlab.IncompletePaginationError("merge_requests", 1000, 11)

        server.mr_events = incomplete
        response = asyncio.run(server.events_route(Request()))
        body = json.loads(response.body)
        assert response.status_code == 503 and body["retryable"] is True
        assert "until" not in body and "incomplete GitLab listing" in body["error"]

        until = datetime.now(timezone.utc) + timedelta(seconds=1)
        server.mr_events = lambda _since, _until=None: {
            "until": until, "events": [{"id": "1:alice"}], "incomplete": []}
        response = asyncio.run(server.events_route(Request()))
        body = json.loads(response.body)
        assert response.status_code == 200 and body["events"] == [{"id": "1:alice"}]
        assert body["until"] == until.isoformat() and body["incomplete"] == []

        class BadUntil:
            query_params = {"since": since, "until": "not-a-time"}

        response = asyncio.run(server.events_route(BadUntil()))
        assert response.status_code == 400
    finally:
        server.mr_events = real


def test_diff_completeness():
    from datetime import timezone

    from docent_mcp import notify, server

    assert server._diff_state({"diff": "+x"}) == "available"
    assert server._diff_state({"diff": ""}) == "empty"
    assert server._diff_state({"diff": "+x", "collapsed": True}) == "collapsed"
    assert server._diff_state({"diff": "+x", "too_large": True}) == "too_large"
    assert server._diff_state({}) == "missing"
    mixed = [
        {"old_path": "old_a.py", "new_path": "a.py", "diff": "+add\n-rem"},
        {"old_path": "empty.txt", "new_path": "empty.txt", "diff": ""},
        {"old_path": "big.js", "new_path": "big.js", "collapsed": True, "diff": "SECRET"},
        {"old_path": "huge.bin", "new_path": "huge.bin", "too_large": True, "diff": "SECRET"},
        {"old_path": "gone.py", "new_path": "gone.py"},
    ]
    current = [list(mixed)]
    real_get, real_get_all = gitlab.get, gitlab.get_all
    proof = server.sign("alice")

    def get_all(path, **q):
        if path.endswith("/diffs"):
            return current[0]
        if path.endswith("/notes"):
            return []
        raise AssertionError(f"unexpected get_all {path}")

    def get(path, **q):
        if path.endswith("/reviewers"):
            return [], {}
        if path.endswith("/approvals"):
            return {"approved_by": [], "approvals_left": 1}, {}
        return {"iid": 1, "title": "T", "web_url": "https://git/demo/other/1", "state": "opened", "draft": False,
                "author": {"username": "alice"}, "references": {"full": "demo/other!1"}, "labels": [],
                "created_at": datetime.now(timezone.utc).isoformat(), "source_branch": "b", "target_branch": "main",
                "description": "d"}, {}

    gitlab.get, gitlab.get_all = get, get_all
    try:
        result = server.mr_diff(project="demo/other", iid=1, caller="alice", caller_proof=proof)
        assert result["truncated"] is False and result["diff_complete"] is False
        comp = result["diff_completeness"]
        assert comp["state"] == "partial" and comp["requested_path"] is None
        assert comp["unavailable_files"] == ["big.js", "huge.bin", "gone.py"]
        assert comp["files_by_status"] == {"available": 1, "empty": 1, "collapsed": 1, "too_large": 1, "missing": 1}
        assert result["files"] == [
            {"path": "a.py", "old_path": "old_a.py", "status": "available"},
            {"path": "empty.txt", "old_path": None, "status": "empty"},
            {"path": "big.js", "old_path": None, "status": "collapsed"},
            {"path": "huge.bin", "old_path": None, "status": "too_large"},
            {"path": "gone.py", "old_path": None, "status": "missing"},
        ]
        assert "+add" in result["diff"] and "SECRET" not in result["diff"]
        assert server.DIFF_PLACEHOLDERS["collapsed"] in result["diff"]
        assert server.DIFF_PLACEHOLDERS["too_large"] in result["diff"]
        assert server.DIFF_PLACEHOLDERS["missing"] in result["diff"]

        # path filter: unavailable only, complete when available, and not_found when absent
        filtered = server.mr_diff(project="demo/other", iid=1, path="big.js", caller="alice", caller_proof=proof)
        assert filtered["diff_completeness"]["state"] == "unavailable"
        assert filtered["diff_completeness"]["requested_path"] == "big.js"
        assert filtered["files"] == [{"path": "big.js", "old_path": None, "status": "collapsed"}]
        assert "SECRET" not in filtered["diff"] and server.DIFF_PLACEHOLDERS["collapsed"] in filtered["diff"]
        filtered = server.mr_diff(project="demo/other", iid=1, path="a.py", caller="alice", caller_proof=proof)
        assert filtered["diff_complete"] is True and filtered["diff_completeness"]["state"] == "complete"
        filtered = server.mr_diff(project="demo/other", iid=1, path="nope.py", caller="alice", caller_proof=proof)
        assert filtered["diff_complete"] is False and filtered["diff_completeness"]["state"] == "not_found"
        assert filtered["files"] == [] and filtered["diff"] == ""

        # complete and empty listings are complete; partial availability is not
        current[0] = mixed[:2]
        complete = server.mr_diff(project="demo/other", iid=1, caller="alice", caller_proof=proof)
        assert complete["diff_complete"] is True and complete["diff_completeness"]["state"] == "complete"
        assert complete["diff_completeness"]["unavailable_files"] == []
        current[0] = []
        empty = server.mr_diff(project="demo/other", iid=1, caller="alice", caller_proof=proof)
        assert empty["diff_completeness"]["state"] == "empty" and empty["diff_complete"] is False

        # truncation is explicit; content is bounded but flagged incomplete
        current[0] = [{"old_path": "long.py", "new_path": "long.py",
                       "diff": "+" + "x" * (server.MAX_DIFF_CHARS + 10)}]
        truncated = server.mr_diff(project="demo/other", iid=1, caller="alice", caller_proof=proof)
        assert truncated["truncated"] is True and truncated["diff_complete"] is False
        assert truncated["diff_completeness"]["state"] == "truncated"
        assert truncated["diff_completeness"]["limit"] == server.MAX_DIFF_CHARS
        assert len(truncated["diff"]) == server.MAX_DIFF_CHARS

        # mr_overview keeps its existing file fields and adds completeness metadata
        current[0] = list(mixed)
        overview = server.mr_overview(project="demo/other", iid=1, caller="alice", caller_proof=proof)
        assert overview["diff_complete"] is False and overview["diff_completeness"]["state"] == "partial"
        assert [f["diff_status"] for f in overview["files"]] == [
            "available", "empty", "collapsed", "too_large", "missing"]
        assert [f["diff_omitted"] for f in overview["files"]] == [False, False, True, True, True]
        assert overview["files"][0]["added"] == 1 and overview["files"][0]["removed"] == 1
        assert all({"path", "old_path", "added", "removed"} <= set(f) for f in overview["files"])

        # DM brief and summary input carry completeness; the DM warns, never claims completion
        brief = server._brief(overview)
        assert brief["diff_complete"] is False
        assert brief["summary_diff_completeness"]["state"] == "partial"
        text = notify.brief(brief)
        assert "Diff is partial" in text and "weren't reviewed here" in text
        assert brief["summary_input"]["diff_completeness"]["state"] == "partial"
        current[0] = mixed[:2]
        complete_overview = server.mr_overview(project="demo/other", iid=1, caller="alice", caller_proof=proof)
        complete_brief = server._brief(complete_overview)
        assert complete_brief["diff_complete"] is True
        assert "Diff is" not in notify.brief(complete_brief)

        # an empty MR has nothing missing: no diff warning at all
        current[0] = []
        empty_overview = server.mr_overview(project="demo/other", iid=1, caller="alice", caller_proof=proof)
        empty_brief = server._brief(empty_overview)
        assert empty_brief["diff_completeness"]["state"] == "empty"
        assert empty_brief["summary_diff_completeness"]["state"] == "empty"
        assert "Diff is" not in notify.brief(empty_brief)

        # Docent's own cut for the summary is explained as such, not blamed on GitLab
        current[0] = [{"old_path": "long.py", "new_path": "long.py",
                       "diff": "+" + "x" * (server.SUMMARY_DIFF_CHARS + 10)}]
        cut_overview = server.mr_overview(project="demo/other", iid=1, caller="alice", caller_proof=proof)
        cut_brief = server._brief(cut_overview)
        assert cut_brief["diff_completeness"]["state"] == "complete"
        assert cut_brief["summary_diff_completeness"]["state"] == "truncated"
        assert cut_brief["summary_diff_completeness"]["limit"] == server.SUMMARY_DIFF_CHARS
        cut_text = notify.brief(cut_brief)
        assert "truncated at 12,000 characters by Docent" in cut_text
        assert "GitLab" not in cut_text and "wasn't reviewed here" in cut_text

        # GitLab-side omissions (collapsed / too large / missing) stay attributed to GitLab
        current[0] = [{"old_path": "big.js", "new_path": "big.js", "too_large": True, "diff": "SECRET"}]
        unavailable_overview = server.mr_overview(project="demo/other", iid=1, caller="alice", caller_proof=proof)
        unavailable_text = notify.brief(server._brief(unavailable_overview))
        assert "Diff is unavailable" in unavailable_text and "GitLab didn't provide" in unavailable_text

        # the summary prompt is told about incomplete input
        seen = {}
        real_call, real_env = notify.call, {k: os.environ.get(k) for k in
                                            ("LLM_BASE_URL", "LLM_API_KEY", "LLM_MODEL", "LLM_REASONING_EFFORT")}
        notify.call = lambda method, url, token, body=None, timeout=30: seen.update(body=body) or {
            "choices": [{"message": {"content": "Adds cache."}}]}
        os.environ.update(LLM_BASE_URL="https://llm", LLM_API_KEY="k", LLM_MODEL="m")
        try:
            summary = notify.summarize(brief)
        finally:
            notify.call = real_call
            for key, value in real_env.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value
        assert summary == "Adds cache."
        assert "Diff completeness: partial (3 files unavailable)" in seen["body"]["messages"][1]["content"]
        assert "do not say or imply" in seen["body"]["messages"][0]["content"]

        # a failed diff page is not silently treated as an empty diff
        def failing_get_all(path, **q):
            raise gitlab.IncompletePaginationError(path, 1000, 11)

        gitlab.get_all = failing_get_all
        try:
            server.mr_diff(project="demo/other", iid=1, caller="alice", caller_proof=proof)
            raise AssertionError("expected error")
        except Exception as exc:
            assert "incomplete GitLab listing" in str(exc)
    finally:
        gitlab.get, gitlab.get_all = real_get, real_get_all


def test_diff_warning_states():
    from docent_mcp import notify

    base = {"files": 1, "added": 1, "removed": 0, "estimated_review_minutes": 2, "pipeline_status": None,
            "lane": None, "sla_working_hours": 8, "sla_breached": False, "first_review_due_at": None,
            "lane_check": {"suggested": "lane::standard", "mismatch": False, "reasons": []}}

    def text(diff_state, summary_state, limit=None):
        unavailable = ["big.js"] if diff_state in ("partial", "unavailable") else []
        return notify.brief({
            **base,
            "diff_completeness": {"state": diff_state, "complete": diff_state == "complete",
                                  "unavailable_files": unavailable},
            "summary_diff_completeness": {"state": summary_state, "complete": summary_state == "complete",
                                          "limit": limit, "unavailable_files": []},
        })

    assert "Diff" not in text("complete", "complete")
    assert "Diff" not in text("empty", "empty")  # nothing missing: no warning
    partial = text("partial", "partial")
    assert "Diff is partial" in partial and "weren't provided by GitLab" in partial
    unavailable = text("unavailable", "unavailable")
    assert "Diff is unavailable" in unavailable and "GitLab didn't provide" in unavailable
    truncated = text("complete", "truncated", limit=12_000)
    assert "Diff is truncated at 12,000 characters by Docent" in truncated
    assert "GitLab" not in truncated and "wasn't reviewed here" in truncated
    assert "Diff is truncated by Docent" in text("complete", "truncated")


def test_notifier_collect_safety():
    from datetime import timedelta, timezone

    from docent_mcp import notify

    now = datetime.now(timezone.utc)
    until1 = (now + timedelta(seconds=1)).isoformat()
    until2 = (now + timedelta(seconds=2)).isoformat()
    until3 = (now + timedelta(seconds=3)).isoformat()
    brief = {"ref": "demo/other!1", "title": "T", "url": "u", "lane": "lane::standard",
             "sla_working_hours": 8, "first_review_due_at": until1, "working_hours_waiting": 0.1,
             "sla_breached": False, "changed_lines": 1, "estimated_review_minutes": 2,
             "pipeline_status": None, "draft": False, "files": 1, "added": 1, "removed": 0,
             "diff_complete": True,
             "diff_completeness": {"state": "complete", "complete": True, "unavailable_files": []},
             "summary_diff_completeness": {"state": "complete", "complete": True, "unavailable_files": []},
             "lane_check": {"suggested": "lane::standard", "mismatch": False, "reasons": []},
             "summary_input": {"description": "", "files": ["a.py (+1 -0)"], "diff": "+a",
                               "diff_completeness": {"state": "complete", "complete": True,
                                                     "unavailable_files": []}}}

    def event(id_, kind="ready", to="alice", ref="demo/other!1", with_brief=False):
        return {"id": f"{id_}:{to}", "kind": kind, "to": to, "by": "@bob.mm", "actor": "bob",
                "at": "", "ref": ref, "title": "T", "url": "u",
                "brief": brief if with_brief else None}

    db = _FakeDB()
    real_call, real_summarize = notify.call, notify.summarize
    summarized = []

    try:
        # first run: cursor is committed before the network call; failure leaves it at the initial time
        def fail_call(*args, **kwargs):
            assert not db.in_transaction, "network call ran inside a transaction"
            raise RuntimeError("events unavailable")

        notify.call = fail_call
        try:
            notify.collect(db, "http://events", "t", {"alice"})
            raise AssertionError("expected failure")
        except RuntimeError:
            pass
        assert db.cursor_since is not None and not db.in_transaction
        assert db.outbox == {}

        # success: LLM summary runs outside any transaction; outbox and cursor move together
        def summarize(b):
            assert not db.in_transaction, "summary ran inside a transaction"
            summarized.append(b["ref"])
            return "Adds a cache."

        def upstream(payload):
            def call(method, url, token, body=None, timeout=30):
                assert not db.in_transaction, "network call ran inside a transaction"
                return payload
            return call

        notify.call = upstream({"events": [event(1, with_brief=True)], "until": until1})
        notify.summarize = summarize
        notify.collect(db, "http://events", "t", {"alice"})
        assert summarized == ["demo/other!1"]
        assert "1:alice" in db.outbox and "Adds a cache." in db.outbox["1:alice"]["message"]
        assert db.cursor_since == datetime.fromisoformat(until1) and not db.in_transaction

        # failed poll leaves cursor and outbox untouched
        notify.call = fail_call
        try:
            notify.collect(db, "http://events", "t", {"alice"})
            raise AssertionError("expected failure")
        except RuntimeError:
            pass
        assert db.cursor_since == datetime.fromisoformat(until1) and list(db.outbox) == ["1:alice"]

        # retrying with an overlapping event dedupes it (and doesn't summarize again) while queueing the new one
        notify.call = upstream({"events": [event(1, with_brief=True),
                                           event(2, kind="approved", ref="demo/other!2")], "until": until2})
        notify.collect(db, "http://events", "t", {"alice"})
        assert summarized == ["demo/other!1"]
        assert sorted(db.outbox) == ["1:alice", "2:alice"]
        assert db.cursor_since == datetime.fromisoformat(until2)

        # a crash mid-write rolls back queued rows and the cursor; a retry delivers both without loss
        broken = event(3, kind="approved", ref="demo/other!3")
        malformed = {"id": "4:alice", "to": "alice", "ref": "demo/other!4"}  # missing kind triggers KeyError
        notify.call = upstream({"events": [broken, malformed], "until": until3})
        try:
            notify.collect(db, "http://events", "t", {"alice"})
            raise AssertionError("expected KeyError")
        except KeyError:
            pass
        assert db.cursor_since == datetime.fromisoformat(until2)
        assert sorted(db.outbox) == ["1:alice", "2:alice"]
        notify.call = upstream({"events": [broken, event(4, kind="approved", ref="demo/other!4")],
                                "until": until3})
        notify.collect(db, "http://events", "t", {"alice"})
        assert sorted(db.outbox) == ["1:alice", "2:alice", "3:alice", "4:alice"]
        assert db.cursor_since == datetime.fromisoformat(until3)

        # remind: /waiting is fetched outside a transaction
        db2 = _FakeDB()

        def waiting_call(method, url, token, body=None, timeout=30):
            assert not db2.in_transaction, "waiting call ran inside a transaction"
            return {"people": {}}

        notify.call = waiting_call
        notify.remind(db2, "http://waiting", "t", {"alice"},
                      now=datetime(2026, 10, 10, 6, 0, tzinfo=timezone.utc))
        assert "digest:2026-10-10:9" in db2.runs and not db2.in_transaction

        # deliver: chat.dm runs outside a transaction; bookkeeping commits per row
        db2.pending = [("9:alice", "alice", "hello")]
        sent = []

        class Chat:
            def dm(self, recipient, text):
                assert not db2.in_transaction, "chat.dm ran inside a transaction"
                sent.append((recipient, text))

        notify.deliver(db2, Chat(), {"alice"})
        assert sent == [("alice", "hello")] and db2.deleted and not db2.in_transaction
    finally:
        notify.call, notify.summarize = real_call, real_summarize


def test_notifier_postgres():
    """Real Postgres: cursor persistence, retry without loss, and atomic outbox+cursor rollback."""
    from datetime import datetime, timedelta, timezone

    from docent_mcp import notify

    with _test_database("test_notifier_postgres") as db:
        if db is None:
            return
        now = datetime.now(timezone.utc)

        def event(id_, kind="approved", ref="demo/other!1"):
            return {"id": f"{id_}:alice", "kind": kind, "to": "alice", "by": "@bob.mm", "actor": "bob",
                    "at": "", "ref": ref, "title": "T", "url": "u", "brief": None}

        def cursor():
            return db.execute("SELECT since FROM docent_notifier_cursor").fetchone()[0]

        def count():
            return db.execute("SELECT count(*) FROM docent_notifications").fetchone()[0]

        real_call, real_summarize = notify.call, notify.summarize

        def fail_call(*args, **kwargs):
            raise RuntimeError("events unavailable")

        try:
            # first run persists a cursor before calling out; the failed poll keeps it and queues nothing
            notify.call = fail_call
            try:
                notify.collect(db, "http://events", "t", {"alice"})
                raise AssertionError("expected failure")
            except RuntimeError:
                pass
            initial = cursor()
            assert initial is not None and count() == 0

            # a successful poll queues and advances
            until1 = now + timedelta(seconds=1)
            notify.call = lambda *a, **k: {"events": [event(1)], "until": until1.isoformat()}
            notify.collect(db, "http://events", "t", {"alice"})
            assert cursor() == until1 and count() == 1

            # failed poll leaves cursor and outbox untouched
            notify.call = fail_call
            try:
                notify.collect(db, "http://events", "t", {"alice"})
                raise AssertionError("expected failure")
            except RuntimeError:
                pass
            assert cursor() == until1 and count() == 1

            # retry with an overlap dedupes the old event and queues the new one
            until2 = now + timedelta(seconds=2)
            notify.call = lambda *a, **k: {"events": [event(1), event(2, ref="demo/other!2")],
                                           "until": until2.isoformat()}
            notify.collect(db, "http://events", "t", {"alice"})
            assert cursor() == until2 and count() == 2

            # a crash mid-write rolls back both the queued row and the cursor
            until3 = now + timedelta(seconds=3)
            notify.call = lambda *a, **k: {"events": [event(3, ref="demo/other!3"),
                                                      {"id": "4:alice", "to": "alice", "ref": "demo/other!4"}],
                                           "until": until3.isoformat()}
            try:
                notify.collect(db, "http://events", "t", {"alice"})
                raise AssertionError("expected KeyError")
            except KeyError:
                pass
            assert cursor() == until2 and count() == 2

            # retrying later processes approved events without loss or duplicates
            notify.call = lambda *a, **k: {"events": [event(3, ref="demo/other!3"),
                                                      event(4, ref="demo/other!4")],
                                           "until": until3.isoformat()}
            notify.collect(db, "http://events", "t", {"alice"})
            assert cursor() == until3 and count() == 4
        finally:
            notify.call, notify.summarize = real_call, real_summarize


def test_oversized_mr_isolation():
    """One MR over MAX_PAGES is skipped/degraded, logged, reported, and never blocks other MRs."""
    from datetime import timedelta, timezone

    from docent_mcp import server

    now = datetime.now(timezone.utc)
    recent, older = (now - timedelta(minutes=1)).isoformat(), (now - timedelta(minutes=2)).isoformat()
    long_ago = (now - timedelta(days=3)).isoformat()

    def mr(iid, project="demo/other", author="alice"):
        return {"iid": iid, "title": f"MR {iid}", "web_url": f"https://git/{project}/{iid}", "state": "opened",
                "draft": False, "author": {"username": author}, "references": {"full": f"{project}!{iid}"},
                "labels": [], "created_at": long_ago, "description": "", "source_branch": "f", "target_branch": "main",
                "assignees": []}

    mrs = {
        "demo/other!1": mr(1), "demo/other!2": mr(2), "demo/other!4": mr(4),
        "demo/review-test!3": mr(3, "demo/review-test"),
    }
    review_request = {"id": 101, "system": True, "created_at": recent, "updated_at": recent,
                      "author": {"username": "alice"}, "body": "requested review from @bob"}
    comment = note("bob", older, "SECRET looks good", type="DiscussionNote")
    mr2_notes = [review_request, comment]  # newest first for get_recent

    def get_all(path, **q):
        if path.startswith("projects/") and path.endswith("/merge_requests"):
            project = path.split("/")[1].replace("%2F", "/")
            items = [m for ref, m in mrs.items() if ref.startswith(project + "!")]
            if q.get("reviewer_username"):
                return [m for m in items if (m["iid"] in (1, 2, 4) if project == "demo/other" else m["iid"] == 3)]
            if q.get("assignee_username"):
                return []
            return items
        if path.endswith("/1/notes") and q.get("sort") == "asc":
            raise gitlab.IncompletePaginationError(path, 1000, 11)  # MR with 1,001 notes, read by _facts
        if path.endswith("/4/notes"):
            raise gitlab.IncompletePaginationError(path, 1000, 11)  # oversized notes even for recent scan
        if path.endswith("/2/discussions"):
            raise gitlab.IncompletePaginationError(path, 1000, 11)
        if path.endswith("/diffs"):
            return [{"old_path": "a.py", "new_path": "a.py", "diff": "+x"}] if "/2/" in path else []
        return []  # facts notes (asc) for normal MRs

    def get(path, **q):
        if path.endswith("/reviewers"):
            who = "bob" if "/3/" not in path else "alice"
            return [{"user": {"username": who}, "state": "unreviewed"}], {}
        if path.endswith("/notes"):  # get_recent: newest updated first
            if "/1/" in path:
                return [review_request], {}
            if "/2/" in path:
                return mr2_notes, {}
            if "/4/" in path:
                raise gitlab.IncompletePaginationError(path, 1000, 11)
            return [], {}
        iid = int(path.split("/")[3])
        project = path.split("/")[1].replace("%2F", "/")
        return mrs[f"{project}!{iid}"], {}

    real = gitlab.get_all, gitlab.get
    gitlab.get_all, gitlab.get = get_all, get
    try:
        # /events: MR 1 degrades to an event without brief, MR 4 is skipped, MR 2 still gets its events.
        result = server.mr_events(now - timedelta(minutes=10))
        got = sorted((e["ref"], e["kind"], e["to"]) for e in result["events"])
        assert got == [
            ("demo/other!1", "review_requested", "bob.mm"),
            ("demo/other!2", "commented", "alice"),
            ("demo/other!2", "review_requested", "bob.mm"),
        ], got
        by_ref = {e["ref"]: e for e in result["events"] if e["kind"] == "review_requested"}
        assert by_ref["demo/other!2"]["brief"] is not None and "brief_incomplete" not in by_ref["demo/other!2"]
        assert by_ref["demo/other!1"]["brief"] is None
        assert by_ref["demo/other!1"]["brief_incomplete"]["endpoint"] == "notes"
        assert by_ref["demo/other!1"]["brief_incomplete"]["reason"] == "truncated_pagination"
        # no thread reply for MR 2 because its discussions listing is incomplete; the comment still notifies
        assert not any(e["kind"] == "replied" for e in result["events"])
        incomplete = {(i["ref"], i["endpoint"]) for i in result["incomplete"]}
        assert {("demo/other!1", "notes"), ("demo/other!4", "notes"),
                ("demo/other!2", "discussions")} <= incomplete

        proof = server.sign("alice")
        pending = server.pending_reviews(caller="alice", caller_proof=proof)
        assert {f["ref"] for f in pending["merge_requests"]} == {"demo/other!2", "demo/review-test!3"}
        assert {i["ref"] for i in pending["incomplete"]} == {"demo/other!1", "demo/other!4"}

        breaches = server.sla_breaches(caller="alice", caller_proof=proof)
        assert {f["ref"] for f in breaches["merge_requests"]} == {"demo/other!2", "demo/review-test!3"}
        assert {i["ref"] for i in breaches["incomplete"]} == {"demo/other!1", "demo/other!4"}

        waiting, waiting_incomplete = server.waiting()
        assert [i["ref"] for i in waiting["bob.mm"]] == ["demo/other!2"]
        assert [i["ref"] for i in waiting["alice"]] == ["demo/review-test!3"]
        assert {i["ref"] for i in waiting_incomplete} == {"demo/other!1", "demo/other!4"}
    finally:
        gitlab.get_all, gitlab.get = real


def test_project_listing_isolation():
    """Oversized listing in one project does not fail other projects or touch unauthorized ones."""
    from datetime import timedelta, timezone

    from docent_mcp import server

    now = datetime.now(timezone.utc)
    recent = (now - timedelta(minutes=1)).isoformat()
    long_ago = (now - timedelta(days=3)).isoformat()
    mr = {"iid": 3, "title": "MR 3", "web_url": "https://git/demo/review-test/3", "state": "opened",
          "draft": False, "author": {"username": "dave"}, "references": {"full": "demo/review-test!3"},
          "labels": [], "created_at": long_ago, "description": "", "source_branch": "f", "target_branch": "main",
          "assignees": []}
    review_request = {"id": 301, "system": True, "created_at": recent, "updated_at": recent,
                      "author": {"username": "dave"}, "body": "requested review from @alice"}
    calls = []

    def get_all(path, **q):
        calls.append(path)
        assert "secret" not in path  # unauthorized projects are never queried
        if path.startswith("projects/") and path.endswith("/merge_requests"):
            if path.startswith("projects/demo%2Fother/"):
                raise gitlab.IncompletePaginationError(path, 1000, 11)  # >1,000 changed MRs in this project
            return [mr] if path.startswith("projects/demo%2Freview-test/") else []
        if path.endswith("/diffs"):
            return [{"old_path": "a.py", "new_path": "a.py", "diff": "+x"}]
        return []

    def get(path, **q):
        if path.endswith("/reviewers"):
            return [{"user": {"username": "alice"}, "state": "unreviewed"}], {}
        if path.endswith("/notes"):
            return [review_request], {}
        return mr, {}

    real = gitlab.get_all, gitlab.get
    gitlab.get_all, gitlab.get = get_all, get
    try:
        result = server.mr_events(now - timedelta(minutes=10))
        assert [(e["ref"], e["kind"], e["to"]) for e in result["events"]] == [
            ("demo/review-test!3", "review_requested", "alice")]
        assert [(i["project"], i["endpoint"], i["ref"]) for i in result["incomplete"]] == [
            ("demo/other", "merge_requests", None)]

        proof = server.sign("alice")
        pending = server.pending_reviews(mine=True, caller="alice", caller_proof=proof)
        assert [f["ref"] for f in pending["merge_requests"]] == ["demo/review-test!3"]
        assert [(i["project"], i["ref"]) for i in pending["incomplete"]] == [("demo/other", None)]

        breaches = server.sla_breaches(caller="alice", caller_proof=proof)
        assert [f["ref"] for f in breaches["merge_requests"]] == ["demo/review-test!3"]
        assert [(i["project"], i["ref"]) for i in breaches["incomplete"]] == [("demo/other", None)]

        waiting, incomplete = server.waiting()
        assert [i["ref"] for i in waiting["alice"]] == ["demo/review-test!3"]
        assert waiting["bob.mm"] == []
        assert incomplete and all(i["project"] == "demo/other" and i["endpoint"] == "merge_requests"
                                  for i in incomplete)
        assert not any(path == "merge_requests" for path in calls)  # no instance-wide listing
    finally:
        gitlab.get_all, gitlab.get = real


def test_notifier_catchup_windows():
    """A stale cursor catches up in bounded windows, never DMs expired events, and survives failures."""
    import urllib.parse
    from datetime import timedelta, timezone

    from docent_mcp import notify

    now = datetime(2026, 12, 29, 12, 0, tzinfo=timezone.utc)

    def event(id_, at, kind="approved", ref="demo/other!1", brief=None):
        return {"id": f"{id_}:alice", "kind": kind, "to": "alice", "by": "@bob.mm", "actor": "bob",
                "at": at.isoformat(), "ref": ref, "title": "T", "url": "u", "brief": brief}

    old = event(1, now - timedelta(hours=24, minutes=1), brief={"ref": "demo/other!1"})  # expired by policy
    eligible = event(2, now - timedelta(hours=23), ref="demo/other!2")
    near = event(3, now - timedelta(minutes=10), ref="demo/other!3")
    db = _FakeDB()
    db.cursor_since = now - timedelta(days=3)
    calls, logs, summarized = [], [], []
    real = notify.call, notify.log, notify.summarize
    notify.log = lambda **fields: logs.append(fields)
    notify.summarize = lambda b: summarized.append(b["ref"]) or "summary"

    def fake_call(method, url, token, body=None, timeout=30):
        assert not db.in_transaction, "events call ran inside a transaction"
        query = dict(urllib.parse.parse_qsl(urllib.parse.urlparse(url).query))
        since, until = datetime.fromisoformat(query["since"]), datetime.fromisoformat(query["until"])
        calls.append((since, until))
        window_end = min(until, since + notify.EVENT_WINDOW)
        events = [e for e in (old, eligible, near)
                  if since < datetime.fromisoformat(e["at"]) <= window_end]
        return {"events": events, "until": window_end.isoformat(), "incomplete": []}

    notify.call = fake_call
    try:
        notify.collect(db, "http://events", "t", {"alice"}, now=now)
    finally:
        notify.call, notify.log, notify.summarize = real

    # expired events are skipped before fetching; eligible ones are fetched in bounded windows
    assert calls[0][0] == now - notify.EVENT_MAX_AGE - notify.OVERLAP
    assert calls[0][1] <= now - notify.EVENT_MAX_AGE + notify.EVENT_WINDOW
    assert len(calls) > 1 and all(until - since <= notify.EVENT_WINDOW + notify.OVERLAP for since, until in calls)
    assert db.cursor_since == now
    assert any(m.get("msg") == "cursor fast-forwarded past expired events" for m in logs)
    assert db.outbox["1:alice"]["message"] == notify.STALE  # dedupe marker, never delivered
    assert db.outbox["2:alice"]["message"] != notify.STALE and db.outbox["3:alice"]["message"] != notify.STALE
    assert summarized == []  # expired event is never summarized

    # a failure on window 2 leaves window 1 committed; a retry resumes there without loss or duplicates
    recent1 = event(10, now - timedelta(minutes=90), ref="demo/other!10")
    recent2 = event(11, now - timedelta(minutes=30), ref="demo/other!11")
    db2 = _FakeDB()
    db2.cursor_since = now - timedelta(hours=2)
    attempts, calls2 = [], []

    def flaky_call(method, url, token, body=None, timeout=30):
        query = dict(urllib.parse.parse_qsl(urllib.parse.urlparse(url).query))
        since, until = datetime.fromisoformat(query["since"]), datetime.fromisoformat(query["until"])
        calls2.append((since, until))
        if len(calls2) == 2:
            raise RuntimeError("events unavailable")
        window_end = min(until, since + notify.EVENT_WINDOW)
        events = [e for e in (recent1, recent2)
                  if since < datetime.fromisoformat(e["at"]) <= window_end]
        return {"events": events, "until": window_end.isoformat(), "incomplete": []}

    notify.call = flaky_call
    try:
        try:
            notify.collect(db2, "http://events", "t", {"alice"}, now=now)
            raise AssertionError("expected failure")
        except RuntimeError:
            pass
        window1_end = db2.cursor_since
        assert window1_end > now - timedelta(hours=2) and window1_end < now
        assert sorted(db2.outbox) == ["10:alice"]
        # retry from the committed cursor: window 1 is not re-fetched, window 2 completes
        notify.collect(db2, "http://events", "t", {"alice"}, now=now)
        assert sorted(db2.outbox) == ["10:alice", "11:alice"]
        assert db2.cursor_since == now
        assert len(calls2) > 2 and calls2[0][0] < calls2[2][0]  # resumed, not restarted
    finally:
        notify.call = real


def test_notifier_steps_isolated():
    """collect/remind failures must not stop deliver (and each failure is logged)."""
    from docent_mcp import notify

    db = _FakeDB()
    calls, logs = [], []
    real = notify.collect, notify.remind, notify.deliver, notify.log
    notify.log = lambda **fields: logs.append(fields)

    def boom(message):
        def fail(*args, **kwargs):
            calls.append(message)
            raise RuntimeError(f"{message} down")
        return fail

    try:
        # collect fails: remind and deliver still run
        notify.collect = boom("collect")
        notify.remind = lambda *a, **k: calls.append("remind")
        notify.deliver = lambda *a, **k: calls.append("deliver")
        notify.run_once(db, "http://events", "http://waiting", "t", {"alice"}, object())
        assert calls == ["collect", "remind", "deliver"]
        assert any(m.get("msg") == "collect failed" and "collect down" in m.get("error", "") for m in logs)

        # remind fails: deliver still runs
        calls.clear(); logs.clear()
        notify.collect = lambda *a, **k: calls.append("collect")
        notify.remind = boom("remind")
        notify.deliver = lambda *a, **k: calls.append("deliver")
        notify.run_once(db, "http://events", "http://waiting", "t", {"alice"}, object())
        assert calls == ["collect", "remind", "deliver"]
        assert any(m.get("msg") == "remind failed" and "remind down" in m.get("error", "") for m in logs)

        # deliver fails: collect and remind already ran, failure is logged without crashing the loop
        calls.clear(); logs.clear()
        notify.collect = lambda *a, **k: calls.append("collect")
        notify.remind = lambda *a, **k: calls.append("remind")
        notify.deliver = boom("deliver")
        notify.run_once(db, "http://events", "http://waiting", "t", {"alice"}, object())
        assert calls == ["collect", "remind", "deliver"]
        assert any(m.get("msg") == "deliver failed" and "deliver down" in m.get("error", "") for m in logs)
    finally:
        notify.collect, notify.remind, notify.deliver, notify.log = real


def test_notifier_catchup_postgres():
    """Real Postgres: cursor fast-forward, stale markers, windowed catch-up and delivery."""
    import urllib.parse
    from datetime import timedelta, timezone

    from docent_mcp import notify

    with _test_database("test_notifier_catchup_postgres") as db:
        if db is None:
            return
        now = datetime.now(timezone.utc).replace(microsecond=0)
        db.execute("INSERT INTO docent_notifier_cursor (id, since) VALUES (1, %s)", (now - timedelta(days=2),))
        db.commit()
        stale = {"id": "1:alice", "kind": "commented", "to": "alice", "by": "@bob.mm", "actor": "bob",
                 "at": (now - timedelta(hours=24, minutes=1)).isoformat(), "ref": "demo/other!1",
                 "title": "T", "url": "u", "brief": None}
        eligible = {"id": "2:alice", "kind": "approved", "to": "alice", "by": "@bob.mm", "actor": "bob",
                    "at": (now - timedelta(hours=23)).isoformat(), "ref": "demo/other!2",
                    "title": "T", "url": "u", "brief": None}
        calls = []

        def fake_call(method, url, token, body=None, timeout=30):
            query = dict(urllib.parse.parse_qsl(urllib.parse.urlparse(url).query))
            since, until = datetime.fromisoformat(query["since"]), datetime.fromisoformat(query["until"])
            calls.append((since, until))
            window_end = min(until, since + notify.EVENT_WINDOW)
            events = [e for e in (stale, eligible) if since < datetime.fromisoformat(e["at"]) <= window_end]
            return {"events": events, "until": window_end.isoformat(), "incomplete": []}

        real_call = notify.call
        notify.call = fake_call
        try:
            notify.collect(db, "http://events", "t", {"alice"}, now=now)
        finally:
            notify.call = real_call
        assert db.execute("SELECT since FROM docent_notifier_cursor").fetchone()[0] == now
        assert calls[0][0] == now - notify.EVENT_MAX_AGE - notify.OVERLAP
        rows = {r[0]: (r[1], r[2]) for r in db.execute(
            "SELECT id, message, sent_at FROM docent_notifications").fetchall()}
        assert rows["1:alice"][0] == notify.STALE and rows["1:alice"][1] is not None
        assert rows["2:alice"][0] != notify.STALE and rows["2:alice"][1] is None

        sent = []

        class Chat:
            def dm(self, recipient, text):
                sent.append((recipient, text))

        notify.deliver(db, Chat(), {"alice"})
        assert [recipient for recipient, _ in sent] == ["alice"]
        assert db.execute("SELECT sent_at IS NOT NULL FROM docent_notifications WHERE id = '2:alice'").fetchone()[0]


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
    print("ok")
