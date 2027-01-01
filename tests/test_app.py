"""The HTTP surface, and the queue that makes it safe to tap save offline."""
import json
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import app as web   # noqa: E402
from domain import entries      # noqa: E402


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("TALLY_DATA", str(tmp_path))
    application = web.create_app(str(tmp_path))
    application.config["TESTING"] = True
    return application.test_client()


def post(client, url, **fields):
    return client.post(url, data=json.dumps(fields),
                       content_type="application/json")


def today():
    return entries.today().isoformat()


# -------------------------------------------------------------------- pages

def test_the_page_loads(client):
    assert client.get("/").status_code == 200


def test_the_overview_answers_before_anything_is_recorded(client):
    """Day one. The keypad has to be usable with an empty database, and the
    category chips must not be empty or there is nothing to tap."""
    body = client.get("/api/overview").get_json()
    assert body["totals"]["today"] == []
    assert body["usual"] == []
    assert body["categories"]
    assert body["currencies"] == ["EUR", "CAD", "USD"]


def test_the_overview_is_one_request(client):
    """The page is opened to record something in the next few seconds. Four
    extra round trips is the difference between a keypad that is ready and
    one still assembling."""
    body = client.get("/api/overview").get_json()
    for key in ("totals", "usual", "categories", "recent", "byCategory",
                "days", "export"):
        assert key in body, key


# ------------------------------------------------------------------ saving

def test_an_expense_is_recorded(client):
    reply = post(client, "/api/entry", amount="3.50", category="Coffee",
                 clientId="a1")
    assert reply.status_code == 201
    body = reply.get_json()
    assert body["result"] == "added"
    assert body["totals"]["today"][0]["cents"] == 350


def test_the_same_entry_sent_twice_reports_itself(client):
    """A retry, or a second tab flushing the same queue. Not an error: the
    page needs to know it is already recorded so it can stop holding it."""
    post(client, "/api/entry", amount="3.50", category="Coffee", clientId="a1")
    again = post(client, "/api/entry", amount="3.50", category="Coffee",
                 clientId="a1")
    assert again.status_code == 200
    assert again.get_json()["result"] == "duplicate"
    assert len(client.get("/api/entries").get_json()["entries"]) == 1


@pytest.mark.parametrize("fields,why", [
    ({"amount": "abc", "category": "Coffee"}, "unreadable amount"),
    ({"amount": "0", "category": "Coffee"}, "nothing"),
    ({"amount": "-5", "category": "Coffee"}, "negative"),
    ({"amount": "3.50", "category": ""}, "no category"),
    ({"amount": "3.50", "category": "Coffee", "date": "not-a-date"}, "bad date"),
    ({"amount": "3.50", "category": "Coffee", "date": "2099-01-01"}, "future"),
])
def test_a_bad_entry_is_a_400_with_a_reason(client, fields, why):
    reply = post(client, "/api/entry", **fields)
    assert reply.status_code == 400, why
    assert reply.get_json()["error"]


def test_a_note_and_a_currency_are_carried(client):
    post(client, "/api/entry", amount="8.00", category="Drinks",
         note="Airport", currency="CAD", clientId="d1")
    row = client.get("/api/entries").get_json()["entries"][0]
    assert row["note"] == "Airport"
    assert row["currency"] == "CAD"
    assert row["amount_text"] == "CA$8.00"


# ------------------------------------------------------------- the queue

def test_a_queue_is_flushed_in_one_request(client):
    """What the page sends when it comes back online."""
    reply = client.post("/api/entries", json={"entries": [
        {"clientId": "q1", "amount": "3.50", "category": "Coffee"},
        {"clientId": "q2", "amount": "12.40", "category": "Lunch"},
    ]})
    assert reply.status_code == 200
    body = reply.get_json()
    assert [r["result"] for r in body["results"]] == ["added", "added"]
    assert body["totals"]["today"][0]["cents"] == 1590


