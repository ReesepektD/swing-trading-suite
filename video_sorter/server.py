"""
Local HTTP server for the Stellar Sorter UI. Standard library only.

This server can move files, so it is locked down on three axes:

* **Binding** — loopback by default. Any other bind prints a loud warning.
* **Confinement** — every path from the client is resolved and must live under
  ``--root``. That kills ``../`` traversal and symlink escapes alike.
* **Token** — the page is served with a per-process random token that every API
  call must echo back in a header. Without it, any website the user happened to
  have open could POST to localhost and rearrange their library. Requests are
  also rejected if they carry a cross-origin ``Origin``.
"""

from __future__ import annotations

import json
import mimetypes
import secrets
import ssl
import sys
import threading
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

from .auth import (
    CSRF_HEADER, SESSION_COOKIE, Credentials, LoginThrottle, SessionStore,
    parse_cookies,
)
from .metadata import VideoFile, ffprobe_path, probe
from .organizer import (
    ACTIONS, DEFAULT_RULE, JOURNAL_DIR, MOVE, PROBE_DEPENDENT_RULES, RULES,
    apply_plan, plan_moves,
)
from .scanner import ProbeCache, scan
from .sorter import summarise

STATIC_DIR = Path(__file__).parent / "static"
MAX_BODY_BYTES = 8 * 1024 * 1024
DEFAULT_PORT = 8770

# How long a connection may sit silent before its thread is reclaimed, and how
# long a client gets to complete a TLS handshake.
IDLE_TIMEOUT_SECONDS = 60
HANDSHAKE_TIMEOUT_SECONDS = 10


class SortRefused(Exception):
    """A sort was not started because it could not have been undone."""


