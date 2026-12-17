"""Deep linking from the Rich Content Editor, through the real app.

Canvas launches the ``editor_button`` placement with an
``LtiDeepLinkingRequest``; the tool lists the course's published documents
that have a tagged PDF; the instructor picks some; the tool posts a signed
``LtiDeepLinkingResponse`` back to Canvas's ``deep_link_return_url``.

What must hold:

  * The tool config offers the placement the way Instructure documents it.
  * Only published, tagged documents of the launching course are offered,
    and only those can come back in the response, however the form is edited.
  * The response JWT verifies against the tool's published JWKS, carries the
    claims IMS Deep Linking 2.0 asks for, and echoes Canvas's ``data``.
  * Students get an explanation, not the picker. Beta works, writing nothing.
"""

from __future__ import annotations

import fnmatch
import hashlib
import json
import re
import time

import pytest
from connector.canvas.state import (
    CONSENT_KEY,
    CURRENT_CONSENT_VERSION,
    CanvasJob,
    ConsentRecord,
    put_consent,
    put_edited_html,
    put_job,
)
from connector.lti import brand
from jwcrypto import jwk, jwt

from tests.integration.iris_fakes import _run
from tests.integration.lti.fakes import (
    BETA_ISS,
    CLIENT_ID,
    DEPLOYMENT_ID,
    LEARNER,
    PROD_ISS,
    RETURN_URL,
    TOOL,
    editor_settings,
    hidden_value,
    id_token,
    launch,
    login,
)

DL = "LtiDeepLinkingRequest"
CONTENT_ITEMS = "https://purl.imsglobal.org/spec/lti-dl/claim/content_items"


def _job(job_id: str, **kw) -> CanvasJob:
    base = dict(
        reflow_job_id=job_id, canvas_file_id=f"f-{job_id}", canvas_file_name=f"{job_id}.pdf",
        canvas_course_id="c1", canvas_user_id="u1", status="published", created_at=time.time(), source_page_count=4,
    )
    base.update(kw)
    return CanvasJob(**base)


@pytest.fixture
def course(redis_client):
    async def go():
        await put_job(redis_client, _job("job-a", canvas_file_name="Syllabus.pdf", source_page_count=1))
        await put_job(redis_client, _job("job-b", canvas_file_name="Draft notes.pdf", status="awaiting_review"))
        await put_job(redis_client, _job("job-c", canvas_file_name="Old scan.pdf", status="rejected"))
        await put_job(redis_client, _job("job-d", canvas_file_name="Week 2 reading.pdf"))
        await put_edited_html(redis_client, "job-d", "<h1>Week 2 reading</h1><p>Edited.</p>")
        await put_job(redis_client, _job("job-e", canvas_file_name="Other course.pdf", canvas_course_id="c2"))
    _run(go())


def _consent(version: str = CURRENT_CONSENT_VERSION) -> ConsentRecord:
    return ConsentRecord(
        user_id="user-1", user_name="Pat Instructor", user_email=None, course_id="c1",
        version=version, agreed_at=time.time(),
    )


@pytest.fixture(autouse=True)
def accepted_disclaimer(redis_client):
    """The launching user has accepted the current Iris disclaimer; the tests
    of the disclaimer rule take it back."""
    _run(put_consent(redis_client, _consent()))


def _picker(client, *, iss=PROD_ISS, roles=None, **settings_overrides):
    _, state, nonce = login(client, iss)
    return launch(client, state, id_token(
        nonce=nonce, iss=iss, message_type=DL, roles=roles,
        dl_settings=editor_settings(**settings_overrides),
    ))


def _submit(client, picker_html: str, *docs: str, action: str = "insert"):
    data = {"token": hidden_value(picker_html, "token"), "action": action, "doc": list(docs)}
    return client.post("/lti/deep-link/respond", data=data, follow_redirects=False)


def _response_jwt(client, page_html: str) -> tuple[dict, dict]:
    """The JWT the page auto-posts, verified against the tool's own JWKS."""
    keyset = jwk.JWKSet.from_json(client.get("/lti/jwks").text)
    signed = hidden_value(page_html, "JWT")
    token = jwt.JWT(jwt=signed, key=keyset)
    header = json.loads(token.header)
    return header, json.loads(token.claims)


def _keys(redis_client, pattern: str) -> list[str]:
    async def go():
        return [k.decode() for k in await redis_client.keys("*")]
    return [k for k in _run(go()) if fnmatch.fnmatch(k, pattern)]


