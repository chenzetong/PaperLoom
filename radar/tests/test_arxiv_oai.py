"""OAI protocol, metadata semantics, incremental discovery, and seed hydration."""
from __future__ import annotations

import json
import xml.etree.ElementTree as ET
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime

import httpx
import pytest
from fastapi.testclient import TestClient

from paperscroll import arxiv, config, db, jobs, main


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    monkeypatch.setattr(arxiv.time, "sleep", lambda seconds: None)


def record(aid="2611.10001", *, published="Fri, 27 Nov 2026 12:00:00 +0000", cats="cs.AI cs.LG",
           stamp="2026-11-29", versions=True, deleted=False):
    if deleted:
        return f'<record><header status="deleted"><datestamp>{stamp}</datestamp></header></record>'
    return f'''<record><header><identifier>oai:arXiv.org:{aid}</identifier><datestamp>{stamp}</datestamp></header>
    <metadata><arXivRaw xmlns="http://arxiv.org/OAI/arXivRaw/">
    <id>{aid}</id><title> A paper\n title </title><abstract>Research abstract.</abstract>
    <authors>Jörg (MIT, USA), Alice (CNRS), and Bob and Carol</authors>
    <categories>{cats}</categories><comments>12 pages</comments><journal-ref>Nature 42</journal-ref><doi>10.1234/paper</doi>
    <version version="v1"><date>{published}</date></version>
    {'<version version="v3"><date>Sat, 28 Nov 2026 13:00:00 -0500</date></version><version version="v2"><date>Fri, 27 Nov 2026 14:00:00 +0000</date></version>' if versions else ''}
    </arXivRaw></metadata></record>'''


def envelope(body, verb="ListRecords", response_date="2026-11-30T10:00:00Z", token=""):
    return f'''<OAI-PMH xmlns="http://www.openarchives.org/OAI/2.0/">
    <responseDate>{response_date}</responseDate><{verb}>{body}
    <resumptionToken>{token}</resumptionToken></{verb}></OAI-PMH>'''


def error(code):
    return f'<OAI-PMH xmlns="http://www.openarchives.org/OAI/2.0/"><responseDate>2026-11-30T10:00:00Z</responseDate><error code="{code}">No result</error></OAI-PMH>'


def parsed(xml):
    return arxiv.parse_oai_record(ET.fromstring(envelope(xml)).find("o:ListRecords/o:record", arxiv.OAI_NS))


@pytest.mark.parametrize("archive", sorted(arxiv._PHYSICS | arxiv._OTHER_ARCHIVES))
def test_category_archive_mapping(archive):
    prefix = f"physics:{archive}" if archive in arxiv._PHYSICS else archive
    assert arxiv.category_to_oai_set(archive) == prefix


@pytest.mark.parametrize("category,expected", [
    ("cs.AI", "cs:cs:AI"), ("math.NA", "math:math:NA"), ("stat.ML", "stat:stat:ML"),
    ("eess.SP", "eess:eess:SP"), ("econ.EM", "econ:econ:EM"), ("q-bio.NC", "q-bio:q-bio:NC"),
    ("q-fin.EC", "q-fin:q-fin:EC"), ("astro-ph.GA", "physics:astro-ph:GA"),
    ("cond-mat.mtrl-sci", "physics:cond-mat:mtrl-sci"), ("nlin.CD", "physics:nlin:CD"),
    ("physics.optics", "physics:physics:optics"),
])
def test_category_subcategory_mapping(category, expected):
    assert arxiv.category_to_oai_set(category) == expected


