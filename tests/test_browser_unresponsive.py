"""One page that never answers must not hold up the browser pool. These tests run Chrome."""

import asyncio
import shutil
import time
from pathlib import Path

import pytest

from leashbyte import browser
from leashbyte.browser import BrowserPool, ProfileLease
from leashbyte.config import Settings
from leashbyte.errors import LeashByteError
from leashbyte.models import BrowserActionRequest

pytestmark = pytest.mark.skipif(
    not Path("/opt/google/chrome/chrome").exists() and shutil.which("google-chrome") is None,
    reason="Google Chrome is not installed.",
)
BIG_ROLE_PAGE = (
    '<title>big</title><button role="'
    + "R" * 5000
    + '">x</button>'
    + '<input type="PASSWORD"><input type="FOO">'
)


SVG_PAGE = (
    "<title>svg</title>"
    '<svg role="button" aria-label="Close" tabindex="0" width="20" height="20">'
    '<rect width="20" height="20"/></svg>'
    '<svg role="button" tabindex="0" width="20" height="20">'
    '<rect width="20" height="20"/></svg>'
)


TWO_BODY_PAGE = (
    "<title>two</title><p>Visible text.</p>"
    '<script>document.documentElement.appendChild(document.createElement("body"))</script>'
)


PAGES = {
    "/ok": "<title>ok</title><p>A normal page.</p>",
    "/tamper": (
        "<title>tamper</title><button>Real label</button>"
        "<script>"
        "const real = Element.prototype.getAttribute;"
        "Element.prototype.getAttribute = function(name) {"
        "  return name === 'role' ? 'LIE' : real.call(this, name);"
        "};"
        "Object.defineProperty(HTMLElement.prototype, 'innerText',"
        " { get() { return 'FAKETEXT'; } });"
        "</script>"
    ),
    "/bigrole": BIG_ROLE_PAGE,
    "/svg": SVG_PAGE,
    "/twobody": TWO_BODY_PAGE,
    "/pop": "<title>pop</title><button onclick=\"window.open('/slow').close()\">Go</button>",
    "/loop": "<title>loop</title><script>while(true){}</script>",
    "/moves": "<title>moves</title><script>setTimeout(()=>location='/slow',500)</script>",
    "/slow": "<title>slow</title>",
    "/trap": "<title>trap</title><button onclick='while(true){}'>Go</button>",
}


@pytest.fixture
async def site():
    async def answer(reader, writer):
        path = (await reader.readuntil(b"\r\n\r\n")).split()[1].decode("ascii")
        if path == "/slow":
            await asyncio.sleep(4)
        body = PAGES.get(path, "").encode("utf-8")
        writer.write(
            b"HTTP/1.1 200 OK\r\nContent-Type: text/html\r\nConnection: close\r\n"
            b"Content-Length: %d\r\n\r\n%s" % (len(body), body)
        )
        await writer.drain()
        writer.close()

    server = await asyncio.start_server(answer, "127.0.0.1", 0)
    yield f"127.0.0.1:{server.sockets[0].getsockname()[1]}"
    server.close()


@pytest.fixture
async def pool(site, tmp_path, monkeypatch):
    monkeypatch.setattr(browser, "PAGE_READ_SECONDS", 2, raising=False)
    pool = BrowserPool(
        Settings(
            _env_file=None,
            respect_robots=False,
            fetch_min_host_interval_seconds=0,
            browser_max_sessions=2,
            browser_profile_root=tmp_path / "profiles",
            private_network_allowlist=site,
        )
    )
    await pool.start()
    yield pool
    async with asyncio.timeout(20):
        await pool.stop()


def assert_released(pool: BrowserPool, profile: str) -> None:
    assert not pool.sessions
    ProfileLease(pool.settings.browser_profile_root, profile).release()


async def test_a_looping_start_page_does_not_block_another_session(pool, site) -> None:
    bad = asyncio.create_task(pool.create("bad", f"http://{site}/loop", None, None))
    await asyncio.sleep(1)
    async with asyncio.timeout(8):
        good = await pool.create("good", f"http://{site}/ok", None, None)
        await pool.close(good["id"])
    async with asyncio.timeout(10):
        with pytest.raises(LeashByteError) as caught:
            await bad
    assert caught.value.code == "page_unresponsive"
    assert_released(pool, "bad")


