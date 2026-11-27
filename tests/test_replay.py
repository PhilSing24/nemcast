"""Replay engine checks on synthetic data (no Kafka): python -m pytest tests/test_replay.py -q"""
import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "replay"))
import replay as rp  # noqa: E402

R = ["NSW1", "QLD1", "SA1", "TAS1", "VIC1"]
PATTERN = rp.DEFAULT_PATTERN


def write(root, t, df):
    p = Path(PATTERN.format(root=root, t=t))
    p.parent.mkdir(parents=True, exist_ok=True)
    df.to_parquet(p, index=False)


@pytest.fixture(scope="module")
def root(tmp_path_factory):
    root = tmp_path_factory.mktemp("data")
    tz = "Etc/GMT-10"
    t = pd.date_range("2026-06-10 00:05", "2026-06-24 00:00", freq="5min", tz=tz)   # tz-aware, like the history
    rng = np.random.default_rng(0)
    dp = pd.DataFrame([(x, r, 0, float(rng.normal(80, 40)), "FIRM", 0, 0, x) for x in t for r in R],
                      columns=["SETTLEMENTDATE", "REGIONID", "INTERVENTION", "RRP", "PRICE_STATUS", "APCFLAG",
                               "MARKETSUSPENDEDFLAG", "LASTCHANGED"])
    write(root, "dispatchprice", dp)
    write(root, "dispatchregionsum", dp[["SETTLEMENTDATE", "REGIONID", "INTERVENTION", "LASTCHANGED"]]
          .assign(TOTALDEMAND=1500.0))
    ic = pd.DataFrame([(x, i, 0, 100.0, np.nan, x) for x in t for i in ["V-SA", "VIC1-NSW1"]],
                      columns=["SETTLEMENTDATE", "INTERCONNECTORID", "INTERVENTION", "MWFLOW", "MARGINALVALUE",
                               "LASTCHANGED"])
    write(root, "dispatchinterconnectorres", ic)
    # forecast runs every 30 min; rows of one run get LASTCHANGED a few seconds apart (published ~2 min after start)
    runs = pd.date_range("2026-06-10 04:00", "2026-06-23 23:30", freq="30min", tz=tz)
    rows = []
    for k, run in enumerate(runs):
        seq = f"{run:%Y%m%d}{k % 48 + 1:02d}"
        for j, r in enumerate(R):
            for lead in (30, 60, 240):
                rows.append((seq, run, r, 0, run + pd.Timedelta(minutes=lead), 90.0,
                             run + pd.Timedelta(minutes=2, seconds=j)))
    pd_ = pd.DataFrame(rows, columns=["PREDISPATCHSEQNO", "RUN_DATETIME", "REGIONID", "INTERVENTION", "DATETIME",
                                      "RRP", "LASTCHANGED"])
    write(root, "predispatchprice", pd_)
    write(root, "predispatchregionsum", pd_.drop(columns="RRP").assign(TOTALDEMAND=1600.0))
    pa_ = pd_.rename(columns={"DATETIME": "INTERVAL_DATETIME"}).drop(columns=["PREDISPATCHSEQNO", "INTERVENTION",
                                                                              "RRP"]).assign(LORCONDITION=0)
    write(root, "pdpasaregionsolution", pa_)
    # market notices: an old MMSDM-like file (datetime column) and a NEMWeb-like file (all text, a duplicate)
    nd = Path(root) / "market_notices"
    nd.mkdir()
    pd.DataFrame({"notice_id": ["1", "2"], "created_at_nem": pd.to_datetime(["2026-06-21 18:02:11", "2026-06-22 06:31:00"]),
                  "type_id": ["RESERVE NOTICE", "MARKET INTERVENTION"], "reason_text": ["LOR1 in SA\nline 2", None]}
                 ).to_parquet(nd / "market_notices_history.parquet", index=False)
    pd.DataFrame({"notice_id": ["2", "3"], "created_at_nem": ["2026-06-22 06:31:00", "2026-06-22 07:10:00"],
                  "type_id": ["MARKET INTERVENTION", "PRICES SUBJECT TO REVIEW"], "reason_text": ["x", ""]}
                 ).to_parquet(nd / "market_notices_nemweb.parquet", index=False)
    return str(root)


def engine(root, out):
    return rp.Engine(rp.JsonlSink(out), root, PATTERN, "nem.", "replay.control", out / "bm.json")


def read(out, topic, e=None):
    if e is not None:
        e.sink.flush()
    p = out / f"{topic}.jsonl"
    return [json.loads(x) for x in p.read_text().splitlines()] if p.exists() else []


