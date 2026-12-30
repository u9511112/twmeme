from .base import PlatformClient, UrllibTransport, HttpTransportError, NetworkTransportError
from .threads import ThreadsClient
from .instagram import InstagramClient
from .facebook import FacebookPageClient

CLIENT_CLASSES = {
    "threads": ThreadsClient,
    "instagram": InstagramClient,
    "facebook": FacebookPageClient,
}


def build_client(platform: str, env=None, transport=None, settings=None, sleep=None) -> PlatformClient:
    cls = CLIENT_CLASSES[platform]
    return cls(env=env, transport=transport, settings=settings, sleep=sleep)


__all__ = [
    "PlatformClient", "UrllibTransport", "HttpTransportError", "NetworkTransportError",
    "ThreadsClient", "InstagramClient", "FacebookPageClient", "CLIENT_CLASSES", "build_client",
]
