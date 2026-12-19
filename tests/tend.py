"""Camera partner and TLS configuration for local playback tests."""

from ssl import PROTOCOL_TLS_CLIENT, SSLContext

from custom_components.myq._vendor.tendcam import TendConfig

TEND_CONFIG = TendConfig(partner_id="test", ssl_context=SSLContext(PROTOCOL_TLS_CLIENT))

SPS = b"\x00\x00\x00\x01\x67s"
PPS = b"\x00\x00\x00\x01\x68p"
IDR = b"\x00\x00\x00\x01\x65i"
PFRAME = b"\x00\x00\x00\x01\x61p"
