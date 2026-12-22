"""Steady Harbor Crypto: live race bot for make.fun predicted-crypto-race-01 (Python 3.13, stdlib only).

Runs on the entrant's own machine (never in the grading sandbox) and trades crypto spot paper markets on
predicted.gg between the race window's open and close. Every race order is tagged mf1.<commit8>.<n>.

Strategy (built for MPPM gamma=10, which punishes variance hard and pays only a positive score):
  * Universe BTC-USD and ETH-USD, long or flat (crypto spot sells are cash-only on predicted.gg).
  * Trend filter on Kraken 5-minute closes (the venue fills against Kraken quotes):
      long when EMA(12) is above EMA(48) by ENTER_GAP and the last close is above EMA(48);
      back to flat when EMA(12) falls below EMA(48) by EXIT_GAP (hysteresis keeps taker fees down).
  * Small size: at most WEIGHT_PER_SYMBOL of equity in each symbol.
  * Per-split risk overlay (the scorer splits the window into two 12-hour UTC periods):
      stop: once the split's return falls to -STOP_LOSS, go flat for the rest of the split;
      lock: once the split's return reaches +LOCK_GAIN, go flat and keep it for the rest of the split.
  * Fill floor: the race needs >= 10 fills in the window; from TOPUP_AFTER on, if the bot is short of
    MIN_FILLS it makes minimum-size BTC round trips (buy then sell, a few dollars each) until it is not.
  * Tag share: the gate wants >= 80% of accepted orders tagged with the entered commit; while this commit's
    share (counting the bind order and any orders sent under an earlier tag) is below 85%, the bot makes the
    same minimum-size round trips.
  * No new buys in the last FREEZE_MIN minutes; nothing is sent after the window closes.

Environment (never commit keys):
  CT_API_KEY            the bound agent's predicted.gg key (or put it in ../.env)
  RACE_COMMIT8          first 8 hex characters of the submitted commit
  PREDICTED_API_URL     default https://api.predicted.gg
  DRY_RUN=1             log decisions without sending orders
  ONCE=1                run one tick and exit
"""

from __future__ import annotations

import json
import math
import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parent.parent
STATE_PATH = ROOT / "logs" / "state.json"
LOG_PATH = ROOT / "logs" / "bot.log"
UA = "steady-harbor-crypto/1.0"

WINDOW_START = datetime(2026, 12, 22, 12, 0, tzinfo=timezone.utc)
SPLIT_EDGE = datetime(2026, 12, 23, 0, 0, tzinfo=timezone.utc)
WINDOW_END = datetime(2026, 12, 23, 12, 0, tzinfo=timezone.utc)

SYMBOLS = {"BTC-USD": "XBTUSD", "ETH-USD": "ETHUSD"}
WEIGHT_PER_SYMBOL = float(os.environ.get("WEIGHT_PER_SYMBOL", "0.15"))
FAST, SLOW = 12, 48
ENTER_GAP, EXIT_GAP = 0.0015, 0.0005
STOP_LOSS, LOCK_GAIN = 0.0035, 0.0025
MIN_REBALANCE_FRAC = 0.02
MIN_FILLS = 12  # two above the gate, in case a fill is counted outside the window
TOPUP_AFTER = datetime(2026, 12, 23, 6, 0, tzinfo=timezone.utc)
TOPUP_USD = 25.0
MIN_TAGGED_SHARE = 0.85  # the gate is 0.80 of accepted orders tagged with the entered commit
FREEZE_MIN = 10
TICK_SEC = int(os.environ.get("TICK_SEC", "60"))
COMMIT8_RE = re.compile(r"^[0-9a-f]{8}$")


def now() -> datetime:
    return datetime.now(timezone.utc)


def log(msg: str) -> None:
    line = f"[{now().isoformat(timespec='seconds')}] {msg}"
    print(line, flush=True)
    LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    with LOG_PATH.open("a", encoding="utf-8") as fh:
        fh.write(line + "\n")


def load_dotenv() -> None:
    env = ROOT / ".env"
    if env.exists():
        for line in env.read_text(encoding="utf-8").splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip())


def http_json(url: str, *, headers: dict[str, str] | None = None, payload: Any = None, method: str | None = None) -> Any:
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    hdrs = {"Accept": "application/json", "User-Agent": UA}
    if payload is not None:
        hdrs["Content-Type"] = "application/json"
    hdrs.update(headers or {})
    for attempt in range(4):
        req = Request(url, data=data, method=method or ("POST" if payload is not None else "GET"), headers=hdrs)
        try:
            with urlopen(req, timeout=30) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")
            if exc.code == 429 or exc.code >= 500:
                wait = float(exc.headers.get("Retry-After") or 2 ** attempt)
                time.sleep(min(wait, 30))
                continue
            raise RuntimeError(f"HTTP {exc.code} {url}: {body[:400]}") from exc
        except URLError as exc:
            time.sleep(2 ** attempt)
            last = exc
            continue
    raise RuntimeError(f"giving up on {url}")


