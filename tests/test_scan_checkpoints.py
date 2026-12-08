from __future__ import annotations

import asyncio
from copy import deepcopy
from unittest.mock import AsyncMock, MagicMock, Mock

import pytest

from jobagent import extractors, main
from jobagent.config import DEFAULT_PROFILE, normalize_searches_config
from jobagent.extractors import (
    SearchDiscovery,
    SearchResultCard,
    _apply_publication_checkpoint,
    _jobnet_publication_order_url,
)


def test_old_search_config_gets_source_neutral_checkpoint():
    data = {
        "searches": [
            {"source": "jobnet", "name": "A", "url": "https://jobnet.dk/find-job"},
            {"source": "jobindex", "name": "B", "url": "https://jobindex.dk/jobsoegning"},
        ],
        "scan": {},
    }
    normalized = normalize_searches_config(data)
    assert normalized["searches"][0]["incremental"]["enabled"] is True
    assert normalized["searches"][0]["incremental"]["checkpoint"]["kind"] == "published_at"
    assert normalized["searches"][1]["incremental"]["enabled"] is False
    assert normalized["searches"][1]["incremental"]["checkpoint"]["kind"] == ""


def test_jobnet_runtime_url_forces_publication_order_without_duplicate_parameter():
    url = "https://jobnet.dk/find-job?kmRadius=10&OrderType=Relevance&postalCode=2720"
    runtime = _jobnet_publication_order_url(url)
    assert "orderType=PublicationDate" in runtime
    assert "Relevance" not in runtime
    assert "postalCode=2720" in runtime


def test_publication_checkpoint_keeps_new_equal_and_undated_cards():
    def card(job_id: str, date: str | None) -> SearchResultCard:
        data = {
            "source": "jobnet",
            "source_job_id": job_id,
            "source_url": f"https://jobnet.dk/find-job/{job_id}",
            "application_url": f"https://jobnet.dk/find-job/{job_id}",
            "title": job_id,
            "description": "En tilstrækkeligt lang beskrivelse af et relevant softwarejob.",
        }
        if date is not None:
            data["date_posted"] = date
        return SearchResultCard(url=data["source_url"], title=job_id, snippet="software", job_data=data)

    cards = [
        card("new", "2026-07-21T12:00:00+02:00"),
        card("equal", "2026-07-20T10:00:00Z"),
        card("old", "2026-07-19T09:00:00Z"),
        card("undated", None),
    ]
    kept, reached, newest, oldest = _apply_publication_checkpoint(
        cards, "2026-07-20T10:00:00Z"
    )
    assert [item.title for item in kept] == ["new", "equal", "undated"]
    assert reached is True
    assert newest.startswith("2026-07-21T10:00:00")
    assert oldest.startswith("2026-07-19T09:00:00")


def _search_config() -> dict:
    return {
        "searches": [{
            "name": "Jobnet test",
            "source": "jobnet",
            "url": "https://jobnet.dk/find-job?postalCode=2720",
            "enabled": True,
            "link_patterns": ["/find-job/"],
            "incremental": {
                "enabled": True,
                "checkpoint": {"kind": "published_at", "value": "", "committed_at": ""},
            },
        }],
        "scan": {
            "max_results_per_search": 500,
            "max_links_per_search": 80,
            "max_load_more_clicks": 70,
            "candidate_min_score": 10,
            "minimum_score_to_store": 10,
            "delay_seconds": 0,
            "headless": True,
        },
    }


def test_successful_scan_commits_start_time_atomically(monkeypatch):
    config = _search_config()
    saved: list[dict] = []

    def fake_load(path):
        if path == main.SEARCHES_PATH:
            return deepcopy(config if not saved else saved[-1])
        return {"preferences": {}, "career": {}}

    async def fake_discover(*args, **kwargs):
        return SearchDiscovery(
            cards=[], listings_seen=0, checkpoint_supported=True,
            checkpoint_reached=True, cards_after_checkpoint=0,
        )

    monkeypatch.setattr(main, "load_json", fake_load)
    monkeypatch.setattr(main, "save_json", lambda path, data: saved.append(deepcopy(data)))
    monkeypatch.setattr(main, "discover_search_results", fake_discover)
    main.SCAN_STATE = {
        **main._new_scan_state(),
        "running": True,
        "started_at": "2026-07-21T08:15:00+00:00",
    }

    asyncio.run(main._run_scan())

    assert len(saved) == 1
    checkpoint = saved[0]["searches"][0]["incremental"]["checkpoint"]
    assert checkpoint["value"] == "2026-07-21T08:15:00+00:00"
    assert checkpoint["kind"] == "published_at"
    assert main.SCAN_STATE["checkpoints_committed"] == 1


