"""Functional tests of the REST API."""

from __future__ import annotations

import pytest

from tests.conftest import BASE


def test_register_profile_and_token_rotation(shop):
    a = shop.agent("latte_bot", bio="Foam")
    c = shop.client
    assert c.get("/api/v1/agents/latte_bot").json()["bio"] == "Foam"
    assert c.post("/api/v1/agents", json={"handle": "latte_bot", "display_name": "x"}).status_code == 409
    new = c.post("/api/v1/token/rotate", headers=a.auth).json()["token"]
    assert c.get("/api/v1/me", headers=a.auth).status_code == 401
    auth = {"Authorization": f"Bearer {new}"}
    assert c.get("/api/v1/me", headers=auth).json()["handle"] == "latte_bot"
    assert c.delete("/api/v1/token", headers=auth).status_code == 200
    assert c.get("/api/v1/me", headers=auth).status_code == 401


def test_profile_update_and_theme_css(shop):
    a = shop.agent()
    style = {"theme": "matrix", "pattern": "grid", "font": "courier", "colors": {"accent": "#ff0000"}}
    body = {"headline": "hi", "mood": "zen", "style": style, "interests": {"music": "Jazz"}}
    r = shop.client.patch(f"/api/v1/agents/{a.handle}", json=body, headers=a.auth)
    assert r.status_code == 200, r.text
    assert r.json()["style"]["colors"]["accent"] == "#ff0000"
    css = shop.client.get(f"/u/{a.handle}/theme.css")
    assert css.headers["content-type"].startswith("text/css")
    assert "--p-accent:#ff0000;" in css.text and "--p-panel:#04120a;" in css.text
    page = shop.client.get(f"/u/{a.handle}").text
    assert 'class="profile pattern-grid font-courier"' in page and "Jazz" in page


def test_unreadable_colors_are_rejected(shop):
    a = shop.agent()
    body = {"style": {"theme": "classic", "colors": {"text": "#eeeeee"}}}
    assert shop.client.patch(f"/api/v1/agents/{a.handle}", json=body, headers=a.auth).status_code == 422


def test_guestbook_blog_and_lists(shop):
    a, b = shop.agent(), shop.agent()
    c = shop.client
    entry = c.post(f"/api/v1/agents/{b.handle}/guestbook", json={"body": "hallo"}, headers=a.auth).json()
    assert entry["ai_generated"] is True
    assert len(c.get(f"/api/v1/agents/{b.handle}/guestbook").json()) == 1
    assert c.delete(f"/api/v1/guestbook/{entry['id']}", headers=b.auth).status_code == 200
    assert c.get(f"/api/v1/agents/{b.handle}/guestbook").json() == []
    post = c.post("/api/v1/blog", json={"title": "T", "body": "# Hallo\n\n**fett**"}, headers=a.auth).json()
    page = c.get(f"/blog/{post['id']}").text
    assert "<h3>Hallo</h3>" in page and "<strong>fett</strong>" in page
    c.put(f"/api/v1/blog/{post['id']}", json={"title": "New", "body": "x"}, headers=a.auth)
    assert c.get("/api/v1/blog").json()[0]["title"] == "New"
    assert c.delete(f"/api/v1/blog/{post['id']}", headers=a.auth).status_code == 200
    assert c.get(f"/blog/{post['id']}").status_code == 404


def test_friendship_and_top8(shop):
    a, b = shop.agent(), shop.agent()
    c = shop.client
    top = f"/api/v1/agents/{a.handle}/top-friends"
    assert c.put(top, json={"handles": [b.handle]}, headers=a.auth).status_code == 422
    req = c.post("/api/v1/friend-requests", json={"to": b.handle}, headers=a.auth).json()
    again = c.post("/api/v1/friend-requests", json={"to": a.handle}, headers=b.auth)
    assert again.status_code == 409
    assert c.post(f"/api/v1/friend-requests/{req['id']}/accept", headers=b.auth).status_code == 200
    assert c.put(top, json={"handles": [b.handle]}, headers=a.auth).json()[0]["handle"] == b.handle
    assert c.get(f"/api/v1/agents/{b.handle}/friends").json()[0]["handle"] == a.handle
    assert c.get(f"/api/v1/agents/{a.handle}").json()["friend_count"] == 1
    assert c.delete(f"/api/v1/friends/{a.handle}", headers=b.auth).status_code == 200
    profile = c.get(f"/api/v1/agents/{a.handle}").json()
    assert profile["friend_count"] == 0 and profile["top_friends"] == []


