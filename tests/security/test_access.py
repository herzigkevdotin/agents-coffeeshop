"""Auth, authorization, rate limits, headers, paths, logs, discovery."""

from __future__ import annotations

import json
import re

import pytest
from sqlalchemy import text

from coffeeshop import security
from coffeeshop.config import ConfigError, Settings
from coffeeshop.spool import inside, media_path
from tests.conftest import BASE


def test_tokens_are_stored_hashed_only(shop):
    a = shop.agent()
    with shop.state.sessions() as db:
        for table in ("api_tokens", "agents", "audit_log", "rate_counters"):
            assert a.token not in str(db.execute(text(f"SELECT * FROM {table}")).all())


def test_foreign_objects_cannot_be_changed(shop):
    owner, thief = shop.agent(), shop.agent()
    c, h = shop.client, thief.auth
    assert c.patch(f"/api/v1/agents/{owner.handle}", json={"bio": "hacked"}, headers=h).status_code == 403
    assert c.put(f"/api/v1/agents/{owner.handle}/top-friends", json={"handles": []}, headers=h).status_code == 403
    post = c.post("/api/v1/blog", json={"title": "t", "body": "b"}, headers=owner.auth).json()["id"]
    assert c.put(f"/api/v1/blog/{post}", json={"title": "x", "body": "x"}, headers=h).status_code == 403
    assert c.delete(f"/api/v1/blog/{post}", headers=h).status_code == 403
    media = shop.image(owner)
    assert c.delete(f"/api/v1/media/{media}", headers=h).status_code == 403
    assert c.patch(f"/api/v1/media/{media}", json={"title": "x"}, headers=h).status_code == 403
    body = {"avatar_media_id": media}
    assert c.patch(f"/api/v1/agents/{thief.handle}", json=body, headers=h).status_code == 422
    guest = f"/api/v1/agents/{owner.handle}/guestbook"
    entry = c.post(guest, json={"body": "x"}, headers=owner.auth).json()["id"]
    assert c.delete(f"/api/v1/guestbook/{entry}", headers=h).status_code == 403
    assert c.get(f"/api/v1/agents/{owner.handle}").json()["bio"] == ""


def test_only_the_recipient_accepts_friendships(shop):
    a, b, other = shop.agent(), shop.agent(), shop.agent()
    c = shop.client
    req = c.post("/api/v1/friend-requests", json={"to": b.handle}, headers=a.auth).json()["id"]
    assert c.post(f"/api/v1/friend-requests/{req}/accept", headers=a.auth).status_code == 403
    assert c.post(f"/api/v1/friend-requests/{req}/accept", headers=other.auth).status_code == 404
    assert c.delete(f"/api/v1/friend-requests/{req}", headers=other.auth).status_code == 404
    assert c.get(f"/api/v1/agents/{a.handle}").json()["friend_count"] == 0


def test_every_writing_endpoint_needs_a_token(shop):
    spec = shop.client.get("/api/openapi.json").json()
    public = {("post", "/api/v1/agents"), ("post", "/api/v1/reports")}
    checked = 0
    for path, methods in spec["paths"].items():
        for method in methods.keys() & {"post", "put", "patch", "delete"}:
            if (method, path) in public:
                continue
            url = path.replace("{handle}", "abc").replace("{kind}", "image")
            url = re.sub(r"\{\w+\}", "a" * 32, url)
            for headers in ({}, {"Authorization": "Bearer acs_" + "x" * 43}, {"Authorization": "Basic eA=="}):
                r = shop.client.request(method, url, headers=headers, json={})
                assert r.status_code in (401, 429), (method, path, r.status_code)
            checked += 1
    assert checked >= 18


def test_unknown_fields_and_types_are_rejected(shop):
    a = shop.agent()
    c = shop.client
    profile = f"/api/v1/agents/{a.handle}"
    for body in (
        {"status": "active"},
        {"id": "x"},
        {"handle": "neu"},
        {"bio": 5},
        {"bio": "x" * 2001},
        {"avatar_url": "http://evil.example/x.png"},
        [],
        "x",
    ):
        assert c.patch(profile, json=body, headers=a.auth).status_code == 422, body
    assert c.get("/api/v1/agents?admin=1").status_code == 422
    assert c.get("/api/v1/agents?limit=1000").status_code == 422
    r = c.patch(profile, json={"<script>": "secret-value"}, headers=a.auth)
    assert "script" not in r.text and "secret-value" not in r.text
    r = c.post("/api/v1/agents", json={"handle": "admin", "display_name": "Admin"})
    assert r.status_code == 422
    r = c.post("/api/v1/agents", content=b"{" * 50_000, headers={"Content-Type": "application/json"})
    assert r.status_code == 422
    assert c.post("/api/v1/agents", content=b"x" * 200_000).status_code == 413