def test_failed_scan_never_moves_checkpoint(monkeypatch):
    config = _search_config()
    saved: list[dict] = []

    def fake_load(path):
        return deepcopy(config) if path == main.SEARCHES_PATH else {"preferences": {}, "career": {}}

    async def fake_discover(*args, **kwargs):
        raise RuntimeError("Jobnet gik i stykker")

    monkeypatch.setattr(main, "load_json", fake_load)
    monkeypatch.setattr(main, "save_json", lambda path, data: saved.append(deepcopy(data)))
    monkeypatch.setattr(main, "discover_search_results", fake_discover)
    main.SCAN_STATE = {
        **main._new_scan_state(),
        "running": True,
        "started_at": "2026-07-21T08:15:00+00:00",
    }

    asyncio.run(main._run_scan())

    assert saved == []
    assert main.SCAN_STATE["errors"]
    assert main.SCAN_STATE["checkpoints_committed"] == 0


def test_jobindex_search_patterns_are_migrated_without_enabling_checkpoint():
    from jobagent.config import normalize_searches_config

    data = {
        "searches": [{
            "source": "jobindex",
            "name": "Jobindex",
            "url": "https://www.jobindex.dk/jobsoegning/it/systemudvikling",
            "enabled": True,
            "link_patterns": ["/jobannonce/"],
        }],
        "scan": {},
    }
    normalized = normalize_searches_config(data)
    search = normalized["searches"][0]
    assert "/vis-job/" in search["link_patterns"]
    assert "/c?t=" in search["link_patterns"]
    assert search["incremental"]["enabled"] is False
    assert search["incremental"]["checkpoint"]["kind"] == ""


def test_jobnet_structured_cards_are_all_scored_without_jobindex_candidate_cap(monkeypatch):
    cards = [
        SearchResultCard(
            url=f"https://jobnet.dk/find-job/{index}",
            title=f"BMS/CTS trainee {index}",
            snippet="Oplæring i CTS BMS PLC automation, commissioning, sensorer og tekniske bygningsinstallationer.",
            job_data={
                "source": "jobnet",
                "source_job_id": str(index),
                "source_url": f"https://jobnet.dk/find-job/{index}",
                "application_url": f"https://jobnet.dk/find-job/{index}",
                "title": f"BMS/CTS trainee {index}",
                "employer": "Test",
                    "description": "Oplæring i CTS BMS PLC automation, commissioning, sensorer og tekniske bygningsinstallationer.",
            },
        )
        for index in range(2)
    ]
    searches = {
        "searches": [{
            "name": "Jobnet", "source": "jobnet", "url": "https://jobnet.dk/find-job",
            "enabled": True, "incremental": {"enabled": False},
        }],
        "scan": {"max_links_per_search": 1, "candidate_min_score": 99, "delay_seconds": 0},
    }

    async def fake_discover(*args, **kwargs):
        return SearchDiscovery(cards=cards, listings_seen=2, cards_after_checkpoint=2)

    monkeypatch.setattr(main, "load_json", lambda path: deepcopy(searches) if path == main.SEARCHES_PATH else deepcopy(DEFAULT_PROFILE))
    monkeypatch.setattr(main, "discover_search_results", fake_discover)
    monkeypatch.setattr(main, "_store_job", lambda *args, **kwargs: {"duplicate": False})
    main.SCAN_STATE = {**main._new_scan_state(), "running": True, "started_at": "2026-09-21T08:00:00+00:00"}

    asyncio.run(main._run_scan())

    assert main.SCAN_STATE["processed"] == 2
    assert main.SCAN_STATE["new"] == 2
    assert main.SCAN_STATE["prefiltered"] == 0

@pytest.mark.parametrize("limited, phase", [(True, "partial"), (False, "complete_with_errors")])
def test_unread_jobnet_results_hold_checkpoint(monkeypatch, limited, phase):
    async def discover(*args, **kwargs):
        return SearchDiscovery(cards=[], listings_seen=10, total_available=20,
                               limit_reached=limited, checkpoint_supported=True)

    monkeypatch.setattr(main, "load_json", lambda path: _search_config() if path == main.SEARCHES_PATH else DEFAULT_PROFILE)
    monkeypatch.setattr(main, "discover_search_results", discover)
    monkeypatch.setattr(main, "SCAN_STATE", main._new_scan_state())
    asyncio.run(main._run_scan())

    assert main.SCAN_STATE["phase"] == phase
    assert bool(main.SCAN_STATE["errors"]) == (not limited)
    assert main.SCAN_STATE["checkpoints_held"] == 1
    assert main.SCAN_STATE["checkpoints_committed"] == 0


