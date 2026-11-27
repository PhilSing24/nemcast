"""NEMCast replay: plays past AEMO data into Kafka as if AEMO were publishing it live.

    python replay/replay.py                                   # dry run: messages go to replay_out/*.jsonl
    python replay/replay.py --sink kafka --broker HOST:9092   # real Kafka
    python replay/replay.py --sink kafka --broker HOST:9092 --topic-prefix test.   # test topics

Then open http://localhost:8765 (opens by itself) to pick a period and play, pause, step, jump, change speed.

How it works
  * A run = a period (e.g. 21 Jun 00:00 .. 23 Jun 00:00) + a lookback (default 30 days before it).
    Every message carries the run's run_id, so a new run never mixes with older ones (no deletes needed).
  * Each row is sent when AEMO had published it, the same rule as the training set:
      dispatch tables (price, region summary, interconnectors): at their SETTLEMENTDATE (interval end)
      forecast tables (predispatch price / region summary, PDPASA): the whole run at max(LASTCHANGED) of the run
      market notices: each notice at its created_at_nem (when AEMO issued it). Read from every
        data/processed/market_notices/*.parquet (MMSDM history + NEMWeb collection); skipped if none.
  * The lookback is sent at full speed when the run starts; then a simulated clock (the cursor) moves at
    the chosen speed and everything published up to the cursor is sent.
  * Two times are reported on the control topic, for the dashboard:
      frontier  = everything published up to here has been sent (data + model can be computed up to here)
      view_time = what the dashboard should show = min(cursor, frontier)
    Going back is instant (the dashboard just shows an earlier view_time); going forward past the frontier
    sends the missing part at full speed. "Buffer ahead" sends the whole period at full speed in the
    background so every jump is instant.

Topics: <prefix><table> (e.g. nem.dispatchprice) + the control topic (default replay.control).
One message = one row as JSON (CaféBot format JSONEachRow), times as 'YYYY-MM-DD HH:MM:SS' in NEM time
(UTC+10, no daylight saving), plus "run_id".

Needs: pip install pandas pyarrow   (+ confluent-kafka for --sink kafka)
"""
import argparse
import glob
import json
import threading
import time
import webbrowser
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pandas as pd
import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.dataset as pads

HERE = Path(__file__).resolve().parent
NEM_TZ = "Etc/GMT-10"                      # fixed UTC+10
FMT = "%Y-%m-%d %H:%M:%S"
DEFAULT_PATTERN = "{root}/{t}/{t}_20230101_20261031.parquet"

# table -> how its publication time is found, and the column used as Kafka key
TABLES = {
    "dispatchprice":             {"kind": "interval", "time": "SETTLEMENTDATE", "key": "REGIONID"},
    "dispatchregionsum":         {"kind": "interval", "time": "SETTLEMENTDATE", "key": "REGIONID"},
    "dispatchinterconnectorres": {"kind": "interval", "time": "SETTLEMENTDATE", "key": "INTERCONNECTORID"},
    "predispatchprice":          {"kind": "run", "run": "PREDISPATCHSEQNO", "key": "REGIONID"},
    "predispatchregionsum":      {"kind": "run", "run": "PREDISPATCHSEQNO", "key": "REGIONID"},
    "pdpasaregionsolution":      {"kind": "run", "run": "RUN_DATETIME", "key": "REGIONID"},
    "market_notices":            {"kind": "event", "time": "created_at_nem", "key": "type_id",
                                  "glob": "{root}/market_notices/*.parquet", "optional": True},
}
MAX_ROWS_PER_TICK = 5000                  # keeps the control page responsive while sending at full speed


# ---------------------------------------------------------------- data
def ts(x):
    return pd.Timestamp(x).floor("s")


def read_window(path, col, lo, hi):
    """Rows with lo < col <= hi (naive NEM times), read with a parquet filter, times returned naive NEM."""
    ds = pads.dataset(path)
    typ = ds.schema.field(col).type

    def scalar(t):
        t = pd.Timestamp(t)
        if getattr(typ, "tz", None):
            t = t.tz_localize(NEM_TZ)
        return pa.scalar(t, type=typ)

    tab = ds.to_table(filter=(pc.field(col) > scalar(lo)) & (pc.field(col) <= scalar(hi)))
    df = tab.to_pandas()
    for c in df.columns:
        if isinstance(df[c].dtype, pd.DatetimeTZDtype):
            df[c] = df[c].dt.tz_convert(NEM_TZ).dt.tz_localize(None)
    return df


