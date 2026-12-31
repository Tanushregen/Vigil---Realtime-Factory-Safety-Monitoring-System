
import os

import httpx

# Where go2rtc runs: this machine by default, the service name under Docker Compose
GO2RTC_HOST = os.getenv("GO2RTC_HOST", "127.0.0.1")
GO2RTC_API = f"http://{GO2RTC_HOST}:1984"
GO2RTC_RTSP = f"rtsp://{GO2RTC_HOST}:8554"


def _check(response: httpx.Response, stream_name: str, wanted: bool) -> None:
    """go2rtc makes the change and then answers 400 when it cannot also write it to its
    config file (mounted read-only under Docker Compose): believe the stream list."""
    if response.status_code == 400:
        streams = httpx.get(f"{GO2RTC_API}/api/streams", timeout=10.0).json()
        if (stream_name in streams) == wanted:
            return
    response.raise_for_status()


def register_stream(stream_name: str, rtsp_url: str):
    """
    Register an RTSP camera stream with go2rtc.
    """

    response = httpx.put(
        f"{GO2RTC_API}/api/streams",
        params={
            "name": stream_name,
            "src": rtsp_url
        },
        timeout=10.0
    )

    _check(response, stream_name, wanted=True)

    return True


def delete_stream(stream_name: str):
    """
    Remove a registered camera stream from go2rtc.
    """

    response = httpx.delete(
        f"{GO2RTC_API}/api/streams",
        params={
            "src": stream_name
        },
        timeout=10.0
    )

    _check(response, stream_name, wanted=False)

    return True
