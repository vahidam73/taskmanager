from io import BytesIO

import httpx
import pytest

from app.bale import BaleClient, BaleError, FileLimitExceeded, Media


def test_bale_download_and_stream_limit():
    requests = []

    def respond(request):
        requests.append((request.method, request.url.path))
        if request.method == "POST":
            assert request.content == b'{"file_id":"id"}'
            return httpx.Response(200, json={"ok": True, "result": {"file_path": "photos/photo.png"}})
        return httpx.Response(200, content=b"123456")

    with httpx.Client(transport=httpx.MockTransport(respond)) as http:
        bale = BaleClient("123:token", http)
        stream = BytesIO()
        bale.download(Media(file_id="id"), stream, 6)
        assert stream.getvalue() == b"123456"
        assert requests == [("POST", "/bot123:token/getFile"), ("GET", "/file/bot123:token/photos/photo.png")]
        with pytest.raises(FileLimitExceeded):
            bale.download(Media(file_id="id"), BytesIO(), 5)


def test_api_failure_uses_retry_after_and_hides_credentials():
    def respond(request):
        return httpx.Response(429, json={
            "ok": False, "error_code": 429, "parameters": {"retry_after": 15},
            "description": str(request.url),
        })

    with httpx.Client(transport=httpx.MockTransport(respond)) as http:
        with pytest.raises(BaleError) as failure:
            BaleClient("private-token", http).call("sendMessage", {"chat_id": 12, "text": "آزمایش"})
    assert failure.value.retry_after == 15
    assert "private-token" not in str(failure.value)
