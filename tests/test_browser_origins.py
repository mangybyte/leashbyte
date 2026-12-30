"""A session's list of allowed origins stops a main-page navigation before it is sent.

These tests run Chrome.
"""

import asyncio
import base64
import shutil
from pathlib import Path

import pytest
from playwright.async_api import Error as PlaywrightError

from leashbyte.browser import BrowserPool
from leashbyte.config import Settings
from leashbyte.errors import LeashByteError
from leashbyte.models import BrowserActionRequest

pytestmark = pytest.mark.skipif(
    not Path("/opt/google/chrome/chrome").exists() and shutil.which("google-chrome") is None,
    reason="Google Chrome is not installed.",
)

# A real one-pixel GIF, so an image request is a real request and not an error page.
PIXEL = base64.b64decode("R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7")


class Site:
    """One local server that counts every request it answers."""

    def __init__(self) -> None:
        self.pages: dict[str, tuple[bytes, str]] = {}
        self.redirects: dict[str, str] = {}
        self.requests: list[str] = []
        self.origin = ""
        self.allowlist_entry = ""
        self._server = None

    async def start(self) -> "Site":
        async def answer(reader, writer):
            head = await reader.readuntil(b"\r\n\r\n")
            path = head.split()[1].decode("ascii")
            self.requests.append(path)
            location = self.redirects.get(path)
            if location:
                writer.write(
                    b"HTTP/1.1 302 Found\r\nLocation: %s\r\nConnection: close\r\n"
                    b"Content-Length: 0\r\n\r\n" % location.encode()
                )
            else:
                body, content_type = self.pages.get(path, (b"", "text/html"))
                writer.write(
                    b"HTTP/1.1 200 OK\r\nContent-Type: %s\r\nConnection: close\r\n"
                    b"Content-Length: %d\r\n\r\n%s" % (content_type.encode(), len(body), body)
                )
            await writer.drain()
            writer.close()

        self._server = await asyncio.start_server(answer, "127.0.0.1", 0)
        port = self._server.sockets[0].getsockname()[1]
        self.origin = f"http://127.0.0.1:{port}"
        self.allowlist_entry = f"127.0.0.1:{port}"
        return self

    async def stop(self) -> None:
        self._server.close()
        await self._server.wait_closed()


@pytest.fixture
async def home():
    site = await Site().start()
    yield site
    await site.stop()


@pytest.fixture
async def other():
    site = await Site().start()
    yield site
    await site.stop()


@pytest.fixture
async def pool(home, other, tmp_path):
    instance = BrowserPool(
        Settings(
            _env_file=None,
            respect_robots=False,
            fetch_min_host_interval_seconds=0,
            browser_max_sessions=2,
            browser_profile_root=tmp_path / "profiles",
            private_network_allowlist=f"{home.allowlist_entry},{other.allowlist_entry}",
        )
    )
    await instance.start()
    yield instance
    async with asyncio.timeout(20):
        await instance.stop()


def page(body: str) -> tuple[bytes, str]:
    return (f"<!doctype html><html><body>{body}</body></html>").encode("utf-8"), "text/html"


async def open_pool_session(
    instance: BrowserPool, profile: str, start_url: str, origins: list[str]
):
    created = await instance.create(profile, start_url, None, None, origins)
    return instance.sessions[created["id"]]


def mark_for(observed: dict, name: str) -> int:
    return next(node["mark"] for node in observed["nodes"] if node["name"] == name)


async def test_an_off_list_link_sends_nothing_to_its_server(pool, home, other) -> None:
    """The finding's check: the off-list server must see no request at all."""
    home.pages["/"] = page(
        "<title>home</title><p>Start page.</p>"
        '<a href="/next">On list</a>'
        f'<a href="{other.origin}/">Off list</a>'
    )
    other.pages["/"] = page("<title>other</title><p>The off-list page.</p>")
    session = await open_pool_session(pool, "offlist", f"{home.origin}/", [home.origin])
    observed = await pool.snapshot(session)
    with pytest.raises(LeashByteError) as caught:
        await pool.act(
            session,
            BrowserActionRequest(
                action="click",
                snapshot_id=observed["snapshot_id"],
                mark=mark_for(observed, "Off list"),
            ),
        )
    assert caught.value.code == "origin_not_allowed"
    assert other.origin in caught.value.message
    assert other.requests == []
    # The refusal is reported once. The next snapshot reads the page and does not raise.
    assert session.refused_origin is None
    assert (await pool.snapshot(session))["session_id"] == session.id


