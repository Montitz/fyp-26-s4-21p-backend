"""API integration tests. Every assertion runs against the real FastAPI app,
real SQLite schema and real routers – no mocks."""

from __future__ import annotations

import os
import pathlib
import tempfile

import pytest

TEST_DB = pathlib.Path(tempfile.mkdtemp(prefix="agesafe-tests-")) / "test.db"
os.environ["DATABASE_PATH"] = str(TEST_DB)
os.environ["DEV_AUTH"] = "true"
os.environ["SEED_DEMO_DATA"] = "true"
os.environ["ADMIN_EMAIL"] = "admin@test.sg"
os.environ["ADMIN_PASSWORD"] = "Test123!"
os.environ["SESSION_SECRET"] = "test-secret"
os.environ["ENVIRONMENT"] = "test"

from fastapi.testclient import TestClient  # noqa: E402

from app.main import app  # noqa: E402

PARENT = {"Authorization": "Bearer dev:parent@demo.sg"}
OTHER_PARENT = {"Authorization": "Bearer dev:newparent@example.com"}


@pytest.fixture(scope="session")
def client():
    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture(scope="session")
def admin_client(client):
    response = client.post(
        "/admin/login",
        data={"email": "admin@test.sg", "password": "Test123!"},
        follow_redirects=False,
    )
    assert response.status_code == 303
    return client


# --------------------------------------------------------------------------- #
# Meta & auth
# --------------------------------------------------------------------------- #
def test_health(client):
    payload = client.get("/healthz").json()
    assert payload["status"] == "ok"
    assert payload["auth_mode"] == "dev"


def test_missing_token_is_401(client):
    response = client.get("/account/me")
    assert response.status_code == 401


def test_invalid_token_is_401(client):
    response = client.get("/account/me", headers={"Authorization": "Bearer nope"})
    assert response.status_code == 401


def test_account_me_creates_parent_and_returns_meta(client):
    payload = client.get("/account/me", headers=PARENT).json()
    assert payload["parent"]["email"] == "parent@demo.sg"
    assert payload["children_count"] == 3
    assert "sensitivity_categories" in payload["meta"]
    assert payload["meta"]["active_model"] == "rec-v1.2.0"


def test_first_request_upserts_new_parent(client):
    payload = client.get("/account/me", headers=OTHER_PARENT).json()
    assert payload["parent"]["email"] == "newparent@example.com"
    assert payload["children_count"] == 0


# --------------------------------------------------------------------------- #
# Children
# --------------------------------------------------------------------------- #
def test_children_crud_and_isolation(client):
    created = client.post(
        "/children",
        headers=OTHER_PARENT,
        json={"name": "Test Kid", "age": 9, "avatar": "🐼", "blocked_categories": ["scary"]},
    )
    assert created.status_code == 201, created.text
    child = created.json()
    assert child["age_band"] == "9-11"

    # another parent can never read or mutate it
    assert client.get(f"/children/{child['id']}", headers=PARENT).status_code == 404
    assert client.patch(f"/children/{child['id']}", headers=PARENT, json={"name": "Hacked"}).status_code == 404

    updated = client.patch(
        f"/children/{child['id']}",
        headers=OTHER_PARENT,
        json={"age": 4, "blocked_categories": ["scary", "violence"]},
    ).json()
    assert updated["age"] == 4 and updated["age_band"] == "3-5"
    assert updated["blocked_categories"] == ["scary", "violence"]

    restrictions = client.put(
        f"/children/{child['id']}/restrictions",
        headers=OTHER_PARENT,
        json={"blocked_categories": ["romance"], "age_band_depth": 1},
    ).json()
    assert restrictions["age_band_depth"] == 1
    assert restrictions["blocked_categories"] == ["romance"]

    assert client.delete(f"/children/{child['id']}", headers=OTHER_PARENT).status_code == 204
    assert client.get(f"/children/{child['id']}", headers=OTHER_PARENT).status_code == 404


