"""アートワーク画像のアップロード処理"""
import base64
import html
import json
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Callable, Optional

import config
import settings as _settings

CATBOX_WRAPPER_BASE = "https://nowplayimg.alicey.dev/catbox_ximg"
LITTERBOX_WRAPPER_BASE = "https://nowplayimg.alicey.dev/litter_ximg"

# 既定の "Python-urllib/3.x" は bot フィルタに弾かれやすいため、一般的な UA を名乗る
_USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"
_TIMEOUT = 15
_SUMMARY_LIMIT = 120
_LOG_BODY_LIMIT = 65536
_LOG_TEXT_LIMIT = 2000

# 選択したサービスが失敗したときの代替先
_FALLBACK = {"catbox": "litterbox", "litterbox": "catbox"}

# 403（WAF によるブロック）を返したサービスは、この間スキップして代替先に直行する
# （ブロック中に送り続けると BAN が延びるため）
_BLOCK_SKIP_SECONDS = 30 * 60
_skip_until: dict[str, float] = {}


class UploadError(ValueError):
    """アップロード失敗。summary は UI 表示用の短文、detail は応答本文の全文。"""

    def __init__(
        self,
        summary: str,
        detail: str = "",
        retryable: bool = True,
        status: Optional[int] = None,
    ) -> None:
        super().__init__(summary)
        self.summary = summary
        self.detail = detail
        self.retryable = retryable
        self.status = status


def log_path() -> Path:
    """失敗ログの保存先（settings.json と同じフォルダ）。"""
    return _settings._FILE.parent / "upload_error.log"


def upload_image(
    data: bytes,
    service: Optional[str] = None,
    notify: Optional[Callable[[str], None]] = None,
) -> Optional[str]:
    """指定サービスに画像をアップロードし URL を返す。無効時は None。

    service を省略した場合は config.IMAGE_UPLOAD_SERVICE を使う。
    catbox / litterbox は失敗するともう一方にフォールバックし、notify があれば経過を通知する。
    """
    if service is None:
        service = config.IMAGE_UPLOAD_SERVICE
    if not service:
        return None
    if service == "imgur":
        return _imgur(data)
    if service in _FALLBACK:
        return _upload_with_fallback(service, data, notify)
    raise ValueError(f"未対応のサービス: {service}")


def _upload_with_fallback(
    primary: str,
    data: bytes,
    notify: Optional[Callable[[str], None]] = None,
) -> str:
    """primary にアップロードし、失敗したら _FALLBACK の代替先に切り替える。"""
    uploaders = {"catbox": _catbox, "litterbox": _litterbox}
    order = [primary, _FALLBACK[primary]]
    now = time.monotonic()
    blocked = [name for name in order if now < _skip_until.get(name, 0.0)]
    candidates = [name for name in order if name not in blocked]
    if not candidates:
        # 全部ブロック中ならスキップせず primary を試す（ユーザーが明示的に押しているため）
        blocked, candidates = [], [primary]

    errors = [f"{name}: ブロック中のためスキップ" for name in blocked]
    last: Optional[UploadError] = None
    for name in candidates:
        if name != primary and notify:
            notify(f"{primary} が使えないため {name} にアップロード中...")
        try:
            return uploaders[name](data)
        except UploadError as e:
            if e.status == 403:
                _skip_until[name] = time.monotonic() + _BLOCK_SKIP_SECONDS
            errors.append(f"{name}: {e.summary}")
            last = e

    raise UploadError(
        " / ".join(errors),
        detail=last.detail if last else "",
        retryable=False,
        status=last.status if last else None,
    )


def _imgur(data: bytes) -> str:
    client_id = config.IMGUR_CLIENT_ID
    if not client_id:
        raise ValueError("config.py の IMGUR_CLIENT_ID を設定してください")

    payload = urllib.parse.urlencode({
        "image": base64.b64encode(data).decode(),
        "type": "base64",
    }).encode()
    req = urllib.request.Request(
        "https://api.imgur.com/3/image",
        data=payload,
        headers={
            "Authorization": f"Client-ID {client_id}",
            "User-Agent": _USER_AGENT,
        },
    )
    with urllib.request.urlopen(req, timeout=_TIMEOUT) as resp:
        result = json.loads(resp.read())
    return result["data"]["link"]


_TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title\s*>", re.I | re.S)
_NOISE_RE = re.compile(r"<(script|style|svg)\b.*?</\1\s*>", re.I | re.S)
_TAG_RE = re.compile(r"<[^>]+>")


def _is_html(s: str) -> bool:
    return s.startswith("<") or bool(re.search(r"<html|<!doctype", s[:1024], re.I))


def _html_text(s: str) -> str:
    """HTML から script/style/svg とタグを除いた表示テキスト（空白は 1 つにまとめる）。"""
    return " ".join(html.unescape(_TAG_RE.sub(" ", _NOISE_RE.sub(" ", s))).split())


def _summarize_body(text: str, limit: int = _SUMMARY_LIMIT) -> str:
    """応答本文を UI に出せる 1 行の短文にする。

    HTML（エラーページ・ブロックページ等）なら <title>、無ければ本文テキストを使う。
    """
    s = (text or "").strip()
    if not s:
        return ""
    if _is_html(s):
        m = _TITLE_RE.search(s)
        title = html.unescape(m.group(1)).strip() if m else ""
        s = title or _html_text(s) or "HTML応答"
    else:
        s = s.splitlines()[0]
    s = " ".join(s.split())
    if len(s) > limit:
        s = s[: limit - 1] + "…"
    return s