async def test_an_off_list_form_sends_nothing_to_its_server(pool, home, other) -> None:
    """A form button is held to the list too, and the refusal names the site.

    A form click to a site off the list can destroy the page's execution
    context while the read runs. The answer must still be the refusal, not a
    failed request, and the off-list server must see no request at all.
    """
    home.pages["/"] = page(
        "<title>home</title>"
        f'<form method=post action="{other.origin}/"><input name=q aria-label=q>'
        "<button>Go</button></form>"
    )
    other.pages["/"] = page("<title>other</title><p>The off-list page.</p>")
    session = await open_pool_session(pool, "offlistform", f"{home.origin}/", [home.origin])
    observed = await pool.snapshot(session)
    with pytest.raises(LeashByteError) as caught:
        await pool.act(
            session,
            BrowserActionRequest(
                action="click",
                snapshot_id=observed["snapshot_id"],
                mark=mark_for(observed, "Go"),
            ),
        )
    assert caught.value.code == "origin_not_allowed"
    assert caught.value.status_code == 403
    assert other.origin in caught.value.message
    assert other.requests == []
    # The refusal is reported once. The page moves off the refused site, so the
    # next snapshot works and the session is not stuck.
    assert session.refused_origin is None
    assert (await pool.snapshot(session))["session_id"] == session.id


async def test_a_failed_page_read_reports_the_recorded_refusal(pool, home, other) -> None:
    """The refusal branch of snapshot(), pinned without page timing.

    A real page read can finish before it meets a destroyed context. A stub
    read that raises makes the branch run every time. An error with no
    recorded refusal must stay an error.
    """
    home.pages["/"] = page("<title>home</title>")
    session = await open_pool_session(pool, "stubread", f"{home.origin}/", [home.origin])
    await pool.snapshot(session)

    async def fail_read(_session):
        raise PlaywrightError("Execution context was destroyed")

    real_read = pool.read_page
    pool.read_page = fail_read
    try:
        # No recorded refusal: the error stays an error.
        with pytest.raises(PlaywrightError):
            await pool.snapshot(session)
        # A recorded refusal: the refusal names the refused site.
        session.refused_origin = other.origin
        with pytest.raises(LeashByteError) as caught:
            await pool.snapshot(session)
    finally:
        pool.read_page = real_read
    assert caught.value.code == "origin_not_allowed"
    assert caught.value.status_code == 403
    assert other.origin in caught.value.message
    assert session.refused_origin is None


async def test_a_failed_click_after_a_recorded_refusal_names_the_site(pool, home, other) -> None:
    """A click that fails after the route recorded a refusal gives the refusal."""
    home.pages["/"] = page("<title>home</title>")
    session = await open_pool_session(pool, "stubclick", f"{home.origin}/", [home.origin])
    observed = await pool.snapshot(session)

    class FailingElement:
        async def click(self):
            raise PlaywrightError("The element went away")

    session.marks[1] = FailingElement()
    session.refused_origin = other.origin
    with pytest.raises(LeashByteError) as caught:
        await pool.act(
            session,
            BrowserActionRequest(action="click", snapshot_id=observed["snapshot_id"], mark=1),
        )
    assert caught.value.code == "origin_not_allowed"
    assert caught.value.status_code == 403
    assert other.origin in caught.value.message
    assert session.refused_origin is None


async def test_an_on_list_link_still_works(pool, home, other) -> None:
    home.pages["/"] = page(
        f'<title>home</title><a href="/next">On list</a><a href="{other.origin}/">Off list</a>'
    )
    home.pages["/next"] = page("<title>next</title><p>The on-list page.</p>")
    other.pages["/"] = page("<title>other</title><p>The off-list page.</p>")
    session = await open_pool_session(pool, "onlist", f"{home.origin}/", [home.origin])
    observed = await pool.snapshot(session)
    arrived = await pool.act(
        session,
        BrowserActionRequest(
            action="click",
            snapshot_id=observed["snapshot_id"],
            mark=mark_for(observed, "On list"),
        ),
    )
    assert arrived["title"] == "next"
    assert "/next" in home.requests


async def test_a_start_url_off_the_list_is_refused_before_the_page_opens(pool, home, other) -> None:
    other.pages["/"] = page("<title>other</title><p>The off-list page.</p>")
    with pytest.raises(LeashByteError) as caught:
        await pool.create("start", f"{other.origin}/", None, None, [home.origin])
    assert caught.value.code == "origin_not_allowed"
    assert other.origin in caught.value.message
    assert other.requests == []
    assert not pool.sessions


