"""
Loading every symbol: one dataset per symbol, cut at split/bonus ex-dates so no dataset shows a fake
price jump; a dataset catalog keeps the dataset list fast with millions of bars.
"""
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import uuid

from glassledger.domain.models import Tick
from glassledger.ingest.bulk import dataset_slug, plan_segments
from glassledger.storage.mongo import MongoStorage
from glassledger.web import server


def test_dataset_names_are_safe():
    assert dataset_slug("RELIANCE") == "reliance"
    assert dataset_slug("M&M") == "m_and_m" and dataset_slug("M&MFIN") == "m_and_mfin"
    assert dataset_slug("BAJAJ-AUTO") == "bajaj_auto"


def test_no_corporate_action_gives_one_dataset():
    assert plan_segments("TCS", "2022-01-03", "2026-11-27", []) == [
        {"dataset": "tcs_15m", "start": "2022-01-03", "end": "2026-11-27"}]


def test_history_is_cut_at_each_ex_date():
    acts = [{"ex_date": "2024-06-10", "kind": "split"}, {"ex_date": "2023-02-01", "kind": "bonus"},
            {"ex_date": "2021-05-05", "kind": "split"}, {"ex_date": "2022-01-03", "kind": "bonus"}]
    segs = plan_segments("ABC", "2022-01-03", "2026-11-27", acts)
    assert [(s["start"], s["end"]) for s in segs] == [
        ("2022-01-03", "2023-01-31"), ("2023-02-01", "2024-06-09"), ("2024-06-10", "2026-11-27")]
    assert segs[0]["dataset"] == "abc_15m_2022-01-03_2023-01-31"
    assert len({s["dataset"] for s in segs}) == 3


def ticks(name, n, start, ohlc=True, sym="CATX"):
    out = []
    for i in range(n):
        p = Decimal("100") + i
        extra = {"open": p, "high": p + 1, "low": p - 1} if ohlc else {}
        out.append(Tick(event_id=f"{name}_{i}", symbol=sym, price=p, volume=10, **extra,
                        timestamp=start + timedelta(minutes=15 * i)))
    return out


def test_catalog_tracks_inserts_and_ignores_duplicates():
    m = MongoStorage()
    name = f"cat_{uuid.uuid4().hex[:6]}"
    t0 = datetime(2025, 3, 3, 4, 0, tzinfo=timezone.utc)
    batch = ticks(name, 30, t0)
    assert m.save_ticks(batch[:20], dataset_name=name) == 20
    assert m.save_ticks(batch[10:], dataset_name=name) == 10          # 10 repeats skipped
    entry = {d["dataset_name"]: d for d in m.get_dataset_catalog()}[name]
    assert entry["ticks"] == 30 == m.db.price_history.count_documents({"dataset_name": name})
    assert entry["has_ohlc"] is True and entry["symbols"] == ["CATX"]
    assert entry["first"].replace(tzinfo=timezone.utc) == t0
    listed = {d["dataset_name"]: d for d in server.list_datasets()}[name]
    assert (listed["ticks"], listed["first_date"], listed["has_ohlc"]) == (30, "2025-03-03", True)


def test_catalog_backfills_datasets_written_before_it_existed():
    m = MongoStorage()
    name = f"old_{uuid.uuid4().hex[:6]}"
    t0 = datetime(2025, 3, 3, 4, 0, tzinfo=timezone.utc)
    m.db.price_history.insert_many([{"ts": t0 + timedelta(minutes=15 * i), "symbol": "OLDX", "event_id": f"{name}_{i}",
                                     "price": 100 + i, "volume": 1, "dataset_name": name} for i in range(7)])
    entry = {d["dataset_name"]: d for d in m.get_dataset_catalog()}[name]
    assert entry["ticks"] == 7 and entry["has_ohlc"] is False