class SorterService:
    """Everything the request handler needs, minus the HTTP plumbing."""

    def __init__(
        self,
        root: Path,
        start_path: Path | None = None,
        use_cache: bool = True,
        *,
        credentials: Credentials | None = None,
        cache_path: Path | None = None,
        skip_directories: tuple[str, ...] = (),
        secure_cookies: bool = False,
    ):
        self.root = Path(root).expanduser().resolve()
        self.start_path = Path(start_path).expanduser().resolve() if start_path else None
        # None means the server was started with --no-auth, which serve()
        # permits only on loopback.
        self.credentials = credentials
        self.sessions = SessionStore()
        self.throttle = LoginThrottle()
        self.secure_cookies = secure_cookies
        self.skip_directories = tuple(skip_directories)
        self.cache = ProbeCache(cache_path) if use_cache else None
        self._lock = threading.Lock()  # One mutating operation at a time.
        # Most recent scan, by path. Planning reuses it so probe data survives
        # the round trip without re-running ffprobe over the whole library.
        self._scanned: dict[str, VideoFile] = {}

    # -- path safety ------------------------------------------------------

    def resolve(self, raw: str) -> Path:
        """Resolve a client-supplied path, refusing anything outside the root.

        ``strict=False`` lets a not-yet-created destination resolve; symlinks
        in the existing prefix are still followed before the check, so a link
        pointing out of the root cannot be used to escape it.
        """
        if not raw or not str(raw).strip():
            raise ValueError("path is required")
        candidate = Path(str(raw)).expanduser()
        if not candidate.is_absolute():
            candidate = self.root / candidate
        candidate = candidate.resolve(strict=False)
        if candidate != self.root and self.root not in candidate.parents:
            raise PermissionError(f"path is outside the served root ({self.root})")
        return candidate

    # -- API handlers -----------------------------------------------------

    @property
    def require_auth(self) -> bool:
        return self.credentials is not None

    def health(self) -> dict:
        return {
            "auth_enabled": self.require_auth,
            "root": str(self.root),
            "start_path": str(self.start_path) if self.start_path else None,
            "ffprobe": ffprobe_path() is not None,
            "default_rule": DEFAULT_RULE,
            "rules": [{"key": key, "label": label} for key, (_, label) in RULES.items()],
            "actions": list(ACTIONS),
        }

    def scan(self, body: dict) -> dict:
        root = self.resolve(body.get("path") or str(self.root))
        if not root.is_dir():
            raise ValueError(f"not a directory: {root}")
        files = scan(
            root,
            recursive=bool(body.get("recursive", True)),
            do_probe=bool(body.get("probe", True)),
            cache=self.cache,
            extensions=body.get("extensions") or None,
            skip_directories=self.skip_directories,
        )
        self._scanned = {str(f.path): f for f in files}
        return {
            "root": str(root),
            "files": [f.to_dict() for f in files],
            "summary": summarise(files),
        }

    def plan(self, body: dict):
        paths = body.get("paths") or []
        if not paths:
            raise ValueError("no files selected")
        destination = self.resolve(body.get("destination") or "")
        rule = body.get("rule") or DEFAULT_RULE
        action = body.get("action") or MOVE

        needs_probe = rule in PROBE_DEPENDENT_RULES
        videos = []
        for raw in paths:
            path = self.resolve(raw)
            if not path.is_file():
                continue  # Moved or deleted since the scan; drop it quietly.
            videos.append(self._load(path, needs_probe=needs_probe))
        if not videos:
            raise ValueError("none of the selected files still exist")

        return plan_moves(videos, destination, rule, action=action)

    def _load(self, path: Path, *, needs_probe: bool) -> VideoFile:
        """Rebuild a VideoFile, recovering its probe data from the cheapest source.

        Tried in order: the last scan, the on-disk probe cache, then ffprobe
        itself. The last step matters — without it a rule like "by resolution"
        would bucket unprobed files under "Unknown" instead of sorting them.
        """
        video = VideoFile.from_path(path)

        previous = self._scanned.get(str(path))
        if previous is not None and _unchanged(previous, video):
            return previous
        if self.cache and self.cache.get(video):
            return video
        if needs_probe:
            probe(video)
            if self.cache:
                self.cache.put(video)
                self.cache.save()
        return video

    def apply(self, body: dict) -> dict:
        # Re-planned server-side from the same inputs: a tampered client plan
        # cannot direct a write anywhere the rules would not have sent it.
        plan = self.plan(body)
        with self._lock:
            try:
                return apply_plan(plan, dry_run=False)
            except OSError as exc:
                # Individual file failures are reported per file; an OSError
                # escaping apply_plan means the journal itself could not be
                # written, and a sort that cannot be recorded is not started.
                raise SortRefused(
                    f"cannot write the undo journal, so nothing was moved ({exc}). "
                    f"Check that {JOURNAL_DIR} is writable."
                ) from exc

    def browse(self, raw: str | None) -> dict:
        target = self.resolve(raw) if raw else self.root
        if not target.is_dir():
            target = target.parent
        try:
            directories = sorted(
                (p for p in target.iterdir() if p.is_dir() and not p.name.startswith(".")),
                key=lambda p: p.name.lower(),
            )
        except PermissionError:
            directories = []
        parent = target.parent
        return {
            "path": str(target),
            "parent": str(parent) if target != self.root and parent != target else None,
            "directories": [{"name": p.name, "path": str(p)} for p in directories],
        }


def _unchanged(previous: VideoFile, current: VideoFile) -> bool:
    """True when the file on disk is the same one the earlier scan measured."""
    return (
        previous.probed
        and previous.size == current.size
        and int(previous.modified) == int(current.modified)
    )