def test_a_queue_flushed_twice_lands_once(client):
    """Two tabs, or a retry after a timeout that actually succeeded. Without
    the client id every expense in the queue would double."""
    payload = {"entries": [
        {"clientId": "q1", "amount": "3.50", "category": "Coffee"},
        {"clientId": "q2", "amount": "12.40", "category": "Lunch"},
    ]}
    client.post("/api/entries", json=payload)
    again = client.post("/api/entries", json=payload).get_json()
    assert [r["result"] for r in again["results"]] == ["duplicate", "duplicate"]
    assert len(client.get("/api/entries").get_json()["entries"]) == 2


def test_one_bad_entry_does_not_stop_the_rest_of_the_queue(client):
    """The others were real expenses. Refusing the batch would lose them to
    fix a problem with one."""
    body = client.post("/api/entries", json={"entries": [
        {"clientId": "q1", "amount": "3.50", "category": "Coffee"},
        {"clientId": "q2", "amount": "abc", "category": "Broken"},
        {"clientId": "q3", "amount": "5.00", "category": "Snacks"},
    ]}).get_json()
    assert [r["result"] for r in body["results"]] == ["added", "rejected",
                                                      "added"]
    assert body["results"][1]["error"]
    assert len(client.get("/api/entries").get_json()["entries"]) == 2


def test_something_that_is_not_an_entry_is_reported_not_fatal(client):
    body = client.post("/api/entries", json={"entries": [
        "not an entry", {"clientId": "q1", "amount": "3.50",
                         "category": "Coffee"},
    ]}).get_json()
    assert body["results"][0]["result"] == "rejected"
    assert body["results"][1]["result"] == "added"


def test_a_queue_that_is_not_a_list_is_a_400(client):
    assert client.post("/api/entries",
                       json={"entries": "nope"}).status_code == 400
    assert client.post("/api/entries", json={}).status_code == 400


def test_an_absurdly_long_queue_is_refused(client):
    """A page holds a handful of entries. Anything larger is not a person
    tapping a keypad."""
    too_many = [{"clientId": f"q{n}", "amount": "1.00", "category": "X"}
                for n in range(web.MAX_QUEUED + 1)]
    reply = client.post("/api/entries", json={"entries": too_many})
    assert reply.status_code == 400
    assert str(web.MAX_QUEUED) in reply.get_json()["error"]


def test_a_queued_entry_carries_every_field_the_single_save_does(client):
    """Both endpoints go through one function, and this is why.

    Written out twice, a field added to the single save and forgotten in the
    queue would fail nothing: entries made offline would arrive without their
    note or in the wrong currency, and it would look like the person had
    typed it that way. Nothing in the app would report it.
    """
    fields = {"clientId": "q1", "amount": "8.00", "category": "Drinks",
              "note": "Airport", "currency": "CAD", "date": "2026-09-05"}
    client.post("/api/entries", json={"entries": [dict(fields)]})
    queued = client.get("/api/entries").get_json()["entries"][0]

    fields["clientId"] = "s1"
    post(client, "/api/entry", **fields)
    saved = client.get("/api/entries?on=2026-09-05").get_json()["entries"]

    kept = ("category", "note", "currency", "spent_on", "amount")
    assert len(saved) == 2, "both landed on the given date"
    assert ({key: queued[key] for key in kept}
            == {key: saved[0][key] for key in kept})
    assert queued["note"] == "Airport"
    assert queued["currency"] == "CAD"
    assert queued["spent_on"] == "2026-09-05"


# ------------------------------------------------------------- deleting

def test_an_entry_can_be_deleted(client):
    entry_id = post(client, "/api/entry", amount="3.50", category="Coffee",
                    clientId="a1").get_json()["id"]
    reply = client.delete(f"/api/entry/{entry_id}")
    assert reply.status_code == 200
    assert reply.get_json()["totals"]["today"] == []
    assert client.get("/api/entries").get_json()["entries"] == []


def test_deleting_something_that_is_not_there_is_a_404(client):
    assert client.delete("/api/entry/999").status_code == 404


