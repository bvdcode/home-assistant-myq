from datetime import timedelta
from typing import Final

from myqcloud import MFA_METHOD_EMAIL

DOMAIN: Final = "myq"
MANUFACTURER: Final = "Chamberlain Group"
EVENT_DEVICE_HISTORY: Final = "myq_device_history"

CONF_ACCESS_TOKEN: Final = "access_token"
CONF_EMAIL: Final = "email"
CONF_EXPIRES_AT: Final = "expires_at"
CONF_MFA_METHOD: Final = "mfa_method"
CONF_REFRESH_TOKEN: Final = "refresh_token"
CONF_TOKENS: Final = "tokens"

DEFAULT_MFA_METHOD: Final = MFA_METHOD_EMAIL
DEFAULT_UPDATE_INTERVAL: Final = timedelta(minutes=2)
MAX_UPDATE_RETRY_INTERVAL: Final = timedelta(minutes=15)
COMMAND_UPDATE_INITIAL_INTERVAL: Final = timedelta(seconds=1)
COMMAND_UPDATE_INTERVAL: Final = timedelta(seconds=5)
COMMAND_UPDATE_MIN_DURATION: Final = timedelta(seconds=30)
COMMAND_UPDATE_TIMEOUT: Final = timedelta(minutes=1)

CONF_CAMERA_LAN_ONLY = "camera_lan_only"