def test_parse_metadata_dates_deleted_and_tex_authors():
    xml = record(published="Tue, 02 Jan 2024 01:00:00 +0000")
    xml = xml.replace('Jörg (MIT, USA), Alice (CNRS), and Bob and Carol',
                      r'''J\"org (MIT, USA), Jos\'e (CNRS (Paris)) and Mu\~noz, and Fran\c{c}ois, L\`a, B\^o, Ale\v{s}''')
    paper, stamp = parsed(xml)
    assert stamp == "2026-11-29"
    assert paper["published"] == "2024-01-02T01:00:00Z"
    assert paper["updated"] == "2026-11-28T18:00:00Z" and paper["version"] == 3
    assert paper["authors"][:2] == [{"name": "Jörg", "aff": ["MIT, USA"]}, {"name": "José", "aff": ["CNRS (Paris)"]}]
    assert [a["name"] for a in paper["authors"]][2:] == ["Muñoz", "François", "Là", "Bô", "Aleš"]
    assert paper["title"] == "A paper title"
    assert paper["categories"] == ["cs.AI", "cs.LG"] and paper["primary_cat"] == "cs.AI"
    assert (paper["comment"], paper["journal_ref"], paper["doi"]) == ("12 pages", "Nature 42", "10.1234/paper")
    assert parsed(record(deleted=True)) == (None, "2026-11-29")
    no_date, _ = parsed(record(versions=False).replace("Fri, 27 Nov 2026 12:00:00 +0000", ""))
    assert no_date["updated"] == "2026-11-29T00:00:00Z"
    assert no_date["published"] == ""  # modification date must never become submission date


def test_pagination_token_is_exclusive_and_response_date_retained():
    calls = []
    def handle(req):
        calls.append(dict(req.url.params))
        if len(calls) == 1:
            return httpx.Response(200, text=envelope(record(), token="opaque&amp;token", response_date="2026-11-29T23:59:59Z"))
        return httpx.Response(200, text=envelope(record("2611.10002")))
    progress = []
    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        records = arxiv.fetch_oai_records("cs:cs:AI", "2026-11-27", "2026-11-29", client=client, progress=progress.append)
        assert [p["id"] for p, _ in records] == ["2611.10001", "2611.10002"]
    assert calls == [{"verb": "ListRecords", "metadataPrefix": "arXivRaw", "set": "cs:cs:AI",
                      "from": "2026-11-27", "until": "2026-11-29"},
                     {"verb": "ListRecords", "resumptionToken": "opaque&token"}]
    assert records.response_date == "2026-11-30T10:00:00Z"
    assert records.max_datestamp == "2026-11-29" and progress == [1, 2]


def test_no_records_and_oai_protocol_errors():
    with httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(200, text=error("noRecordsMatch")))) as client:
        records = arxiv.fetch_oai_records("cs", "2026-11-28", client=client)
        assert list(records) == [] and records.response_date.startswith("2026-11-30")
    with httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(200, text=error("badResumptionToken")))) as client:
        with pytest.raises(RuntimeError, match="badResumptionToken"):
            list(arxiv.fetch_oai_records("cs", "2026-11-28", client=client))


@pytest.mark.parametrize("retry_after", ["7", format_datetime(datetime.now(UTC) + timedelta(seconds=20), usegmt=True)])
def test_retry_after(monkeypatch, retry_after):
    calls, sleeps = [], []
    def handle(req):
        calls.append(req)
        return (httpx.Response(503, headers={"Retry-After": retry_after}) if len(calls) == 1
                else httpx.Response(200, text=error("noRecordsMatch")))
    monkeypatch.setattr(arxiv.time, "sleep", sleeps.append)
    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        arxiv._oai_get(client, {"verb": "ListRecords"})
    assert len(calls) == 2 and len(sleeps) == 1
    assert sleeps[0] == 7 if retry_after == "7" else 0 < sleeps[0] <= 20


@pytest.mark.parametrize("status,count", [(403, 1), (400, 1), (429, 4), (500, 4), (503, 4)])
def test_permanent_errors_fail_fast_and_transient_retries_are_bounded(status, count):
    calls = []
    def handle(req):
        calls.append(req)
        return httpx.Response(status)
    with httpx.Client(transport=httpx.MockTransport(handle)) as client, pytest.raises(RuntimeError, match=f"HTTP {status}"):
        arxiv._oai_get(client, {"verb": "GetRecord"})
    assert len(calls) == count