class SorterHandler(BaseHTTPRequestHandler):
    server_version = "StellarSorter/1.0"
    protocol_version = "HTTP/1.1"
    # Applied to the socket by StreamRequestHandler: a keep-alive connection
    # that goes quiet gives its thread back instead of holding it forever.
    timeout = IDLE_TIMEOUT_SECONDS
    service: SorterService  # injected via the server instance

    def setup(self) -> None:
        # The TLS handshake happens here, in this connection's own thread. If
        # it ran inside accept() — the default when a listening socket is
        # wrapped — one client that connected and then said nothing would
        # stall the accept loop and lock every other user out.
        if isinstance(self.request, ssl.SSLSocket):
            self.request.settimeout(HANDSHAKE_TIMEOUT_SECONDS)
            self.request.do_handshake()
        super().setup()

    # -- routing ----------------------------------------------------------

    def do_GET(self) -> None:  # noqa: N802 — BaseHTTPRequestHandler's naming
        route = urlparse(self.path)
        path = unquote(route.path)
        self._drain_body()

        if path in ("/", "/index.html"):
            return self._send_index()
        if path.startswith("/static/"):
            return self._send_static(path[len("/static/"):])
        if not self._authorised():
            return
        if path == "/api/session":
            return self._send_json({"username": self._session().username})
        if path == "/api/health":
            return self._send_json(self.service.health())
        if path == "/api/browse":
            query = parse_qs(route.query)
            return self._guarded(lambda: self.service.browse((query.get("path") or [None])[0]))
        self._send_error_json(HTTPStatus.NOT_FOUND, "no such endpoint")

    def do_POST(self) -> None:  # noqa: N802
        path = unquote(urlparse(self.path).path)

        # Read the body first, whatever the outcome. On a keep-alive
        # connection an unread body stays in the socket and the *next*
        # request is parsed starting from those leftover bytes — a POST of
        # "{}" followed by a GET arrives as the method "{}GET" and the
        # connection is dead from then on. Rejecting a request without
        # draining it is exactly how that happens.
        try:
            body = self._read_json()
        except ValueError as exc:
            return self._send_error_json(HTTPStatus.BAD_REQUEST, str(exc))

        # Login is deliberately outside the session check — it is how a
        # session is obtained. It is rate limited instead.
        if path == "/api/login":
            return self._handle_login(body)
        if not self._authorised():
            return
        if path == "/api/logout":
            return self._handle_logout()

        if path == "/api/scan":
            return self._guarded(lambda: self.service.scan(body))
        if path == "/api/plan":
            return self._guarded(lambda: self.service.plan(body).to_dict())
        if path == "/api/apply":
            return self._guarded(lambda: self.service.apply(body))
        self._send_error_json(HTTPStatus.NOT_FOUND, "no such endpoint")

    # -- auth -------------------------------------------------------------

    def _session_id(self) -> str | None:
        return parse_cookies(self.headers.get("Cookie")).get(SESSION_COOKIE)

    def _session(self):
        return self.service.sessions.get(self._session_id())

    def _client(self) -> str:
        return self.client_address[0] if self.client_address else "unknown"

    def _authorised(self) -> bool:
        """Every API call needs a live session *and* its CSRF token.

        The session cookie is HttpOnly, so a page on another origin cannot
        read it; the CSRF token is embedded in our own page, so that page
        cannot guess it either. Needing both means neither a stolen cookie in
        a cross-site request nor a guessed token alone is enough.
        """
        session_id = self._session_id()
        if self.service.sessions.get(session_id) is None:
            # 401, not 403: the client should go and log in, and the UI
            # redirects to the airlock on exactly this status.
            self._send_error_json(HTTPStatus.UNAUTHORIZED, "not signed in")
            return False
        if not self.service.sessions.validate_csrf(session_id, self.headers.get(CSRF_HEADER)):
            self._send_error_json(HTTPStatus.FORBIDDEN, "bad or missing request token")
            return False
        origin = self.headers.get("Origin")
        if origin and urlparse(origin).netloc != self.headers.get("Host"):
            self._send_error_json(HTTPStatus.FORBIDDEN, "cross-origin request refused")
            return False
        return True

    # -- login / logout ---------------------------------------------------

    def _handle_login(self, body: dict) -> None:
        client = self._client()
        remaining = self.service.throttle.locked_for(client)
        if remaining > 0:
            return self._send_error_json(
                HTTPStatus.TOO_MANY_REQUESTS,
                f"too many failed attempts — try again in {int(remaining // 60) + 1} min",
            )

        credentials = self.service.credentials
        if credentials is None:
            return self._send_error_json(HTTPStatus.BAD_REQUEST, "this server has no login")

        username = str(body.get("username") or "")
        password = str(body.get("password") or "")
        if not credentials.check(username, password):
            self.service.throttle.record_failure(client)
            # One message for both wrong username and wrong password, so the
            # response cannot be used to discover which usernames exist.
            return self._send_error_json(HTTPStatus.UNAUTHORIZED, "incorrect username or password")

        self.service.throttle.record_success(client)
        session_id, _csrf = self.service.sessions.create(username)
        self._send_json({"ok": True}, cookie=session_id)

    def _handle_logout(self) -> None:
        self.service.sessions.revoke(self._session_id())
        self._send_json({"ok": True}, cookie="")

    # -- responses --------------------------------------------------------

    def _guarded(self, produce) -> None:
        """Run a service call, mapping its exceptions onto status codes."""
        try:
            self._send_json(produce())
        except SortRefused as exc:
            self._send_error_json(HTTPStatus.INTERNAL_SERVER_ERROR, str(exc))
        except PermissionError as exc:
            self._send_error_json(HTTPStatus.FORBIDDEN, str(exc))
        except FileNotFoundError as exc:
            self._send_error_json(HTTPStatus.NOT_FOUND, str(exc))
        except (ValueError, NotADirectoryError) as exc:
            self._send_error_json(HTTPStatus.BAD_REQUEST, str(exc))
        except OSError as exc:
            self._send_error_json(HTTPStatus.INTERNAL_SERVER_ERROR, str(exc))

    def _send_index(self) -> None:
        session = self._session()
        cookie = None

        if session is None:
            if self.service.require_auth:
                return self._send_page("login.html")
            # --no-auth, which serve() allows only on loopback: mint a session
            # anyway so the API path below is identical in both modes.
            session_id, _csrf = self.service.sessions.create("local")
            session = self.service.sessions.get(session_id)
            cookie = session_id

        self._send_page("index.html", token=session.csrf_token, cookie=cookie)

    def _send_page(self, name: str, *, token: str = "", cookie: str | None = None) -> None:
        try:
            html = (STATIC_DIR / name).read_text(encoding="utf-8")
        except OSError:
            return self._send_error_json(HTTPStatus.INTERNAL_SERVER_ERROR, "UI missing")
        html = html.replace("__TOKEN__", token)
        self._send_bytes(
            html.encode("utf-8"), "text/html; charset=utf-8",
            no_store=True, cookie=cookie,
        )

    def _send_static(self, relative: str) -> None:
        target = (STATIC_DIR / relative).resolve()
        if STATIC_DIR.resolve() not in target.parents or not target.is_file():
            return self._send_error_json(HTTPStatus.NOT_FOUND, "not found")
        content_type = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
        self._send_bytes(target.read_bytes(), content_type)

    def _send_json(self, payload, *, cookie: str | None = None) -> None:
        body = json.dumps(payload, default=str).encode("utf-8")
        self._send_bytes(
            body, "application/json; charset=utf-8", no_store=True, cookie=cookie,
        )

    def _send_error_json(self, status: HTTPStatus, message: str) -> None:
        body = json.dumps({"error": message}).encode("utf-8")
        self._send_bytes(body, "application/json; charset=utf-8", status=status, no_store=True)

    def _send_bytes(
        self, body: bytes, content_type: str, status=HTTPStatus.OK,
        *, no_store=False, cookie: str | None = None,
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        if no_store:
            self.send_header("Cache-Control", "no-store")
        if cookie is not None:
            self.send_header("Set-Cookie", self._cookie_header(cookie))
        # The UI is entirely first-party; no external origin needs to load it.
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; img-src 'self' data:; style-src 'self'; "
            "script-src 'self'; form-action 'self'; base-uri 'none'; "
            "object-src 'none'; frame-ancestors 'none'",
        )
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _cookie_header(self, session_id: str) -> str:
        """Build the session cookie. An empty session_id expires it.

        HttpOnly keeps it away from page scripts, and SameSite=Strict means a
        request started by any other site never carries it at all.
        """
        parts = [
            f"{SESSION_COOKIE}={session_id}",
            "Path=/",
            "HttpOnly",
            "SameSite=Strict",
        ]
        if self.service.secure_cookies:
            parts.append("Secure")
        if not session_id:
            parts.append("Max-Age=0")
        return "; ".join(parts)

    def _drain_body(self) -> None:
        """Consume any request body, so keep-alive framing stays intact."""
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            return
        if 0 < length <= MAX_BODY_BYTES:
            self.rfile.read(length)

    def _read_json(self) -> dict:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            raise ValueError("invalid Content-Length")
        if length <= 0:
            return {}
        if length > MAX_BODY_BYTES:
            raise ValueError("request body too large")
        try:
            payload = json.loads(self.rfile.read(length) or b"{}")
        except json.JSONDecodeError as exc:
            raise ValueError(f"invalid JSON: {exc}") from exc
        if not isinstance(payload, dict):
            raise ValueError("expected a JSON object")
        return payload

    def log_message(self, fmt: str, *args) -> None:
        # Default logging writes a line per static asset; keep the console for
        # things the user actually needs to see.
        pass