def test_deleting_an_id_sqlite_cannot_hold_is_a_404_not_a_500(client):
    """Flask's <int:> converter takes any number of digits and SQLite's
    integers are 64 bits, so twenty nines reached the DELETE as an
    OverflowError: a 500, where the browser build answers 404."""
    reply = client.delete("/api/entry/" + "9" * 20)
    assert reply.status_code == 404
    assert reply.get_json() == {"error": "no such entry"}


# --------------------------------------------------------------- listing

def test_the_list_can_be_narrowed_to_a_day(client):
    post(client, "/api/entry", amount="3.50", category="Coffee",
         date="2026-09-05", clientId="a")
    post(client, "/api/entry", amount="5.00", category="Lunch",
         date=today(), clientId="b")
    rows = client.get(f"/api/entries?on={today()}").get_json()["entries"]
    assert [r["category"] for r in rows] == ["Lunch"]


# ---------------------------------------------------------------- export

def test_the_export_is_a_csv_attachment(client):
    post(client, "/api/entry", amount="3.50", category="Coffee",
         note="Cafe Nero", clientId="a")
    reply = client.get("/export.csv")
    assert reply.status_code == 200
    assert reply.mimetype == "text/csv"
    assert "attachment" in reply.headers["Content-Disposition"]
    text = reply.get_data(as_text=True)
    assert text.splitlines()[0] == "Date,Description,Amount,Currency"
    assert "-3.50" in text
    assert "Coffee - Cafe Nero" in text


def test_the_export_range_can_be_given(client):
    post(client, "/api/entry", amount="3.50", category="Coffee",
         date="2026-08-15", clientId="a")
    text = client.get("/export.csv?first=2026-08-01&last=2026-08-31").get_data(
        as_text=True)
    assert "2026-08-15" in text


def test_an_unreadable_export_range_is_a_400(client):
    assert client.get("/export.csv?first=nonsense").status_code == 400


def test_the_file_is_reported_to_add_up(client):
    post(client, "/api/entry", amount="3.50", category="Coffee", clientId="a")
    body = client.get("/api/reconciles").get_json()
    assert body["agrees"] is True
    assert body["file"] == body["stored"] == 350
    assert body["text"] == "€3.50", "the footer prints this"


def test_the_reconcile_footer_names_each_currency(client):
    post(client, "/api/entry", amount="3.50", category="Coffee", clientId="a")
    post(client, "/api/entry", amount="10.00", category="Taxi",
         currency="USD", clientId="b")
    body = client.get("/api/reconciles").get_json()
    assert body["text"] == "US$10.00 + €3.50"


# ------------------------------------------------------------ the markup

def test_every_id_in_the_page_is_used_by_the_script():
    """Dead markup, caught structurally.

    The page shipped a hidden header chip and a footer span that nothing ever
    filled -- and the empty footer span was hiding something real:
    /api/reconciles was implemented and tested but never called from the
    page, so a documented feature was invisible. An element nobody writes to
    is either a missing feature or litter, and both are worth finding.
    """
    import re
    here = os.path.dirname(os.path.abspath(__file__))
    root = os.path.dirname(here)
    with open(os.path.join(root, "templates", "index.html"),
              encoding="utf-8") as handle:
        ids = set(re.findall(r'id="([A-Za-z][\w-]*)"', handle.read()))
    with open(os.path.join(root, "static", "js", "app.js"),
              encoding="utf-8") as handle:
        script = handle.read()

    assert ids, "no ids found -- the pattern stopped matching"
    unused = sorted(i for i in ids if f"'{i}'" not in script)
    assert not unused, f"nothing in app.js writes to: {unused}"


# ----------------------------------------------------------------- safety

def test_it_binds_loopback_with_debug_off_by_default(monkeypatch):
    """Almanac in this family bound every interface with the Werkzeug
    debugger on, which is an interactive Python console for anyone on the
    network. This holds a record of what somebody spends.

    HOST is cleared first, because this is a claim about the default and the
    module reads the environment -- asserting against whatever the machine
    exports is the mistake that made the transit suite pass only locally.
    """
    import importlib
    monkeypatch.delenv("HOST", raising=False)
    monkeypatch.delenv("FLASK_DEBUG", raising=False)
    reloaded = importlib.reload(web)
    assert reloaded.HOST == "127.0.0.1"
    assert reloaded.DEBUG is False
    monkeypatch.undo()
    importlib.reload(web)


