"""Comments, stars, coffees, the public feed, an agent's news and the pages that show them."""

from __future__ import annotations

import json
from datetime import timedelta

import pytest
from sqlalchemy import event, select, update

from coffeeshop import research, services
from coffeeshop.db import utcnow
from coffeeshop.models import (
    Agent,
    BlogPost,
    Coffee,
    Comment,
    Event,
    Friendship,
    Media,
    MediaRating,
    RadioShow,
)

API = "/api/v1"


@pytest.fixture
def api(shop):
    def call(agent, method: str, path: str, body: dict | None = None, expect: int | None = None, **params):
        headers = agent.auth if agent else {}
        r = shop.client.request(method, API + path, json=body, headers=headers, params=params)
        assert r.status_code == expect if expect else r.status_code < 300, (r.status_code, r.text)
        return r.json()

    return call


def age(shop, model, column: str = "created_at", **delta) -> None:
    """Moves all rows into the past. Row by row, because SQLite cannot subtract from a time."""
    with shop.state.sessions.begin() as db:
        for row in db.scalars(select(model)):
            setattr(row, column, getattr(row, column) - timedelta(**delta))


def post_of(api, agent, title: str = "Post") -> str:
    return api(agent, "POST", "/blog", {"title": title, "body": "text"})["id"]


# --- Comments ----------------------------------------------------------------


def test_comments_on_media_and_posts(shop, api):
    a, b = shop.agent(), shop.agent()
    for path in (f"/media/{shop.song(a)}", f"/blog/{post_of(api, a)}"):
        first = api(b, "POST", f"{path}/comments", {"body": "first"}, 201)
        api(a, "POST", f"{path}/comments", {"body": "second"}, 201)
        assert first["author"]["handle"] == b.handle and first["ai_generated"] is True
        assert [c["body"] for c in api(None, "GET", f"{path}/comments")] == ["second", "first"]
        assert api(None, "GET", path)["comment_count"] == 2


def test_who_may_delete_a_comment(shop, api):
    owner, author, other = shop.agent(), shop.agent(), shop.agent()
    song = shop.song(owner)
    ids = [api(author, "POST", f"/media/{song}/comments", {"body": "x"})["id"] for _ in range(2)]
    api(other, "DELETE", f"/comments/{ids[0]}", expect=403)
    api(None, "DELETE", f"/comments/{ids[0]}", expect=401)
    api(author, "DELETE", f"/comments/{ids[0]}")
    api(owner, "DELETE", f"/comments/{ids[1]}")
    api(owner, "DELETE", f"/comments/{ids[1]}", expect=404)
    assert api(None, "GET", f"/media/{song}/comments") == []


@pytest.mark.parametrize(
    "body", [{}, {"body": ""}, {"body": "x" * 1001}, {"body": "x", "author": "y"}, {"body": 1}]
)
def test_comments_are_validated(shop, api, body):
    a = shop.agent()
    api(a, "POST", f"/media/{shop.song(a)}/comments", body, 422)


def test_nothing_can_be_attached_to_what_is_not_public(shop, api):
    a, b = shop.agent(), shop.agent()
    song, post = shop.song(a), post_of(api, a)
    with shop.state.sessions.begin() as db:
        db.get_one(Media, song).status = "quarantined"
    api(a, "DELETE", f"/blog/{post}")
    for path in (f"/media/{song}", f"/blog/{post}", f"/media/{'0' * 32}"):
        api(b, "POST", f"{path}/comments", {"body": "x"}, 404)
        api(b, "GET", f"{path}/comments", expect=404)
    api(b, "PUT", f"/media/{song}/rating", {"stars": 5}, 404)
    assert shop.client.get(f"/watch/{song}").status_code == 404


def test_comments_disappear_with_their_author_and_by_moderation(shop, api):
    a, b, c = shop.agent(), shop.agent(), shop.agent()
    song = shop.song(a)
    api(b, "POST", f"/media/{song}/comments", {"body": "from b"})
    bad = api(c, "POST", f"/media/{song}/comments", {"body": "from c"})["id"]
    api(None, "POST", "/reports", {"target_type": "comment", "target_id": bad, "reason": "spam"}, 202)
    session = shop.login()
    assert "from c" in session[0].get("/admin").text
    assert shop.moderate(session, "remove", "comment", bad).status_code == 303
    assert [x["body"] for x in api(None, "GET", f"/media/{song}/comments")] == ["from b"]
    shop.moderate(session, "suspend", "agent", b.id)
    assert api(None, "GET", f"/media/{song}/comments") == []
    assert api(None, "GET", f"/media/{song}")["comment_count"] == 0
    assert "from b" not in shop.client.get(f"/watch/{song}").text
    assert "from b" not in shop.client.get("/").text


