from http import HTTPStatus
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from time import monotonic
from urllib.parse import urlsplit
import json
import logging
import re

from briefing_store import BriefingStore, SESSION_DAYS, utc_now
from delivery import DeliveryWorker
from settings import EMAIL_PATTERN, LOCAL_ZONE, ROOT, Settings, load_local_env


COOKIE_NAME = "briefing_session"
STATIC = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/styles.css": ("styles.css", "text/css; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/static/styles.css": ("styles.css", "text/css; charset=utf-8"),
    "/static/app.js": ("app.js", "text/javascript; charset=utf-8"),
}
LOG = logging.getLogger(__name__)


class RequestError(Exception):
    def __init__(self, status: HTTPStatus, message: str):
        super().__init__(message)
        self.status = status


class BriefingServer(ThreadingHTTPServer):
    def __init__(self, settings: Settings):
        self.settings = settings
        super().__init__(("127.0.0.1", settings.port), BriefingHandler)
        self.addresses = {"127.0.0.1", "localhost", f"127.0.0.1:{self.server_port}", f"localhost:{self.server_port}"}
        try:
            self.store = BriefingStore(settings.data_dir / "briefings.sqlite3")
            self.worker = DeliveryWorker(settings, self.store)
        except Exception:
            self.server_close()
            raise


class BriefingHandler(BaseHTTPRequestHandler):
    server: BriefingServer
    protocol_version = "HTTP/1.1"

    def setup(self) -> None:
        super().setup()
        self.connection.settimeout(15)

    def do_GET(self) -> None:
        self.dispatch()

    def do_POST(self) -> None:
        self.dispatch()

    def do_PUT(self) -> None:
        self.dispatch()

    def do_DELETE(self) -> None:
        self.dispatch()

    def log_message(self, *_args) -> None:
        pass

    def dispatch(self) -> None:
        self.close_connection = True
        try:
            host = self.headers.get("Host", "").lower()
            if host not in self.server.addresses:
                raise RequestError(HTTPStatus.FORBIDDEN, "该服务只接受本机地址。")
            origin = self.headers.get("Origin")
            if ((origin and origin != f"http://{host}") or self.headers.get("Sec-Fetch-Site") == "cross-site"):
                raise RequestError(HTTPStatus.FORBIDDEN, "请从本机页面打开此服务。")
            path = urlsplit(self.path).path
            self.route(path)
        except RequestError as error:
            self.send_json(error.status, {"error": str(error)})
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, TimeoutError):
            return
        except Exception:
            LOG.exception("请求处理异常")
            self.send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "服务内部错误，请稍后重试。"})

    def route(self, path: str) -> None:
        method = self.command
        store = self.server.store
        settings = self.server.settings
        if method == "GET" and path in STATIC:
            filename, content_type = STATIC[path]
            return self.send_bytes(HTTPStatus.OK, (ROOT / "static" / filename).read_bytes(), content_type)
        if method == "GET" and path == "/api/config":
            return self.send_json(HTTPStatus.OK, {
                "model_configured": settings.model_configured,
                "email_delivery_available": settings.mail is not None,
                "delivery_time": settings.delivery_time.strftime("%H:%M"),
                "timezone": "Asia/Shanghai",
                "next_delivery_at": settings.next_delivery(utc_now()).isoformat(),
            })
        if path == "/api/session" and method == "POST":
            email = self.read_json().get("email")
            if not isinstance(email, str) or len(email.strip()) > 254 or not EMAIL_PATTERN.fullmatch(email.strip()):
                raise RequestError(HTTPStatus.BAD_REQUEST, "请输入有效的邮箱地址。")
            token, profile = store.start_session(email.strip().lower(), self.session_token())
            return self.send_json(HTTPStatus.OK, {"profile": profile}, session_cookie(token))
        if path == "/api/session" and method == "DELETE":
            store.end_session(self.session_token())
            return self.send_json(HTTPStatus.OK, {"ok": True}, session_cookie(""))
        if (method, path) not in {
            ("GET", "/api/profile"), ("PUT", "/api/profile"), ("GET", "/api/briefings"),
            ("POST", "/api/briefings/run"), ("POST", "/api/briefings/demo"), ("GET", "/api/events"),
        }:
            raise RequestError(HTTPStatus.NOT_FOUND, "页面或接口不存在。")
        token = self.session_token()
        email = store.session_email(token)
        if email is None:
            raise RequestError(HTTPStatus.UNAUTHORIZED, "请先填写邮箱进入简报。")
        if path == "/api/profile":
            if method == "GET":
                return self.send_json(HTTPStatus.OK, {"profile": store.profile(email)})
            body = self.read_json()
            identity = body.get("identity")
            if "identity" in body:
                if (not isinstance(identity, str) or len(identity.strip()) > 60
                        or any(ord(char) < 32 or 0xD800 <= ord(char) <= 0xDFFF for char in identity)):
                    raise RequestError(HTTPStatus.BAD_REQUEST, "身份或职业角色最多 60 个字符，且不能包含换行或控制字符。")
                identity = identity.strip()
            topics = preference_list(body, "topics", "关注话题")
            keywords = preference_list(body, "keywords", "关键词")
            enabled = body.get("enabled")
            email_delivery = body.get("email_delivery")
            if not isinstance(enabled, bool) or not isinstance(email_delivery, bool):
                raise RequestError(HTTPStatus.BAD_REQUEST, "请选择订阅和邮件推送状态。")
            if email_delivery and settings.mail is None and not store.profile(email)["email_delivery"]:
                raise RequestError(HTTPStatus.BAD_REQUEST, "当前未配置 SMTP，邮件推送暂不可用。")
            profile = store.save_profile(email, topics, keywords, enabled, email_delivery, identity=identity)
            self.server.worker.wake.set()
            return self.send_json(HTTPStatus.OK, {"profile": profile})
        if path == "/api/briefings":
            return self.send_json(HTTPStatus.OK, {"briefings": store.history(email)})
        if path in {"/api/briefings/run", "/api/briefings/demo"}:
            if not settings.model_configured:
                raise RequestError(HTTPStatus.SERVICE_UNAVAILABLE, "请配置 DEEPSEEK_API_KEY 并重启应用。")
            row = store.enqueue_manual(email, utc_now().astimezone(LOCAL_ZONE).date().isoformat(),
                                       tool_demo=path == "/api/briefings/demo")
            self.server.worker.wake.set()
            return self.send_json(HTTPStatus.ACCEPTED, {"briefing": row})
        self.stream_events(email, token)

    def read_json(self) -> dict:
        if self.headers.get_content_type() != "application/json":
            raise RequestError(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, "请求内容需要使用 JSON 格式。")
        length = self.headers.get("Content-Length", "")
        if not re.fullmatch(r"[0-9]{1,6}", length) or int(length) > 32768:
            raise RequestError(HTTPStatus.BAD_REQUEST, "请求长度无效或内容过长。")
        try:
            body = json.loads(self.rfile.read(int(length)))
        except (json.JSONDecodeError, UnicodeError, RecursionError):
            raise RequestError(HTTPStatus.BAD_REQUEST, "无法解析 JSON 请求。") from None
        if not isinstance(body, dict):
            raise RequestError(HTTPStatus.BAD_REQUEST, "请求必须是 JSON 对象。")
        return body

    def session_token(self) -> str | None:
        try:
            cookie = SimpleCookie(self.headers.get("Cookie", ""))
        except CookieError:
            return None
        if COOKIE_NAME in cookie and re.fullmatch(r"[A-Za-z0-9_-]{43}", cookie[COOKIE_NAME].value):
            return cookie[COOKIE_NAME].value
        return None

    def send_json(self, status: HTTPStatus, data: dict, cookie: str | None = None) -> None:
        payload = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode()
        self.send_bytes(status, payload, "application/json; charset=utf-8", cookie)

    def send_bytes(self, status: HTTPStatus, payload: bytes, content_type: str, cookie: str | None = None) -> None:
        self.send_common_headers(status, content_type)
        self.send_header("Content-Length", str(len(payload)))
        if cookie is not None:
            self.send_header("Set-Cookie", cookie)
        self.end_headers()
        self.wfile.write(payload)

    def send_common_headers(self, status: HTTPStatus, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Connection", "close")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", "default-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'")

    def stream_events(self, email: str, token: str) -> None:
        store = self.server.store
        worker = self.server.worker
        latest = store.last_event(email)
        last_id = self.headers.get("Last-Event-ID", "")
        cursor = min(int(last_id), latest) if re.fullmatch(r"[0-9]{1,19}", last_id) else latest
        self.send_common_headers(HTTPStatus.OK, "text/event-stream; charset=utf-8")
        self.end_headers()
        deadline = monotonic() + 30
        try:
            self.wfile.write(b"retry: 1500\n: connected\n\n")
            while monotonic() < deadline and not worker.stopping.is_set():
                if store.session_email(token) != email:
                    return
                with worker.events:
                    events = store.events_after(email, cursor)
                    if not events:
                        worker.events.wait(timeout=5)
                if events:
                    for cursor, briefing in events:
                        data = json.dumps(briefing, ensure_ascii=False, separators=(",", ":"))
                        self.wfile.write(f"id: {cursor}\nevent: briefing\ndata: {data}\n\n".encode())
                else:
                    self.wfile.write(b": heartbeat\n\n")
        except OSError:
            return
        except Exception:
            LOG.exception("简报推送连接发生异常")