def test_config_offers_an_editor_button_deep_linking_placement(https_client):
    config = https_client.get("/lti/config.json").json()
    placements = {p["placement"]: p for p in config["extensions"][0]["settings"]["placements"]}
    editor = placements["editor_button"]
    assert editor["message_type"] == "LtiDeepLinkingRequest"
    assert editor["target_link_uri"] == f"{TOOL}/lti/deep-link"
    logo = f"{TOOL}/lti/icon.png?v={brand.ICON_VERSION}"
    assert editor["icon_url"] == logo
    assert config["extensions"][0]["settings"]["icon_url"] == logo
    assert editor["text"] == "Equalify Iris"
    assert editor["visibility"] == "admins"
    assert editor["selection_width"] > 0 and editor["selection_height"] > 0
    # The course navigation launch is untouched.
    assert placements["course_navigation"]["message_type"] == "LtiResourceLinkRequest"
    assert placements["course_navigation"]["windowTarget"] == "_blank"
    assert f"{TOOL}/lti/launch" in config["redirect_uris"]


def test_icon_and_info_page(https_client):
    # The Equalify app's own icon.png, byte for byte.
    assert (
        hashlib.sha256(brand.ICON_PNG).hexdigest()
        == "c7a65fa3b24e6b2ce0f0a583959f346a697b6ff89fed246cb09c6108422569c7"
    )
    icon = https_client.get(f"/lti/icon.png?v={brand.ICON_VERSION}")
    assert icon.status_code == 200
    assert icon.headers["content-type"] == "image/png"
    assert icon.content == brand.ICON_PNG
    info = https_client.get("/lti/deep-link")
    assert info.status_code == 200
    assert "Rich Content Editor" in info.text


def test_picker_offers_only_published_documents_of_this_course(https_client, course):
    resp = _picker(https_client)
    assert resp.status_code == 200, resp.text
    assert "Insert accessible PDFs" in resp.text
    assert "Biology 101" in resp.text
    offered = re.findall(r'name="doc" value="([^"]+)"', resp.text)
    assert offered == ["job-a", "job-d"]  # by title: Syllabus, Week 2 reading
    assert 'type="checkbox"' in resp.text
    assert "Syllabus.pdf, 1 page" in resp.text
    # The picker sets no cookies: it runs in Canvas's iframe.
    assert not [c for c in resp.headers.get_list("set-cookie") if c.startswith("iris_lti_session=")]
    csp = resp.headers["content-security-policy"]
    assert "form-action 'self'" in csp
    # Only this institution's Canvas (production, beta, test) may frame it.
    assert ("frame-ancestors https://school.instructure.com https://school.beta.instructure.com "
            "https://school.test.instructure.com") in csp


def test_insert_posts_a_signed_response_back_to_canvas(https_client, course, lti_env):
    picker = _picker(https_client)
    resp = _submit(https_client, picker.text, "job-d", "job-a")
    assert resp.status_code == 200
    assert f'action="{RETURN_URL.replace("&", "&amp;")}"' in resp.text
    assert "form-action https://school.instructure.com" in resp.headers["content-security-policy"]

    header, claims = _response_jwt(https_client, resp.text)
    published_kid = json.loads(https_client.get("/lti/jwks").text)["keys"][0]["kid"]
    assert header["alg"] == "RS256" and header["kid"] == published_kid
    assert claims["iss"] == CLIENT_ID
    assert claims["aud"] == PROD_ISS
    assert claims["exp"] - claims["iat"] == 300
    assert claims["nonce"] and claims["jti"]
    assert claims["https://purl.imsglobal.org/spec/lti/claim/message_type"] == "LtiDeepLinkingResponse"
    assert claims["https://purl.imsglobal.org/spec/lti/claim/version"] == "1.3.0"
    assert claims["https://purl.imsglobal.org/spec/lti/claim/deployment_id"] == DEPLOYMENT_ID
    assert claims["https://purl.imsglobal.org/spec/lti-dl/claim/data"] == "canvas-opaque-data-token"

    items = claims[CONTENT_ITEMS]
    assert len(items) == 1 and items[0]["type"] == "html"
    assert items[0]["html"] == (
        "<ul>"
        f'<li><a href="{TOOL}/canvas/panorama/alt/job-a/ocr">Syllabus (accessible PDF)</a></li>'
        f'<li><a href="{TOOL}/canvas/panorama/alt/job-d/ocr">Week 2 reading (accessible PDF)</a></li>'
        "</ul>"
    )


