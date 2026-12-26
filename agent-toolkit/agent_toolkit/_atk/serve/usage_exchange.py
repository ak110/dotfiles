import datetime
import math
import xml.etree.ElementTree as ET

import requests

from agent_toolkit._atk import usage_refresh

_DAILY_RATES_URL = "https://www.ecb.europa.eu/stats/eurofxref/eurofxref-daily.xml"
_MAX_RESPONSE_BYTES = 64 * 1024


def parse_daily_rate(payload: bytes) -> dict[str, str | float]:
    root = ET.fromstring(payload)
    day = root.find("./{*}Cube/{*}Cube[@time]")
    if day is None:
        raise ValueError("基準日がありません")
    reference_date = datetime.date.fromisoformat(day.attrib["time"])
    rates = {
        node.attrib["currency"]: float(node.attrib["rate"])
        for node in day
        if node.attrib.get("currency") in {"USD", "JPY"} and "rate" in node.attrib
    }
    if set(rates) != {"USD", "JPY"} or not all(math.isfinite(rate) and rate > 0 for rate in rates.values()):
        raise ValueError("USDとJPYの有効な基準値がありません")
    rate = rates["JPY"] / rates["USD"]
    if not math.isfinite(rate) or rate <= 0:
        raise ValueError("円換算の参考値が範囲外です")
    return {"reference_date": reference_date.isoformat(), "jpy_per_usd": rate}


def fetch_daily_rate() -> dict[str, str | float] | None:
    if usage_refresh.refresh_disabled():
        return None
    try:
        with requests.Session() as session:
            session.trust_env = False
            with session.get(_DAILY_RATES_URL, timeout=(2, 3), stream=True, allow_redirects=False) as response:
                if response.status_code != 200:
                    raise ValueError(f"HTTP {response.status_code}")
                data = bytearray()
                for chunk in response.iter_content(chunk_size=8192):
                    data.extend(chunk)
                    if len(data) > _MAX_RESPONSE_BYTES:
                        raise ValueError(f"応答が{_MAX_RESPONSE_BYTES}バイトを超えました")
            return parse_daily_rate(bytes(data))
    except (OSError, ValueError, requests.RequestException, ET.ParseError) as error:
        raise OSError("為替レートを取得できません") from error