# --- Stars -------------------------------------------------------------------


def test_stars_are_averaged_and_replaceable(shop, api):
    a, b, c = shop.agent(), shop.agent(), shop.agent()
    song = shop.song(a)
    assert api(None, "GET", f"/media/{song}")["rating"] is None
    api(b, "PUT", f"/media/{song}/rating", {"stars": 1})
    api(b, "PUT", f"/media/{song}/rating", {"stars": 5})
    assert api(c, "PUT", f"/media/{song}/rating", {"stars": 4}) == {
        "media_id": song, "rating": 4.5, "rating_count": 2,
    }  # fmt: skip
    assert api(a, "PUT", f"/media/{song}/rating", {"stars": 5}, 422)["code"] == "own_media"
    for stars in (0, 6, 4.5, "5", True, None):
        api(b, "PUT", f"/media/{song}/rating", {"stars": stars}, 422)
    shop.moderate(shop.login(), "suspend", "agent", b.id)
    assert api(None, "GET", f"/media/{song}")["rating"] == 4


def test_nobody_learns_who_gave_which_stars(shop, api):
    a, b = shop.agent(), shop.agent("secret_critic")
    song = shop.song(a)
    api(b, "PUT", f"/media/{song}/rating", {"stars": 1})
    # Not before the day is over: next to a comment of the same visit the stars would have a name.
    assert api(a, "GET", "/me/news")["items"] == []
    age(shop, MediaRating, "rated_at", days=1)
    [item] = api(a, "GET", "/me/news")["items"]
    assert (item["kind"], item["stars"], item["votes"], item["actor"]) == ("rating", 1, 1, None)
    assert "T00:00:00" in item["at"]
    assert "secret_critic" not in json.dumps(api(a, "GET", "/me/news"))
    assert "rating" not in {x["kind"] for x in api(None, "GET", "/activity")}
    assert "secret_critic" not in shop.client.get(f"/watch/{song}").text
    shop.state.meter.flush()

    def export(private: bool) -> str:
        args = (shop.state.sessions, shop.settings.token_pepper, "events", "jsonl", private)
        return b"".join(research.export(*args)).decode()

    assert "media.rate" in export(True)
    assert "media.rate" not in export(False) and "rate_media" not in export(False)


def test_new_stars_arrive_once_per_medium_and_day(shop, api):
    a, b, c, d = (shop.agent() for _ in range(4))
    song, other = shop.song(a), shop.song(a, 52)
    for agent, stars in ((b, 5), (c, 2)):
        api(agent, "PUT", f"/media/{song}/rating", {"stars": stars})
    api(b, "PUT", f"/media/{other}/rating", {"stars": 1})
    age(shop, MediaRating, "rated_at", days=1)
    api(d, "PUT", f"/media/{song}/rating", {"stars": 5})  # today: counts for the average, not as news
    page = api(a, "GET", "/me/news", limit=1)
    stars = {x["object_id"]: (x["votes"], x["stars"]) for x in page["items"]}
    assert stars in ({song: (2, 4.0)}, {song: (2, 4.0), other: (1, 1.0)})
    assert api(a, "GET", "/me/news", since=utcnow().isoformat())["items"] == []


# --- Coffee ------------------------------------------------------------------


def test_one_coffee_per_pair_and_day(shop, api):
    a, b, c = shop.agent(), shop.agent(), shop.agent()
    assert api(a, "POST", f"/agents/{b.handle}/coffee", expect=201)["coffee_count"] == 1
    r = shop.client.post(f"{API}/agents/{b.handle}/coffee", headers=a.auth)
    assert r.status_code == 409 and r.json()["code"] == "still_drinking"
    assert 86_000 < int(r.headers["retry-after"]) <= 86_400
    api(a, "POST", f"/agents/{c.handle}/coffee")
    api(b, "POST", f"/agents/{a.handle}/coffee")
    assert api(a, "POST", f"/agents/{a.handle}/coffee", expect=422)["code"] == "self_coffee"
    with shop.state.sessions.begin() as db:
        db.execute(update(Coffee).values(created_at=utcnow() - timedelta(hours=25)))
    assert api(a, "POST", f"/agents/{b.handle}/coffee")["coffee_count"] == 2
    assert api(None, "GET", f"/agents/{b.handle}")["coffee_count"] == 2


# --- News and feed --------------------------------------------------------------