async def test_an_action_on_a_page_that_stops_answering_ends_the_session(pool, site) -> None:
    created = await pool.create("bad", f"http://{site}/trap", None, None)
    session = pool.get(created["id"])
    observed = await pool.snapshot(session)
    click = BrowserActionRequest(action="click", snapshot_id=observed["snapshot_id"], mark=1)
    async with asyncio.timeout(10):
        with pytest.raises(LeashByteError) as caught:
            await pool.act(session, click)
    assert caught.value.code == "page_unresponsive"
    assert_released(pool, "bad")


@pytest.mark.parametrize("how", ["delete", "lease end"])
async def test_a_stuck_action_does_not_delay_the_close(pool, site, monkeypatch, how) -> None:
    monkeypatch.setattr(browser, "PAGE_READ_SECONDS", 60, raising=False)
    created = await pool.create("bad", f"http://{site}/trap", None, None)
    session = pool.get(created["id"])
    observed = await pool.snapshot(session)
    click = BrowserActionRequest(action="click", snapshot_id=observed["snapshot_id"], mark=1)
    stuck = asyncio.create_task(pool.act(session, click))
    await asyncio.sleep(1)
    async with asyncio.timeout(8):
        if how == "delete":
            await pool.close(created["id"])
        else:
            session.expires_at = time.time() - 1
            await pool.reap()
            await session.closing
        with pytest.raises(LeashByteError):
            await stuck
    assert_released(pool, "bad")


async def test_a_slow_server_does_not_end_the_session(pool, site) -> None:
    created = await pool.create("slow", f"http://{site}/moves", None, None)
    await asyncio.sleep(1)
    observed = await pool.snapshot(pool.get(created["id"]))
    assert observed["title"] == "slow"


async def test_a_tampered_page_cannot_rewrite_node_names_or_roles(pool, site) -> None:
    """The node reads go through the protocol and the utility world, not the page."""
    session = await pool.create("tamper", f"http://{site}/tamper", None, None)
    snap = await pool.snapshot(pool.sessions[session["id"]])
    button = next(node for node in snap["nodes"] if node["tag"] == "button")
    assert button["name"] == "Real label"
    assert button["role"] == "button"
    assert "FAKETEXT" not in snap["text"]


async def test_a_huge_role_or_type_attribute_is_bounded(pool, site) -> None:
    session = await pool.create("bigrole", f"http://{site}/bigrole", None, None)
    snap = await pool.snapshot(pool.sessions[session["id"]])
    button = next(node for node in snap["nodes"] if node["tag"] == "button")
    assert button["role"] == "R" * browser.NODE_NAME_LIMIT
    # An input type reads as the browser reads it: a known type lowercases, an
    # unknown one reads as text.
    types = {node["input_type"] for node in snap["nodes"] if node["tag"] == "input"}
    assert types == {"password", "text"}


async def test_a_popup_that_closes_does_not_stall_later_snapshots(pool, site) -> None:
    """A popup closes before its server answers. Its navigation must not stay in the set."""
    session = await pool.create("popup", f"http://{site}/pop", None, None)
    live = pool.sessions[session["id"]]
    snap = await pool.snapshot(live)
    mark = next(node["mark"] for node in snap["nodes"] if node["role"] == "button")
    started = time.monotonic()
    await pool.act(
        live, BrowserActionRequest(snapshot_id=snap["snapshot_id"], action="click", mark=mark)
    )
    elapsed = time.monotonic() - started
    # The /slow server answers after 4 s. A leftover navigation would make the
    # snapshot inside the action wait for it.
    assert elapsed < 2.5, f"the click and its snapshot took {elapsed:.1f} s"


async def test_svg_controls_keep_their_marks(pool, site) -> None:
    """An SVG control has no inner text: that read raises, and the node must stay."""
    session = await pool.create("svg", f"http://{site}/svg", None, None)
    snap = await pool.snapshot(pool.sessions[session["id"]])
    svgs = [node for node in snap["nodes"] if node["tag"] == "svg"]
    assert len(svgs) == 2
    assert svgs[0]["name"] == "Close"
    assert svgs[1]["name"] == ""


async def test_a_second_body_element_does_not_blank_the_text(pool, site) -> None:
    """The page-text read takes the first body, so a second one cannot make it strict."""
    session = await pool.create("twobody", f"http://{site}/twobody", None, None)
    snap = await pool.snapshot(pool.sessions[session["id"]])
    assert "Visible text." in snap["text"]