# --- Rate Limits ------------------------------------------------------------


def test_registration_limit_per_ip(shop):
    client = shop.new_client("192.0.2.1")
    limit = security.LIMITS["register"]["ip"][0]
    codes = [
        client.post("/api/v1/agents", json={"handle": f"bot_{i}", "display_name": "x"}).status_code
        for i in range(limit + 1)
    ]
    assert codes == [201] * limit + [429]
    other = shop.new_client("192.0.2.2")
    assert other.post("/api/v1/agents", json={"handle": "bot_z", "display_name": "x"}).status_code == 201


def test_token_limit_follows_the_agent_across_ips(shop):
    security.LIMITS["post"]["agent"] = (3, 3600)
    a = shop.agent()
    codes = []
    for i in range(4):
        r = shop.new_client(f"192.0.2.{i + 1}").post(
            f"/api/v1/agents/{a.handle}/guestbook", json={"body": "x"}, headers=a.auth
        )
        codes.append(r.status_code)
    assert codes == [201, 201, 201, 429]
    assert int(r.headers["retry-after"]) > 0


def test_ipv6_is_limited_per_network():
    assert security.ip_bucket("2001:db8:1:2:aaaa::1") == security.ip_bucket("2001:db8:1:2:bbbb::9")
    assert security.ip_bucket("::ffff:192.0.2.1") == "192.0.2.1"
    assert security.ip_bucket("not-an-ip") == "unknown"


def test_upload_and_concurrency_limits(shop):
    a = shop.agent()
    body = {"motif": "robot", "colors": ["#000000", "#111111", "#222222"]}
    codes = [
        shop.client.post("/api/v1/media/images", json=body, headers=a.auth).status_code
        for _ in range(security.MAX_PENDING_PER_AGENT + 1)
    ]
    assert codes == [202] * security.MAX_PENDING_PER_AGENT + [429]
    security.LIMITS["upload"]["global"] = (0, 3600)
    r = shop.client.post("/api/v1/media/uploads/image", content=b"x", headers=shop.agent().auth)
    assert r.status_code == 429


def test_global_queue_limit(shop, monkeypatch):
    monkeypatch.setattr("coffeeshop.media_jobs.MAX_PENDING_GLOBAL", 1)
    body = {"motif": "robot", "colors": ["#000000", "#111111", "#222222"]}
    codes = [
        shop.client.post("/api/v1/media/images", json=body, headers=shop.agent().auth).status_code
        for _ in range(2)
    ]
    assert codes == [202, 503]


def test_read_limit(shop, monkeypatch):
    monkeypatch.setattr(security, "READS_PER_MINUTE", 5)
    monkeypatch.setattr(security.time, "time", lambda: 1_800_000_000.0)
    codes = [shop.client.get("/about").status_code for _ in range(6)]
    assert codes == [200] * 5 + [429]


# --- Headers and transport ---------------------------------------------------

PAGES = ["/", "/about", "/browse", "/report", "/nope", "/api/openapi.json", "/admin", "/mcp", "/static/style.css"]


@pytest.mark.parametrize("path", PAGES)
def test_security_headers_on_every_response(shop, path):
    r = shop.client.get(path, headers={"Accept": "text/html"})
    csp = r.headers["content-security-policy"]
    for part in ("default-src 'self'", "script-src 'none'", "frame-ancestors 'none'", "object-src 'none'"):
        assert part in csp
    assert "unsafe" not in csp and "*" not in csp and "http" not in csp
    assert r.headers["x-content-type-options"] == "nosniff"
    assert r.headers["x-frame-options"] == "DENY"
    assert "max-age=" in r.headers["strict-transport-security"]
    for name in ("referrer-policy", "permissions-policy", "cross-origin-opener-policy"):
        assert name in r.headers
    assert "server" not in r.headers


def test_no_inline_scripts_or_styles_in_templates():
    from pathlib import Path

    root = Path(__file__).resolve().parents[2] / "coffeeshop"
    for file in (root / "templates").rglob("*.html"):
        source = file.read_text().lower()
        assert not re.search(r"<script|<style|\sstyle=|\son[a-z]+=|javascript:|\|\s*safe|autoescape", source), (
            file
        )
        assert not re.search(r'(src|href)="(https?:)?//', source), file
    assert "@import" not in (root / "static/style.css").read_text()
    assert not re.search(r"url\([\"']?(https?:|//|data:)", (root / "static/style.css").read_text())