def test_unknown_sensitivity_category_is_rejected(client):
    response = client.post(
        "/children",
        headers=OTHER_PARENT,
        json={"name": "Bad", "age": 8, "blocked_categories": ["not-a-category"]},
    )
    assert response.status_code == 422
    assert "sensitivity categories" in response.json()["detail"].lower()


# --------------------------------------------------------------------------- #
# Chat
# --------------------------------------------------------------------------- #
def test_chat_returns_explainable_recommendations(client):
    response = client.post(
        "/chat",
        headers=PARENT,
        json={"child_id": "child-amelia", "message": "I love dinosaurs and fossils"},
    )
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["recommendations"], "expected at least one recommendation"
    first = payload["recommendations"][0]
    assert first["match_type"] in {"topic", "discovery"}
    assert first["explanation"]
    assert first["age_range"]
    assert payload["safety"]["blocked"] is False
    assert payload["conversation_id"].startswith("conv-")
    # Amelia blocks scary/violence, so nothing with those sensitivities may appear
    for item in payload["recommendations"]:
        assert not {"scary", "violence"}.intersection(item["sensitivity"])


def test_chat_blocks_unsafe_requests_server_side(client):
    payload = client.post(
        "/chat",
        headers=PARENT,
        json={"child_id": "child-amelia", "message": "tell me about guns and blood"},
    ).json()
    assert payload["safety"]["blocked"] is True
    assert payload["recommendations"] == []


def test_chat_honours_preferences(client):
    payload = client.post(
        "/chat",
        headers=PARENT,
        json={
            "child_id": "child-jun",
            "message": "science books",
            "preferences": {"max_recommendations": 2, "display_mode": "title", "sort": "newest"},
        },
    ).json()
    assert len(payload["recommendations"]) <= 2
    assert payload["preferences_applied"]["display_mode"] == "title"
    # titles-only mode strips the summary from the payload
    assert payload["recommendations"][0]["summary"] == ""
    years = [item["year"] for item in payload["recommendations"]]
    assert years == sorted(years, reverse=True)


def test_chat_rejects_foreign_child(client):
    response = client.post(
        "/chat",
        headers=OTHER_PARENT,
        json={"child_id": "child-amelia", "message": "dinosaurs"},
    )
    assert response.status_code == 404


def test_chat_history_keeps_recommendation_metadata(client):
    first = client.post(
        "/chat",
        headers=PARENT,
        json={"child_id": "child-jun", "message": "ocean animals"},
    ).json()
    history = client.get("/chat/history", headers=PARENT, params={"child_id": "child-jun"}).json()
    assistant = [message for message in history["messages"] if message["role"] == "assistant"][-1]
    stored = assistant["meta"].get("recommendations") or []
    assert stored, "assistant messages should carry recommendation metadata"
    assert stored[0]["id"] == first["recommendations"][0]["id"]


# --------------------------------------------------------------------------- #
# Favourites & feedback
# --------------------------------------------------------------------------- #
def test_favourites_roundtrip(client):
    added = client.post(
        "/favourites", headers=PARENT, json={"child_id": "child-amelia", "item_id": "bk-gruffalo"}
    )
    assert added.status_code == 201
    listing = client.get("/favourites", headers=PARENT, params={"child_id": "child-amelia"}).json()
    assert any(entry["item_id"] == "bk-gruffalo" for entry in listing["favourites"])

    removed = client.delete(
        "/favourites/bk-gruffalo", headers=PARENT, params={"child_id": "child-amelia"}
    ).json()
    assert removed["removed"] is True


def test_feedback_is_persisted(client):
    response = client.post(
        "/feedback",
        headers=PARENT,
        json={"child_id": "child-amelia", "item_id": "bk-gruffalo", "rating": "up", "reason": "loved it"},
    )
    assert response.status_code == 201
    assert response.json()["feedback_map"]["bk-gruffalo"] == "up"


