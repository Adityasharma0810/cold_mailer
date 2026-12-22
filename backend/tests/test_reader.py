from email.message import EmailMessage
from pathlib import Path
import hashlib
import json

from coldpilot.mail.mime import parse_raw_email
from coldpilot.mail.reader import prepare_reader, reading_tree


def test_real_alternatives_and_nested_attachment():
    msg = EmailMessage()
    msg.set_content("https://example.org/" + "x" * 500)
    msg.add_alternative("<h2>Meeting</h2><p>Thursday <b>at noon</b></p>", subtype="html")
    msg.get_payload()[1].add_related(b"binary", maintype="image", subtype="png", cid="<logo>")
    forwarded = EmailMessage()
    forwarded.set_content("ATTACHED MESSAGE")
    msg.add_attachment(forwarded, filename="forwarded.eml")
    msg.add_attachment("IGNORED", subtype="plain", filename="info.txt")
    result = parse_raw_email(msg.as_bytes())
    assert result["body_text"].startswith("https://example.org/")
    assert "ATTACHED" not in result["body_text"] and "IGNORED" not in result["body_text"]
    assert "Meeting" in result["body_html"]


def test_reader_preserves_visible_text_without_tracking_or_active_content():
    tree = reading_tree("""
    <style>badcss</style><div style="display: none !important">badpreview</div>
    <script>badcode</script><iframe src="https://badframe.invalid"></iframe>
    <table><tr><td>Name</td><td>Alex</td></tr></table>
    <a href="javascript:badcode()">Caption</a>
    <a href="https://example.org/note" onclick="badcode()">Read more</a>
    <img src="https://badpixel.invalid/open" width="1" alt="badpixel">
    <img src="cid:x" alt="Company logo">
    <blockquote>Previous reply</blockquote>
    """)
    text = json.dumps(tree)
    assert all(word in text for word in ("Name", "Alex", "Caption", "Company logo", "quote", "Previous reply", "https://example.org/note"))
    assert "bad" not in text and "javascript" not in text and "onclick" not in text


def test_saved_original_is_read_again_without_writing(tmp_path: Path):
    msg = EmailMessage()
    mid = "<reader-test@example.org>"
    msg["Message-ID"] = mid
    msg.set_content("Résumé — Thursday", cte="quoted-printable")
    msg.add_alternative("<p>Résumé — Thursday</p>", subtype="html", cte="base64")
    msg.add_attachment(b"abc", maintype="application", subtype="pdf", filename="notes.pdf")
    raw = msg.as_bytes()
    path = tmp_path / (hashlib.sha1(mid.encode()).hexdigest()[:16] + ".eml")
    path.write_bytes(raw)
    item = dict(body_text="broken", message_id=mid, raw_path=str(path), is_read=False)
    prepare_reader(item, tmp_path)
    assert item["body_text"] == "Résumé — Thursday"
    assert item["reader"] and item["attachment_names"] == ["notes.pdf"]
    assert item["is_read"] is False and path.read_bytes() == raw


def test_unknown_charset_and_missing_original(tmp_path: Path):
    raw = b"Content-Type: text/plain; charset=invalid-test\r\n\r\nCaf\xe9 \x96 afternoon"
    assert parse_raw_email(raw)["body_text"] == "Café – afternoon"
    saved = dict(body_text="<div>Hello<br>world</div>", raw_path="missing", message_id="missing")
    prepare_reader(saved, tmp_path)
    assert saved["body_text"] == "Hello\nworld" and saved["reader"]
    assert not reading_tree("<img src='https://example.org/pixel'>")
    plain = parse_raw_email(b"Content-Type: text/plain\r\n\r\nHello <friend@example.org>")
    assert plain["body_text"] == "Hello <friend@example.org>"