def to_lines(df):
    """DataFrame -> one JSON line per row (times as text, NaN/NaT -> null)."""
    out = df.copy()
    for c in out.columns:
        if pd.api.types.is_datetime64_any_dtype(out[c]):
            out[c] = out[c].dt.strftime(FMT)
    text = out.to_json(orient="records", lines=True, force_ascii=False)
    return text.splitlines()


def read_events(root, spec, lo, hi):
    """Small event tables (market notices): every matching file, all columns as text, de-duplicated by the
    first column, kept when lo < time <= hi. The time column is text in the files; parsed here."""
    files = sorted(glob.glob(spec["glob"].format(root=root)))
    if not files:
        return None
    df = pd.concat([pd.read_parquet(f).astype("string") for f in files], ignore_index=True)
    df = df.drop_duplicates(df.columns[0], keep="last")
    df[spec["time"]] = pd.to_datetime(df[spec["time"]].where(df[spec["time"]].str.len() > 0), errors="coerce")
    return df[(df[spec["time"]] > lo) & (df[spec["time"]] <= hi)]


def load_batches(root, pattern, start, end, lookback_days, log=print):
    """All messages of a run, grouped by publication time: [(pub_time, table, [json lines], [keys]), ...]."""
    lo = start - pd.Timedelta(days=lookback_days)
    batches, counts = [], {}
    for t, spec in TABLES.items():
        path = pattern.format(root=root, t=t)
        if spec["kind"] == "event":
            df = read_events(root, spec, lo, end)
            if df is None:
                log(f"  {t:28s} (no files: skipped)")
                continue
            df["_pub"] = df[spec["time"]]
        elif spec["kind"] == "interval":
            df = read_window(path, spec["time"], lo, end)
            df["_pub"] = df[spec["time"]]
        else:
            # a run is published when its last row is: max(LASTCHANGED) over the run (as in training)
            df = read_window(path, "LASTCHANGED", lo - pd.Timedelta(days=1), end + pd.Timedelta(days=1))
            df["_pub"] = df.groupby(spec["run"])["LASTCHANGED"].transform("max")
            df = df[(df["_pub"] > lo) & (df["_pub"] <= end)]
        df = df.sort_values("_pub", kind="stable")
        pub = df.pop("_pub")
        lines = to_lines(df)
        keys = df[spec["key"]].astype(str).tolist() if spec["key"] in df else [None] * len(df)
        counts[t] = len(df)
        pos = 0
        for p, n in pub.groupby(pub, sort=True).size().items():
            batches.append((p, t, lines[pos:pos + n], keys[pos:pos + n]))
            pos += n
        log(f"  {t:28s} {len(df):>9,} rows")
    order = {t: i for i, t in enumerate(TABLES)}       # same moment: dispatch tables first, in a fixed order
    batches.sort(key=lambda b: (b[0], order[b[1]]))
    return batches, counts


# ---------------------------------------------------------------- sinks
class JsonlSink:
    """Dry run: append each message to <out>/<topic>.jsonl (open them to see exactly what Kafka would get)."""
    name = "jsonl"

    def __init__(self, out):
        self.out = Path(out)
        self.out.mkdir(parents=True, exist_ok=True)
        self.files = {}

    def send(self, topic, value, key=None):
        f = self.files.get(topic)
        if f is None:
            f = self.files[topic] = open(self.out / f"{topic}.jsonl", "a", encoding="utf-8")
        f.write(value + "\n")

    def flush(self):
        for f in self.files.values():
            f.flush()


class KafkaSink:
    name = "kafka"

    def __init__(self, broker, user=None, password=None):
        from confluent_kafka import Producer
        conf = {"bootstrap.servers": broker, "linger.ms": 50, "queue.buffering.max.messages": 500000}
        if user:
            conf.update({"security.protocol": "SASL_SSL", "sasl.mechanisms": "PLAIN",
                         "sasl.username": user, "sasl.password": password})
        self.p = Producer(conf)
        self.errors = 0

    def _cb(self, err, msg):
        if err is not None:
            self.errors += 1

    def send(self, topic, value, key=None):
        while True:
            try:
                self.p.produce(topic, value=value.encode(), key=key.encode() if key else None, callback=self._cb)
                break
            except BufferError:                       # local queue full: let it drain
                self.p.poll(0.2)
        self.p.poll(0)

    def flush(self):
        self.p.flush(10)


