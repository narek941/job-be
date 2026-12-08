"""More-Armenian-jobs changes: target-role pre-filter, full staff.am walk,
iJob.am Telegram channels and the ijob.am API source."""

from __future__ import annotations

import httpx

from jobfox import discovery
from jobfox.discovery import (
    DEFAULT_TELEGRAM_CHANNELS,
    _ijobam_item,
    _tg_parse_page,
    blocked_families,
    title_prefilter,
    user_target_terms,
)
from jobfox.pipeline import _prioritise_for_scoring


# --- target-role pre-filter -------------------------------------------------

def test_no_target_keeps_everything() -> None:
    keep = title_prefilter([])
    assert keep("Senior Accountant")
    assert keep("Barista")


def test_tech_target_still_drops_other_families() -> None:
    keep = title_prefilter(["Backend developer", "python", "fastapi"])
    assert not keep("Senior Accountant")
    assert not keep("Retail Sales Manager")
    assert keep("Senior Python Engineer")
    # Titles no family recognises go through to the scorer.
    assert keep("Project Coordinator")


def test_accountant_target_opens_finance_only() -> None:
    keep = title_prefilter(["Accountant"])
    assert keep("Senior Accountant")
    assert keep("Chief Cashier")
    assert not keep("Barista")
    assert not keep("Sales Agent")


def test_armenian_and_russian_targets_open_families() -> None:
    assert "finance" not in blocked_families(["հաշվապահ"])
    assert "sales" not in blocked_families(["менеджер по продажам"])


def test_short_words_match_whole_words_only() -> None:
    # "hr" must not open the HR family through "chrome".
    assert "hr" in blocked_families(["chrome extension developer"])
    assert "hr" not in blocked_families(["HR generalist"])


def test_user_target_terms_role_first() -> None:
    user = {"desired_role": "Sales manager", "queries": ["b2b", ""]}
    assert user_target_terms(user) == ["Sales manager", "b2b"]  # type: ignore[arg-type]


def test_scoring_prioritises_target_matches_then_newest() -> None:
    jobs = [
        {"id": 1, "title": "Accountant"},
        {"id": 2, "title": "Python Developer"},
        {"id": 3, "title": "Cashier"},
        {"id": 4, "title": "Senior python engineer"},
    ]
    out = _prioritise_for_scoring(jobs, ["python"])  # type: ignore[arg-type]
    assert [j["id"] for j in out] == [4, 2, 3, 1]


# --- staff.am full walk -----------------------------------------------------

def _staffam_page(slugs: list[str]) -> str:
    cards = "".join(
        f'<div class="card"><a href="/en/jobs/it/{s}">{s.replace("-", " ").title()}</a>'
        f'<a href="/en/company/acme">Acme</a> Yerevan</div>'
        for s in slugs
    )
    return f"<html><body>{cards}</body></html>"