def test_one_document_is_one_inline_link(https_client, course):
    picker = _picker(https_client)
    _, claims = _response_jwt(https_client, _submit(https_client, picker.text, "job-a").text)
    assert claims[CONTENT_ITEMS] == [{
        "type": "html",
        "html": f'<a href="{TOOL}/canvas/panorama/alt/job-a/ocr">Syllabus (accessible PDF)</a>',
    }]


def test_link_items_when_canvas_does_not_take_html(https_client, course):
    picker = _picker(https_client, accept_types=["link", "ltiResourceLink"])
    _, claims = _response_jwt(https_client, _submit(https_client, picker.text, "job-a", "job-d").text)
    assert claims[CONTENT_ITEMS] == [
        {"type": "link", "url": f"{TOOL}/canvas/panorama/alt/job-a/ocr", "title": "Syllabus (accessible PDF)"},
        {"type": "link", "url": f"{TOOL}/canvas/panorama/alt/job-d/ocr",
         "title": "Week 2 reading (accessible PDF)"},
    ]


def test_single_choice_requests_get_radios_and_one_item(https_client, course):
    picker = _picker(https_client, accept_multiple=False, accept_types=["link"])
    assert 'type="radio"' in picker.text and 'type="checkbox"' not in picker.text
    _, claims = _response_jwt(https_client, _submit(https_client, picker.text, "job-a", "job-d").text)
    assert len(claims[CONTENT_ITEMS]) == 1


def test_data_is_left_out_when_canvas_sent_none(https_client, course):
    _, state, nonce = login(https_client)
    settings = editor_settings()
    settings.pop("data")
    picker = launch(https_client, state, id_token(nonce=nonce, message_type=DL, dl_settings=settings))
    _, claims = _response_jwt(https_client, _submit(https_client, picker.text, "job-a").text)
    assert "https://purl.imsglobal.org/spec/lti-dl/claim/data" not in claims


def test_cancel_sends_canvas_an_empty_selection(https_client, course):
    picker = _picker(https_client)
    _, claims = _response_jwt(https_client, _submit(https_client, picker.text, action="cancel").text)
    assert claims[CONTENT_ITEMS] == []


def test_documents_that_were_not_offered_cannot_be_sent(https_client, course, redis_client):
    picker = _picker(https_client)
    resp = _submit(https_client, picker.text, "job-e", "job-b", "job-c")
    assert resp.status_code == 200
    assert "Choose at least one document." in resp.text
    assert 'name="JWT"' not in resp.text
    # The same launch can still finish.
    _, claims = _response_jwt(https_client, _submit(https_client, resp.text, "job-a").text)
    assert len(claims[CONTENT_ITEMS]) == 1


def test_a_document_unpublished_after_the_picker_opened_is_dropped(https_client, course, redis_client):
    picker = _picker(https_client)
    _run(put_job(redis_client, _job("job-a", canvas_file_name="Syllabus.pdf", status="rejected")))
    _, claims = _response_jwt(https_client, _submit(https_client, picker.text, "job-a", "job-d").text)
    assert "job-a" not in claims[CONTENT_ITEMS][0]["html"]
    assert "job-d" in claims[CONTENT_ITEMS][0]["html"]


def test_an_acceptance_gone_while_the_picker_is_open_sends_nothing(https_client, course, redis_client):
    picker = _picker(https_client)
    _run(redis_client.delete(CONSENT_KEY.format(user_id="user-1")))
    _, claims = _response_jwt(https_client, _submit(https_client, picker.text, "job-a").text)
    assert claims[CONTENT_ITEMS] == []


def test_each_launch_answers_once(https_client, course):
    picker = _picker(https_client)
    assert _submit(https_client, picker.text, "job-a").status_code == 200
    again = _submit(https_client, picker.text, "job-a")
    assert again.status_code == 400
    assert "expired" in again.text


def test_empty_course_explains_where_documents_come_from(https_client):
    resp = _picker(https_client)
    assert resp.status_code == 200
    assert "No accessible PDFs in Biology 101 yet." in resp.text
    _, claims = _response_jwt(https_client, _submit(https_client, resp.text, action="cancel").text)
    assert claims[CONTENT_ITEMS] == []


