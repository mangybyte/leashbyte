"""Chrome lifecycle, marked observations, request controls, and CDP grants."""

import asyncio
import base64
import fcntl
import hashlib
import hmac
import html
import importlib
import logging
import os
import re
import secrets
import signal
import time
import uuid
from collections.abc import Awaitable
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import quote, quote_plus, urlsplit

import httpx
import websockets
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import load_pem_private_key
from playwright.async_api import BrowserContext, ElementHandle, Page, Route, async_playwright
from playwright.async_api import Error as PlaywrightError
from playwright.async_api import Request as PlaywrightRequest

from .config import Settings
from .errors import LeashByteError
from .fetch import Fetcher, HostThrottle
from .models import BrowserActionRequest
from .proxy import GuardedProxy
from .url_guard import URLGuard, run_origin
from .vault import https_page_origin, placeholder_parts

logger = logging.getLogger("leashbyte.browser")

USER_AGENT = "LeashByte/0.1 (+https://leashbyte.com)"
# The model sees at most this much visible page text per observation. The read takes
# up to the scan limit, so redaction runs on more text than the model gets.
PAGE_TEXT_LIMIT = 4_000
PAGE_TEXT_SCAN_LIMIT = 100_000
NODE_NAME_LIMIT = 300
NODE_NAME_SCAN_LIMIT = 2_000
TITLE_LIMIT = 300
TITLE_SCAN_LIMIT = 2_000
# The input types the HTML standard defines. An unknown type reads as text, as the
# browser's own type property does.
INPUT_TYPES = frozenset(
    {
        "button",
        "checkbox",
        "color",
        "date",
        "datetime-local",
        "email",
        "file",
        "hidden",
        "image",
        "month",
        "number",
        "password",
        "radio",
        "range",
        "reset",
        "search",
        "submit",
        "tel",
        "text",
        "time",
        "url",
        "week",
    }
)
# The role a node gets when the page sets no role attribute of its own.
NODE_TAG_ROLES = {
    "a": "link",
    "button": "button",
    "input": "textbox",
    "select": "combobox",
    "textarea": "textbox",
}
# A page can keep its main thread busy forever, and Playwright has no time limit of its own
# for most reads. One read gets PAGE_READ_SECONDS. A whole snapshot makes hundreds of reads,
# so it has a limit too. A page that goes over either limit loses its browser.
PAGE_READ_SECONDS = 10
SNAPSHOT_SECONDS = 20
# Chrome gets this long to close by itself before we kill it.
BROWSER_CLOSE_SECONDS = 5
BROWSER_KILL_SECONDS = 5


