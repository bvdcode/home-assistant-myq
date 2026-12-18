from firebase_messaging.proto.mcs_pb2 import DataMessageStanza

from custom_components.myq._vendor.myqcloud.push_receiver import PUSH_SENDER_ID, ReceiverIdentity

IDENTITY = ReceiverIdentity(
    app_id="abcdefghijklabcdefghijklabcdefgh",
    instance_id="YQgNfw6Pm7Y",
    android_id="123",
    security_token="456",
)


def make_message(fields: dict[str, str], sent: int = 1796150000000) -> DataMessageStanza:
    message = DataMessageStanza(category=IDENTITY["app_id"], sent=sent)
    setattr(message, "from", PUSH_SENDER_ID)
    for key, value in fields.items():
        message.app_data.add(key=key, value=value)
    return message
