"""Outbound check in calls: a Protocol, a fake for tests, and the Kipps campaign client (live only on request)."""
import json
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timezone
from typing import Protocol

from .kipps import BASE_URL
from .store import norm_phone


class Caller(Protocol):
    def start_call(self, phone: str, name: str, language: str, day: int) -> str: ...
    def start_nurse_call(self, nurse_phone: str, alert_id: str, summary_lines: list[str]) -> str: ...
    def recent_leads(self) -> list[tuple[str, datetime]]: ...


class FakeCaller:
    def __init__(self):
        self.calls: list[dict] = []
        self.nurse_calls: list[dict] = []
        self.leads: list[tuple[str, datetime]] = []  # (phone10, aware datetime), as Kipps would list them

    def recent_leads(self):
        return list(self.leads)

    def start_call(self, phone, name, language, day):
        self.calls.append({"phone": phone, "name": name, "language": language, "day": day})
        return f"fake-{len(self.calls)}"

    def start_nurse_call(self, nurse_phone, alert_id, summary_lines):
        self.nurse_calls.append({"nurse_phone": nurse_phone, "alert_id": alert_id, "summary_lines": summary_lines})
        return f"fake-nurse-{len(self.nurse_calls)}"


class CampaignCaller:
    """Posts one lead to a Kipps campaign, which starts the voice workflow. Costs trial credits per minute,
    so app.py builds it only when CALLS_LIVE=1 and KIPPS_CALL_CAMPAIGN are set. Not exercised by tests."""

    def __init__(self, api_key: str, campaign_uuid: str, base_url: str = BASE_URL, nurse_campaign: str = "",
                 node: str = "dndnode_1"):
        self.api_key, self.campaign_uuid, self.base_url = api_key, campaign_uuid, base_url.rstrip("/")
        self.nurse_campaign, self.node = nurse_campaign, node

    def build_request(self, phone, name, language, day) -> urllib.request.Request:
        digits = "".join(ch for ch in str(phone) if ch.isdigit())
        e164 = "+91" + digits if len(digits) == 10 else "+" + digits  # the store keeps the last 10 digits
        body = {"phone": e164, "first_name": name, "language": language, "day": day}
        return self._request(self.campaign_uuid, body)

    def _request(self, campaign, body):
        return self._build("POST", f"{self.base_url}/campaign/webhook/{campaign}/{self.node}/inbound/", body)

    def _build(self, method, url, body=None):
        return urllib.request.Request(
            url, data=json.dumps(body).encode() if body is not None else None, method=method,
            headers={"Authorization": f"Api-Key {self.api_key}", "Content-Type": "application/json",
                     "Accept": "application/json", "User-Agent": "RecoveryDesk/1.0"})

    def _send(self, req):  # the only place that touches the network
        with urllib.request.urlopen(req, timeout=10) as r:
            raw = r.read()
        return json.loads(raw) if raw else None

    def start_call(self, phone, name, language, day):
        res = self._send(self.build_request(phone, name, language, day))
        res = res if isinstance(res, dict) else {}
        return str(res.get("lead_id") or res.get("id") or f"campaign-{uuid.uuid4().hex[:8]}")

    def start_nurse_call(self, nurse_phone, alert_id, summary_lines):
        if not self.nurse_campaign:
            raise ValueError("nurse campaign not configured")
        digits = "".join(ch for ch in str(nurse_phone) if ch.isdigit())
        phone = "+91" + digits if len(digits) == 10 else "+" + digits
        body = {"phone": phone, "alert_id": alert_id, "summary": "\n".join(summary_lines[:3])}
        res = self._send(self._request(self.nurse_campaign, body))
        res = res if isinstance(res, dict) else {}
        return str(res.get("lead_id") or res.get("id") or f"campaign-{uuid.uuid4().hex[:8]}")

    def recent_leads(self):
        """(phone10, created_at) of the check in campaign's leads. Errors are raised: the caller must not guess."""
        url = f"{self.base_url}/campaign/leads/?" + urllib.parse.urlencode({"campaign": self.campaign_uuid})
        out = []
        for _ in range(20):
            # keep only the path: "next" may carry a proxy host, and our API key must stay with Kipps
            parsed = urllib.parse.urlsplit(url)
            if not parsed.path.startswith("/campaign/leads"):
                raise ValueError("unexpected leads page path")
            page = self._send(self._build("GET", self.base_url + urllib.parse.urlunsplit(
                ("", "", parsed.path, parsed.query, ""))))
            for r in page["results"]:
                made = datetime.fromisoformat(r["created_at"].replace("Z", "+00:00"))
                out.append((norm_phone(r["phone_number"]), made if made.tzinfo else made.replace(tzinfo=timezone.utc)))
            if not page.get("next"):
                return out
            url = urllib.parse.urljoin(url, page["next"])
        raise ValueError("leads page limit reached")