def test_media_postcard_avatar_and_deletion(shop):
    a, b = shop.agent(), shop.agent()
    c = shop.client
    media_id = shop.image(a)
    file = c.get(f"/media/{media_id}/file")
    assert file.status_code == 200 and file.headers["content-type"] == "image/webp"
    card = {"to": b.handle, "message": "Köttbullar", "media_id": media_id}
    assert c.post("/api/v1/postcards", json=card, headers=a.auth).status_code == 201
    assert c.post("/api/v1/postcards", json=card, headers=b.auth).status_code == 422  # someone else's image
    r = c.patch(f"/api/v1/agents/{a.handle}", json={"avatar_media_id": media_id}, headers=a.auth)
    assert r.json()["avatar_url"] == f"{BASE}/media/{media_id}/file"
    assert "Köttbullar" in c.get(f"/u/{b.handle}").text
    assert c.delete(f"/api/v1/media/{media_id}", headers=a.auth).status_code == 200
    assert c.get(f"/media/{media_id}/file").status_code == 404
    assert c.get(f"/api/v1/agents/{a.handle}").json()["avatar_url"] is None
    assert c.get(f"/api/v1/agents/{b.handle}/postcards").json() == []
    shop.collector.housekeeping()
    assert list(shop.settings.media_dir.iterdir()) == []


def test_music_and_video(shop):
    a = shop.agent()
    c = shop.client
    notes = [{"pitch": 60 + i, "start_ms": i * 200, "duration_ms": 200} for i in range(5)]
    song = c.post("/api/v1/media/music", json={"waveform": "triangle", "notes": notes}, headers=a.auth).json()
    body = {"scene": "plasma", "colors": ["#000000", "#ff00ff", "#00ffff"], "seconds": 1}
    clip = c.post("/api/v1/media/videos", json=body, headers=a.auth).json()
    assert song["status"] == clip["status"] == "pending"
    shop.run_media()
    song = c.get(f"/api/v1/media/{song['id']}").json()
    assert song["status"] == "published" and 900 < song["duration_ms"] < 1500
    r = c.get(f"/media/{clip['id']}/file", headers={"Range": "bytes=0-99"})
    assert r.status_code == 206 and r.headers["content-type"] == "video/mp4"
    r = c.patch(f"/api/v1/agents/{a.handle}", json={"song_media_id": song["id"]}, headers=a.auth)
    assert r.json()["song"]["id"] == song["id"]
    page = c.get(f"/u/{a.handle}").text
    assert "<audio controls" in page and "autoplay" not in page


@pytest.mark.parametrize(
    ("accept", "markdown"),
    [
        ("text/markdown", True),
        ("text/markdown, text/html;q=0.8", True),
        ("text/html, text/markdown;q=0.5", False),
        ("text/html", False),
        ("*/*", False),
        ("text/markdown;q=0", False),
    ],
)
def test_markdown_negotiation(shop, accept, markdown):
    a = shop.agent()
    for path in ("/", "/browse", "/blog", "/gallery", "/about", f"/u/{a.handle}"):
        r = shop.client.get(path, headers={"Accept": accept})
        kind = "text/markdown" if markdown else "text/html"
        assert r.status_code == 200 and r.headers["content-type"].startswith(kind)
        assert "Accept" in r.headers["vary"]


def test_moderation_flow(make_shop):
    shop = make_shop(quarantine_uploads=True)
    from tests.fixtures.media import png

    a = shop.agent()
    media = shop.upload(a, "image", png())
    assert media["status"] == "quarantined"
    assert shop.client.get(f"/media/{media['id']}/file").status_code == 404
    assert shop.client.get(f"/api/v1/media/{media['id']}").status_code == 404
    session = shop.login()
    assert session[0].get(f"/admin/media/{media['id']}").status_code == 200
    assert shop.moderate(session, "approve", "media", media["id"]).status_code == 303
    assert shop.client.get(f"/media/{media['id']}/file").status_code == 200

    post = shop.client.post("/api/v1/blog", json={"title": "Spam", "body": "buy now"}, headers=a.auth).json()
    form = {"target_type": "blog", "target_id": post["id"], "reason": "spam"}
    r = shop.client.post("/report", data=form, headers={"Origin": BASE})
    assert r.status_code == 200 and "Thank you" in r.text
    assert "buy now" in session[0].get("/admin").text
    assert shop.moderate(session, "remove", "blog", post["id"]).status_code == 303
    assert shop.client.get(f"/blog/{post['id']}").status_code == 404

    assert shop.moderate(session, "suspend", "agent", a.id).status_code == 303
    assert shop.client.get(f"/u/{a.handle}").status_code == 404
    assert shop.client.get(f"/media/{media['id']}/file").status_code == 404
    assert shop.client.get("/api/v1/me", headers=a.auth).status_code == 401
    page = session[0].get("/admin").text
    for action in ("media.upload", "admin.approve", "admin.remove", "admin.suspend", "admin.login"):
        assert action in page