# ---------------------------------------------------------------- engine
class Engine:
    """The replay state. tick(dt) advances it by dt wall seconds; commands come from the control page."""

    def __init__(self, sink, root, pattern, prefix, control_topic, bookmarks_file):
        self.sink, self.root, self.pattern = sink, root, pattern
        self.prefix, self.control_topic = prefix, control_topic
        self.bookmarks_file = Path(bookmarks_file)
        self.lock = threading.RLock()
        self.run_id = None
        self.batches, self.counts = [], {}
        self.idx = 0
        self.start = self.end = self.cursor = self.frontier = None
        self.playing, self.speed, self.buffer_ahead = False, 60.0, False
        self.phase, self.message, self.sent = "idle", "Pick a period and start a run", 0
        self.last_control = 0.0

    # ---- commands
    def new_run(self, start, end, lookback_days=30):
        start, end = ts(start), ts(end)
        if end <= start:
            raise ValueError("the end must be after the start")
        with self.lock:
            self.playing = False
            self.phase, self.message = "loading", "Reading the parquet files…"
            self.batches, self.idx, self.sent = [], 0, 0
        t0 = time.time()
        batches, counts = load_batches(self.root, self.pattern, start, end, lookback_days)
        with self.lock:
            self.run_id = "demo_" + datetime.now().strftime("%Y%m%d_%H%M%S")
            self.batches, self.counts, self.idx = batches, counts, 0
            self.start, self.end, self.cursor = start, end, start
            self.frontier = start - pd.Timedelta(days=lookback_days)
            self.lookback_days = lookback_days
            self.phase = "lookback"
            self.message = f"Loaded {sum(counts.values()):,} rows in {time.time() - t0:.0f} s; sending the lookback"
        self.send_control(force=True)

    def play(self):
        with self.lock:
            if self.run_id and self.cursor < self.end:
                self.playing = True

    def pause(self):
        with self.lock:
            self.playing = False

    def set_speed(self, s):
        with self.lock:
            self.speed = max(0.1, float(s))

    def set_buffer(self, on):
        with self.lock:
            self.buffer_ahead = bool(on)

    def jump(self, t):
        with self.lock:
            if self.run_id:
                self.cursor = min(max(ts(t), self.start), self.end)
        self.send_control(force=True)

    def step(self, n):
        with self.lock:
            if self.run_id:
                self.playing = False
                c = self.cursor.floor("5min") + pd.Timedelta(minutes=5 * int(n))
                self.cursor = min(max(c, self.start), self.end)
        self.send_control(force=True)

    # ---- bookmarks
    def bookmarks(self):
        try:
            return json.loads(self.bookmarks_file.read_text())
        except (OSError, ValueError):
            return []

    def add_bookmark(self, name, t=None):
        bms = [b for b in self.bookmarks() if b["name"] != name]
        bms.append({"name": name, "time": ts(t or self.cursor).strftime(FMT)})
        self.bookmarks_file.write_text(json.dumps(sorted(bms, key=lambda b: b["time"]), indent=1))

    def del_bookmark(self, name):
        self.bookmarks_file.write_text(json.dumps([b for b in self.bookmarks() if b["name"] != name], indent=1))

    # ---- clock
    def tick(self, dt):
        """Advance by dt wall seconds: move the cursor if playing, then send what is due."""
        with self.lock:
            if not self.run_id or self.phase == "loading":
                return
            phase_before = self.phase
            if self.playing:
                self.cursor = min(self.end, self.cursor + pd.Timedelta(seconds=dt * self.speed))
                if self.cursor >= self.end:
                    self.playing = False
            target = self.end if self.buffer_ahead else self.cursor
            rows = 0
            while self.idx < len(self.batches) and self.batches[self.idx][0] <= target and rows < MAX_ROWS_PER_TICK:
                pub, table, lines, keys = self.batches[self.idx]
                topic = self.prefix + table
                head = '{"run_id":"%s",' % self.run_id
                for line, key in zip(lines, keys):
                    self.sink.send(topic, head + line[1:], key)
                rows += len(lines)
                self.sent += len(lines)
                self.frontier = pub
                self.idx += 1
            caught_up = self.idx >= len(self.batches) or self.batches[self.idx][0] > target
            if caught_up:
                self.frontier = max(self.frontier, min(target, self.end))
                if self.phase == "lookback":
                    self.phase, self.message = "ready", "Lookback sent. Press play."
                elif self.cursor >= self.end and self.frontier >= self.end:
                    self.phase, self.message = "done", "End of the period"
                elif self.phase in ("streaming", "catching up", "done") or self.cursor > self.start:
                    self.phase, self.message = "streaming", ""
            elif self.phase in ("ready", "streaming", "done"):
                self.phase, self.message = "catching up", "Sending at full speed to reach the cursor"
            changed = self.phase != phase_before
        self.send_control(force=changed)

    def view_time(self):
        return min(self.cursor, self.frontier) if self.cursor is not None else None

    def state(self):
        with self.lock:
            f = (lambda t: t.strftime(FMT) if t is not None else None)
            return {"run_id": self.run_id, "phase": self.phase, "message": self.message,
                    "start": f(self.start), "end": f(self.end), "cursor": f(self.cursor),
                    "frontier": f(self.frontier), "view_time": f(self.view_time()),
                    "playing": self.playing, "speed": self.speed, "buffer_ahead": self.buffer_ahead,
                    "sent": self.sent, "total": sum(self.counts.values()), "counts": self.counts,
                    "sink": self.sink.name, "bookmarks": self.bookmarks()}

    def send_control(self, force=False):
        """Tell the dashboard where we are (at most twice a second unless something changed)."""
        now = time.time()
        if not self.run_id or (not force and now - self.last_control < 0.5):
            return
        self.last_control = now
        s = self.state()
        msg = {k: s[k] for k in ("run_id", "phase", "start", "end", "cursor", "frontier", "view_time",
                                 "playing", "speed")}
        msg["sent_at"] = datetime.now().strftime(FMT)
        self.sink.send(self.control_topic, json.dumps(msg), self.run_id)
        self.sink.flush()


