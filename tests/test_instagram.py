import hashlib
import hmac

from app.instagram import parse_webhook, split_text, verify_signature

BUSINESS = "17841400000000000"
CUSTOMER = "998877665544"


def wrap(message, sender=CUSTOMER, recipient=BUSINESS):
    return {
        "object": "instagram",
        "entry": [
            {
                "id": BUSINESS,
                "time": 1,
                "messaging": [
                    {"sender": {"id": sender}, "recipient": {"id": recipient}, "timestamp": 1, "message": message}
                ],
            }
        ],
    }


def test_text_with_link():
    [m] = parse_webhook(wrap({"mid": "m1", "text": "Есть ещё? https://www.instagram.com/p/EXAMPLEpost1/"}))
    assert m.customer_id == CUSTOMER and not m.is_echo
    assert m.links == ["https://www.instagram.com/p/EXAMPLEpost1/"]


def test_post_share_transition_payload_is_deduplicated():
    payload = {"ig_post_media_id": "1813", "title": "Новинка ALF-002", "url": "https://lookaside.fbsbx.com/x"}
    msg = {"mid": "m2", "attachments": [{"type": "share", "payload": payload}, {"type": "ig_post", "payload": payload}]}
    [m] = parse_webhook(wrap(msg))
    assert len(m.shared) == 1
    assert m.shared[0].media_id == "1813" and m.shared[0].kind == "post"


def test_story_reply_and_image():
    msg = {
        "mid": "m3",
        "text": "Это есть?",
        "reply_to": {"story": {"id": "180001", "url": "https://lookaside.fbsbx.com/story"}},
        "attachments": [{"type": "image", "payload": {"url": "https://cdn/img.jpg"}}],
    }
    [m] = parse_webhook(wrap(msg))
    assert m.images == ["https://cdn/img.jpg"]
    assert m.shared[0].kind == "story_reply" and m.shared[0].media_id == "180001"


def test_echo_detected():
    [m] = parse_webhook(wrap({"mid": "m4", "text": "Здравствуйте!", "is_echo": True}, sender=BUSINESS, recipient=CUSTOMER))
    assert m.is_echo and m.customer_id == CUSTOMER


def test_signature():
    body = b'{"object":"instagram"}'
    good = "sha256=" + hmac.new(b"secret", body, hashlib.sha256).hexdigest()
    assert verify_signature("secret", body, good)
    assert not verify_signature("secret", body, "sha256=bad")
    assert not verify_signature("secret", body, None)


def test_split_text():
    text = ("а" * 600 + "\n") * 3
    chunks = split_text(text, 1000)
    assert all(len(c) <= 1000 for c in chunks) and len(chunks) == 3