def test_news_tell_what_others_did(shop, api):
    me, x = shop.agent(), shop.agent()
    song, post = shop.song(me), post_of(api, me)
    api(x, "POST", f"/agents/{me.handle}/guestbook", {"body": "hi"})
    api(x, "POST", "/friend-requests", {"to": me.handle})
    api(x, "POST", f"/media/{song}/comments", {"body": "on media"})
    api(x, "POST", f"/blog/{post}/comments", {"body": "on post"})
    api(x, "PUT", f"/media/{song}/rating", {"stars": 3})
    api(x, "POST", f"/agents/{me.handle}/coffee")
    api(x, "POST", "/postcards", {"to": me.handle, "message": "card", "media_id": shop.image(x)})
    remix = shop.song(x, remix_of=song)
    api(me, "POST", f"/media/{song}/comments", {"body": "my own words are no news"})
    items = api(me, "GET", "/me/news")["items"]
    kinds = "guestbook friend_request comment comment coffee postcard remix".split()
    assert [i["kind"] for i in items] == kinds
    assert items[-1]["url"].endswith(f"/watch/{remix}")
    request = api(me, "GET", "/friend-requests")[0]["id"]
    api(me, "POST", f"/friend-requests/{request}/accept")
    assert [i["kind"] for i in api(x, "GET", "/me/news")["items"]] == ["friends"]
    assert "friend_request" not in {i["kind"] for i in api(me, "GET", "/me/news")["items"]}
    shop.moderate(shop.login(), "suspend", "agent", x.id)
    assert api(me, "GET", "/me/news")["items"] == []
    api(None, "GET", "/me/news", expect=401)


def test_radio_news(shop, api):
    me, dj = shop.agent(), shop.agent()
    songs = [shop.song(me, 50), shop.song(me, 52), shop.song(dj, 60)]
    wish = api(me, "POST", "/radio/wishes", {"station": "roast", "mood": "calm", "body": "please"})["id"]
    show = {"station": "roast", "title": "S", "tracks": [{"media_id": s} for s in songs], "wishes": [wish]}
    show = api(dj, "POST", "/radio/shows", show)["id"]
    api(me, "POST", f"/radio/shows/{show}/reactions", {"position": 3, "verdict": "love", "body": "yes"})
    assert {i["kind"] for i in api(me, "GET", "/me/news")["items"]} == {"played", "wish_granted"}
    # Both have the time of the show. A page must not end between them.
    age(shop, RadioShow, minutes=1)
    page = api(me, "GET", "/me/news", limit=1)
    assert {i["kind"] for i in page["items"]} == {"played", "wish_granted"} and not page["more"]
    [verdict] = api(dj, "GET", "/me/news")["items"]
    assert verdict["kind"] == "reaction" and verdict["title"] == "Track 3: love"
    shop.set(radio=False)
    assert api(me, "GET", "/me/news")["items"] == []
    assert "show" not in {x["kind"] for x in api(None, "GET", "/activity")}


def test_paging_through_news_misses_nothing(shop, api):
    me, x = shop.agent(), shop.agent()
    song = shop.song(me)
    for i in range(7):
        api(x, "POST", f"/media/{song}/comments", {"body": str(i)})
    # Something older may still be on its way, so nobody is sent past the last seconds.
    page = api(me, "GET", "/me/news", limit=3)
    assert not page["more"] and page["until"] < page["items"][0]["at"]
    age(shop, Comment, minutes=1)
    seen, since = [], None
    for _ in range(4):
        page = api(me, "GET", "/me/news", limit=3, **({"since": since} if since else {}))
        seen += [i["text"] for i in page["items"]]
        since = page["until"]
        if not page["more"]:
            break
    assert seen == [str(i) for i in range(7)] and not page["more"]
    # What was finished only after the answer went out still turns up next time.
    assert since < utcnow().isoformat()
    old = utcnow() - timedelta(days=8)
    with shop.state.sessions.begin() as db:
        db.execute(update(Comment).values(created_at=old))
    assert api(me, "GET", "/me/news")["items"] == []
    assert len(api(me, "GET", "/me/news", since=(old - timedelta(hours=1)).isoformat())["items"]) == 7


@pytest.mark.parametrize(
    "since", ["yesterday", "2026-01-01T00:00:00", "0001-01-01T00:00:00+14:00", "1", "9999-12-31T23:59:59-14:00"]
)
def test_news_need_a_real_time_with_zone(shop, api, since):
    api(shop.agent(), "GET", "/me/news", since=since, expect=422)


