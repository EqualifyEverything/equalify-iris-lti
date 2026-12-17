"""Which API host a stored platform record keeps across launches."""

from __future__ import annotations

import fakeredis.aioredis
import pytest
from connector.lti.platform import build_install_from_launch
from connector.lti.platform_store import get_platform, put_platform

ISSUER = "https://canvas.instructure.com"


def _install(api_host: str | None = None):
    install = build_install_from_launch(issuer=ISSUER, client_id="10000000000001", deployment_id="1:abc")
    if api_host:
        install.canvas_api_base = f"https://{api_host}/api/v1"
        install.canvas_domain = api_host
    return install


@pytest.mark.unit
@pytest.mark.asyncio
async def test_a_launch_with_only_the_default_host_keeps_the_stored_one() -> None:
    redis = fakeredis.aioredis.FakeRedis()
    await put_platform(redis, _install("school.instructure.com"))
    await put_platform(redis, _install())
    stored = await get_platform(redis, _install().platform_id)
    assert stored is not None
    assert stored.canvas_api_base == "https://school.instructure.com/api/v1"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_a_new_configured_host_replaces_the_stored_one() -> None:
    redis = fakeredis.aioredis.FakeRedis()
    await put_platform(redis, _install("school.instructure.com"))
    await put_platform(redis, _install("canvas.school.edu"))
    stored = await get_platform(redis, _install().platform_id)
    assert stored is not None
    assert stored.canvas_api_base == "https://canvas.school.edu/api/v1"
    assert stored.canvas_domain == "canvas.school.edu"
