"""画像アップロード処理のテスト（ネットワークには出ない）"""
import io
import sys
import urllib.error
from email.message import Message
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

import uploader
from uploader import UploadError, _post_upload, _summarize_body, _with_retry

LITTER_EP = "https://litterbox.catbox.moe/resources/internals/api.php"
CATBOX_EP = "https://catbox.moe/user/api.php"

HTML_PAGE = (
    "<!DOCTYPE html><html><head><title>Uploads Paused</title></head><body>"
    '<svg viewBox="0 0 120 120"><path fill="url(#s5e)" d="M11.6 107c9.7-1.2 28.3-2.8 41.5"/></svg>'
    "</body></html>"
)


class _FakeResponse:
    def __init__(self, body: str, status: int = 200, content_type: str = "text/plain") -> None:
        self._body = body.encode()
        self.status = status
        self.headers = {"Content-Type": content_type}

    def read(self) -> bytes:
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc) -> bool:
        return False


def _http_error(code: int, body: str) -> urllib.error.HTTPError:
    hdrs = Message()
    hdrs["Content-Type"] = "text/html"
    return urllib.error.HTTPError(LITTER_EP, code, "error", hdrs, io.BytesIO(body.encode()))


@pytest.fixture(autouse=True)
def _tmp_log(tmp_path, monkeypatch):
    """失敗ログを一時ディレクトリへ"""
    log = tmp_path / "upload_error.log"
    monkeypatch.setattr(uploader, "log_path", lambda: log)
    return log


@pytest.fixture(autouse=True)
def _reset_skip(monkeypatch):
    """テスト間でブロック中スキップの状態を持ち越さない"""
    monkeypatch.setattr(uploader, "_skip_until", {})


@pytest.fixture
def no_sleep(monkeypatch):
    monkeypatch.setattr(uploader.time, "sleep", lambda _s: None)


def _patch_urlopen(monkeypatch, handler):
    """handler(req) が返す値を urlopen の戻り値にする（例外なら送出）"""
    calls = []

    def fake_urlopen(req, timeout=None):
        calls.append(req)
        result = handler(req)
        if isinstance(result, BaseException):
            raise result
        return result

    monkeypatch.setattr(uploader.urllib.request, "urlopen", fake_urlopen)
    return calls


class TestSummarizeBody:
    def test_html_title(self):
        assert _summarize_body(HTML_PAGE) == "Uploads Paused"

    def test_html_without_title_uses_visible_text(self):
        page = "<html><body><svg><path d='M1 2'/></svg><p>Service  unavailable</p></body></html>"
        assert _summarize_body(page) == "Service unavailable"

    def test_html_without_text(self):
        assert _summarize_body("<html><body><svg><path d='M1 2'/></svg></body></html>") == "HTML応答"

    def test_plain_text_first_line(self):
        assert _summarize_body("No request type given.\nmore") == "No request type given."

    def test_truncate(self):
        s = _summarize_body("x" * 500)
        assert len(s) == 120
        assert s.endswith("…")

    def test_empty(self):
        assert _summarize_body("") == ""