# ---------------------------------------------------------------- control page (http://localhost:PORT)
def make_handler(engine):
    page = (HERE / "control.html").read_bytes()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def reply(self, code, body, ctype="application/json"):
            data = body if isinstance(body, bytes) else json.dumps(body).encode()
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            if self.path == "/api/state":
                return self.reply(200, engine.state())
            return self.reply(200, page, "text/html; charset=utf-8")

        def do_POST(self):
            if self.path != "/api/cmd":
                return self.reply(404, {"error": "unknown"})
            try:
                c = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
                cmd = c.get("cmd")
                if cmd == "new_run":
                    threading.Thread(target=run_safely, daemon=True,
                                     args=(engine, c["start"], c["end"], int(c.get("lookback_days", 30)))).start()
                elif cmd == "play":
                    engine.play()
                elif cmd == "pause":
                    engine.pause()
                elif cmd == "speed":
                    engine.set_speed(c["value"])
                elif cmd == "buffer":
                    engine.set_buffer(c["on"])
                elif cmd == "jump":
                    engine.jump(c["time"])
                elif cmd == "step":
                    engine.step(c.get("n", 1))
                elif cmd == "bookmark_add":
                    engine.add_bookmark(c["name"], c.get("time"))
                elif cmd == "bookmark_del":
                    engine.del_bookmark(c["name"])
                else:
                    return self.reply(400, {"error": f"unknown command {cmd}"})
                return self.reply(200, engine.state())
            except Exception as e:                    # shown on the page
                return self.reply(400, {"error": str(e)})

    return Handler


def run_safely(engine, start, end, lookback_days):
    try:
        engine.new_run(start, end, lookback_days)
    except Exception as e:
        with engine.lock:
            engine.phase, engine.message = "error", f"Could not start the run: {e}"


def clock(engine, period=0.05):
    last = time.time()
    while True:
        time.sleep(period)
        now = time.time()
        try:
            engine.tick(now - last)
        except Exception as e:
            with engine.lock:
                engine.playing, engine.phase, engine.message = False, "error", f"Sending failed: {e}"
        last = now


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--root", default="data/processed", help="folder with one sub-folder per table")
    ap.add_argument("--pattern", default=DEFAULT_PATTERN, help="parquet path, {root} and {t} = table name")
    ap.add_argument("--sink", choices=["jsonl", "kafka"], default="jsonl")
    ap.add_argument("--out", default="replay_out", help="jsonl sink: output folder")
    ap.add_argument("--broker", help="kafka sink: HOST:PORT")
    ap.add_argument("--user")
    ap.add_argument("--password")
    ap.add_argument("--topic-prefix", default="nem.", help="data topics = prefix + table name")
    ap.add_argument("--control-topic", default="replay.control")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--no-browser", action="store_true")
    args = ap.parse_args()

    if args.sink == "kafka":
        if not args.broker:
            ap.error("--sink kafka needs --broker HOST:PORT")
        sink = KafkaSink(args.broker, args.user, args.password)
    else:
        sink = JsonlSink(args.out)
    engine = Engine(sink, args.root, args.pattern, args.topic_prefix, args.control_topic,
                    HERE / "bookmarks.json")
    threading.Thread(target=clock, args=(engine,), daemon=True).start()
    server = ThreadingHTTPServer(("127.0.0.1", args.port), make_handler(engine))
    url = f"http://localhost:{args.port}"
    where = f"Kafka {args.broker}" if args.sink == "kafka" else f"files in {args.out}/"
    print(f"Replay control page: {url}   (messages -> {where})   Ctrl+C to stop")
    if not args.no_browser:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        sink.flush()
        print("stopped")


if __name__ == "__main__":
    main()