def test_students_get_an_explanation_and_a_close_button(https_client, course):
    resp = _picker(https_client, roles=LEARNER)
    assert resp.status_code == 200
    assert "Only course staff can insert accessible PDFs" in resp.text
    assert 'name="doc"' not in resp.text
    # Even an edited form gets a student nothing: Canvas is told "no
    # selection", which closes its window.
    _, claims = _response_jwt(https_client, _submit(https_client, resp.text, "job-a").text)
    assert claims[CONTENT_ITEMS] == []


def test_staff_who_have_not_accepted_the_disclaimer_are_sent_to_accept_it(https_client, redis_client, course):
    _run(redis_client.delete(CONSENT_KEY.format(user_id="user-1")))
    resp = _picker(https_client)
    assert resp.status_code == 200
    assert "Accept the Iris disclaimer first" in resp.text
    assert "open Equalify Iris in this course" in resp.text
    assert 'name="doc"' not in resp.text
    # Nothing comes back, however the form is edited.
    _, claims = _response_jwt(https_client, _submit(https_client, resp.text, "job-a").text)
    assert claims[CONTENT_ITEMS] == []


def test_an_earlier_disclaimer_is_not_enough(https_client, redis_client, course):
    _run(put_consent(redis_client, _consent(version="1.0")))
    resp = _picker(https_client)
    assert "Accept the Iris disclaimer first" in resp.text
    assert 'name="doc"' not in resp.text


def test_outside_a_course_explains_itself(https_client, course):
    _, state, nonce = login(https_client)
    outside = launch(https_client, state, id_token(
        nonce=nonce, message_type=DL, course_id="$Canvas.course.id", dl_settings=editor_settings(),
    ))
    assert "Open the editor in a course" in outside.text


def test_a_request_without_a_return_url_is_refused(https_client):
    _, state, nonce = login(https_client)
    resp = launch(https_client, state, id_token(
        nonce=nonce, message_type=DL, dl_settings=editor_settings(deep_link_return_url=None),
    ))
    assert resp.status_code == 401


def test_beta_deep_linking_works_and_writes_no_records(https_client, course, redis_client, lti_env):
    picker = _picker(https_client, iss=BETA_ISS)
    assert picker.status_code == 200
    assert lti_env.fetched[-1] == "https://sso.beta.canvaslms.com/api/lti/security/jwks"
    _, claims = _response_jwt(https_client, _submit(https_client, picker.text, "job-a").text)
    assert claims["aud"] == BETA_ISS
    assert not _keys(redis_client, "*lti:platform*")
    assert not _keys(redis_client, "*lti:course*")


def test_safari_deep_linking_goes_through_platform_storage(https_client, course):
    _, state, nonce = login(https_client, storage_target="post_message_forwarding")
    https_client.cookies.clear()
    check = launch(https_client, state, id_token(
        nonce=nonce, message_type=DL, dl_settings=editor_settings(),
    ))
    assert "lti.get_data" in check.text
    picker = https_client.post(
        "/lti/launch/verified", data={"token": hidden_value(check.text, "token")},
        follow_redirects=False,
    )
    assert picker.status_code == 200
    assert re.findall(r'name="doc" value="([^"]+)"', picker.text) == ["job-a", "job-d"]


def test_many_documents_get_a_filter(https_client, redis_client):
    async def go():
        for i in range(10):
            await put_job(redis_client, _job(f"job-{i:02d}", canvas_file_name=f"Reading {i:02d}.pdf"))
    _run(go())
    resp = _picker(https_client)
    assert 'id="doc-filter"' in resp.text
    nonce_attr = re.search(r"script-src 'nonce-([^']+)'", resp.headers["content-security-policy"]).group(1)
    assert f'<script nonce="{nonce_attr}">' in resp.text


def test_config_uses_the_public_address_and_asks_for_no_scopes(https_client, monkeypatch):
    """Behind a proxy that doesn't pass the scheme, the request says http;
    LTI_PUBLIC_URL is the address Canvas must use."""
    from connector.config import settings

    monkeypatch.setattr(settings, "lti_public_url", "https://iris-canvas.example.edu/")
    config = https_client.get("/lti/config.json").json()
    assert config["oidc_initiation_url"] == "https://iris-canvas.example.edu/lti/login"
    assert config["public_jwk_url"] == "https://iris-canvas.example.edu/lti/jwks"
    assert config["extensions"][0]["domain"] == "iris-canvas.example.edu"
    assert config["scopes"] == []
