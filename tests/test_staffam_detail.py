"""staff.am detail pages: relay email and external form from the live markup."""
from __future__ import annotations

import json

from jobfox import discovery


def _flight(payload: dict) -> str:
    # Next.js embeds data as a JS string literal holding JSON.
    return f'<script>self.__next_f.push([1,{json.dumps(json.dumps(payload))}])</script>'


class _Resp:
    def __init__(self, text: str) -> None:
        self.text = text

    def raise_for_status(self) -> None:
        pass


class _Client:
    def __init__(self, text: str) -> None:
        self._text = text

    def get(self, url):
        return _Resp(self._text)


def _job() -> dict:
    return dict(source="staff_am", url="https://staff.am/en/jobs/x/full-stack-developer-408",
                title="Full-Stack Developer", company="Acme", location="Yerevan",
                description=None, salary=None, recruiter_email=None)


def test_relay_email_from_escaped_flight_payload():
    html = "<html><body>" + _flight({
        "companyId": 9542, "hrMail": "full-stack-1349760@e.staff.am", "applyType": 0,
        "description": "<p>Build things</p>",
    }) + "</body></html>"
    out = discovery._staffam_enrich(_Client(html), _job())
    assert out["recruiter_email"] == "full-stack-1349760@e.staff.am"
    assert out["description"] == "Build things"
    assert "apply_url" not in out


def test_legacy_hr_mail_still_parsed():
    html = '<script>{"hr_mail":"dev-1@e.staff.am"}</script>'
    out = discovery._staffam_enrich(_Client(html), _job())
    assert out["recruiter_email"] == "dev-1@e.staff.am"


def test_company_website_job_gets_employer_form_url():
    href = ("https://staff.am/en/applicants/job-announcement/add-cv-submits?id=1168779&amp;"
            "originUrl=https%3A%2F%2Fats.hirebee.ai%2Fen%2Fjobs%2Faml-specialist-42%2Fapply"
            "%3Fsource_id%3Dstaff&amp;type=4")
    html = f'<a href="{href}">Apply on company website</a>'
    out = discovery._staffam_enrich(_Client(html), _job())
    assert out["recruiter_email"] is None
    assert out["apply_url"] == "https://ats.hirebee.ai/en/jobs/aml-specialist-42/apply?source_id=staff"
