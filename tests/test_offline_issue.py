"""Test repair issues for accounts that have been offline too long."""

from unittest.mock import AsyncMock, patch

from custom_components.life360.config_flow import Life360ConfigFlow
from custom_components.life360.const import (
    DOMAIN,
    OFFLINE_CHECK_INTERVAL,
    OFFLINE_ISSUE_DELAY,
)
from custom_components.life360.coordinator import (
    CirclesMembersDataUpdateCoordinator,
    LoginRateLimitErrResp,
)
from freezegun.api import FrozenDateTimeFactory
from life360 import (
    CommError,
    Life360Error,
    LoginError,
    NotFound,
    NotModified,
    RateLimited,
    Unauthorized,
)
import pytest
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)

from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir

from .test_init import cfg_options

ISSUE_1 = "offline_aid1"


async def setup_entry(hass: HomeAssistant, accts: int = 1) -> MockConfigEntry:
    """Set up integration."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=Life360ConfigFlow.VERSION,
        options=cfg_options(accts, verbosity=3),
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


async def request(
    coordinator: CirclesMembersDataUpdateCoordinator,
    exc: Life360Error | None = None,
    aid: str = "aid1",
    lrle_resp: LoginRateLimitErrResp = LoginRateLimitErrResp.LTD_LOGIN_ERROR_RETRY,
) -> None:
    """Make a request that succeeds, or fails with given exception."""
    await coordinator._request(  # noqa: SLF001
        aid, AsyncMock(side_effect=exc), msg="testing", lrle_resp=lrle_resp
    )


async def advance(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, delta=OFFLINE_CHECK_INTERVAL
) -> None:
    """Advance time and let periodic check run."""
    freezer.tick(delta)
    async_fire_time_changed(hass)
    await hass.async_block_till_done()


@pytest.mark.parametrize(
    ("exc", "translation_key"),
    [
        (Unauthorized("expired", None), "offline_unauthorized"),
        (CommError("down", 503), "offline"),
    ],
)
@pytest.mark.parametrize("recovery", [None, NotModified(), NotFound("gone")])
async def test_issue_created_and_removed(
    hass: HomeAssistant,
    issue_registry: ir.IssueRegistry,
    freezer: FrozenDateTimeFactory,
    exc: Life360Error,
    translation_key: str,
    recovery: Life360Error | None,
) -> None:
    """Test issue is created once failing long enough & removed upon recovery."""
    coordinator = (await setup_entry(hass)).runtime_data.coordinator

    await request(coordinator, exc)
    for _ in range(OFFLINE_ISSUE_DELAY // OFFLINE_CHECK_INTERVAL - 1):
        await advance(hass, freezer)
        await request(coordinator, exc)
        assert not issue_registry.async_get_issue(DOMAIN, ISSUE_1)
    await advance(hass, freezer)

    issue = issue_registry.async_get_issue(DOMAIN, ISSUE_1)
    assert issue
    assert issue.translation_key == translation_key
    assert issue.translation_placeholders == {"acct_id": "aid1"}

    await request(coordinator, recovery)
    assert not issue_registry.async_get_issue(DOMAIN, ISSUE_1)


async def test_recovery_restarts_delay(
    hass: HomeAssistant,
    issue_registry: ir.IssueRegistry,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Test a success in between failures prevents issue."""
    coordinator = (await setup_entry(hass)).runtime_data.coordinator

    await request(coordinator, CommError("down", 503))
    await advance(hass, freezer, OFFLINE_ISSUE_DELAY - OFFLINE_CHECK_INTERVAL)
    await request(coordinator)
    await request(coordinator, CommError("down", 503))
    await advance(hass, freezer)
    assert not issue_registry.async_get_issue(DOMAIN, ISSUE_1)


@pytest.mark.parametrize(
    "exc", [LoginError("forbidden"), RateLimited("slow down", 3600)]
)
async def test_issue_while_retrying(
    hass: HomeAssistant,
    issue_registry: ir.IssueRegistry,
    freezer: FrozenDateTimeFactory,
    exc: Life360Error,
) -> None:
    """Test issue is created while a refused request is waiting to be retried."""
    # Second account is working, but first is still being used.
    coordinator = (await setup_entry(hass, 2)).runtime_data.coordinator

    async def sleep(_: float) -> None:
        """Let time pass while request is waiting to be retried."""
        freezer.tick(OFFLINE_ISSUE_DELAY)
        coordinator._check_offline_accts(None)  # noqa: SLF001
        assert issue_registry.async_get_issue(DOMAIN, ISSUE_1)

    target = AsyncMock(side_effect=[exc, {}])
    with patch("custom_components.life360.coordinator.asyncio.sleep", sleep):
        result = await coordinator._request("aid1", target, msg="testing")  # noqa: SLF001
    assert result == {}
    assert target.await_count == 2
    assert not issue_registry.async_get_issue(DOMAIN, ISSUE_1)


@pytest.mark.parametrize("exc", [LoginError("forbidden"), RateLimited("slow", 60)])
async def test_circles_refusal_ignored(
    hass: HomeAssistant,
    issue_registry: ir.IssueRegistry,
    freezer: FrozenDateTimeFactory,
    exc: Life360Error,
) -> None:
    """Test normal refusal to provide Circles does not cause issue."""
    coordinator = (await setup_entry(hass)).runtime_data.coordinator

    await request(coordinator, exc, lrle_resp=LoginRateLimitErrResp.SILENT)
    await advance(hass, freezer, OFFLINE_ISSUE_DELAY)
    assert not issue_registry.async_get_issue(DOMAIN, ISSUE_1)


@pytest.mark.parametrize(("accts", "expected"), [(1, True), (2, False)])
async def test_unused_account(
    hass: HomeAssistant,
    issue_registry: ir.IssueRegistry,
    freezer: FrozenDateTimeFactory,
    accts: int,
    expected: bool,
) -> None:
    """Test account no longer used only causes issue if no other account works."""
    coordinator = (await setup_entry(hass, accts)).runtime_data.coordinator

    await request(coordinator, CommError("down", 503))
    await advance(hass, freezer, OFFLINE_ISSUE_DELAY)
    assert bool(issue_registry.async_get_issue(DOMAIN, ISSUE_1)) is expected


async def test_issue_removed_on_unload(
    hass: HomeAssistant,
    issue_registry: ir.IssueRegistry,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Test issue is removed when integration is unloaded."""
    entry = await setup_entry(hass)
    await request(entry.runtime_data.coordinator, Unauthorized("expired", None))
    await advance(hass, freezer, OFFLINE_ISSUE_DELAY)
    assert issue_registry.async_get_issue(DOMAIN, ISSUE_1)

    assert await hass.config_entries.async_unload(entry.entry_id)
    assert not issue_registry.async_get_issue(DOMAIN, ISSUE_1)
