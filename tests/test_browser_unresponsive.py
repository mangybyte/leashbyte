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
PAGES = {
    "/ok": "<title>ok</title><p>A normal page.</p>",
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