def test_lookback_then_stream_and_no_future(root, tmp_path):
    e = engine(root, tmp_path)
    e.new_run("2026-06-22 00:00", "2026-06-23 00:00", lookback_days=3)
    e.tick(0.05)
    while e.phase == "lookback":
        e.tick(0.05)
    assert e.phase == "ready"
    dp = read(tmp_path, "nem.dispatchprice", e)
    assert max(r["SETTLEMENTDATE"] for r in dp) == "2026-06-22 00:00:00"      # nothing after the cursor
    assert min(r["SETTLEMENTDATE"] for r in dp) == "2026-06-19 00:05:00"      # 3-day lookback
    assert all(r["run_id"] == e.run_id for r in dp)
    # every forecast row sent so far: its run was published (max LASTCHANGED) by the cursor
    for t in ("predispatchprice", "pdpasaregionsolution"):
        assert max(r["LASTCHANGED"] for r in read(tmp_path, f"nem.{t}", e)) <= "2026-06-22 00:00:00"

    e.set_speed(600)                      # 10 simulated minutes per real second
    e.play()
    for _ in range(60):                   # 3 real seconds -> 30 simulated minutes
        e.tick(0.05)
    assert e.cursor == pd.Timestamp("2026-06-22 00:30")
    dp = read(tmp_path, "nem.dispatchprice", e)
    assert max(r["SETTLEMENTDATE"] for r in dp) == "2026-06-22 00:30:00"
    e.send_control(force=True)
    ctl = read(tmp_path, "replay.control", e)[-1]
    assert ctl["view_time"] == "2026-06-22 00:30:00" and ctl["run_id"] == e.run_id


def test_jump_back_is_instant_and_forward_catches_up(root, tmp_path):
    e = engine(root, tmp_path)
    e.new_run("2026-06-22 00:00", "2026-06-23 00:00", lookback_days=1)
    for _ in range(200):
        e.tick(0.05)
    e.jump("2026-06-22 12:00")            # forward past the frontier: sends the gap at full speed
    e.tick(0.05)
    while e.phase == "catching up":
        e.tick(0.05)
    assert e.frontier >= pd.Timestamp("2026-06-22 12:00")
    sent = e.sent
    e.jump("2026-06-22 06:00")            # back: nothing to send, the dashboard just shows an earlier time
    e.tick(0.05)
    assert e.sent == sent
    assert e.state()["view_time"] == "2026-06-22 06:00:00"
    e.step(1)
    assert e.state()["cursor"] == "2026-06-22 06:05:00"


def test_buffer_ahead_and_new_run_gets_new_id(root, tmp_path):
    e = engine(root, tmp_path)
    e.new_run("2026-06-22 00:00", "2026-06-22 06:00", lookback_days=1)
    first = e.run_id
    e.set_buffer(True)
    for _ in range(500):
        e.tick(0.05)
    assert e.frontier == pd.Timestamp("2026-06-22 06:00") and e.idx == len(e.batches)
    assert e.state()["view_time"] == "2026-06-22 00:00:00"   # the view stays at the cursor
    import time
    time.sleep(1.1)                                           # run ids are per second
    e.new_run("2026-06-22 00:00", "2026-06-22 06:00", lookback_days=1)
    assert e.run_id != first


def test_dispatch_tables_of_one_interval_go_together(root, tmp_path):
    e = engine(root, tmp_path)
    e.new_run("2026-06-22 00:00", "2026-06-22 01:00", lookback_days=1)
    order = [(b[0], b[1]) for b in e.batches]
    i = order.index((pd.Timestamp("2026-06-22 00:30"), "dispatchprice"))
    assert [t for _, t in order[i:i + 3]] == ["dispatchprice", "dispatchregionsum", "dispatchinterconnectorres"]


def test_market_notices_sent_when_issued(root, tmp_path):
    e = engine(root, tmp_path)
    e.new_run("2026-06-22 00:00", "2026-06-23 00:00", lookback_days=3)
    assert e.counts["market_notices"] == 3                      # notice 2 appears in both files: once
    while e.phase == "lookback":
        e.tick(0.05)
    n = read(tmp_path, "nem.market_notices", e)
    assert [r["notice_id"] for r in n] == ["1"]                 # 21 Jun 18:02 is before the start
    e.jump("2026-06-22 07:00")
    for _ in range(50):
        e.tick(0.05)
    n = read(tmp_path, "nem.market_notices", e)
    assert [r["notice_id"] for r in n] == ["1", "2"]            # 07:10 not yet published at 07:00
    assert n[0]["created_at_nem"] == "2026-06-21 18:02:11" and n[0]["reason_text"] == "LOR1 in SA\nline 2"
    assert n[1]["reason_text"] in ("x", None) and n[1]["run_id"] == e.run_id