def use_oai_transport(monkeypatch, handler):
    original = arxiv.fetch_oai_records
    client = httpx.Client(transport=httpx.MockTransport(handler))
    monkeypatch.setattr(arxiv, "fetch_oai_records", lambda *args, **kwargs: original(*args, client=client, **kwargs))
    return client


def test_incremental_filter_update_dedup_and_watermarks(isolated_env, monkeypatch):
    old, _ = parsed(record("2401.00001", published="Tue, 02 Jan 2024 01:00:00 +0000", versions=False))
    old.update(doi="", journal_ref="", comment="")
    arxiv.upsert_paper_record(old, source="arxiv")
    calls = []
    def handle(req):
        calls.append(dict(req.url.params))
        xml = (record("2401.00001", published="Tue, 02 Jan 2024 01:00:00 +0000", versions=False)
               + record("2401.00002", published="Tue, 02 Jan 2024 01:00:00 +0000")
               + record() + record("2611.10009", cats="math.NA"))
        return httpx.Response(200, text=envelope(xml))
    with use_oai_transport(monkeypatch, handle):
        assert arxiv.ingest(["cs.AI", "cs.LG"], datetime(2026, 11, 20, tzinfo=UTC)) == 2
        assert arxiv.oai_watermarks() == {"cs.AI": "2026-11-30", "cs.LG": "2026-11-30"}
        assert all(c["from"] == "2026-11-20" and "until" not in c for c in calls)
        con = db.connect()
        try:
            rows = {row["id"]: dict(row) for row in con.execute("SELECT * FROM papers")}
        finally:
            con.close()
        assert set(rows) == {"2401.00001", "2611.10001"}
        assert rows["2401.00001"]["doi"] == "10.1234/paper" and rows["2401.00001"]["journal_ref"] == "Nature 42"
        assert rows["2401.00001"]["published"] == "2024-01-02T01:00:00Z"
        calls.clear()
        arxiv.ingest(["cs.AI"], datetime(2026, 11, 22, tzinfo=UTC))
        assert calls[0]["from"] == "2026-11-28"
        calls.clear()
        arxiv.ingest(["cs.AI"], datetime(2026, 11, 22, tzinfo=UTC), full=True)
        assert calls[0]["from"] == "2026-11-22"


def test_archive_match_empty_harvest_and_historical_bound(isolated_env, monkeypatch):
    calls = []
    def handle(req):
        calls.append(dict(req.url.params))
        return httpx.Response(200, text=envelope(record()) if req.url.params["set"] == "cs" else error("noRecordsMatch"))
    with use_oai_transport(monkeypatch, handle):
        assert arxiv.ingest(["cs", "stat.ML"], datetime(2026, 11, 20, tzinfo=UTC)) == 1
        assert arxiv.oai_watermarks() == {"cs": "2026-11-30", "stat.ML": "2026-11-30"}
        arxiv.ingest(["math.NA"], datetime(2026, 11, 1, tzinfo=UTC), datetime(2026, 11, 15, tzinfo=UTC))
    assert calls[-1]["until"] == "2026-11-15"
    assert arxiv.oai_watermarks()["math.NA"] == "2026-11-15"


def test_partial_failure_only_advances_completed_category(isolated_env, monkeypatch):
    db.kv_set("oai_watermarks", json.dumps({"cs.AI": "2026-11-20", "cs.LG": "2026-11-20"}))
    def handle(req):
        if "resumptionToken" in req.url.params:
            return httpx.Response(503)
        return httpx.Response(200, text=envelope(record(), token="next" if req.url.params["set"].endswith("LG") else ""))
    with use_oai_transport(monkeypatch, handle), pytest.raises(arxiv.OAITransportError):
        arxiv.ingest(["cs.AI", "cs.LG"], datetime(2026, 11, 20, tzinfo=UTC))
    assert arxiv.oai_watermarks() == {"cs.AI": "2026-11-30", "cs.LG": "2026-11-20"}