def test_staffam_walks_until_pages_repeat(monkeypatch) -> None:
    discovery._reset_staffam_cache()
    hot = ["hot-job-one", "hot-job-two"]  # carousel shown on every page
    pages = {
        1: hot + ["python-developer", "senior-accountant"],
        2: hot + ["qa-engineer"],
        3: hot,  # past the end: nothing new → stop
    }
    requested: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if "/jobs/it/" in request.url.path:
            return httpx.Response(200, text='<script>"hr_mail":"x@e.staff.am"</script>')
        page = int(request.url.params.get("page", "1"))
        requested.append(page)
        return httpx.Response(200, text=_staffam_page(pages.get(page, hot)))

    real_client = httpx.Client

    def fake_client(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(handler)
        return real_client(*args, **kwargs)

    monkeypatch.setattr(discovery.httpx, "Client", fake_client)
    jobs = discovery.discover_staffam([], keep_title=title_prefilter(["python"]))
    assert requested == [1, 2, 3]
    titles = {j["title"] for j in jobs}
    assert "Python Developer" in titles
    assert "Senior Accountant" not in titles  # filtered by target role
    assert all(j["recruiter_email"] == "x@e.staff.am" for j in jobs)

    # Second user in the same run: served from cache, no list requests.
    requested.clear()
    discovery.discover_staffam([], keep_title=title_prefilter(["accountant"]))
    assert requested == []
    discovery._reset_staffam_cache()


# --- Telegram: iJob.am ------------------------------------------------------

def test_default_channels_include_ijob_and_drop_bot() -> None:
    assert "iJobAm" in DEFAULT_TELEGRAM_CHANNELS
    assert "iJobAm_IT" in DEFAULT_TELEGRAM_CHANNELS
    assert "djinni_jobs_bot" not in DEFAULT_TELEGRAM_CHANNELS


_DIGEST = """
<div class="tgme_widget_message" data-post="iJobAm/30388">
 <a class="tgme_widget_message_date" href="https://t.me/iJobAm/30388">x</a>
 <div class="tgme_widget_message_text">
  🗂 <a href="?q=%23SecurityServices"><b>#SecurityServices</b></a><br>2 new jobs<br><br>
  💼 <a href="https://ijob.am/?p=100099173&amp;amp;utm_source=telegram&amp;amp;utm_content=job"><b>Citizen Service Operator</b></a><br>
  🏢 <a href="https://ijob.am/companies/HayPass/?utm_content=company">HayPass</a><br>
  <a href="?q=%23FullTime">#FullTime</a><br>Deadline: 6 Jan 2027<br><br>
  💼 <a href="https://ijob.am/?p=100099171&amp;amp;utm_content=job"><b>Night shift cashier</b></a><br>
  🏢 <a href="https://ijob.am/companies/Fast%20Bank/?utm_content=company">Fast Bank CJSC</a><br>
  ━━━━━━━━━━<br><a href="https://fb.com/groups/iJobAm">Facebook Group</a>
 </div>
</div>
<div class="tgme_widget_message" data-post="iJobAm/30389">
 <a class="tgme_widget_message_date" href="https://t.me/iJobAm/30389">x</a>
 <div class="tgme_widget_message_text">💰 Exchange rates<br>⏰ 2026-12-08<br>🏷️ #ExchangeRates<br>1$ = 358.94֏</div>
</div>
<div class="tgme_widget_message" data-post="iJobAm_IT/9221">
 <a class="tgme_widget_message_date" href="https://t.me/iJobAm_IT/9221">x</a>
 <div class="tgme_widget_message_text"><b>PHP Developer</b><br><i>Sigma World</i><br><br>
  <i class="emoji"><b>📅</b></i> Deadline: 2027-01-07<br>
  <i class="emoji"><b>📢</b></i> We are looking for an experienced PHP Developer.<br><br>
  <i class="emoji"><b>🆔</b></i> 100099213<br></div>
</div>
"""


def test_ijob_digest_is_split_and_non_jobs_dropped() -> None:
    jobs = _tg_parse_page(_DIGEST)
    by_url = {j["url"]: j for j in jobs}
    assert set(by_url) == {
        "https://ijob.am/?p=100099173",
        "https://ijob.am/?p=100099171",
        "https://ijob.am/?p=100099213",
    }
    op = by_url["https://ijob.am/?p=100099173"]
    assert op["title"] == "Citizen Service Operator"
    assert op["company"] == "HayPass"
    assert op["apply_url"] == "https://ijob.am/?p=100099173"
    php = by_url["https://ijob.am/?p=100099213"]
    assert php["title"] == "PHP Developer"
    assert php["company"] == "Sigma World"


# --- ijob.am API ------------------------------------------------------------

def test_ijobam_item_parses_wp_job_listing() -> None:
    item = {
        "id": 100099205,
        "link": "https://ijob.am/jobs/network-engineer/",
        "title": {"rendered": "Network Engineer"},
        "content": {"rendered": "<p>Design networks. Send your CV to <a href='mailto:jobs@softconstruct.io'>us</a>.</p>"},
        "meta": {"_company_name": "SoftConstruct LLC", "_job_location": "Yerevan", "_filled": 0},
    }
    j = _ijobam_item(item)
    assert j is not None
    assert j["url"] == "https://ijob.am/?p=100099205"  # same id as Telegram posts
    assert j["source"] == "ijob_am"
    assert j["company"] == "SoftConstruct LLC"
    assert j["recruiter_email"] == "jobs@softconstruct.io"
    assert j["apply_url"] is None


def test_ijobam_item_skips_filled_and_sets_apply_url() -> None:
    assert _ijobam_item({"id": 1, "title": {"rendered": "X"}, "meta": {"_filled": 1}}) is None
    j = _ijobam_item({"id": 2, "link": "https://ijob.am/jobs/x/", "title": {"rendered": "Cook"}, "content": {"rendered": "<p>Kitchen</p>"}, "meta": {}})
    assert j is not None and j["apply_url"] == "https://ijob.am/jobs/x/"
    assert j["location"] == "Armenia"