def _log_failure(endpoint: str, status, headers, body: str) -> None:
    """失敗時の応答をログファイル（と stderr があればそこ）に残す。

    ブロック元（WAF/CDN）の特定に使えるよう、ヘッダー・表示テキスト・本文を記録する。
    """
    header_lines = "".join(f"  {k}: {v}\n" for k, v in (headers.items() if headers else []))
    entry = (
        f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {endpoint}\n"
        f"status={status}\n"
        f"headers:\n{header_lines}"
    )
    if body and _is_html(body):
        entry += f"text: {_html_text(body)[:_LOG_TEXT_LIMIT]}\n"
    entry += f"body:\n{body[:_LOG_BODY_LIMIT]}\n\n"
    try:
        with open(log_path(), "a", encoding="utf-8") as f:
            f.write(entry)
    except Exception:
        pass
    if sys.stderr is not None:  # pyw / exe では None
        try:
            sys.stderr.write(entry)
        except Exception:
            pass


def _multipart_body(fields: dict, file_bytes: bytes, boundary: str) -> bytes:
    """テキストフィールド + 画像ファイルの multipart/form-data ボディを組み立てる。"""
    parts = b""
    for name, value in fields.items():
        parts += (
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="{name}"\r\n\r\n'
            f"{value}\r\n"
        ).encode()
    parts += (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="fileToUpload"; filename="artwork.jpg"\r\n'
        f"Content-Type: image/jpeg\r\n\r\n"
    ).encode() + file_bytes + f"\r\n--{boundary}--\r\n".encode()
    return parts


def _post_upload(endpoint: str, fields: dict, data: bytes, wrapper_base: str) -> str:
    """catbox 系エンドポイントへ 1 回アップロードし、wrapper URL を返す。失敗時は UploadError。"""
    boundary = "------------------------catboxboundary"
    body = _multipart_body(fields, data, boundary)
    req = urllib.request.Request(
        endpoint,
        data=body,
        headers={
            "Content-Type": f"multipart/form-data; boundary={boundary}",
            "User-Agent": _USER_AGENT,
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=_TIMEOUT) as resp:
            status = resp.status
            headers = resp.headers
            text = resp.read().decode(errors="replace").strip()
    except urllib.error.HTTPError as e:
        # catbox は理由を本文で返す（例: 412 "Uploads paused until I can resolve storage issues."）
        text = ""
        try:
            text = e.read().decode(errors="replace").strip()
        except Exception:
            pass
        _log_failure(endpoint, e.code, e.headers, text)
        summary = _summarize_body(text) or str(e.reason)
        raise UploadError(
            f"HTTP {e.code}: {summary}", detail=text, retryable=e.code >= 500, status=e.code,
        )
    except OSError as e:
        # timeout / 名前解決失敗 / 接続断 / SSL など → 一時的とみなして再試行
        _log_failure(endpoint, "-", None, repr(e))
        raise UploadError(f"通信エラー: {e}", detail=repr(e), retryable=True)

    # 断続的に空応答（HTTP 200 だが本文なし）を返すことがある → 再試行
    if not text:
        _log_failure(endpoint, status, headers, "")
        raise UploadError("空の応答が返りました", retryable=True, status=status)
    # URL 以外（エラーページ等の HTML）→ 何度送っても同じなので再試行しない
    if not text.startswith("https://"):
        _log_failure(endpoint, status, headers, text)
        raise UploadError(
            f"HTTP {status}: {_summarize_body(text)}", detail=text, retryable=False, status=status,
        )

    # 実体 URL (https://files.catbox.moe/xxx.jpg 等) → wrapper URL に変換
    filename = text.rsplit("/", 1)[-1]
    return f"{wrapper_base}/{filename}"


def _with_retry(once: Callable[[], str], attempts: int = 3) -> str:
    """断続的な失敗を吸収するため、最大 attempts 回リトライする。"""
    last: Optional[Exception] = None
    for i in range(attempts):
        try:
            return once()
        except UploadError as e:
            if not e.retryable:
                raise
            last = e
        except Exception as e:
            last = e
        if i < attempts - 1:
            time.sleep(0.6)
    if isinstance(last, UploadError):
        summary, detail, status = last.summary, last.detail, last.status
    else:
        summary, detail, status = str(last), repr(last), None
    raise UploadError(f"{summary}（{attempts}回試行）", detail=detail, retryable=False, status=status)


def _catbox(data: bytes) -> str:
    return _with_retry(lambda: _post_upload(
        "https://catbox.moe/user/api.php",
        {"reqtype": "fileupload"},
        data,
        CATBOX_WRAPPER_BASE,
    ))


def _litterbox(data: bytes) -> str:
    return _with_retry(lambda: _post_upload(
        "https://litterbox.catbox.moe/resources/internals/api.php",
        {"reqtype": "fileupload", "time": config.LITTERBOX_TIME},
        data,
        LITTERBOX_WRAPPER_BASE,
    ))