class SorterHTTPServer(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address) -> None:
        # A port scan, a browser rejecting a self-signed certificate or a
        # client that simply went away is routine on a LAN, not a traceback.
        if isinstance(sys.exc_info()[1], (ssl.SSLError, TimeoutError, ConnectionError)):
            return
        super().handle_error(request, client_address)


LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def is_loopback(host: str) -> bool:
    return host in LOOPBACK_HOSTS


def build_server(
    root: Path | str,
    *,
    start_path: Path | str | None = None,
    host: str = "127.0.0.1",
    port: int = DEFAULT_PORT,
    use_cache: bool = True,
    credentials: Credentials | None = None,
    allow_no_auth: bool = False,
    cache_path: Path | str | None = None,
    skip_directories: tuple[str, ...] = (),
    tls_cert: Path | str | None = None,
    tls_key: Path | str | None = None,
) -> SorterHTTPServer:
    """Construct the server without starting it. ``httpd.service`` is its state.

    Refuses when it would listen beyond this machine without a login, unless
    ``allow_no_auth`` says that was deliberate. The sorter moves files, and a
    NAS is exactly where forgetting to set a password would be expensive — so
    the guard catches the accident, not the informed choice.
    """
    if credentials is None and not is_loopback(host) and not allow_no_auth:
        raise ValueError(
            f"refusing to listen on {host} without a login — anyone who could reach "
            f"this port would be able to move your files.\n"
            f"Set a password with:  python3 -m video_sorter passwd\n"
            f"or bind to 127.0.0.1, or pass --no-auth if you really mean it."
        )

    context = None
    if tls_cert or tls_key:
        if not (tls_cert and tls_key):
            raise ValueError("--tls-cert and --tls-key must be given together")
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        context.load_cert_chain(certfile=str(tls_cert), keyfile=str(tls_key))

    service = SorterService(
        Path(root),
        Path(start_path) if start_path else None,
        use_cache,
        credentials=credentials,
        cache_path=Path(cache_path) if cache_path else None,
        skip_directories=skip_directories,
        secure_cookies=context is not None,
    )

    handler = type("BoundSorterHandler", (SorterHandler,), {"service": service})
    httpd = SorterHTTPServer((host, port), handler)
    httpd.service = service
    httpd.uses_tls = context is not None
    if context is not None:
        httpd.socket = context.wrap_socket(
            httpd.socket, server_side=True,
            # Deferred to SorterHandler.setup(); see the note there.
            do_handshake_on_connect=False,
        )
    return httpd