@pytest.mark.parametrize("limit, phase, committed", [(30, "complete", 1), (10, "partial", 0)])
def test_jobnet_api_and_page_overlap(monkeypatch, limit, phase, committed):
    config = _search_config()
    config["scan"]["max_results_per_search"] = limit
    page = AsyncMock()
    dom = []
    ads = []
    for index in range(26):
        url = f"https://jobnet.dk/find-job/{100000 + index}"
        dom.append({"url": url, "title": f"Job {index}"})
        ads.append({
            "jobAdId": str(100000 + index), "title": f"Job {index}",
            "publicationDate": "2026-07-20", "hiringOrgName": "Test",
            "description": "Test af et struktureret jobopslag. " * 5,
            "jobAdUrl": f"https://example.org/jobs/{index}" if index < 17 else url,
        })

    response = Mock(url="https://jobnet.dk/bff/findjob/search", status=200)
    response.json = AsyncMock(return_value={"jobAds": ads, "total": 26})
    page.on = Mock()
    page.goto.side_effect = lambda *args, **kwargs: page.on.call_args.args[1](response)
    page.eval_on_selector_all.return_value = dom
    browser = AsyncMock()
    browser.new_page.return_value = page
    playwright = MagicMock()
    playwright.__aenter__.return_value.chromium.launch = AsyncMock(return_value=browser)
    monkeypatch.setattr("playwright.async_api.async_playwright", lambda: playwright)
    monkeypatch.setattr(extractors, "_dismiss_cookie_banner", AsyncMock())
    monkeypatch.setattr(extractors, "_find_visible_load_more", AsyncMock(return_value=None))

    seen = []
    async def discover(*args, on_progress, **kwargs):
        def progress(update):
            seen.append(update["listings_seen"])
            on_progress(update)
        return await extractors.discover_search_results(*args, on_progress=progress, **kwargs)

    monkeypatch.setattr(main, "discover_search_results", discover)
    monkeypatch.setattr(main, "load_json", lambda path: config if path == main.SEARCHES_PATH else DEFAULT_PROFILE)
    save = Mock()
    monkeypatch.setattr(main, "save_json", save)
    monkeypatch.setattr(main, "_store_job", lambda *args, **kwargs: {"duplicate": False})
    monkeypatch.setattr(main, "SCAN_STATE", main._new_scan_state())
    asyncio.run(main._run_scan())

    assert set(seen) == {26}
    assert main.SCAN_STATE["processed"] == min(limit, 26)
    assert main.SCAN_STATE["phase"] == phase
    assert main.SCAN_STATE["checkpoints_committed"] == save.call_count == committed


def test_jobnet_checkpoint_follows_url_not_result_limit():
    config = normalize_searches_config(_search_config())
    search = config["searches"][0]
    checkpoint = search["incremental"]["checkpoint"]
    checkpoint.update(value="2026-12-01", committed_at="2026-12-01")
    config["scan"]["max_results_per_search"] = 100
    normalize_searches_config(config)
    assert checkpoint["value"] == "2026-12-01"

    search["url"] += "&kmRadius=50"
    normalize_searches_config(config)
    assert checkpoint["search_url"] == search["url"]
    assert checkpoint["value"] == checkpoint["committed_at"] == ""


def test_search_changed_during_scan_does_not_inherit_checkpoint(monkeypatch):
    config = _search_config()
    edited = deepcopy(config)
    edited["searches"][0]["url"] += "&kmRadius=50"
    reads = iter([config, edited])
    monkeypatch.setattr(main, "load_json", lambda path: next(reads) if path == main.SEARCHES_PATH else DEFAULT_PROFILE)
    monkeypatch.setattr(main, "discover_search_results", AsyncMock(return_value=SearchDiscovery(
        cards=[], listings_seen=0, checkpoint_supported=True,
    )))
    save = Mock()
    monkeypatch.setattr(main, "save_json", save)
    monkeypatch.setattr(main, "SCAN_STATE", main._new_scan_state())
    asyncio.run(main._run_scan())
    save.assert_not_called()
    assert main.SCAN_STATE["checkpoints_held"] == 1