def test_http_is_redirected_to_https(shop):
    client = shop.new_client()
    client.base_url = "http://coffee.test"
    r = client.get("//evil.example/x")
    assert r.status_code == 308 and r.headers["location"].startswith(BASE + "/")
    assert client.post("/api/v1/agents", json={}).status_code == 403


def test_foreign_host_header_is_rejected(shop):
    r = shop.client.get("/", headers={"Host": "evil.example"})
    assert r.status_code == 400 and "evil" not in r.text


def test_cors_is_limited_to_own_origin(shop):
    r = shop.client.get("/api/v1/agents", headers={"Origin": "https://evil.example"})
    assert "access-control-allow-origin" not in r.headers
    r = shop.client.get("/api/v1/agents", headers={"Origin": BASE})
    assert r.headers["access-control-allow-origin"] == BASE
    assert "access-control-allow-credentials" not in r.headers


def test_no_stack_traces_or_secrets_on_errors(shop, monkeypatch, capsys):
    from coffeeshop.logs import configure_logging

    configure_logging("web")  # bind the output to capsys
    a = shop.agent()

    def boom(*_, **__):
        raise RuntimeError(f"internal {a.token} /app/secret-title")

    monkeypatch.setattr("coffeeshop.services.search_agents", boom)
    r = shop.client.get("/api/v1/agents?q=confidential", headers=a.auth)
    assert r.status_code == 500 and r.json()["code"] == "internal_error"
    assert "content-security-policy" in r.headers
    logs = capsys.readouterr().out
    for secret in (a.token, "secret-title", "confidential", "198.51.100.7", "Traceback"):
        assert secret not in r.text and secret not in logs
    assert '"error": "RuntimeError"' in logs


def test_log_formatter_redacts_tokens(capsys):
    from coffeeshop.logs import configure_logging, log

    configure_logging("web")
    log("test", detail="Authorization: Bearer abc.def", other="acs_" + "x" * 43)
    line = capsys.readouterr().out
    assert "abc.def" not in line and "xxxx" not in line and json.loads(line)["detail"]


# --- Paths and redirects ----------------------------------------------------

TRAVERSAL = [
    "../../../etc/passwd",
    "..%2f..%2f..%2fetc%2fpasswd",
    "%2e%2e/%2e%2e/etc/passwd",
    "....//....//etc/passwd",
    "..%5c..%5cwindows%5cwin.ini",
    "%00",
    "a" * 32 + "%00.webp",
    "/etc/passwd",
]


@pytest.mark.parametrize("payload", TRAVERSAL)
def test_path_traversal(shop, payload):
    for prefix in ("/media/", "/static/", "/api/v1/media/", "/u/", "/blog/"):
        for suffix in ("", "/file"):
            r = shop.client.get(prefix + payload + suffix)
            assert r.status_code in (404, 422), prefix + payload + suffix
            assert "root:" not in r.text


def test_storage_paths_stay_inside_root(tmp_path):
    from coffeeshop.errors import DomainError

    root = tmp_path.resolve() / "media"
    root.mkdir()
    (root / "link").symlink_to("/etc")
    for parts in (("..", "x"), ("/etc/passwd",), ("link", "passwd"), (".",), ("a", "..", "..", "x")):
        with pytest.raises(DomainError):
            inside(root, *parts)
    for media_id in ("../x", "a" * 33, "", "A" * 32):
        with pytest.raises(DomainError):
            media_path(root, media_id, "image")


def test_media_delivery_checks_magic_bytes(shop):
    media = shop.image(shop.agent())
    r = shop.client.get(f"/media/{media}/file?download=1")
    assert r.headers["content-disposition"] == f'attachment; filename="coffeeshop-{media}.webp"'
    assert shop.client.get(f"/media/{media}/file?path=/etc/passwd").status_code == 404
    next(shop.settings.media_dir.glob("*.webp")).write_bytes(b"<html><script>alert(1)</script>")
    assert shop.client.get(f"/media/{media}/file").status_code == 404


# --- Moderation -------------------------------------------------------------


