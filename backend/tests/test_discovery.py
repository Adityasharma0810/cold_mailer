"""Coverage for provider credentials, source links and audit completeness."""
from coldpilot.discovery import sources
from coldpilot.leak_audit import Snapshot, diff
from coldpilot.vault import VAULT, VaultLocked


def test_source_links_survive_html_parsing(monkeypatch):
    post = ('Pilot Labs | Software Engineer | Remote'
            '<p><a href="https://boards.greenhouse.io/pilot">Apply</a> '
            '<a href="https://www.pilot.example/team?ref=jobs">Visit us</a></p>')

    def fetch(url, **kwargs):
        if url.endswith("search_by_date"):
            return {"hits": [{"title": "Ask HN: Who is hiring?", "objectID": "123"}]}
        return {"hits": [{"comment_text": post, "objectID": "456"}]}

    monkeypatch.setattr(sources.FETCHER, "get_json", fetch)
    feed = f"<rss version='2.0'><channel><item><title>Pilot</title><description><![CDATA[{post}]]></description></item></channel></rss>"
    monkeypatch.setattr(sources.FETCHER, "get", lambda *args, **kwargs: feed)
    monkeypatch.setattr(sources, "resolve_domain", lambda *args: (_ for _ in ()).throw(AssertionError("unexpected search")))
    hn, _ = sources.fetch_hackernews()
    ph, _ = sources.fetch_producthunt()
    assert hn[0]["source_url"].endswith("id=456")
    assert hn[0]["website"] == ph[0]["website"] == "https://pilot.example"


def test_provider_credentials_from_vault(unlocked, monkeypatch):
    keys = {"github_token": "github-test", "companies_house_key": "uk-test",
            "opencorporates_key": "open-test", "telegram_bot_token": "telegram-test"}
    calls = []

    def fetch(url, **kwargs):
        calls.append(kwargs)
        return {}

    monkeypatch.setattr(sources.FETCHER, "get_json", fetch)
    try:
        response = unlocked.patch("/api/settings", json=keys)
        assert response.status_code == 200
        assert all(secret not in response.text for secret in keys.values())
        sources.fetch_github()
        sources.fetch_companies_house()
        sources.fetch_opencorporates(country="India")
        assert calls[0]["headers"]["Authorization"] == "Bearer github-test"
        assert calls[1]["auth"] == ("uk-test", "")
        assert calls[2]["params"]["api_token"] == "open-test"
    finally:
        unlocked.patch("/api/settings", json=dict.fromkeys(keys, ""))
    assert not any(unlocked.get("/api/settings/secrets").json()["present"][k] for k in keys)


def test_locked_provider_credentials(monkeypatch):
    def locked(*args):
        raise VaultLocked("locked")

    monkeypatch.setattr(VAULT, "get", locked)
    assert sources._provider_key("github_token") == ""
    assert sources.fetch_companies_house() == ([], None)


def test_incomplete_profile_scan_is_inconclusive():
    ok = Snapshot({}, {}, ["profile"], [])
    partial = Snapshot({}, {}, ["profile"], [], errors=["denied"])
    empty = Snapshot({}, {}, [], [])
    assert diff(ok, ok)["clean"]
    for before, after in ((partial, ok), (ok, partial), (empty, empty), (empty, ok)):
        result = diff(before, after)
        assert not result["clean"] and not result["complete"]