def session_cookie(token: str) -> str:
    max_age = SESSION_DAYS * 86400 if token else 0
    return f"{COOKIE_NAME}={token}; Path=/; Max-Age={max_age}; HttpOnly; SameSite=Strict"


def preference_list(body: dict, key: str, label: str) -> list[str]:
    entries = body.get(key)
    if not isinstance(entries, list) or len(entries) > 20:
        raise RequestError(HTTPStatus.BAD_REQUEST, f"{label}最多填写 20 项。")
    clean = {}
    for item in entries:
        if (not isinstance(item, str) or len(item.strip()) > 60
                or any(ord(char) < 32 or 0xD800 <= ord(char) <= 0xDFFF for char in item)):
            raise RequestError(HTTPStatus.BAD_REQUEST, f"{label}每项最多 60 个字符，且不能包含换行或控制字符。")
        item = item.strip()
        if item:
            clean.setdefault(item.casefold(), item)
    return list(clean.values())


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        load_local_env()
        settings = Settings.from_env()
        with BriefingServer(settings) as server:
            server.worker.start()
            LOG.info("AI 新闻简报已启动：http://127.0.0.1:%s", server.server_port)
            if not settings.model_configured:
                LOG.info("配置 DEEPSEEK_API_KEY 并重启后可生成简报。")
            try:
                server.serve_forever()
            finally:
                server.worker.stop()
    except KeyboardInterrupt:
        return
    except (ValueError, OSError) as error:
        raise SystemExit(f"应用启动失败：{error}") from None


if __name__ == "__main__":
    main()