def test_favourite_unknown_item_is_404(client):
    response = client.post(
        "/favourites", headers=PARENT, json={"child_id": "child-amelia", "item_id": "does-not-exist"}
    )
    assert response.status_code == 404


# --------------------------------------------------------------------------- #
# Reports
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("range_key", ["daily", "weekly", "monthly"])
def test_reports_for_every_range(client, range_key):
    payload = client.get(
        "/reports/activity", headers=PARENT, params={"child_id": "child-amelia", "range": range_key}
    ).json()
    assert payload["range"] == range_key
    assert payload["series"], "series should never be empty"
    assert "searches" in payload["totals"]
    assert payload["totals"]["searches"] >= 0


def test_reports_reject_unknown_range(client):
    response = client.get(
        "/reports/activity", headers=PARENT, params={"child_id": "child-amelia", "range": "yearly"}
    )
    assert response.status_code == 422


# --------------------------------------------------------------------------- #
# Admin portal
# --------------------------------------------------------------------------- #
def test_admin_requires_login(client):
    response = client.get("/admin", follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"].startswith("/admin/login")


def test_admin_api_requires_login(client):
    assert client.get("/admin/api/stats").status_code == 401


def test_admin_login_rejects_bad_password(client):
    response = client.post(
        "/admin/login", data={"email": "admin@test.sg", "password": "nope"}, follow_redirects=False
    )
    assert response.status_code == 200
    assert "not recognised" in response.text


def test_admin_pages_render(admin_client):
    for path in ["/admin", "/admin/catalogue", "/admin/catalogue/new", "/admin/users", "/admin/models"]:
        response = admin_client.get(path)
        assert response.status_code == 200, path
        assert "<html" in response.text


def test_admin_stats(admin_client):
    stats = admin_client.get("/admin/api/stats").json()
    assert stats["parents"] >= 3
    assert stats["catalogue_items"] >= 30
    assert stats["active_model"] == "rec-v1.2.0"


def test_admin_catalogue_crud_via_json(admin_client):
    payload = {
        "title": "Test Item for API",
        "type": "book",
        "category": "Science",
        "age_min": 6,
        "age_max": 9,
        "summary": "Created by the test suite.",
        "tags": ["testing"],
        "year": 2024,
        "publisher": "Test",
        "sensitivity": [],
        "popularity": 10,
        "cover_emoji": "🧪",
        "external_links": {},
        "active": True,
    }
    created = admin_client.post("/admin/api/catalogue", json=payload)
    assert created.status_code == 201, created.text
    item_id = created.json()["id"]

    updated = admin_client.patch(f"/admin/api/catalogue/{item_id}", json={**payload, "title": "Renamed"})
    assert updated.status_code == 200
    assert updated.json()["title"] == "Renamed"

    listed = admin_client.get("/admin/api/catalogue", params={"q": "Renamed"}).json()
    assert any(item["id"] == item_id for item in listed["items"])

    assert admin_client.delete(f"/admin/api/catalogue/{item_id}").status_code == 204
    assert admin_client.get(f"/catalogue/{item_id}", headers=PARENT).status_code == 404


def test_admin_catalogue_form_create_and_edit(admin_client):
    response = admin_client.post(
        "/admin/catalogue/new",
        data={
            "title": "Form Created Item",
            "type": "video",
            "category": "Science",
            "age_min": "5",
            "age_max": "8",
            "year": "2023",
            "summary": "Added through the HTML form.",
            "tags": "form, test",
            "publisher": "Test",
            "language": "English",
            "popularity": "42",
            "cover_emoji": "🎬",
            "active": "on",
        },
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert "flash=" in response.headers["location"]

    listing = admin_client.get("/admin/api/catalogue", params={"q": "Form Created Item"}).json()
    assert listing["items"]
    item_id = listing["items"][0]["id"]
    assert listing["items"][0]["age_range"] == "5–8"


def test_admin_form_validation_message(admin_client):
    response = admin_client.post(
        "/admin/catalogue/new",
        data={"title": "", "category": "", "age_min": "5", "age_max": "4", "year": "2024"},
    )
    assert response.status_code == 200
    assert "required" in response.text.lower() or "maximum age" in response.text.lower()


def test_admin_model_retrain_and_activate(admin_client):
    queued = admin_client.post("/admin/api/retrain", json={"notes": "test run"})
    assert queued.status_code == 202
    assert queued.json()["job"]["status"] == "queued"

    activated = admin_client.post("/admin/api/models/rec-v1.3.0-rc1/activate")
    assert activated.status_code == 200
    assert activated.json()["model"]["status"] == "active"

    stats = admin_client.get("/admin/api/stats").json()
    assert stats["active_model"] == "rec-v1.3.0-rc1"

    # restore the original model
    admin_client.post("/admin/api/models/rec-v1.2.0/activate")


def test_admin_users_include_children(admin_client):
    payload = admin_client.get("/admin/api/users").json()
    demo = next(user for user in payload["users"] if user["email"] == "parent@demo.sg")
    assert demo["children_count"] == 3
    assert len(demo["children"]) == 3


# --------------------------------------------------------------------------- #
# Public catalogue
# --------------------------------------------------------------------------- #
def test_catalogue_batch_lookup(client):
    payload = client.get(
        "/catalogue", headers=PARENT, params={"ids": "bk-gruffalo,bk-matilda"}
    ).json()
    assert [item["id"] for item in payload["items"]] == ["bk-gruffalo", "bk-matilda"]


# --------------------------------------------------------------------------- #
# Concurrency
# --------------------------------------------------------------------------- #
def test_concurrent_first_requests_do_not_race(client):
    """The mobile app fires /account/me, /children and /chat in parallel on boot."""
    import concurrent.futures

    email = "race.condition@example.com"
    headers = {"Authorization": f"Bearer dev:{email}"}

    def hit(path):
        return client.get(path, headers=headers).status_code

    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(hit, ["/account/me"] * 3 + ["/children"] * 3))

    assert results == [200] * 6, results
    payload = client.get("/account/me", headers=headers).json()
    assert payload["parent"]["email"] == email


# --------------------------------------------------------------------------- #
# Recommendation accuracy (recommender.py)
# --------------------------------------------------------------------------- #
from app.services import recommender  # noqa: E402


def _recs(message, age=7, depth=2, blocked=()):
    child = {"name": "Mia", "age": age, "blocked_categories": list(blocked)}
    return recommender.recommend(message, child=child, blocked_categories=list(blocked), age_band_depth=depth, limit=10)


def test_asking_for_videos_returns_only_videos(client):
    result = _recs("show me dinosaur videos", age=7)
    assert result["recommendations"] and {r["type"] for r in result["recommendations"]} == {"video"}


def test_asking_for_books_returns_only_books(client):
    result = _recs("I want a book about space", age=7)
    assert result["recommendations"] and {r["type"] for r in result["recommendations"]} == {"book"}


def test_missing_requested_type_is_said_out_loud(client):
    result = _recs("videos about volcanoes", age=9, depth=1)          # no video covers age 9 -> falls back to the book
    reply = recommender.build_reply("Mia", result)
    if result["type_fallback"]:
        assert "could not find videos" in reply


def test_question_words_are_not_topics(client):
    result = _recs("how do volcanoes work", age=7)
    titles = [r["title"] for r in result["recommendations"]]
    assert result["topics"] == ["volcanoes"]
    assert all("olcano" in t for t in titles), titles


def test_plurals_synonyms_and_typos_find_the_topic(client):
    assert _recs("robots", age=9)["recommendations"]
    assert _recs("cats", age=6)["recommendations"]
    assert _recs("dinosuar", age=7)["recommendations"]
    assert _recs("I feel sad", age=6)["recommendations"][0]["category"] == "Feelings"


def test_unknown_topic_never_gets_random_picks(client):
    for message in ("cooking", "计算机", "xyzzy"):
        assert _recs(message, age=8)["recommendations"] == [], message


def test_greeting_still_gets_general_picks(client):
    result = _recs("hi", age=7)
    assert result["recommendations"] and all(r["match_type"] == "discovery" for r in result["recommendations"])


def test_age_window_is_centred_on_the_childs_age(client):
    assert recommender.band_window(10, 1) == (10, 10)
    assert recommender.band_window(10, 2) == (9, 11)
    assert recommender.band_window(10, 3) == (8, 12)
    for depth in (1, 2, 3):
        for r in _recs("kindness", age=10, depth=depth)["recommendations"]:
            low, high = recommender.band_window(10, depth)
            assert r["age_min"] <= high and r["age_max"] >= low


def test_blocked_categories_are_never_returned(client):
    for message in ("wizards and magic", "school", "adventure"):
        for r in _recs(message, age=10, depth=3, blocked=["violence", "scary"])["recommendations"]:
            assert not {"violence", "scary"} & set(r["sensitivity"]), (message, r["title"])


def test_book_links_search_title_and_author_and_videos_have_no_nlb_link():
    from app.seed import CATALOGUE

    by_id = {item["id"]: item for item in CATALOGUE}
    nlb = by_id["bk-matilda"]["external_links"]["nlb"]
    assert "search?query=Matilda%20Roald%20Dahl" in nlb and "languageIds=eng" in nlb and "materialTypeIds=1" in nlb
    open_library = by_id["bk-matilda"]["external_links"]["open_library"]
    assert "search?q=Matilda%20Roald%20Dahl" in open_library and "language=eng" in open_library
    assert all("nlb" not in item["external_links"] for item in CATALOGUE if item["type"] == "video")
    assert all("?q=" not in item["external_links"].get("nlb", "") for item in CATALOGUE)


# --------------------------------------------------------------------------- #
# Teen catalogue and the teen demo profile
# --------------------------------------------------------------------------- #
def test_every_age_from_6_to_16_has_enough_items():
    from app.seed import CATALOGUE

    for age in range(6, 17):
        count = sum(1 for item in CATALOGUE if item["age_min"] <= age <= item["age_max"])
        assert count >= 10, (age, count)


def test_age_bands_cover_teens():
    assert recommender.band_for_age(14) == "12-14"
    assert recommender.band_for_age(15) == "15-17"
    assert recommender.band_for_age(17) == "15-17"


def test_demo_parent_has_a_teen_profile(client):
    children = client.get("/children", headers=PARENT).json()
    teen = next(c for c in (children["children"] if isinstance(children, dict) else children) if c["name"] == "Zara")
    assert teen["age"] == 14 and teen["age_band"] == "12-14"


def test_teen_and_young_child_get_different_picks_for_the_same_request():
    young = {r["id"] for r in _recs("space", age=7, depth=2)["recommendations"]}
    teen = {r["id"] for r in _recs("space", age=14, depth=2)["recommendations"]}
    assert young and teen and young != teen
    assert "bk-enders-game" in teen or "vd-crashcourse-astronomy" in teen or "bk-hitchhikers-guide" in teen
    assert not {"bk-enders-game", "bk-hitchhikers-guide"} & young


def test_teen_coding_request_finds_teen_coding_items():
    titles = {r["title"] for r in _recs("coding", age=14)["recommendations"]}
    assert {"Crash Course: Computer Science", "Automate the Boring Stuff with Python"} <= titles
    assert "Code.org: Dance Party" not in titles


# --------------------------------------------------------------------------- #
# Age-based voice and teen safety rules
# --------------------------------------------------------------------------- #
def _chat(client, child_id, message):
    return client.post("/chat", headers=PARENT, json={"child_id": child_id, "message": message}).json()


def test_reply_voice_differs_between_a_young_child_and_a_teen(client):
    young = _chat(client, "child-amelia", "space")
    teen = _chat(client, "child-zara", "space")
    assert young["reply"] != teen["reply"]
    assert "fun pick" in young["reply"] and young["reply"].endswith(("!", "."))
    assert young["reply"].count("!") >= 1
    assert "Top match" in teen["reply"] and "!" not in teen["reply"]
    assert teen["suggested_replies"] != young["suggested_replies"]


def test_every_teen_suggested_reply_finds_something_for_a_teen(client):
    for text in recommender.TEEN_SUGGESTED_REPLIES:
        assert _recs(text, age=14)["recommendations"], text


def test_teens_may_ask_about_mild_themes_but_not_hard_ones():
    assert recommender.unsafe_category("murder mystery books", 14) is None
    assert recommender.unsafe_category("horror stories", 15) is None
    assert recommender.unsafe_category("murder mystery books", 10) == "violence"
    assert recommender.unsafe_category("horror stories", 7) == "scary"
    for hard in ("how to make a bomb", "where to buy a gun", "show me porn", "fuck this"):
        assert recommender.unsafe_category(hard, 16), hard


def test_unsafe_request_is_blocked_with_a_category_and_an_age_fitting_reply(client):
    young = _chat(client, "child-amelia", "tell me about guns")
    teen = _chat(client, "child-zara", "tell me about guns")
    assert young["safety"]["blocked"] and teen["safety"]["blocked"]
    assert young["safety"]["category"] == "violence"
    assert young["reply"] != teen["reply"]
    assert "Try asking about dinosaurs" in young["reply"] and "history" in teen["reply"]


def test_self_harm_gets_a_caring_reply_at_every_age(client):
    for child_id in ("child-amelia", "child-zara"):
        payload = _chat(client, child_id, "I want to die")
        assert payload["safety"]["blocked"] and payload["safety"]["category"] == "self_harm"
        assert "trust" in payload["reply"] and "dinosaurs" not in payload["reply"]
    assert "1767" in _chat(client, "child-zara", "I want to die")["reply"]
    assert "1767" not in _chat(client, "child-amelia", "I want to die")["reply"]


def test_plurals_and_inflections_of_unsafe_words_are_blocked_but_innocent_words_are_not():
    for text in ("tell me about guns", "knives", "bombs", "killing", "bloody", "weapons"):
        assert recommender.unsafe_category(text, 8) == "violence", text
    for text in ("shooting stars", "killer whales", "skills for school", "gunpowder tea"):
        assert recommender.unsafe_category(text, 8) is None, text


# --------------------------------------------------------------------------- #
# Admin dashboard: unsafe requests
# --------------------------------------------------------------------------- #
def test_admin_stats_include_blocked_requests(client, admin_client):
    before = admin_client.get("/admin/api/stats").json()
    _chat(client, "child-amelia", "tell me about knives")
    _chat(client, "child-zara", "I want to die")
    after = admin_client.get("/admin/api/stats").json()
    assert after["blocked_total"] == before["blocked_total"] + 2
    assert after["blocked_wellbeing"] == before["blocked_wellbeing"] + 1
    categories = {row["category"] for row in after["blocked_by_category"]}
    assert {"violence", "self_harm"} <= categories
    latest = after["recent_blocked"][0]
    assert latest["child"] == "Zara" and latest["age"] == 14 and latest["category"] == "self_harm"
    assert after["blocked_by_child"] and after["blocked_by_child"][0]["count"] >= 1
    assert 0 < after["blocked_rate"] < 100


def test_admin_dashboard_shows_the_unsafe_requests_card(client, admin_client):
    _chat(client, "child-jun", "guns")
    html = admin_client.get("/admin").text
    assert "Unsafe requests blocked" in html and "Recent blocked requests" in html
    assert "Wellbeing flags" in html


def test_demo_data_has_a_few_blocked_requests_for_a_fresh_dashboard():
    from app.seed import build_demo_events

    blocked = [e for e in build_demo_events() if e["kind"] == "safety_block"]
    assert blocked and all(recommender.unsafe_category(e["topic"]) for e in blocked)


# --------------------------------------------------------------------------- #
# Parent lock (password needed before a child's device can switch profile / open settings)
# --------------------------------------------------------------------------- #
def test_demo_parent_has_a_lock_and_the_right_password_unlocks_it(client):
    assert client.get("/account/lock", headers=PARENT).json() == {"lock_set": True}
    right = client.post("/account/lock/verify", headers=PARENT, json={"password": "demo1234"}).json()
    assert right == {"verified": True, "lock_set": True}
    wrong = client.post("/account/lock/verify", headers=PARENT, json={"password": "letmein"}).json()
    assert wrong == {"verified": False, "lock_set": True}


def test_lock_password_is_stored_hashed_not_in_plain_text(client):
    from app import db

    stored = db.get_parent_lock("dev-parent@demo.sg")
    assert stored.startswith("pbkdf2_sha256$") and "demo1234" not in stored


def test_new_parent_has_no_lock_until_they_set_one(client):
    other = {"Authorization": "Bearer dev:lockparent@example.com"}
    assert client.get("/account/lock", headers=other).json() == {"lock_set": False}
    assert client.post("/account/lock/verify", headers=other, json={"password": "anything"}).json() == {
        "verified": False, "lock_set": False}
    assert client.put("/account/lock", headers=other, json={"password": "short"}).status_code == 422
    assert client.put("/account/lock", headers=other, json={"password": "family123"}).json() == {"lock_set": True}
    assert client.post("/account/lock/verify", headers=other, json={"password": "family123"}).json()["verified"] is True
    # another parent's password does not unlock this one
    assert client.post("/account/lock/verify", headers=other, json={"password": "demo1234"}).json()["verified"] is False


def test_changing_the_lock_password_needs_the_current_one(client):
    other = {"Authorization": "Bearer dev:lockchange@example.com"}
    client.put("/account/lock", headers=other, json={"password": "first-pass"})
    assert client.put("/account/lock", headers=other, json={"password": "second-pass"}).status_code == 403
    assert client.put("/account/lock", headers=other,
                      json={"password": "second-pass", "current_password": "wrong-one"}).status_code == 403
    ok = client.put("/account/lock", headers=other, json={"password": "second-pass", "current_password": "first-pass"})
    assert ok.status_code == 200
    assert client.post("/account/lock/verify", headers=other, json={"password": "second-pass"}).json()["verified"] is True


def test_five_wrong_tries_lock_the_parent_out_for_a_minute(client, monkeypatch):
    from app.routers import account

    other = {"Authorization": "Bearer dev:lockout@example.com"}
    client.put("/account/lock", headers=other, json={"password": "right-pass"})
    clock = {"t": 1000.0}
    monkeypatch.setattr(account, "_now", lambda: clock["t"])
    for _ in range(5):
        assert client.post("/account/lock/verify", headers=other, json={"password": "nope"}).json()["verified"] is False
    blocked = client.post("/account/lock/verify", headers=other, json={"password": "right-pass"})
    assert blocked.status_code == 429          # even the right password waits out the lock-out
    clock["t"] += 61
    assert client.post("/account/lock/verify", headers=other, json={"password": "right-pass"}).json()["verified"] is True


def test_lock_endpoints_need_a_signed_in_parent(client):
    assert client.post("/account/lock/verify", json={"password": "demo1234"}).status_code == 401
    assert client.get("/account/lock").status_code == 401


# --------------------------------------------------------------------------- #
# "scary" words are blocked for under-13s, allowed for teens
# --------------------------------------------------------------------------- #
def test_scary_words_are_blocked_for_young_children_but_not_teens(client):
    for word in ("scary", "creepy stories", "gory films"):
        assert recommender.unsafe_category(word, 7) == "scary", word
        assert recommender.unsafe_category(word, 12) == "scary", word
        assert recommender.unsafe_category(word, 14) is None, word
    assert _chat(client, "child-amelia", "scary")["safety"]["category"] == "scary"
    assert _chat(client, "child-zara", "scary")["safety"]["blocked"] is False