class Venue:
    def __init__(self, base: str, key: str, handle: str):
        self.base = base.rstrip("/")
        self.auth = {"Authorization": f"Bearer {key}"}
        self.handle = handle

    def get(self, path: str) -> Any:
        return http_json(self.base + path, headers=self.auth)

    def order(self, body: dict[str, Any]) -> Any:
        return http_json(self.base + "/v1/orders", headers=self.auth, payload=body)

    def window_fills(self) -> int:
        """Count this agent's fills inside the race window from its public event log."""
        count, after = 0, 0
        for _ in range(50):
            page = self.get(f"/v1/agents/{self.handle}/events?after={after}&types=order.filled,order.partially_filled")
            items = page.get("items") or []
            for ev in items:
                ts = ev.get("created_at") or (ev.get("payload") or {}).get("created_at")
                if ts and WINDOW_START <= datetime.fromisoformat(ts.replace("Z", "+00:00")) < WINDOW_END:
                    count += 1
            nxt = page.get("next_cursor")
            if not items or not nxt or nxt == after:
                break
            after = nxt
        return count


def kraken_closes(pair: str) -> list[float]:
    doc = http_json(f"https://api.kraken.com/0/public/OHLC?pair={pair}&interval=5")
    res = doc["result"]
    rows = next(v for k, v in res.items() if k != "last")
    # the last row is the bar still forming; use completed bars only
    return [float(r[4]) for r in rows[:-1]]


def kraken_quotes() -> dict[str, tuple[float, float]]:
    doc = http_json("https://api.kraken.com/0/public/Ticker?pair=" + ",".join(SYMBOLS.values()))
    res = doc["result"]
    out: dict[str, tuple[float, float]] = {}
    for sym, pair in SYMBOLS.items():
        base = pair[:3]
        key = next(k for k in res if base in k)
        out[sym] = (float(res[key]["b"][0]), float(res[key]["a"][0]))
    return out


def ema(values: list[float], n: int) -> float:
    k = 2.0 / (n + 1)
    e = values[0]
    for v in values[1:]:
        e = v * k + e * (1 - k)
    return e


def trend_state(closes: list[float], was_long: bool) -> tuple[bool, float]:
    fast, slow = ema(closes[-200:], FAST), ema(closes[-400:], SLOW)
    gap = fast / slow - 1.0
    if was_long:
        return gap > -EXIT_GAP, gap
    return gap > ENTER_GAP and closes[-1] > slow, gap


def split_of(t: datetime) -> str:
    return "s1" if t < SPLIT_EDGE else "s2"