class TestPostUpload:
    def test_success_returns_wrapper_url(self, monkeypatch):
        _patch_urlopen(monkeypatch, lambda req: _FakeResponse("https://litter.catbox.moe/abc123.jpg\n"))
        url = _post_upload(LITTER_EP, {"reqtype": "fileupload"}, b"img", uploader.LITTERBOX_WRAPPER_BASE)
        assert url == "https://nowplayimg.alicey.dev/litter_ximg/abc123.jpg"

    def test_user_agent_is_generic(self, monkeypatch):
        calls = _patch_urlopen(monkeypatch, lambda req: _FakeResponse("https://litter.catbox.moe/a.jpg"))
        _post_upload(LITTER_EP, {}, b"img", uploader.LITTERBOX_WRAPPER_BASE)
        ua = calls[0].get_header("User-agent")
        assert ua == uploader._USER_AGENT
        assert "Python-urllib" not in ua

    def test_html_200_is_short_and_not_retryable(self, monkeypatch, _tmp_log):
        _patch_urlopen(monkeypatch, lambda req: _FakeResponse(HTML_PAGE, content_type="text/html"))
        with pytest.raises(UploadError) as ei:
            _post_upload(LITTER_EP, {}, b"img", uploader.LITTERBOX_WRAPPER_BASE)
        assert str(ei.value) == "HTTP 200: Uploads Paused"
        assert ei.value.retryable is False
        assert ei.value.detail == HTML_PAGE
        # 全文はログに残る
        assert "s5e" in _tmp_log.read_text(encoding="utf-8")

    def test_log_has_headers_and_visible_text(self, monkeypatch, _tmp_log):
        page = (
            "<!doctype html><html><head><title>403 | Forbidden</title>"
            "<style>" + "x{color:red}" * 1000 + "</style></head>"
            "<body><p class='reason'>Blocked by security policy</p></body></html>"
        )
        _patch_urlopen(monkeypatch, lambda req: _http_error(403, page))
        with pytest.raises(UploadError):
            _post_upload(LITTER_EP, {}, b"img", uploader.LITTERBOX_WRAPPER_BASE)
        log = _tmp_log.read_text(encoding="utf-8")
        assert "Content-Type: text/html" in log
        # 長い CSS に埋もれず、理由のテキストが拾える
        assert "text: 403 | Forbidden Blocked by security policy" in log

    def test_http_412_includes_code(self, monkeypatch):
        body = "Uploads paused until I can resolve storage issues."
        _patch_urlopen(monkeypatch, lambda req: _http_error(412, body))
        with pytest.raises(UploadError) as ei:
            _post_upload(LITTER_EP, {}, b"img", uploader.LITTERBOX_WRAPPER_BASE)
        assert "412" in str(ei.value)
        assert body in str(ei.value)
        assert ei.value.retryable is False

    def test_http_5xx_is_retryable(self, monkeypatch):
        _patch_urlopen(monkeypatch, lambda req: _http_error(502, HTML_PAGE))
        with pytest.raises(UploadError) as ei:
            _post_upload(LITTER_EP, {}, b"img", uploader.LITTERBOX_WRAPPER_BASE)
        assert ei.value.retryable is True

    def test_empty_response_is_retryable(self, monkeypatch):
        _patch_urlopen(monkeypatch, lambda req: _FakeResponse(""))
        with pytest.raises(UploadError) as ei:
            _post_upload(LITTER_EP, {}, b"img", uploader.LITTERBOX_WRAPPER_BASE)
        assert ei.value.retryable is True

    def test_timeout_is_retryable(self, monkeypatch):
        _patch_urlopen(monkeypatch, lambda req: TimeoutError("timed out"))
        with pytest.raises(UploadError) as ei:
            _post_upload(LITTER_EP, {}, b"img", uploader.LITTERBOX_WRAPPER_BASE)
        assert ei.value.retryable is True


class TestWithRetry:
    def test_retries_retryable_up_to_attempts(self, no_sleep):
        calls = []

        def once():
            calls.append(1)
            raise UploadError("通信エラー: timed out", retryable=True)

        with pytest.raises(UploadError) as ei:
            _with_retry(once, attempts=3)
        assert len(calls) == 3
        assert "3回試行" in str(ei.value)

    def test_stops_on_non_retryable(self, no_sleep):
        calls = []

        def once():
            calls.append(1)
            raise UploadError("HTTP 200: Uploads Paused", retryable=False)

        with pytest.raises(UploadError) as ei:
            _with_retry(once, attempts=3)
        assert len(calls) == 1
        assert str(ei.value) == "HTTP 200: Uploads Paused"

    def test_succeeds_after_transient_failure(self, no_sleep):
        results = iter([UploadError("空の応答が返りました"), "https://ok"])

        def once():
            r = next(results)
            if isinstance(r, Exception):
                raise r
            return r

        assert _with_retry(once, attempts=3) == "https://ok"



CATBOX_OK = "https://files.catbox.moe/xyz789.jpg"
LITTER_OK = "https://litter.catbox.moe/abc123.jpg"
CATBOX_WRAPPED = "https://nowplayimg.alicey.dev/catbox_ximg/xyz789.jpg"
LITTER_WRAPPED = "https://nowplayimg.alicey.dev/litter_ximg/abc123.jpg"