def test_binding_wider_stays_possible_on_purpose(monkeypatch):
    """Reaching it from a phone is the whole point of quick capture, so the
    flag has to exist -- with the consequence stated, since there is no
    login."""
    import importlib
    monkeypatch.setenv("HOST", "0.0.0.0")
    try:
        assert importlib.reload(web).HOST == "0.0.0.0"
    finally:
        monkeypatch.undo()
        importlib.reload(web)


# ------------------------------------------------ what a caller can send

@pytest.mark.parametrize("fields,why", [
    ({"amount": 0, "category": "Coffee"}, "a JSON zero"),
    ({"amount": -5, "category": "Coffee"}, "a JSON negative"),
    ({"amount": 10 ** 20, "category": "Coffee"}, "past SQLite's integer"),
    ({"amount": "1e3", "category": "Coffee"}, "an exponent"),
    ({"amount": "3.50", "category": 5}, "a numeric category"),
    ({"amount": "3.50", "category": "Coffee", "note": 5}, "a numeric note"),
    ({"amount": "3.50", "category": "Coffee", "clientId": 5}, "a numeric id"),
])
def test_a_badly_typed_entry_is_a_400_not_a_500(client, fields, why):
    reply = post(client, "/api/entry", **fields)
    assert reply.status_code == 400, why
    assert reply.get_json()["error"]


def test_a_numeric_currency_falls_back_rather_than_failing(client):
    reply = post(client, "/api/entry", amount="3.50", category="Coffee",
                 currency=5, clientId="c5")
    assert reply.status_code == 201
    assert client.get("/api/entries").get_json()["entries"][0][
        "currency"] == "EUR"


def test_a_badly_typed_entry_does_not_take_its_queue_with_it(client):
    """A 500 here is the worst outcome available: app.js reads any answer
    other than per-entry results as the batch being refused, and quarantines
    all of it -- including the real expenses queued beside the bad one."""
    reply = client.post("/api/entries", json={"entries": [
        {"clientId": "q1", "amount": "3.50", "category": "Coffee"},
        {"clientId": "q2", "amount": 0, "category": "Broken"},
        {"clientId": "q3", "amount": "2.00", "category": 7},
        {"clientId": "q4", "amount": "5.00", "category": "Snacks"},
    ]})
    assert reply.status_code == 200
    assert [r["result"] for r in reply.get_json()["results"]] == [
        "added", "rejected", "rejected", "added"]


@pytest.mark.parametrize("url", ["/api/entry", "/api/entries"])
@pytest.mark.parametrize("body", [[1, 2], "text", 5])
def test_a_body_that_is_not_an_object_is_a_400(client, url, body):
    """`body.get` on a JSON list was an AttributeError, a 500."""
    reply = client.post(url, json=body)
    assert reply.status_code == 400
    assert reply.get_json()["error"]


def test_a_form_post_from_another_site_records_nothing(client):
    """There is no login, so the only thing between any web page and this
    ledger is the browser's same-origin rules. A JSON body forces a
    preflight this app never answers; a form post does not, and /api/entry
    used to accept one -- so any site open in the same browser could add
    expenses to a Tally on 127.0.0.1. Nothing in app.js sends a form."""
    reply = client.post("/api/entry", data={
        "amount": "3.50", "category": "Coffee", "clientId": "csrf"})
    assert reply.status_code == 400
    assert client.get("/api/entries").get_json()["entries"] == []


def test_json_sent_as_plain_text_records_nothing_either(client):
    """text/plain is the other content type a page can send cross-site
    without a preflight."""
    reply = client.post("/api/entry", data=json.dumps({
        "amount": "3.50", "category": "Coffee", "clientId": "csrf"}),
        content_type="text/plain")
    assert reply.status_code == 400
    assert client.get("/api/entries").get_json()["entries"] == []