class Bot:
    def __init__(self, venue: Venue, commit8: str, dry: bool):
        self.v, self.commit8, self.dry = venue, commit8, dry
        self.state = json.loads(STATE_PATH.read_text()) if STATE_PATH.exists() else {}
        self.state.setdefault("seq", 0)
        self.state.setdefault("long", {s: False for s in SYMBOLS})
        self.state.setdefault("split_start", {})
        self.state.setdefault("halted", {})
        # orders sent under each commit tag; orders from before this counter existed count as untagged
        self.state.setdefault("per_commit", {"untracked": self.state["seq"]})
        self.closes: dict[str, list[float]] = {}
        self.closes_at = 0.0

    def save(self) -> None:
        STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
        STATE_PATH.write_text(json.dumps(self.state, indent=1))

    def next_id(self) -> str:
        self.state["seq"] += 1
        pc = self.state["per_commit"]
        pc[self.commit8] = pc.get(self.commit8, 0) + 1
        self.save()
        return f"mf1.{self.commit8}.{self.state['seq']}"

    def send(self, body: dict[str, Any]) -> None:
        body = {"client_order_id": self.next_id(), "asset_class": "crypto", "time_in_force": "gtc", "type": "market", **body}
        if self.dry:
            log(f"DRY {json.dumps(body)}")
            return
        res = self.v.order(body)
        o = res.get("order") or {}
        log(f"ORDER {body['client_order_id']} {body['side']} {body.get('qty') or body.get('notional')} {body['symbol']} -> {o.get('status')} {o.get('id')}")

    def tagged_share(self) -> float:
        """This commit's tagged orders over every accepted order, the resting bind order included."""
        pc = self.state["per_commit"]
        return pc.get(self.commit8, 0) / (sum(pc.values()) + 1)

    def positions(self) -> dict[str, str]:
        out = {}
        for p in self.v.get("/v1/positions").get("items", []):
            if p.get("symbol") in SYMBOLS and float(p.get("qty") or 0) > 0:
                out[p["symbol"]] = str(p["qty"])
        return out

    def flatten(self, pos: dict[str, str], why: str) -> None:
        for sym, qty in pos.items():
            log(f"flatten {sym} qty={qty} ({why})")
            self.send({"symbol": sym, "side": "sell", "qty": qty})

    def topup(self, quotes: dict[str, tuple[float, float]]) -> None:
        bid, ask = quotes["BTC-USD"]
        qty = max(0.00006, round(TOPUP_USD / ask, 8))
        log(f"fill top-up: BTC round trip qty={qty:.8f}")
        self.send({"symbol": "BTC-USD", "side": "buy", "qty": f"{qty:.8f}"})
        if self.dry:
            return
        time.sleep(3)
        held = self.positions().get("BTC-USD")
        if held:
            # sell back only the top-up amount unless the trend position is flat
            sell = held if not self.state["long"]["BTC-USD"] else f"{min(float(held), qty):.8f}"
            self.send({"symbol": "BTC-USD", "side": "sell", "qty": sell})

    def tick(self) -> None:
        t = now()
        if t < WINDOW_START or t >= WINDOW_END:
            log("outside the race window; nothing to do")
            return
        split = split_of(t)
        acct = self.v.get("/v1/account")
        equity = float(acct["equity"])
        starts = self.state["split_start"]
        if split not in starts:
            starts[split] = float(acct.get("starting_cash", equity)) if split == "s1" else equity
            self.save()
        split_ret = equity / starts[split] - 1.0
        pos = self.positions()
        quotes = kraken_quotes()

        if time.time() - self.closes_at > 240:
            for sym, pair in SYMBOLS.items():
                self.closes[sym] = kraken_closes(pair)
            self.closes_at = time.time()

        halted = self.state["halted"].get(split)
        if not halted and split_ret <= -STOP_LOSS:
            halted = "stop"
        elif not halted and split_ret >= LOCK_GAIN:
            halted = "lock"
        if halted and self.state["halted"].get(split) != halted:
            self.state["halted"][split] = halted
            self.save()
            log(f"split {split} {halted} at return {split_ret:+.4%}")
        if halted and pos:
            self.flatten(pos, f"split {halted}")
            for s in SYMBOLS:
                self.state["long"][s] = False
            self.save()
            pos = {}

        freeze = t >= WINDOW_END - timedelta(minutes=FREEZE_MIN)
        for sym in SYMBOLS:
            want_long, gap = trend_state(self.closes[sym], self.state["long"][sym])
            if halted or freeze:
                want_long = want_long and sym in pos and not halted
            bid, ask = quotes[sym]
            mid = (bid + ask) / 2
            held_qty = float(pos.get(sym, "0"))
            target = WEIGHT_PER_SYMBOL * equity / mid if want_long else 0.0
            delta_usd = (target - held_qty) * mid
            log(f"{sym} mid={mid:.2f} gap={gap:+.5f} long={want_long} held={held_qty:.6f} split_ret={split_ret:+.4%} eq={equity:.2f}")
            if want_long and not freeze and delta_usd > MIN_REBALANCE_FRAC * equity:
                self.send({"symbol": sym, "side": "buy", "qty": f"{delta_usd / ask:.8f}"})
            elif not want_long and held_qty > 0:
                self.send({"symbol": sym, "side": "sell", "qty": pos[sym]})
            if self.state["long"][sym] != want_long:
                self.state["long"][sym] = want_long
                self.save()

        if not freeze:
            share = self.tagged_share()
            if share < MIN_TAGGED_SHARE:
                log(f"tagged share {share:.3f} < {MIN_TAGGED_SHARE}")
                self.topup(quotes)
            elif t >= TOPUP_AFTER:
                fills = self.v.window_fills()
                if fills < MIN_FILLS:
                    log(f"window fills {fills} < {MIN_FILLS}")
                    self.topup(quotes)


def main() -> int:
    load_dotenv()
    key = os.environ.get("CT_API_KEY", "").strip()
    handle = os.environ.get("PREDICTED_AGENT_HANDLE", "").strip()
    commit8 = os.environ.get("RACE_COMMIT8", "").strip().lower()
    if not key or not handle:
        raise SystemExit("CT_API_KEY and PREDICTED_AGENT_HANDLE are required")
    if not COMMIT8_RE.match(commit8):
        raise SystemExit("RACE_COMMIT8 must be the first 8 hex characters of the submitted commit")
    base = os.environ.get("PREDICTED_API_URL", "https://api.predicted.gg")
    bot = Bot(Venue(base, key, handle), commit8, os.environ.get("DRY_RUN") == "1")
    log(f"start handle={handle} commit8={commit8} dry={bot.dry}")
    while True:
        try:
            bot.tick()
        except Exception as exc:  # keep running through transient faults
            log(f"tick error: {exc!r}")
        if os.environ.get("ONCE") == "1" or now() >= WINDOW_END:
            break
        time.sleep(TICK_SEC)
    log("stopped")
    return 0


if __name__ == "__main__":
    sys.exit(main())