async def test_a_navigation_action_off_the_list_is_refused(pool, home, other) -> None:
    home.pages["/"] = page("<title>home</title>")
    other.pages["/"] = page("<title>other</title><p>The off-list page.</p>")
    session = await open_pool_session(pool, "action", f"{home.origin}/", [home.origin])
    observed = await pool.snapshot(session)
    with pytest.raises(LeashByteError) as caught:
        await pool.act(
            session,
            BrowserActionRequest(
                action="navigate",
                snapshot_id=observed["snapshot_id"],
                url=f"{other.origin}/",
            ),
        )
    assert caught.value.code == "origin_not_allowed"
    assert other.origin in caught.value.message
    assert other.requests == []


async def test_images_and_scripts_are_not_limited_by_the_list(pool, home, other) -> None:
    """The documented exception: only a main-page navigation is held to the list."""
    home.pages["/"] = page(
        f'<title>home</title><img src="{other.origin}/pixel">'
        f"<script>fetch('{other.origin}/script')</script>"
    )
    other.pages["/pixel"] = (PIXEL, "image/gif")
    other.pages["/script"] = page("")
    session = await open_pool_session(pool, "assets", f"{home.origin}/", [home.origin])
    observed = await pool.snapshot(session)
    assert observed["title"] == "home"
    assert "/pixel" in other.requests
    assert "/script" in other.requests


async def test_a_session_with_no_list_is_not_limited(pool, home, other) -> None:
    """An empty list keeps the old behaviour: every origin is allowed."""
    home.pages["/"] = page(f'<title>home</title><a href="{other.origin}/">Off list</a>')
    other.pages["/"] = page("<title>other</title><p>The off-list page.</p>")
    session = await open_pool_session(pool, "nolist", f"{home.origin}/", [])
    observed = await pool.snapshot(session)
    arrived = await pool.act(
        session,
        BrowserActionRequest(
            action="click",
            snapshot_id=observed["snapshot_id"],
            mark=mark_for(observed, "Off list"),
        ),
    )
    assert arrived["title"] == "other"
    assert other.requests


async def test_a_redirect_that_leaves_the_list_is_refused(pool, home, other) -> None:
    """Chrome follows a redirect, so the list is read back on the page it lands on."""
    home.pages["/"] = page("<title>home</title>")
    home.redirects["/out"] = f"{other.origin}/"
    other.pages["/"] = page("<title>other</title><p>The off-list page.</p>")
    with pytest.raises(LeashByteError) as caught:
        await pool.create("redirect", f"{home.origin}/out", None, None, [home.origin])
    assert caught.value.code == "origin_not_allowed"
    assert other.origin in caught.value.message
    assert not pool.sessions


async def test_an_on_list_redirect_chain_is_delivered(pool, home, other) -> None:
    """A chain that stays on the list is followed, and its last page is delivered."""
    home.pages["/final"] = page("<title>final</title><p>The end of the chain.</p>")
    home.redirects["/one"] = f"{home.origin}/two"
    home.redirects["/two"] = "/final"
    other.pages["/"] = page("<title>other</title>")
    session = await open_pool_session(pool, "chain", f"{home.origin}/one", [home.origin])
    observed = await pool.snapshot(session)
    assert observed["title"] == "final"
    assert observed["url"] == f"{home.origin}/final"
    assert "The end of the chain." in observed["text"]
    for path in ("/one", "/two", "/final"):
        assert home.requests.count(path) == 1
    assert other.requests == []


async def test_a_redirect_reached_by_a_click_is_refused(pool, home, other) -> None:
    """A click that a redirect carries off the list is refused, and the page moves off it."""
    home.pages["/"] = page('<title>home</title><a href="/away">Away</a>')
    home.redirects["/away"] = f"{other.origin}/"
    other.pages["/"] = page("<title>other</title><p>The off-list text.</p>")
    session = await open_pool_session(pool, "clickredirect", f"{home.origin}/", [home.origin])
    observed = await pool.snapshot(session)
    with pytest.raises(LeashByteError) as caught:
        await pool.act(
            session,
            BrowserActionRequest(
                action="click",
                snapshot_id=observed["snapshot_id"],
                mark=mark_for(observed, "Away"),
            ),
        )
    assert caught.value.code == "origin_not_allowed"
    assert other.origin in caught.value.message
    # The page moved off the site the list refuses, so the next snapshot works and
    # holds none of its text. Without that move the session would be stuck.
    after = await pool.snapshot(session)
    assert after["url"] == "about:blank"
    assert "The off-list text." not in after["text"]