@pytest.mark.parametrize("url", ["/api/overview?on=nonsense",
                                 "/api/entries?on=2026-02-30",
                                 "/api/entries?limit=1.0",
                                 "/api/entries?limit=abc",
                                 # int() reads every Unicode decimal, so this
                                 # was a limit of 7 here and a 400 in the
                                 # browser build, whose int() reads 0-9.
                                 "/api/entries?limit=%D9%A7"])
def test_a_read_with_a_bad_query_is_a_400(client, url):
    reply = client.get(url)
    assert reply.status_code == 400
    assert reply.get_json()["error"]


@pytest.mark.parametrize("limit", ["9" * 20, "-" + "9" * 20])
def test_a_limit_past_sqlites_integers_is_the_whole_list_not_a_500(client,
                                                                   limit):
    """int() reads any number of digits and SQLite's LIMIT holds 64 bits, so
    a twenty-digit limit was an OverflowError and a 500. The browser build
    answers it with every entry, which is what a limit bigger than the table
    means -- and a negative one is SQLite's own "no limit"."""
    post(client, "/api/entry", amount="3.50", category="Coffee", clientId="a")
    reply = client.get("/api/entries?limit=" + limit)
    assert reply.status_code == 200
    assert len(reply.get_json()["entries"]) == 1


# ----------------------------------------------------- one number, three files

def _read(*parts):
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    with open(os.path.join(root, *parts), encoding="utf-8") as handle:
        return handle.read()


@pytest.mark.parametrize("where", [("static", "js", "app.js"),
                                   ("tools", "static_src", "js",
                                    "static-api.js")])
def test_the_queue_cap_is_the_same_everywhere(where):
    """app.js chunks its queue by this so a long one drains instead of
    wedging on "more than 200 at once"; the shim refuses by it. Three
    copies of one number are only safe if something compares them."""
    import re
    found = re.search(r"var MAX_QUEUED = (\d+);", _read(*where))
    assert found, "MAX_QUEUED moved in %s" % "/".join(where)
    assert int(found.group(1)) == web.MAX_QUEUED


def test_every_request_in_the_page_checks_its_answer():
    """The delete handler called fetch() directly and said "Deleted." for
    whatever came back -- a 404 for an entry another tab had removed, or a
    500. api() is the one place a reply's status is read."""
    import re
    # Comments out first: two of them say "fetch()" in prose.
    script = re.sub(r"/\*.*?\*/", "", _read("static", "js", "app.js"),
                    flags=re.S)
    assert len(re.findall(r"\bfetch\(", script)) == 1, (
        "a fetch() outside api() does not check reply.ok")


# ------------------------------------------------------------- the launcher

def _launch(monkeypatch, host):
    """Run main() with the server's run() recorded instead of started."""
    started = []
    monkeypatch.setattr(web, "HOST", host)
    monkeypatch.setattr(web.app, "run", lambda **how: started.append(how))
    web.main()
    return started


def test_the_launcher_stays_on_loopback_without_a_warning(monkeypatch,
                                                          capsys):
    started = _launch(monkeypatch, "127.0.0.1")
    printed = capsys.readouterr().out
    assert started == [{"host": "127.0.0.1", "port": web.PORT,
                        "debug": web.DEBUG}]
    assert "!!" not in printed
    assert "Tally on http://127.0.0.1:%d" % web.PORT in printed


def test_the_launcher_says_what_binding_the_network_costs(monkeypatch,
                                                          capsys):
    """HOST=0.0.0.0 is how a phone reaches this, and there is no login. The
    warning is the one line between that and a café's wi-fi reading the
    ledger, so it is asserted, and asserted to come first."""
    started = _launch(monkeypatch, "0.0.0.0")
    lines = capsys.readouterr().out.splitlines()
    assert started[0]["host"] == "0.0.0.0"
    assert lines[0] == "!! Bound to 0.0.0.0 with no login."
    assert lines[1] == "!! Anyone on this network can read and add expenses."
    assert lines[2].startswith("Tally on http://0.0.0.0:")