def test_fetch_by_ids_oai_missing_and_pacing(monkeypatch):
    calls, sleeps = [], []
    monkeypatch.setattr(arxiv.time, "sleep", sleeps.append)
    def handle(req):
        calls.append(dict(req.url.params))
        found = req.url.params["identifier"] == "oai:arXiv.org:2611.10001"
        return httpx.Response(200, text=envelope(record(), verb="GetRecord") if found else error("idDoesNotExist"))
    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        papers = arxiv.fetch_by_ids(["2611.10001v2", "2611.10002", "2611.10001"], client)
    assert len(papers) == 1 and papers[0]["id"] == "2611.10001"
    assert calls == [{"verb": "GetRecord", "identifier": f"oai:arXiv.org:{aid}", "metadataPrefix": "arXivRaw"}
                     for aid in ("2611.10001", "2611.10002")]
    assert sleeps == [0.25]


@pytest.mark.parametrize("network", [False, True])
def test_get_record_transient_failure_falls_back_to_atom(network):
    calls = []
    def handle(req):
        calls.append(req)
        if req.url.host == "oaipmh.arxiv.org":
            if network:
                raise httpx.ConnectError("offline", request=req)
            return httpx.Response(503)
        assert req.url.params["id_list"] == "2611.10001"
        return httpx.Response(200, text='''<feed xmlns="http://www.w3.org/2005/Atom"><entry>
        <id>https://arxiv.org/abs/2611.10001v2</id><title>Fallback</title></entry></feed>''')
    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        papers = arxiv.fetch_by_ids(["2611.10001"], client)
    assert len(calls) == 5 and papers[0]["title"] == "Fallback" and papers[0]["version"] == 2


def test_get_record_protocol_error_does_not_fall_back():
    calls = []
    def handle(req):
        calls.append(req)
        return httpx.Response(200, text=error("badArgument"))
    with httpx.Client(transport=httpx.MockTransport(handle)) as client, pytest.raises(RuntimeError, match="badArgument"):
        arxiv.fetch_by_ids(["2611.10001"], client)
    assert len(calls) == 1


@pytest.mark.parametrize("full", [False, True])
def test_pipeline_cutoff_ignores_seed_imports_and_passes_full(isolated_env, monkeypatch, full):
    cfg = config.load()
    cfg.update(categories=["cs.AI", "stat.ML"], window_days=14)
    config.save(cfg)
    db.kv_set("synced_cats", '["cs.AI"]')
    db.kv_set("oai_watermarks", '{"cs.AI":"2026-11-29"}')
    arxiv.upsert_paper_record({"id": "2401.00001", "title": "Old seed", "published": "2024-01-01T00:00:00Z"})
    arxiv.upsert_paper_record({"id": "2611.10001", "title": "Recent seed", "published": db.now_iso()})
    calls = []
    monkeypatch.setattr(arxiv, "ingest", lambda *args, **kwargs: calls.append((args, kwargs)))
    for module, names in [(jobs.embed, ["embed_pending", "embed_anchors_pending", "refresh_anchor_ref_stats"]),
                          (jobs.openalex, ["enrich_pending"]), (jobs.enrich, ["enrich_pending"]),
                          (jobs.notify, ["evaluate_s_tier_matches", "process_pending_deliveries"])]:
        for name in names:
            monkeypatch.setattr(module, name, lambda *a, **k: None)
    before = datetime.now(UTC)
    assert jobs.run_pipeline(full=full)
    assert len(calls) == 1
    args, kwargs = calls[0]
    assert args[0] == cfg["categories"]
    assert before - timedelta(days=14) <= args[1] <= datetime.now(UTC) - timedelta(days=14)
    assert kwargs["full"] is full and kwargs["window_days"] == 14


def test_status_exposes_oai_health(isolated_env):
    db.kv_set("oai_watermarks", '{"cs.AI":"2026-11-29"}')
    with TestClient(main.create_app(enable_background=False)) as client:
        body = client.get("/api/status").json()
    assert body["arxiv_backend"] == "oai-pmh" and body["oai_watermarks"] == {"cs.AI": "2026-11-29"}
