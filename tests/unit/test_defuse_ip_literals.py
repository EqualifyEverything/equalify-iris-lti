"""IPv4 addresses must not reach Canvas as bare dotted quads.

Canvas Cloud's web application firewall rejects a page write containing
one (an SSRF signature) with an HTML 403 that looks like a permissions
error. The rule matched the address in an href and in plain text, and did
not decode entities, so the dots are written as ``&#46;``: the page reads
and links the same.
"""

from __future__ import annotations

from connector.canvas.rendering import render_html_body


def _html(body: str) -> str:
    return render_html_body(body, title="t").html


def test_ip_in_a_link_is_encoded():
    html = _html('<p><a href="http://192.0.2.17/tool/">Tool</a></p>')

    assert "192.0.2.17" not in html
    assert 'href="http://192&#46;0&#46;2&#46;17/tool/"' in html
    assert ">Tool</a>" in html


def test_ip_in_plain_text_is_encoded():
    html = _html("<p>Connect to the server at 192.0.2.17 to continue.</p>")

    assert "192.0.2.17" not in html
    assert "192&#46;0&#46;2&#46;17" in html


def test_ordinary_prose_is_untouched():
    html = _html("<p>The active site contains three residues.</p>")

    assert "&#46;" not in html


def test_a_four_part_version_keeps_every_digit():
    html = _html("<p>Version 1.2.3.4 of the tool.</p>")

    assert "1&#46;2&#46;3&#46;4" in html


def test_three_part_versions_are_left_alone():
    html = _html("<p>Release 2.1.0 shipped.</p>")

    assert "2.1.0" in html
    assert "&#46;" not in html