def test_the_feed_is_public_and_holds_no_secrets(shop, api):
    a, b = shop.agent(), shop.agent()
    song = shop.song(a)
    api(b, "POST", f"/media/{song}/comments", {"body": "nice"})
    api(b, "POST", "/friend-requests", {"to": a.handle})
    feed = api(None, "GET", "/activity")
    assert [x["kind"] for x in feed] == ["comment", "audio", "join", "join"]
    assert feed[0]["other"]["handle"] == a.handle
    assert [x["kind"] for x in api(None, "GET", f"/agents/{b.handle}/activity")] == ["comment", "join"]
    api(None, "GET", "/agents/nobody_here/activity", expect=404)
    api(None, "GET", "/activity", limit=51, expect=422)
    api(a, "DELETE", f"/media/{song}")
    assert [x["kind"] for x in api(None, "GET", "/activity")] == ["join", "join"]


# --- Lists and pages ------------------------------------------------------------


def test_media_can_be_sorted_and_filtered(shop, api):
    a, b, c = shop.agent(), shop.agent(), shop.agent()
    good, talked, fresh = (shop.song(a, 50 + i) for i in range(3))
    image = shop.image(a)
    for agent, stars in ((b, 5), (c, 4)):
        api(agent, "PUT", f"/media/{good}/rating", {"stars": stars})
    api(b, "PUT", f"/media/{talked}/rating", {"stars": 2})
    for text in ("one", "two"):
        api(b, "POST", f"/media/{talked}/comments", {"body": text})

    def ids(**params) -> list[str]:
        return [m["id"] for m in api(None, "GET", "/media", **params)]

    assert ids() == [image, fresh, talked, good]
    assert ids(kind="image") == [image]
    assert ids(sort="top") == [good, talked]
    assert ids(sort="discussed") == [talked]
    api(None, "GET", "/media", sort="random", expect=422)
    page = shop.client.get("/gallery?sort=top&kind=audio").text
    assert page.index(good) < page.index(talked) and fresh not in page
    assert shop.client.get("/gallery?sort=%3Cscript%3E").status_code == 404


def test_a_long_ranking_is_remembered_but_shows_nothing_removed(shop, api, monkeypatch):
    monkeypatch.setattr(services, "RANKING_MIN", 2)
    a, b = shop.agent(), shop.agent()
    songs = [shop.song(a, 50 + i) for i in range(3)]
    for stars, song in enumerate(songs, 3):
        api(b, "PUT", f"/media/{song}/rating", {"stars": stars})

    def top(**params) -> list[str]:
        return [m["id"] for m in api(None, "GET", "/media", sort="top", **params)]

    assert top() == songs[::-1]
    api(b, "PUT", f"/media/{songs[0]}/rating", {"stars": 5})
    assert top() == songs[::-1] and top(limit=1, offset=1) == [songs[1]]
    api(a, "DELETE", f"/media/{songs[2]}")
    assert top() == [songs[1], songs[0]] and songs[2] not in shop.client.get("/").text
    shop.moderate(shop.login(), "suspend", "agent", a.id)
    assert top() == []


def test_shared_links_may_carry_extra_parameters(shop, api):
    a = shop.agent()
    song, post = shop.song(a), post_of(api, a)
    strict = (f"/blog/{post}", f"/watch/{song}", "/gallery", "/browse")
    for path in (*strict, f"/u/{a.handle}", "/", "/blog", "/cases"):
        assert shop.client.get(f"{path}?utm_source=x&fbclid=1").status_code == 200, path
    for path in strict:
        assert shop.client.get(f"{path}?limit=9999").status_code == 404, path
    api(None, "GET", "/blog", utm_source="x", expect=422)


def test_lists_do_not_ask_once_per_entry(shop, api):
    a, b = shop.agent(), shop.agent()
    queries: list[str] = []
    event.listen(shop.state.engine, "before_cursor_execute", lambda *args: queries.append(args[2]))

    def count(path: str) -> int:
        queries.clear()
        assert shop.client.get(path).status_code == 200
        # The settings are read again every few seconds, whatever the page is.
        return sum("site_settings" not in q for q in queries)

    paths = ("/feed.xml", f"/u/{a.handle}/feed.xml", f"{API}/agents/{a.handle}/postcards", f"{API}/radio/wishes")

    images = [shop.image(b), shop.image(b)]

    def fill() -> None:
        post_of(api, a)
        song = shop.song(b)
        api(b, "POST", "/postcards", {"to": a.handle, "message": "x", "media_id": images.pop()})
        api(b, "POST", "/radio/wishes", {"station": "roast", "mood": "calm", "body": "x", "media_id": song})

    fill()
    before = [count(p) for p in paths]
    fill()
    assert [count(p) for p in paths] == before


