from collections.abc import Generator
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from myqcloud import MyQDevices
from tendcam import TendSession


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(
    enable_custom_integrations: None,
) -> None:
    del enable_custom_integrations


@pytest.fixture(autouse=True, scope="session")
def mock_bluetooth_adapters() -> Generator[None]:
    with (
        patch(
            "habluetooth.channels.bluez.MGMTBluetoothCtl.setup",
            AsyncMock(side_effect=OSError),
        ),
        patch("bluetooth_auto_recovery.recover_adapter"),
        patch("bluetooth_adapters.systems.platform.system", return_value="Linux"),
        patch("bluetooth_adapters.systems.linux.LinuxAdapters.refresh"),
        patch(
            "bluetooth_adapters.systems.linux.LinuxAdapters.adapters",
            {
                "hci0": {
                    "address": "00:00:00:00:00:01",
                    "hw_version": "usb:v1D6Bp0246d053F",
                    "passive_scan": False,
                    "sw_version": "homeassistant",
                    "manufacturer": "ACME",
                    "product": "Bluetooth Adapter 5.0",
                    "product_id": "aa01",
                    "vendor_id": "cc01",
                },
            },
        ),
    ):
        yield


@pytest.fixture(autouse=True)
def mock_push_subscription() -> Generator[MagicMock]:
    with patch("custom_components.myq.MyQPushSubscription", autospec=True) as push:
        push.return_value.async_run.return_value = None
        yield push


@pytest.fixture
def mock_login_session() -> Generator[MagicMock]:
    with (
        patch("custom_components.myq.sign_in.MyQLoginSession") as login_class,
        patch("custom_components.myq.config_flow.async_create_clientsession") as create_session,
    ):
        session = create_session.return_value
        login = login_class.return_value
        login.async_start = AsyncMock()
        login.async_submit_mfa = AsyncMock()
        login.async_complete_browser = AsyncMock()
        login.start_browser.return_value = (
            "https://partner-identity.myq-cloud.com/connect/authorize"
        )
        login.http_session = session
        yield login


@pytest.fixture
def mock_myq_client() -> Generator[MagicMock]:
    with patch("custom_components.myq.config_flow.MyQClient") as client_class:
        client = client_class.return_value
        client.async_get_devices = AsyncMock(return_value=MyQDevices())
        yield client


@pytest.fixture
def open_session() -> Generator[AsyncMock]:
    with patch.object(TendSession, "open", new_callable=AsyncMock) as opened:
        opened.return_value = MagicMock(ended=False, media_path="unknown", close=AsyncMock())
        yield opened