def journal_dir_problem() -> str | None:
    """Why undo journals cannot be written, or None when they can.

    Checked at startup so a mis-owned config volume is reported before the
    first sort is attempted, not as a failure in the middle of one.
    """
    try:
        JOURNAL_DIR.mkdir(parents=True, exist_ok=True)
        probe_file = JOURNAL_DIR / f".write-test-{secrets.token_hex(4)}"
        probe_file.write_text("")
        probe_file.unlink()
    except OSError as exc:
        return str(exc)
    return None


def serve(
    root: Path | str,
    *,
    host: str = "127.0.0.1",
    port: int = DEFAULT_PORT,
    open_browser: bool = True,
    **options,
) -> None:
    """Run the UI server until interrupted. Options are :func:`build_server`'s."""
    httpd = build_server(root, host=host, port=port, **options)
    service = httpd.service

    scheme = "https" if httpd.uses_tls else "http"
    shown_host = "127.0.0.1" if host in ("0.0.0.0", "::") else host
    url = f"{scheme}://{shown_host}:{port}/"

    print("  \u2726 Stellar Sorter")
    print(f"    {url}")
    print(f"    root: {service.root}")
    if not ffprobe_path():
        print("    note: ffprobe not found \u2014 duration/resolution/codec unavailable")
    if service.require_auth:
        print(f"    login: {service.credentials.username}")
    problem = journal_dir_problem()
    if problem:
        print(f"    WARNING: cannot write undo journals to {JOURNAL_DIR}")
        print(f"             ({problem})")
        print("             Sorting is refused until this is fixed, since it could not be undone.")
    if not is_loopback(host):
        if not httpd.uses_tls:
            print(f"    WARNING: serving plain HTTP on {host}.")
            print("             Passwords and traffic cross the network unencrypted.")
        if not service.require_auth:
            print(f"    DANGER: no login, listening on {host}.")
            print("            Anyone who can reach this port can move files under the root.")
    print("    Ctrl-C to stop\n")

    if open_browser:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n  \u2726 shutting down")
    finally:
        httpd.server_close()