def _hosts(catbox, litter):
    """エンドポイントごとの応答を返す handler（値が Exception なら送出）"""
    def handler(req):
        r = catbox if req.full_url == CATBOX_EP else litter
        return r() if callable(r) else r
    return handler


class TestFallback:
    def test_catbox_first_falls_back_to_litterbox(self, monkeypatch, no_sleep):
        calls = _patch_urlopen(monkeypatch, _hosts(
            lambda: _http_error(412, "Uploads paused until I can resolve storage issues."),
            lambda: _FakeResponse(LITTER_OK),
        ))
        notes = []
        url = uploader.upload_image(b"img", "catbox", notify=notes.append)
        assert url == LITTER_WRAPPED
        assert [r.full_url for r in calls] == [CATBOX_EP, LITTER_EP]
        assert notes == ["catbox が使えないため litterbox にアップロード中..."]

    def test_litterbox_first_falls_back_to_catbox(self, monkeypatch, no_sleep):
        calls = _patch_urlopen(monkeypatch, _hosts(
            lambda: _FakeResponse(CATBOX_OK),
            lambda: _http_error(403, HTML_PAGE),
        ))
        url = uploader.upload_image(b"img", "litterbox")
        assert url == CATBOX_WRAPPED
        # 403 は再試行せず 1 回で代替先へ
        assert [r.full_url for r in calls] == [LITTER_EP, CATBOX_EP]

    def test_primary_success_does_not_touch_fallback(self, monkeypatch):
        calls = _patch_urlopen(monkeypatch, _hosts(
            lambda: _FakeResponse(CATBOX_OK),
            lambda: _FakeResponse(LITTER_OK),
        ))
        assert uploader.upload_image(b"img", "catbox") == CATBOX_WRAPPED
        assert [r.full_url for r in calls] == [CATBOX_EP]

    def test_403_skips_that_host_next_time(self, monkeypatch, no_sleep):
        calls = _patch_urlopen(monkeypatch, _hosts(
            lambda: _http_error(403, HTML_PAGE),
            lambda: _FakeResponse(LITTER_OK),
        ))
        uploader.upload_image(b"img", "catbox")
        calls.clear()
        notes = []
        # ブロック中は catbox に送らず litterbox に直行（BAN を延ばさない）
        assert uploader.upload_image(b"img", "catbox", notify=notes.append) == LITTER_WRAPPED
        assert [r.full_url for r in calls] == [LITTER_EP]
        assert len(notes) == 1

    def test_non_403_failure_does_not_skip(self, monkeypatch, no_sleep):
        calls = _patch_urlopen(monkeypatch, _hosts(
            lambda: _FakeResponse(HTML_PAGE, content_type="text/html"),  # 200 だが URL でない
            lambda: _FakeResponse(LITTER_OK),
        ))
        uploader.upload_image(b"img", "catbox")
        calls.clear()
        uploader.upload_image(b"img", "catbox")
        assert [r.full_url for r in calls] == [CATBOX_EP, LITTER_EP]

    def test_both_fail_reports_both(self, monkeypatch, no_sleep):
        _patch_urlopen(monkeypatch, _hosts(
            lambda: _http_error(412, "Uploads paused until I can resolve storage issues."),
            lambda: _http_error(403, HTML_PAGE),
        ))
        with pytest.raises(UploadError) as ei:
            uploader.upload_image(b"img", "catbox")
        msg = str(ei.value)
        assert msg.startswith("catbox: HTTP 412")
        assert "litterbox: HTTP 403" in msg

    def test_all_blocked_still_tries_primary(self, monkeypatch, no_sleep):
        calls = _patch_urlopen(monkeypatch, _hosts(
            lambda: _http_error(403, HTML_PAGE),
            lambda: _http_error(403, HTML_PAGE),
        ))
        with pytest.raises(UploadError):
            uploader.upload_image(b"img", "catbox")
        calls.clear()
        # 両方ブロック中でも、何も送らずに終わらせず primary だけは試す
        with pytest.raises(UploadError):
            uploader.upload_image(b"img", "catbox")
        assert [r.full_url for r in calls] == [CATBOX_EP]