class ProfileLease:
    """An advisory lock that works across browser-pool processes."""

    def __init__(self, root: Path, profile: str) -> None:
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.path = root / f"{profile}.lock"
        self.handle = self.path.open("a+b")
        os.chmod(self.path, 0o600)
        try:
            fcntl.flock(self.handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            self.handle.close()
            raise LeashByteError(
                409, "profile_in_use", "The profile is in another live session."
            ) from error

    def release(self) -> None:
        if self.handle.closed:
            return
        fcntl.flock(self.handle.fileno(), fcntl.LOCK_UN)
        self.handle.close()


def chrome_processes(profile_dir: Path) -> list[int]:
    """Find the Chrome processes that use a profile directory."""
    argument = f"--user-data-dir={profile_dir}".encode()
    found = []
    for entry in Path("/proc").glob("[0-9]*"):
        try:
            if argument in (entry / "cmdline").read_bytes().split(b"\0"):
                found.append(int(entry.name))
        except OSError:
            continue
    return found


async def kill_chrome(profile_dir: Path) -> None:
    """Kill what is left of a browser and wait until it is gone."""
    deadline = time.monotonic() + BROWSER_KILL_SECONDS
    while processes := chrome_processes(profile_dir):
        if time.monotonic() > deadline:
            logger.error("Chrome did not stop after a kill processes=%d", len(processes))
            return
        for pid in processes:
            with suppress(ProcessLookupError, PermissionError):
                # Playwright starts Chrome as a group leader, so this takes the renderers too.
                if os.getpgid(pid) == pid:
                    os.killpg(pid, signal.SIGKILL)
                else:
                    os.kill(pid, signal.SIGKILL)
        await asyncio.sleep(0.05)


class CDPGrantStore:
    """One-time, short-lived CDP credentials stored as hashes."""

    def __init__(self, ttl_seconds: int) -> None:
        self.ttl_seconds = ttl_seconds
        self.grants: dict[tuple[str, str], float] = {}

    def issue(self, session_id: str) -> tuple[str, int]:
        now = time.time()
        self.grants = {key: expiry for key, expiry in self.grants.items() if expiry > now}
        token = secrets.token_urlsafe(32)
        digest = hashlib.sha256(token.encode("ascii")).hexdigest()
        self.grants[(session_id, digest)] = now + self.ttl_seconds
        return token, self.ttl_seconds

    def consume(self, session_id: str, token: str, now: float | None = None) -> bool:
        now = time.time() if now is None else now
        try:
            digest = hashlib.sha256(token.encode("ascii")).hexdigest()
        except UnicodeEncodeError:
            return False
        expires = self.grants.get((session_id, digest))
        if expires is None or expires <= now:
            return False
        del self.grants[(session_id, digest)]
        return True


class WebBotAuthSigner:
    """Optional HTTP message signatures for the identified bot."""

    def __init__(self, settings: Settings) -> None:
        self.key = None
        self.key_id = settings.web_bot_auth_key_id
        self.agent_url = settings.web_bot_auth_agent_url
        if settings.web_bot_auth_key_file is None:
            return
        if re.fullmatch(r"[A-Za-z0-9._-]{1,128}", self.key_id) is None:
            raise RuntimeError("LEASHBYTE_WEB_BOT_AUTH_KEY_ID is not valid.")
        key = load_pem_private_key(settings.web_bot_auth_key_file.read_bytes(), password=None)
        if not isinstance(key, Ed25519PrivateKey):
            raise RuntimeError("The Web Bot Auth key must be an Ed25519 private key.")
        self.key = key

    @property
    def enabled(self) -> bool:
        return self.key is not None

    def headers(self, method: str, url: str) -> dict[str, str]:
        if self.key is None:
            return {}
        parts = urlsplit(url)
        authority = parts.netloc
        created = int(time.time())
        parameters = (
            '("@method" "@authority" "@target-uri")'
            f';created={created};expires={created + 300};keyid="{self.key_id}";tag="web-bot-auth"'
        )
        covered = (
            f'"@method": {method}\n"@authority": {authority}\n"@target-uri": {url}\n'
            f'"@signature-params": {parameters}'
        )
        signature = self.key.sign(covered.encode("utf-8"))
        return {
            "Signature-Agent": f'"{self.agent_url}"',
            "Signature-Input": f"sig1={parameters}",
            "Signature": f"sig1=:{base64.b64encode(signature).decode('ascii')}:",
        }


@dataclass
class Session:
    id: str
    profile: str
    context: BrowserContext
    lease: ProfileLease
    expires_at: float
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    latest_snapshot: str = ""
    page: Page | None = None
    marks: dict[int, ElementHandle] = field(default_factory=dict)
    redactions: list[str] = field(default_factory=list)
    cdp_issued: bool = False
    closed: bool = False
    closing: asyncio.Task | None = None
    navigations: set[PlaywrightRequest] = field(default_factory=set)
    # The origins this session's client allows for a main-page navigation. Empty means
    # no limit. Images, scripts and other subresources are not held to this list.
    allowed_origins: frozenset[str] = frozenset()
    # The origin of the last main-page navigation the session refused, kept until the
    # next snapshot reports it.
    refused_origin: str | None = None


class BrowserPool:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.guard = URLGuard(settings.allowlist())
        self.proxy = GuardedProxy(self.guard, settings.fetch_connect_timeout_seconds)
        self.fetcher = Fetcher(settings)
        self.throttle = HostThrottle(settings.fetch_min_host_interval_seconds)
        self.sessions: dict[str, Session] = {}
        self.opening: set[str] = set()
        self.playwright = None
        self.grants = CDPGrantStore(settings.cdp_grant_seconds)
        self.signer = WebBotAuthSigner(settings)
        self.plugins = []
        if settings.browser_plugins_enabled:
            for name in settings.browser_plugin_modules.split(","):
                if name.strip():
                    self.plugins.append(importlib.import_module(name.strip()))

    async def start(self) -> None:
        await self.proxy.start()
        self.playwright = await async_playwright().start()

    async def stop(self) -> None:
        sessions = list(self.sessions.values())
        await asyncio.gather(*(self.end(session) for session in sessions), return_exceptions=True)
        if self.playwright is not None:
            await self.playwright.stop()
        await self.proxy.stop()

    async def reap(self) -> None:
        now = time.time()
        for session in list(self.sessions.values()):
            if session.expires_at <= now:
                # Not awaited: one browser that is slow to stop must not delay the others.
                self.end(session)

    async def create(
        self,
        profile: str,
        start_url: str | None,
        proxy: str | None,
        lease_seconds: int | None,
        allowed_origins: list[str] | None = None,
    ) -> dict:
        origins = frozenset(run_origin(item) for item in allowed_origins or ())
        # There is no await between these checks and the reservation, so two calls can't both
        # take the last place. Other clients don't wait while this browser opens its page.
        if len(self.sessions) + len(self.opening) >= self.settings.browser_max_sessions:
            raise LeashByteError(429, "browser_capacity", "The browser pool is full.")
        if profile in self.opening or any(
            session.profile == profile for session in self.sessions.values()
        ):
            raise LeashByteError(409, "profile_in_use", "The profile is in another live session.")
        if proxy is not None:
            raise LeashByteError(
                422,
                "proxy_not_supported",
                "Custom proxies are not supported. The browser uses its own guarded proxy.",
            )
        lease = ProfileLease(self.settings.browser_profile_root, profile)
        self.opening.add(profile)
        try:
            session = await self.launch(profile, lease, lease_seconds, origins)
        except BaseException:
            try:
                await kill_chrome(self.settings.browser_profile_root / profile)
                # A cancelled launch can leave a Chrome that finishes starting after the
                # sweep above found nothing yet. Sweep once more after a short wait.
                await asyncio.sleep(0.25)
                await kill_chrome(self.settings.browser_profile_root / profile)
            finally:
                # A second cancellation can land in the wait above. The lease must go.
                lease.release()
            raise
        finally:
            self.opening.discard(profile)
        try:
            await session.context.route(
                "**/*", lambda route, request: self.intercept(session, route, request)
            )
            if start_url:
                await self.navigate(session, start_url)
            await self.snapshot(session)
            return self.describe(session)
        except BaseException:
            await self.close(session.id, missing_ok=True)
            raise

    async def launch(
        self,
        profile: str,
        lease: ProfileLease,
        lease_seconds: int | None,
        allowed_origins: frozenset[str] = frozenset(),
    ) -> Session:
        duration = min(
            lease_seconds or self.settings.browser_lease_seconds,
            self.settings.browser_lease_seconds,
        )
        args = [
            "--remote-debugging-address=127.0.0.1",
            "--remote-debugging-port=0",
            "--disable-background-networking",
            "--disable-component-update",
            "--disable-dev-shm-usage",
            "--disable-quic",
            "--disable-sync",
            "--force-webrtc-ip-handling-policy=disable_non_proxied_udp",
            "--host-resolver-rules=MAP * ~NOTFOUND , EXCLUDE 127.0.0.1",
            "--metrics-recording-only",
            "--no-default-browser-check",
            "--no-first-run",
            "--proxy-bypass-list=<-loopback>",
        ]
        spkis = [
            item.strip()
            for item in self.settings.browser_tls_spki_allowlist.split(",")
            if item.strip()
        ]
        if spkis:
            args.append(f"--ignore-certificate-errors-spki-list={','.join(spkis)}")
        proxy_settings = {"server": f"http://127.0.0.1:{self.proxy.port}"}
        context = await self.playwright.chromium.launch_persistent_context(
            user_data_dir=str(self.settings.browser_profile_root / profile),
            channel="chrome",
            headless=True,
            chromium_sandbox=False,
            accept_downloads=False,
            proxy=proxy_settings,
            args=args,
            user_agent=USER_AGENT,
            service_workers="block",
            env={
                "HOME": "/tmp",  # noqa: S108 - private container tmpfs
                "LANG": "C.UTF-8",
                "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
                "TMPDIR": "/tmp",  # noqa: S108 - private container tmpfs
                "TZ": "UTC",
            },
        )
        session = Session(
            id=uuid.uuid4().hex,
            profile=profile,
            context=context,
            lease=lease,
            expires_at=time.time() + duration,
            allowed_origins=allowed_origins,
        )
        self.sessions[session.id] = session

        def release_closed_context() -> None:
            if not session.closed:
                session.closed = True
                session.lease.release()
                self.sessions.pop(session.id, None)

        def navigation_started(request: PlaywrightRequest) -> None:
            # Only the main page counts. A frame must not be able to look like a slow site.
            with suppress(PlaywrightError):
                if request.is_navigation_request() and request.frame.parent_frame is None:
                    session.navigations.add(request)

        def page_closed(page: Page) -> None:
            # A popup that closes before its server answers leaves its navigation in the
            # set: no response and no requestfailed ever arrives for it. Every later
            # snapshot would then wait for that entry until its deadline.
            for request in list(session.navigations):
                if request.frame is page.main_frame:
                    session.navigations.discard(request)

        def hook_page(page: Page) -> None:
            page.on("close", page_closed)

        context.on("close", release_closed_context)
        context.on("request", navigation_started)
        context.on("response", lambda response: session.navigations.discard(response.request))
        context.on("requestfailed", lambda request: session.navigations.discard(request))
        context.on("page", hook_page)
        for page in context.pages:
            hook_page(page)
        return session

    @staticmethod
    def redaction_variants(secret: str) -> set[str]:
        encoded = quote(secret, safe="")
        form_encoded = quote_plus(secret, safe="")
        lower_escapes = re.sub(r"%[0-9A-F]{2}", lambda match: match.group().lower(), encoded)
        return {
            secret,
            # innerText and our own whitespace collapse can turn a tab, a no-break space
            # or a run of spaces in a secret into one space.
            " ".join(secret.split()),
            html.escape(secret),
            html.escape(secret, quote=False),
            encoded,
            form_encoded,
            lower_escapes,
            encoded.lower(),
        }

    @staticmethod
    def redact(session: Session, value: str) -> str:
        for secret in session.redactions:
            for variant in BrowserPool.redaction_variants(secret):
                if variant:
                    value = re.sub(re.escape(variant), "[redacted]", value, flags=re.IGNORECASE)
        return value

    @staticmethod
    def bounded_redact(
        session: Session, value: object, scan_cut: bool, limit: int, scan_limit: int
    ) -> tuple[str, bool]:
        """Redact page text, then cut it to the limit.

        A read can return more than the scan limit, and we cut it here. A secret that
        crosses that cut is only partly there, so redaction cannot match it. In that
        case we drop a tail as long as the longest secret form before the final cut.
        """
        if not isinstance(value, str):
            return "", False
        # Do not trust the read to have applied the scan limit.
        if len(value) > scan_limit:
            value, scan_cut = value[:scan_limit], True
        value = value.encode("utf-16", "surrogatepass").decode("utf-16", "replace")
        # Redact before collapsing whitespace, so a secret with a tab or a double space
        # still matches its stored form.
        redacted = BrowserPool.redact(session, value)
        if scan_cut:
            margin = max(
                (
                    len(variant)
                    for secret in session.redactions
                    for variant in BrowserPool.redaction_variants(secret)
                ),
                default=0,
            )
            redacted = redacted[: max(0, len(redacted) - margin)]
        redacted = re.sub(r"[ \t\f\v\u00a0]+", " ", redacted)
        redacted = re.sub(r" *\n *", "\n", redacted)
        redacted = re.sub(r"\n{3,}", "\n\n", redacted).strip()
        # Collapsing can rebuild a secret that the page showed with other whitespace.
        redacted = BrowserPool.redact(session, redacted)
        return redacted[:limit], scan_cut or len(redacted) > limit

    def describe(self, session: Session) -> dict:
        page = session.context.pages[0] if session.context.pages else None
        return {
            "id": session.id,
            "profile": session.profile,
            "state": "closed" if session.closed else "active",
            "current_url": self.redact(session, page.url) if page else "about:blank",
            "expires_at": datetime.fromtimestamp(session.expires_at, UTC).isoformat(),
            "capabilities": ["snapshot", "actions", "screenshot", "cdp"],
        }

    def get(self, session_id: str) -> Session:
        session = self.sessions.get(session_id)
        if session is None or session.closed:
            raise LeashByteError(404, "session_not_found", "The browser session was not found.")
        if session.expires_at <= time.time():
            raise LeashByteError(410, "session_expired", "The browser session lease expired.")
        return session

    async def close(self, session_id: str, missing_ok: bool = False) -> None:
        session = self.sessions.get(session_id)
        if session is None:
            if missing_ok:
                return
            raise LeashByteError(404, "session_not_found", "The browser session was not found.")
        await asyncio.shield(self.end(session))

    def end(self, session: Session) -> asyncio.Task:
        """Start to close a session. Every caller gets the same task.

        This doesn't take the session lock. A stuck action can hold that lock, and closing the
        browser is what ends the action.
        """
        if session.closing is None:
            session.closed = True
            session.closing = asyncio.create_task(self.stop_browser(session))
        return session.closing

    async def stop_browser(self, session: Session) -> None:
        try:
            async with asyncio.timeout(BROWSER_CLOSE_SECONDS):
                await session.context.close()
        except (TimeoutError, PlaywrightError) as error:
            logger.warning("Chrome did not close by itself type=%s", type(error).__name__)
        finally:
            await kill_chrome(self.settings.browser_profile_root / session.profile)
            session.lease.release()
            self.sessions.pop(session.id, None)

    @asynccontextmanager
    async def page_limit(self, session: Session, seconds: float | None):
        """Bound work that needs an answer from the page, and close the browser if it's late."""
        try:
            async with asyncio.timeout(seconds):
                yield
        except TimeoutError as error:
            await self.close(session.id, missing_ok=True)
            raise LeashByteError(
                504,
                "page_unresponsive",
                "The page stopped responding, so the browser session was closed.",
            ) from error
        except (PlaywrightError, IndexError) as error:
            # A closed context has no pages, so a lookup can fail before Playwright does.
            if not session.closed:
                raise
            if session.expires_at <= time.time():
                raise LeashByteError(
                    410, "session_expired", "The browser session lease expired."
                ) from error
            raise LeashByteError(
                404, "session_not_found", "The browser session was closed."
            ) from error

    async def while_responsive(self, session: Session, page: Page, step: Awaitable):
        """Wait for a slow browser step for as long as the page can still run a script.

        The step has its own Playwright time limit. A button that never becomes clickable or a
        slow download runs into that one and keeps the session.
        """
        task = asyncio.ensure_future(step)
        # Nobody awaits the step after the page went over its limit, so read its error here.
        task.add_done_callback(lambda done: done.cancelled() or done.exception())
        try:
            async with self.page_limit(session, None):
                last_answer = time.monotonic()
                while not task.done():
                    try:
                        async with asyncio.timeout(1):
                            with suppress(PlaywrightError):
                                await page.evaluate("0")
                        last_answer = time.monotonic()
                    except TimeoutError:
                        # Chrome holds scripts back while a navigation waits for its server.
                        # That is a slow site, and not a page that hangs.
                        if session.navigations:
                            last_answer = time.monotonic()
                        elif time.monotonic() - last_answer >= PAGE_READ_SECONDS:
                            raise
                    await asyncio.wait({task}, timeout=0.25)
                return await task
        finally:
            task.cancel()

    async def await_navigations(self, session: Session) -> None:
        """Wait for the main-frame navigations the page started, up to the limit.

        A script can send the page to a slow server after the action is done. Reads get
        no answer until that server responds, so callers wait here, where the wait does
        not count as a hang.
        """
        deadline = time.monotonic() + self.settings.browser_navigation_timeout_seconds
        while session.navigations and not session.closed and time.monotonic() < deadline:  # noqa: ASYNC110
            await asyncio.sleep(0.05)

    @staticmethod
    def origin_refused(origin: str) -> LeashByteError:
        """The one error a refused origin gives, and it names the site."""
        return LeashByteError(
            403, "origin_not_allowed", f"{origin} is not on the list of allowed origins."
        )

    def page_outside_list(self, session: Session, url: str) -> str | None:
        """The origin a page is outside the list for, or None when the list allows it.

        A page that is not an HTTP or HTTPS page, such as about:blank or a Chrome
        error page, is neither on the list nor off it. An HTTP page whose origin
        cannot be read is refused, and named by its URL.
        """
        if not session.allowed_origins:
            return None
        if urlsplit(url).scheme.lower() not in {"http", "https"}:
            return None
        try:
            origin = run_origin(url)
        except LeashByteError:
            # A URL with a user name, for example. Name the host, not the address.
            return urlsplit(url).hostname or "The page's address"
        return None if origin in session.allowed_origins else origin

    async def refuse_landing(self, session: Session, origin: str) -> LeashByteError:
        """Report a page that left the list, and move the page off that site.

        Without the move, every later snapshot would raise the same error, so the
        client could never take a snapshot ID again and the session would be stuck.
        """
        session.refused_origin = None
        async with self.page_limit(session, PAGE_READ_SECONDS):
            # A browser that died between the action and the refusal can have
            # no pages left: the move then does nothing and the refusal stands.
            with suppress(PlaywrightError, IndexError):
                await session.context.pages[-1].goto("about:blank")
        return self.origin_refused(origin)

    async def snapshot(self, session: Session) -> dict:
        await self.await_navigations(session)
        try:
            async with self.page_limit(session, SNAPSHOT_SECONDS):
                observed = await self.read_page(session)
        except PlaywrightError:
            # A form click to a site off the list can destroy the page's
            # execution context while the read runs. The page read then fails
            # before the code checks the recorded refusal. Give the same
            # refusal a link click gets: name the refused site. An error with
            # no recorded refusal is raised again. Time limits and dead
            # browsers are usually turned into their own errors first, in
            # page_limit().
            refused = session.refused_origin
            if refused is None:
                raise
            raise await self.refuse_landing(session, refused)
        # A refusal the route recorded, and a page that a redirect left outside the
        # list. Chrome follows a redirect on its own, so the second is read here,
        # on the raw page URL, and not from the redacted text of the observation.
        refused = session.refused_origin
        if refused is None:
            refused = self.page_outside_list(session, session.page.url if session.page else "")
        if refused is not None:
            raise await self.refuse_landing(session, refused)
        return observed

    async def read_page(self, session: Session) -> dict:
        page = session.context.pages[-1]
        marks: dict[int, ElementHandle] = {}
        nodes = []
        async with self.page_limit(session, PAGE_READ_SECONDS):
            elements = await page.query_selector_all(
                "a[href],button,input,select,textarea,[role='button'],[role='link'],[tabindex]"
            )
        for element in elements[:200]:
            try:
                async with self.page_limit(session, PAGE_READ_SECONDS):
                    visible, enabled = await asyncio.gather(
                        element.is_visible(), element.is_enabled()
                    )
                    if not visible or not enabled:
                        continue
                    try:
                        inner = await element.inner_text()
                    except PlaywrightError:
                        # SVG and MathML nodes have no inner text: the read raises.
                        inner = ""
                    # These reads go through the Playwright protocol, so a page cannot
                    # rewrite them. The tag is the one main-world read, and it is
                    # bounded and redacted like the other fields below.
                    (
                        tag,
                        aria,
                        placeholder,
                        name_attr,
                        role_attr,
                        type_attr,
                    ) = await asyncio.gather(
                        element.evaluate("e => e.tagName.toLowerCase()"),
                        element.get_attribute("aria-label"),
                        element.get_attribute("placeholder"),
                        element.get_attribute("name"),
                        element.get_attribute("role"),
                        element.get_attribute("type"),
                    )
                    if not isinstance(tag, str):
                        # A page that rewrites tagName can return anything. The role
                        # lookup below needs a string, and the tag is output.
                        tag = ""
                    text = aria or inner or placeholder or name_attr or ""
                    role = role_attr or NODE_TAG_ROLES.get(tag, tag)
                    if tag == "input":
                        declared = (type_attr or "").lower()
                        input_type = declared if declared in INPUT_TYPES else "text"
                    else:
                        input_type = None
                name, _ = self.bounded_redact(
                    session, text, False, NODE_NAME_LIMIT, NODE_NAME_SCAN_LIMIT
                )
                role, _ = self.bounded_redact(
                    session, role, False, NODE_NAME_LIMIT, NODE_NAME_SCAN_LIMIT
                )
                tag, _ = self.bounded_redact(
                    session, tag, False, NODE_NAME_LIMIT, NODE_NAME_SCAN_LIMIT
                )
                mark = len(marks) + 1
                marks[mark] = element
                nodes.append(
                    {
                        "mark": mark,
                        "tag": tag,
                        "role": role,
                        "input_type": input_type,
                        "name": name,
                    }
                )
            except PlaywrightError:
                continue
        raw_text = ""
        try:
            async with self.page_limit(session, PAGE_READ_SECONDS):
                # .first: a page that adds a second body must not make the read strict.
                body = page.locator("body").first
                if await body.count():
                    # inner_text() runs in the utility world: the page cannot rewrite
                    # what it returns, and a stalled page hits the read limit. The
                    # read keeps its own, shorter timeout: a body removed between the
                    # count and the read must give empty text, not close the session.
                    raw_text = await body.inner_text(timeout=int(PAGE_READ_SECONDS * 900))
        except PlaywrightError:
            raw_text = ""
        text, text_truncated = self.bounded_redact(
            session, raw_text, False, PAGE_TEXT_LIMIT, PAGE_TEXT_SCAN_LIMIT
        )
        async with self.page_limit(session, PAGE_READ_SECONDS):
            title = await page.title()
        title_text, _ = self.bounded_redact(session, title, False, TITLE_LIMIT, TITLE_SCAN_LIMIT)
        session.page = page
        session.marks = marks
        session.latest_snapshot = uuid.uuid4().hex
        return {
            "session_id": session.id,
            "snapshot_id": session.latest_snapshot,
            "url": self.redact(session, page.url),
            "title": title_text,
            "nodes": nodes,
            "text": text,
            "text_truncated": text_truncated,
        }

    async def intercept(self, session: Session, route: Route, request: PlaywrightRequest) -> None:
        url = request.url
        if url.startswith(("about:", "data:", "blob:", "chrome:")):
            await route.continue_()
            return
        try:
            target = await self.guard.resolve(url)
            if request.is_navigation_request():
                if session.allowed_origins and self.is_main_page(request):
                    origin = run_origin(target.url)
                    if origin not in session.allowed_origins:
                        # Stop the navigation before the request goes out, so a site the
                        # client did not allow gets nothing from this page. The check is
                        # for the main page only: images, scripts and frames are not
                        # limited. Chrome follows a redirect on its own, so a page that
                        # lands outside the list is read back in snapshot() and navigate().
                        session.refused_origin = origin
                        await route.abort("blockedbyclient")
                        return
                if self.settings.respect_robots:
                    await self.fetcher.check_robots(
                        target.url,
                        self.settings.browser_navigation_timeout_seconds,
                        512_000,
                    )
                await self.throttle.wait(target.host)
            headers = {
                **await request.all_headers(),
                **self.signer.headers(request.method, target.url),
            }
            for plugin in self.plugins:
                hook = getattr(plugin, "before_request", None)
                if hook is not None:
                    headers = hook(headers=headers, url=target.url, method=request.method)
            await route.continue_(headers=headers)
        except Exception as error:
            logger.error("A request was blocked type=%s", type(error).__name__)
            await route.abort("blockedbyclient")

    @staticmethod
    def is_main_page(request: PlaywrightRequest) -> bool:
        """Whether a navigation request belongs to the page's own frame.

        A tab that is not open yet has no frame of its own. Read it as the main page,
        so a link that opens a new tab is held to the list too.
        """
        try:
            return request.frame.parent_frame is None
        except PlaywrightError:
            return True

    async def navigate(self, session: Session, raw_url: str) -> None:
        target = await self.guard.resolve(raw_url)
        origin = run_origin(target.url)
        if session.allowed_origins and origin not in session.allowed_origins:
            raise self.origin_refused(origin)
        if self.settings.respect_robots:
            await self.fetcher.check_robots(
                target.url,
                self.settings.browser_navigation_timeout_seconds,
                512_000,
            )
        try:
            async with self.page_limit(session, None):
                page = session.context.pages[-1]
            response = await self.while_responsive(
                session,
                page,
                page.goto(
                    target.url,
                    wait_until="domcontentloaded",
                    timeout=self.settings.browser_navigation_timeout_seconds * 1000,
                ),
            )
            # Read the list back before the status of the answer: a redirect that
            # lands outside the list is a refusal of the list, not a failed page.
            landed = response.url if response is not None else page.url
            outside = self.page_outside_list(session, landed)
            if outside is not None:
                raise await self.refuse_landing(session, outside)
            if response is not None and response.status >= 400:
                raise LeashByteError(
                    502, "navigation_failed", f"The destination returned HTTP {response.status}."
                )
        except PlaywrightError as error:
            refused = session.refused_origin
            if refused is not None:
                # The route stopped a navigation in this one. Report it with its site.
                session.refused_origin = None
                raise self.origin_refused(refused) from error
            raise LeashByteError(
                403, "browser_request_denied", "The browser could not open this destination."
            ) from error

    async def act(self, session: Session, body: BrowserActionRequest) -> dict:
        async with session.lock:
            if body.snapshot_id != session.latest_snapshot:
                raise LeashByteError(
                    409, "stale_snapshot", "Take a new snapshot before the next action."
                )
            if body.action == "navigate":
                if not body.url:
                    raise LeashByteError(422, "invalid_action", "Navigation needs a URL.")
                await self.navigate(session, body.url)
            elif body.action == "scroll":
                async with self.page_limit(session, PAGE_READ_SECONDS):
                    await session.context.pages[-1].mouse.wheel(body.x, body.y)
                await asyncio.sleep(0.1)
            else:
                if body.mark is None or body.mark not in session.marks:
                    raise LeashByteError(
                        422, "invalid_mark", "The action needs a mark from the current snapshot."
                    )
                element = session.marks[body.mark]
                # The page the marks came from. A click can have opened another one since.
                page = session.page
                try:
                    if body.action == "click":
                        await self.while_responsive(session, page, element.click())
                    elif body.action == "type":
                        if body.text is None or "{{credential:" in body.text:
                            raise LeashByteError(
                                422,
                                "invalid_action",
                                "Use public text or a credential placeholder action.",
                            )
                        await self.while_responsive(session, page, element.type(body.text))
                    elif body.action == "select":
                        if not body.values:
                            raise LeashByteError(
                                422, "invalid_action", "Select needs at least one option value."
                            )
                        await self.while_responsive(
                            session, page, element.select_option(body.values)
                        )
                    elif body.action == "fill_secret":
                        if body.placeholder is None:
                            raise LeashByteError(
                                422, "invalid_action", "Secret fill needs a credential placeholder."
                            )
                        await self.while_responsive(
                            session, page, self.fill_secret(session, element, body.placeholder)
                        )
                except PlaywrightError as error:
                    refused = session.refused_origin
                    if refused is not None:
                        # A refused site is recorded, from this action or
                        # from a navigation before it, and the element then
                        # failed. Report the refusal with its site, as
                        # navigate() does.
                        session.refused_origin = None
                        raise self.origin_refused(refused) from error
                    raise LeashByteError(
                        409, "action_failed", "The marked element did not accept the action."
                    ) from error
            return await self.snapshot(session)

    async def fill_secret(self, session: Session, element: ElementHandle, placeholder: str) -> None:
        if session.cdp_issued:
            raise LeashByteError(
                409,
                "cdp_fill_conflict",
                "Use a different session for CDP or credential fills.",
            )
        alias, field_name = placeholder_parts(placeholder)
        # A navigation that is still pending blocks every read below, so wait for it
        # first instead of losing the session to the read limit.
        await self.await_navigations(session)
        async with self.page_limit(session, PAGE_READ_SECONDS):
            frame = await element.owner_frame()
        if frame is None or frame.parent_frame is not None:
            raise LeashByteError(
                422, "invalid_secret_target", "Fill credentials only in a main-page input."
            )
        page_url = frame.url
        origin = https_page_origin(page_url)

        async def check_target() -> None:
            # A navigation that is still pending blocks the page read below, so wait
            # for it here instead of losing the session to the read limit.
            await self.await_navigations(session)
            async with self.page_limit(session, PAGE_READ_SECONDS):
                target = await element.evaluate(
                    """element => ({
                      tag: element.tagName.toLowerCase(),
                      type: element.type || '',
                      form_action: element.form ? element.form.action : ''
                    })"""
                )
            allowed = {"password"} if field_name == "password" else {"text", "email", "tel"}
            if target["tag"] != "input" or target["type"] not in allowed:
                raise LeashByteError(
                    422,
                    "invalid_secret_target",
                    "The credential field does not match the marked input.",
                )
            if target["form_action"] and https_page_origin(target["form_action"]) != origin:
                raise LeashByteError(
                    422,
                    "invalid_secret_target",
                    "The credential form must submit to the current origin.",
                )

        await check_target()
        try:
            async with httpx.AsyncClient(trust_env=False, timeout=5) as client:
                response = await client.post(
                    f"{self.settings.vault_base_url}/internal/resolve",
                    headers={"X-Vault-Resolve-Key": self.settings.require_vault_resolve_key()},
                    json={"alias": alias, "field": field_name, "origin": origin},
                )
        except httpx.HTTPError as error:
            raise LeashByteError(502, "vault_unavailable", "The vault did not answer.") from error
        if response.status_code >= 400:
            try:
                code = response.json()["error"]["code"]
            except (ValueError, KeyError, TypeError):
                code = "vault_request_failed"
            if code == "origin_not_allowed":
                raise LeashByteError(403, code, "This origin cannot use the credential.")
            if code == "credential_not_found":
                raise LeashByteError(404, code, "The credential was not found.")
            raise LeashByteError(
                502, "vault_request_failed", "The vault did not complete the fill."
            )
        secret = response.json().get("value")
        if not isinstance(secret, str):
            raise LeashByteError(
                502, "vault_request_failed", "The vault returned an invalid value."
            )
        if session.cdp_issued:
            raise LeashByteError(
                409,
                "cdp_fill_conflict",
                "Use a different session for CDP or credential fills.",
            )
        if frame.url != page_url or https_page_origin(frame.url) != origin:
            raise LeashByteError(
                409, "origin_changed", "The page origin changed before the credential fill."
            )
        await check_target()
        if secret not in session.redactions:
            session.redactions.append(secret)
            session.redactions = session.redactions[-20:]
        await element.fill(secret)
        secret = ""

    async def screenshot(self, session: Session) -> bytes:
        async with session.lock:
            if session.redactions:
                raise LeashByteError(
                    409,
                    "screenshot_redaction_active",
                    "Screenshots are disabled after a credential fill in this session.",
                )
            async with self.page_limit(session, None):
                page = session.context.pages[-1]
            return await self.while_responsive(
                session, page, page.screenshot(type="png", full_page=False)
            )

    async def cdp_grant(self, session: Session, supplied_key: str | None) -> dict:
        async with session.lock:
            if session.redactions:
                raise LeashByteError(
                    409,
                    "cdp_fill_conflict",
                    "Use a different session for CDP or credential fills.",
                )
            expected = self.settings.require_cdp_key().encode("utf-8")
            if supplied_key is None or not hmac.compare_digest(
                supplied_key.encode("utf-8"), expected
            ):
                raise LeashByteError(
                    403, "cdp_capability_required", "Provide the separate CDP capability key."
                )
            token, expires = self.grants.issue(session.id)
            session.cdp_issued = True
            return {
                "session_id": session.id,
                "token": token,
                "expires_in": expires,
                "path": f"/v1/browser/sessions/{session.id}/cdp/connect",
            }

    async def debugger_url(self, session: Session) -> str:
        port_file = self.settings.browser_profile_root / session.profile / "DevToolsActivePort"
        try:
            port = int(port_file.read_text(encoding="ascii").splitlines()[0])
        except (OSError, ValueError, IndexError) as error:
            raise LeashByteError(
                503, "cdp_unavailable", "Chrome debugging is not available."
            ) from error
        try:
            async with httpx.AsyncClient(trust_env=False, timeout=5) as client:
                response = await client.get(f"http://127.0.0.1:{port}/json/list")
                response.raise_for_status()
                targets = response.json()
            page_url = session.context.pages[-1].url
            matches = [
                item
                for item in targets
                if item.get("type") == "page" and item.get("url") == page_url
            ]
            if len(matches) != 1:
                raise ValueError
            url = matches[0]["webSocketDebuggerUrl"]
            if not urlsplit(url).path.startswith("/devtools/page/"):
                raise ValueError
        except (httpx.HTTPError, ValueError, KeyError, TypeError, IndexError) as error:
            # A session that closes at this moment has no pages left to match.
            raise LeashByteError(
                503, "cdp_unavailable", "Chrome page debugging is not available."
            ) from error
        return url

    async def open_cdp(self, session_id: str, token: str):
        session = self.get(session_id)
        if not self.grants.consume(session_id, token):
            raise LeashByteError(
                403, "invalid_cdp_grant", "The CDP grant is invalid, used, or expired."
            )
        url = await self.debugger_url(session)
        return await websockets.connect(url, max_size=32 * 1024 * 1024)