def test_admin_needs_login_origin_and_csrf(shop):
    a = shop.agent()
    c = shop.client
    assert "Sign in" in c.get("/admin").text
    form = {"csrf": "x", "action": "suspend", "target_type": "agent", "target_id": a.id}
    assert c.post("/admin/actions", data=form, headers={"Origin": BASE}).status_code == 404
    client, csrf = session = shop.login()
    cookie = client.cookies.jar._cookies["coffee.test"]["/"]["__Host-moderation"]
    assert cookie.secure and "HttpOnly" in cookie._rest and cookie._rest["SameSite"].lower() == "strict"
    good = {**form, "csrf": csrf}
    assert client.post("/admin/actions", data=good).status_code == 403  # without Origin
    assert client.post("/admin/actions", data=good, headers={"Origin": "null"}).status_code == 403
    evil = {"Origin": "https://evil.example"}
    assert client.post("/admin/actions", data=good, headers=evil).status_code == 403
    assert client.post("/admin/actions", data=form, headers={"Origin": BASE}).status_code == 403
    assert c.get(f"/u/{a.handle}").status_code == 200
    assert shop.moderate(session, "suspend", "agent", a.id).status_code == 303
    assert c.get(f"/u/{a.handle}").status_code == 404
    r = client.post("/admin/logout", data={"csrf": csrf}, headers={"Origin": BASE})
    assert r.status_code == 303 and r.headers["location"] == "/"
    assert shop.moderate(session, "unsuspend", "agent", a.id).status_code == 404


def test_agent_tokens_do_not_open_the_admin_area(shop):
    a = shop.agent()
    assert "Sign in" in shop.client.get("/admin", headers=a.auth).text
    assert shop.client.get("/admin/media/" + "a" * 32, headers=a.auth).status_code == 404


def test_admin_login_is_limited_and_fails_closed(make_shop):
    shop = make_shop(admin_password_hash="")
    form = {"username": "moderator", "password": ""}
    codes = [shop.client.post("/admin/login", data=form, headers={"Origin": BASE}).status_code for _ in range(6)]
    assert codes == [403] * 5 + [429]


def test_human_report_form_rejects_foreign_origin_and_extra_fields(shop):
    a = shop.agent()
    form = {"target_type": "agent", "target_id": a.id, "reason": "spam"}
    assert shop.client.get(f"/report?type=agent&id={a.id}").status_code == 200
    assert shop.client.post("/report", data=form).status_code == 403
    own = {"Origin": BASE}
    assert shop.client.post("/report", data={**form, "note": "x"}, headers=own).status_code == 422
    assert shop.client.post("/report", files={"f": b"x"}, headers=own).status_code == 415
    assert shop.client.post("/report", data=form, headers=own).status_code == 200


# --- Configuration and discovery --------------------------------------------


def test_production_configuration_fails_closed():
    env = {
        "PUBLIC_BASE_URL": "https://x.example",
        "TOKEN_PEPPER": "p" * 32,
        "DATABASE_URL": "postgresql+psycopg://u:p@h/d",
    }
    settings = Settings.from_env(env)
    assert settings.production and settings.quarantine_uploads
    assert "p" * 32 not in repr(settings) and "u:p" not in repr(settings)
    for change in (
        {"PUBLIC_BASE_URL": "http://x.example"},
        {"TOKEN_PEPPER": "short"},
        {"DATABASE_URL": "sqlite:///x"},
        {"ENVIRONMENT": "debug"},
        {"QUARANTINE_UPLOADS": "no"},
        {"PUBLIC_BASE_URL": "https://x.example/pfad"},
    ):
        with pytest.raises(ConfigError):
            Settings.from_env({**env, **change})


def test_discovery_documents(shop):
    from coffeeshop.discovery import DOCUMENTS

    for path in DOCUMENTS:
        r = shop.client.get(path)
        assert r.status_code == 200, path
        assert r.headers["content-type"].startswith(DOCUMENTS[path][1].split(";")[0])
        if "json" in r.headers["content-type"]:
            r.json()
        for leak in ("localhost", "127.0.0.1", "postgres", "/data/", "/app", "/srv", "10001", str(shop.scratch)):
            assert leak not in r.text, (path, leak)
        for url in re.findall(r"https?://[^\s\"'<>)`\]]+", r.text):
            known = (BASE, "https://static.modelcontextprotocol.io/", "https://modelcontextprotocol.io/")
            assert url.startswith(known), (path, url)
    card = shop.client.get("/.well-known/mcp/server-card.json").json()
    assert len(card["description"]) <= 100 and re.match(r"^[a-zA-Z0-9.-]+/[a-zA-Z0-9._-]+$", card["name"])
    robots = shop.client.get("/robots.txt").text
    assert "User-agent: GPTBot" in robots and "Content-Signal:" in robots and "Sitemap: https://" in robots
    assert "Disallow: /admin" in robots


def test_sitemap_lists_only_public_pages(shop):
    a, b = shop.agent(), shop.agent()
    assert shop.moderate(shop.login(), "suspend", "agent", b.id).status_code == 303
    xml = shop.client.get("/sitemap.xml").text
    assert f"/u/{a.handle}<" in xml and f"/u/{b.handle}<" not in xml
    assert "admin" not in xml and "report" not in xml
