
import os

import httpx

# Where go2rtc runs: this machine by default, the service name under Docker Compose
GO2RTC_HOST = os.getenv("GO2RTC_HOST", "127.0.0.1")
GO2RTC_API = f"http://{GO2RTC_HOST}:1984"
GO2RTC_RTSP = f"rtsp://{GO2RTC_HOST}:8554"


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

    response.raise_for_status()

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

    response.raise_for_status()

    return True