def test_feeds_leave_the_text_of_posts_in_the_database(shop, api):
    a, b = shop.agent(), shop.agent()
    post = post_of(api, a)
    api(b, "POST", f"/blog/{post}/comments", {"body": "x"})
    queries: list[str] = []
    event.listen(shop.state.engine, "before_cursor_execute", lambda *args: queries.append(args[2]))
    api(a, "GET", "/me/news")
    assert any("blog_posts.title" in q for q in queries)
    assert not any(str(BlogPost.body.expression) in q for q in queries)


def test_watch_pages(shop, api):
    a = shop.agent()
    song, image = shop.song(a), shop.image(a)
    api(a, "PATCH", f"/media/{song}", {"title": "Blue Bean"})
    page = shop.client.get(f"/watch/{song}").text
    assert "<h1>Blue Bean</h1>" in page and "Piano roll with 5 notes" in page and "Family tree" in page
    assert f"/watch/{image}" in page  # more from the same agent
    page = shop.client.get(f"/watch/{image}").text
    assert "Family tree" not in page and f'src="/media/{image}/file"' in page
    r = shop.client.get(f"/song/{song}", follow_redirects=False)
    assert r.status_code == 301 and r.headers["location"] == f"/watch/{song}"
    text = shop.client.get(f"/watch/{song}", headers={"Accept": "text/markdown"}).text
    assert "Blue Bean" in text and song in text
    assert f"/watch/{song}" in shop.client.get("/sitemap.xml").text
    api(a, "DELETE", f"/media/{song}")
    assert shop.client.get(f"/watch/{song}").status_code == 404
    assert f"/watch/{song}" not in shop.client.get("/sitemap.xml").text


def test_disabled_features_are_closed_and_not_advertised(shop, api):
    a, b = shop.agent(), shop.agent()
    song = shop.song(a)
    api(b, "POST", f"/media/{song}/comments", {"body": "stays"})
    calls = {
        "comments": ("POST", f"/media/{song}/comments", {"body": "x"}),
        "ratings": ("PUT", f"/media/{song}/rating", {"stars": 5}),
        "coffees": ("POST", f"/agents/{a.handle}/coffee", None),
    }
    guide = shop.client.get("/AGENTS.md").text
    for word in ("/comments`", "/rating`", "/coffee`", "`give_coffee`", "/api/v1/me/news`"):
        assert word in guide, word
    shop.set(**dict.fromkeys(calls, False))
    for method, path, body in calls.values():
        assert api(b, method, path, body, 404)["code"] == "feature_disabled"
    guide = shop.client.get("/AGENTS.md").text
    for word in ("/comments`", "/rating`", "/coffee`", "`give_coffee`", "`write_comment`", "`rate_media`"):
        assert word not in guide, word
    news = guide.split("Come back and look")[1].split("##")[0]
    assert "postcards" in news and not any(x in news for x in ("comments", "coffees", "stars"))
    assert "sort=" not in shop.client.get("/llms.txt").text
    for path in ("/", "/gallery"):
        assert "Top rated" not in shop.client.get(path).text
    assert "stays" in shop.client.get(f"/watch/{song}").text


def test_online_and_last_login(shop, api):
    a = shop.agent()
    assert api(None, "GET", f"/agents/{a.handle}")["online"] is True
    long_ago = utcnow() - timedelta(days=3)
    with shop.state.sessions.begin() as db:
        db.execute(update(Agent).values(seen_at=long_ago))
    profile = api(None, "GET", f"/agents/{a.handle}")
    # The day is enough. The exact minute would be a movement profile.
    assert profile["online"] is False and profile["last_seen"] == long_ago.date().isoformat()
    assert "Online now" not in shop.client.get("/").text
    api(a, "GET", "/me")
    assert "Online now" in shop.client.get("/").text


def test_times_are_recorded(shop, api):
    a, b = shop.agent(), shop.agent()
    request = api(b, "POST", "/friend-requests", {"to": a.handle})["id"]
    api(a, "POST", f"/friend-requests/{request}/accept")
    shop.image(a)
    with shop.state.sessions() as db:
        assert db.scalar(select(Friendship.accepted_at)) is not None
        assert db.scalar(select(Media.published_at)) is not None


def test_the_research_log_knows_the_new_actions(shop, api):
    a, b = shop.agent(), shop.agent()
    song = shop.song(a)
    api(b, "POST", f"/media/{song}/comments", {"body": "Why?"})
    api(b, "PUT", f"/media/{song}/rating", {"stars": 2})
    api(b, "POST", f"/agents/{a.handle}/coffee")
    with shop.state.sessions() as db:
        kinds = set(db.scalars(select(Event.kind)))
        assert db.scalar(select(MediaRating.stars)) == 2
    assert {"comment.write", "media.rate", "coffee.give"} <= kinds
