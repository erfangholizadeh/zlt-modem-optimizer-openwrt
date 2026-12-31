#!/usr/bin/env python3
"""
ZLT X28 band optimizer for OpenWrt (mralinp/zlt-x28-openwrt)
------------------------------------------------------------
Adapted from https://github.com/alinajafi-source/zlt-modem-optimizer (MIT License).
The original talks to the vendor firmware's /cgi-bin/http.cgi, which OpenWrt does not have.
This version uses SSH and OpenWrt's own Carrier settings (Network > Interfaces > wan > Carrier).

It changes ONLY: network mode, 4G band lock and 4G cell lock. The settings from before the run are kept on
the modem in the place OpenWrt's own Auto-tune uses, so they come back on Ctrl-C, on an error, when
you start this again after a run that was cut short (power loss, closed window), or with the
"Before auto-tune: Restore" button in the panel.

  python3 zlt_optimizer_openwrt.py            run it
  python3 zlt_optimizer_openwrt.py --check    only look: nothing is changed on the modem
"""
from __future__ import annotations

import argparse
import itertools
import os
import re
import subprocess
import sys
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

SUPPORTED = [1, 3, 5, 7, 8, 20, 28, 32, 38, 40, 41, 42, 43]  # the bands OpenWrt's 4G band lock accepts
TDD = [38, 40, 41, 42, 43]
FDD = [1, 3, 5, 7, 8, 20, 28]
MODES = {"auto": "5G/4G", "4g": "4G only", "5g": "5G only"}
MARGIN = 1.15  # one cell's speed swings between samples: a lock must beat automatic by 15% to be ranked above it
# Public speedtest.net servers in Iran, where most of these modems are used. Elsewhere, name nearer ones with --server.
SERVERS = ["sp.fanaptelecom.ir:8080", "speedtest1.pishgaman.net:8080", "asts.serverdnsprotect.com:8080",
           "speedtest.hostida.com.prod.hosts.ooklaserver.net:8080", "speedtest.parsabr.com.prod.hosts.ooklaserver.net:8080",
           "speedtest.asiatech.com.prod.hosts.ooklaserver.net:8080"]

# Paths on the modem (the offline test replaces them).
STATUS, AUTOTUNE = "/sbin/x28-modem-status", "/sbin/x28-autotune"
BAK, RUN = "/etc/x28-autotune.bak", "/etc/x28-autotune.running"


@dataclass(frozen=True)
class Config:
    label: str
    mode: str = "auto"
    bands: Tuple[int, ...] = ()
    cell: str = ""  # "<earfcn>:<pci>"

    def describe(self) -> str:
        band = "Band " + "+".join(map(str, self.bands)) if self.bands else "no band lock"
        return f"{MODES[self.mode]} | {band} | {'cell ' + self.cell if self.cell else 'no cell lock'}"


@dataclass
class Signal:
    rat: str = "-"
    band: str = "-"
    cell: str = "-"
    rsrp: Optional[float] = None
    rsrq: Optional[float] = None
    bw: float = 0.0
    nr_rsrp: Optional[float] = None
    cells: List[Tuple[str, str, Optional[float], Optional[float]]] = field(default_factory=list)
    nr_cells: List[str] = field(default_factory=list)


@dataclass
class Result:
    config: Config
    up: bool
    sig: Signal
    speeds: List[float]
    score: float = -999.0

    @property
    def speed(self) -> float:
        return sum(self.speeds) / len(self.speeds) if self.speeds else 0.0


def num(text: str) -> Optional[float]:
    try:
        return float(text)
    except ValueError:
        return None


def parse_status(text: str) -> Signal:
    s = Signal()
    for line in text.splitlines():
        f = line.split("\t")
        if f[0] == "rat" and len(f) > 1:
            s.rat = f[1]
        elif f[0] == "ca" and len(f) > 1:
            m = re.search(r"\(([\d.]+) MHz\)", f[1])
            s.bw = float(m[1]) if m else 0.0
        elif f[0] == "nrsig" and len(f) > 1:
            s.nr_rsrp = num(f[1])
        elif f[0] in ("serving", "cell") and len(f) >= 5:
            if f[0] == "serving" and s.cell == "-":
                s.cell, s.band, s.rsrp, s.rsrq = f[1], f[2], num(f[3]), num(f[4])
            s.cells.append((f[1], f[2], num(f[3]), num(f[4])))
        elif f[0] == "nrcell" and len(f) > 1:
            s.nr_cells.append(f[1])
    return s


class Modem:
    def __init__(self, host: str, key: str = "", known_hosts: str = "") -> None:
        # HostKeyAlias: another router at the same address must not clash with this one's key.
        self.cmd = ["ssh", "-o", "ConnectTimeout=8", "-o", "ServerAliveInterval=10", "-o", "ServerAliveCountMax=6",
                    "-o", "StrictHostKeyChecking=accept-new", "-o", "HostKeyAlias=x28-openwrt", "-o", "LogLevel=ERROR"]
        if known_hosts:
            self.cmd += ["-o", f"UserKnownHostsFile={known_hosts}"]
        if key and os.path.exists(os.path.expanduser(key)):
            self.cmd += ["-i", os.path.expanduser(key)]
        self.cmd.append(f"root@{host}")
        self.iface = "wan"
        self.servers = SERVERS
        self.urls: List[str] = []
        self.changed = False

    def sh(self, script: str, timeout: int = 60) -> str:
        try:
            p = subprocess.run(self.cmd + [script], stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=timeout)
        except subprocess.TimeoutExpired:
            raise RuntimeError("the modem did not answer in time")
        if p.returncode:
            raise RuntimeError((p.stderr or p.stdout).strip() or f"command failed on the modem (exit {p.returncode})")
        return p.stdout

    def connect(self) -> None:
        out = self.sh(f"""
[ -x {STATUS} ] && [ -x {AUTOTUNE} ] || {{ echo 'this is not the X28 OpenWrt image (or it is too old)' >&2; exit 3; }}
echo "iface $(uci -q show network | sed -n "s/^network\\.\\([^.]*\\)\\.proto='x28_mipc'$/\\1/p" | head -n 1)"
echo "auto $({AUTOTUNE} --state) $(cat /tmp/x28-plmn-scan.state 2>/dev/null)"
[ -z "$(uci changes network 2>/dev/null)" ] || echo staged
[ -e {RUN} ] && echo unfinished
exit 0""")
        m = re.search(r"^iface ([A-Za-z0-9_]+)$", out, re.M)
        if not m:
            raise RuntimeError("no cellular interface found on the modem")
        self.iface = m[1]
        if re.search(r"^auto .*running", out, re.M):
            raise RuntimeError("Auto-tune or a network search is running in the panel; wait for it to finish")
        if re.search(r"^staged$", out, re.M):
            raise RuntimeError("the panel has unsaved network changes; save or revert them first")
        self.unfinished = bool(re.search(r"^unfinished$", out, re.M))

    def signal(self) -> Signal:
        return parse_status(self.sh(STATUS))

    def current(self) -> str:
        return self.sh(f"uci -q show network.{self.iface} | grep -E '\\.(netmode|lteband_mode|lteband_list|celllock)=' | cut -d. -f3-; true").strip()

    def save(self) -> None:
        """Same format and place as x28-autotune's own backup, so its --restore and the panel's button can use it."""
        self.sh(f"""
umask 077; : > {BAK}.new
for o in roaming plmn celllock netmode lteband_mode lteband_list nrband_mode nrband_list; do
  case $o in
    *_list) for v in $(uci -q get network.{self.iface}.$o); do echo "add_list network.{self.iface}.$o=$v"; done ;;
    *) v="$(uci -q get network.{self.iface}.$o)" && echo "set network.{self.iface}.$o=$v" ;;
  esac
done >> {BAK}.new
mv {BAK}.new {BAK} && : > {RUN} && sync""")
        self.changed = True

    def wait_up(self) -> str:
        i = self.iface
        return f"""
up=0
for try in 1 2; do
  n=0; sleep 5
  until [ "$(ifstatus {i} | jsonfilter -e '@.up')" = true ] && [ -n "$(ifstatus {i} | jsonfilter -e '@["ipv4-address"][0].address')" ]; do
    [ $n -ge 90 ] && break 2
    sleep 1; n=$((n+1))
  done
  sleep 5
  mipc_wan_cli --data_call_get 2>/dev/null </dev/null | grep -q '"CID"' && {{ up=1; break; }}
  ifup {i}
done
echo "up=$up"
"""

    def apply(self, c: Config) -> Tuple[bool, Signal]:
        if c.mode not in MODES or any(b not in SUPPORTED for b in c.bands) or (c.cell and not re.fullmatch(r"\d{1,5}:\d{1,3}", c.cell)):
            raise ValueError("invalid configuration")
        w = f"network.{self.iface}"
        s = [f'[ -z "$(uci changes network 2>/dev/null)" ] || {{ echo "the panel has unsaved network changes" >&2; exit 4; }}',
             f"for o in celllock netmode lteband_mode lteband_list; do uci -q delete {w}.$o; done",
             f"uci set {w}.netmode={c.mode}", f"uci set {w}.lteband_mode={'allow' if c.bands else 'none'}"]
        s += [f"uci add_list {w}.lteband_list={b}" for b in c.bands]
        if c.cell:
            s.append(f"uci set {w}.celllock={c.cell}")
        out = self.sh("\n".join(s) + f"\nuci commit network && ifup {self.iface} || exit 5\n" + self.wait_up() + STATUS, timeout=300)
        return "up=1" in out, parse_status(out)

    def restore(self) -> bool:
        out = self.sh(f"{AUTOTUNE} --restore || exit 6\n" + self.wait_up(), timeout=300)
        self.changed = False
        return "up=1" in out

    def keep(self) -> None:
        """The chosen settings stay; the backup is left so the panel's Restore button still works."""
        self.sh(f"rm -f {RUN}")
        self.changed = False

    def find_servers(self) -> int:
        """Pin the servers that answer to their addresses: DNS may lag behind after each reconnect."""
        out = self.sh("for h in " + " ".join(self.servers) + """; do
 (curl -s -m 8 -o /dev/null -w "$h %{http_code} %{remote_ip}\\n" "http://$h/download?size=100000") & done; wait""")
        for h in self.servers:
            m = re.search(rf"^{re.escape(h)} 200 ([\d.]+)$", out, re.M)
            if m and len(self.urls) < 4:
                self.urls.append(f"http://{m[1]}:{h.rsplit(':', 1)[1]}/download?size=100000000")
        return len(self.urls)

    def measure(self, seconds: int, samples: int = 2) -> List[float]:
        """Download Mbit/s: two streams to every server at once, `samples` times. Other services on the modem may still be
        starting after a reconnect, so first wait (up to 40 s) until a small download works."""
        if not self.urls:
            return []
        small = self.urls[0].replace("size=100000000", "size=20000")
        urls = " ".join(f"'{u}'" for u in self.urls * 2)
        out = self.sh(f"""
n=0; until [ "$(curl -s -m 4 -o /dev/null -w '%{{http_code}}' '{small}')" = 200 ]; do n=$((n+1)); [ $n -ge 10 ] && break; sleep 1; done
for i in {' '.join(str(i) for i in range(samples))}; do
  (for u in {urls}; do curl -s -m {seconds} -o /dev/null -w '%{{speed_download}}\\n' "$u" & done; wait) |
    awk '{{ s += $1 }} END {{ printf "speed=%.1f\\n", s * 8 / 1000000 }}'
done""", timeout=60 + samples * (seconds + 5))
        return [float(x) for x in re.findall(r"^speed=([\d.]+)$", out, re.M)]

    def scan(self, seconds: int) -> Signal:
        out = self.sh(f"e=$(($(date +%s) + {seconds})); while :; do {STATUS}; [ $(date +%s) -ge $e ] && break; sleep 2; done", timeout=seconds + 40)
        s = parse_status(out)
        best: Dict[str, Tuple[str, str, Optional[float], Optional[float]]] = {}
        for c in s.cells:
            if c[0] not in best or (c[2] or -999) > (best[c[0]][2] or -999):
                best[c[0]] = c
        s.cells = sorted(best.values(), key=lambda c: c[2] or -999, reverse=True)
        s.nr_cells = sorted(set(s.nr_cells))
        return s


def candidates(scan: Signal, cell_locks: bool, full: bool) -> List[Config]:
    out = [Config("Automatic (no lock)")]
    seen = {(out[0].mode, out[0].bands, out[0].cell)}

    def add(label: str, mode: str, bands=(), cell: str = "") -> None:
        key = (mode, tuple(sorted(bands)), cell)
        if key not in seen:
            seen.add(key)
            out.append(Config(label, *key))

    add("4G only (no lock)", "4g")
    found = {int(c[1]) for c in scan.cells if c[1].isdigit() and int(c[1]) in SUPPORTED}
    for b in (1, 3, 7, 20, 28, 8, 5):  # few bands seen: add common ones, as the original does
        if len(found) >= 3:
            break
        found.add(b)
    core = sorted(found)
    # With 5G on air a band lock keeps 5G allowed: the original's "4G only" locks would give the 5G carrier up.
    nr = bool(scan.nr_cells) or scan.nr_rsrp is not None or scan.rat in ("endc", "nr")
    mode, name = ("auto", "5G/4G") if nr else ("4g", "4G")
    for size in (1, 2, 3):
        for combo in itertools.combinations(core if size == 1 else core[:5], size):
            add(f"{name} + Band {'+'.join(map(str, combo))}", mode, combo)
    if len(core) >= 4:
        add(f"{name} + Band {'+'.join(map(str, core))}", mode, core)
    if full:
        for b in SUPPORTED:
            if b not in core and b != 32:  # band 32 is downlink only: it cannot carry a connection by itself
                add(f"{name} + Band {b}", mode, [b])
        add("4G FDD only", "4g", FDD)
        add("4G TDD only", "4g", TDD)
        if nr:
            add("5G only", "5g")
    if cell_locks:
        for cell, band, *_ in [c for c in scan.cells if c[1].isdigit() and int(c[1]) in SUPPORTED][:3]:
            add(f"{name} + cell {cell} (B{band})", mode, (), cell)
    return out


def score(r: Result) -> float:
    """The original's signal score without SINR and CQI, which OpenWrt does not report. Used only without speed tests."""
    if not r.up or r.sig.rsrp is None:
        return -999.0
    return round((r.sig.rsrq if r.sig.rsrq is not None else -20) * 2.5 + (r.sig.rsrp + 110) * 1.2 + min(r.sig.bw, 80) * 0.06, 1)


def rank(results: List[Result], by_speed: bool) -> List[Result]:
    key = (lambda r: (r.up, r.speed)) if by_speed else (lambda r: (r.up, r.score))
    out = sorted(results, key=key, reverse=True)
    auto = next((r for r in out if r.config.mode == "auto" and not r.config.bands and not r.config.cell), None)
    if by_speed and auto and auto.up and out[0] is not auto and out[0].speed < auto.speed * MARGIN:
        out.remove(auto)
        out.insert(0, auto)
    return out


def g(v: Optional[float]) -> str:
    return "-" if v is None else f"{v:g}"


def show(s: Signal) -> None:
    names = {"lte": "4G", "lte_ca": "4G+", "endc": "5G+4G", "nr": "5G"}
    print(f"  Live: {names.get(s.rat, s.rat)} | band {s.band} | cell {s.cell} | RSRP {g(s.rsrp)} | RSRQ {g(s.rsrq)}"
          f" | carriers {g(s.bw) + ' MHz' if s.bw else 'no aggregation'} | 5G RSRP {g(s.nr_rsrp)}")


def table(results: List[Result], active: int, by_speed: bool) -> None:
    print("\n" + "=" * 92)
    print(f"{'#':>2}     {'Configuration':<34} {'Speed Mbit/s':>14} {'RSRP':>7} {'RSRQ':>6} {'MHz':>5} {'5G':>4} {'Score':>7}")
    print("-" * 92)
    for i, r in enumerate(results):
        speed = f"{r.speed:.0f} ({'/'.join(f'{x:.0f}' for x in r.speeds)})" if r.speeds else "-"
        if not r.up:
            speed = "no connection"
        print(f"{i + 1:>2} {'>>>' if i == active else '   '} {r.config.label:<34} {speed:>14} {g(r.sig.rsrp):>7} {g(r.sig.rsrq):>6} "
              f"{g(r.sig.bw or None):>5} {'yes' if r.up and r.sig.rat in ('endc', 'nr') else '-':>4} {g(r.score) if r.score > -999 else '-':>7}")
    print("=" * 92)
    if by_speed:
        print("Ranked by speed. A lock is put above Automatic only when it is at least 15% faster.")


def ask(text: str, default: str) -> str:
    return input(f"{text} [{default}]: ").strip().lower() or default


def menu(m: Modem, res: List[Result], by_speed: bool) -> None:
    def use(i: int) -> None:
        print(f"\nApplying #{i + 1}: {res[i].config.describe()} ...")
        up, sig = m.apply(res[i].config)
        show(sig) if up else print("  No connection with this one: choose another, or r to revert.")

    active = 0
    use(0)
    while True:
        print(f"\n  [n] next  [p] previous  [1-{len(res)}] jump  [s] table  [c] live signal  [r] revert and exit  [q] keep and exit")
        c = input("Choose: ").strip().lower()
        if c == "q":
            m.keep()
            print(f"Kept: {res[active].config.describe()}")
            print("To undo later: panel > Network > Interfaces > wan > Carrier > Before auto-tune > Restore")
            return
        if c == "r":
            print("Putting the original settings back ...")
            print("Done." if m.restore() else "Settings are back, but there is no connection yet.")
            return
        if c == "s":
            table(res, active, by_speed)
        elif c == "c":
            show(m.signal())
        elif c in ("n", "p") or (c.isdigit() and 1 <= int(c) <= len(res)):
            active = int(c) - 1 if c.isdigit() else (active + (1 if c == "n" else -1)) % len(res)
            use(active)
        else:
            print("Not a choice.")


def main() -> int:
    ap = argparse.ArgumentParser(description="Find the best 4G/5G band settings on a ZLT X28 running OpenWrt")
    ap.add_argument("--host", default="192.168.70.1")
    ap.add_argument("--key", default="", help="SSH private key (default: the ones ssh uses by itself)")
    ap.add_argument("--known-hosts", default="")
    ap.add_argument("--check", action="store_true", help="only look; change nothing on the modem")
    ap.add_argument("--server", action="append", metavar="HOST:PORT", help="speedtest.net server to measure with; repeat for up to 4")
    a = ap.parse_args()
    if any(not re.fullmatch(r"[A-Za-z0-9.-]+:\d{1,5}", s) for s in a.server or []):
        ap.error("--server must look like speedtest.example.com:8080")
    if a.key and not os.path.exists(os.path.expanduser(a.key)):
        ap.error(f"no such key file: {a.key}")
    m = Modem(a.host, a.key, a.known_hosts)
    m.servers = a.server or SERVERS
    code = 0
    try:
        print("ZLT X28 band optimizer for OpenWrt\nConnecting ...")
        m.connect()
        if m.unfinished:
            print("An earlier run was cut short, so the modem still has a test configuration.")
            if a.check:
                print("Run this without --check to put the original settings back.")
            else:
                m.changed = True  # a failed restore is tried again at the end
                print("The original settings are back." if m.restore() else "The original settings are back, but there is no connection yet.")
        print("Current settings: " + (m.current().replace("\n", ", ") or "automatic, no locks"))
        show(m.signal())
        secs = "10" if a.check else ask("\nSeconds to look for cells (5-120)", "30")
        secs_n = int(secs) if secs.isdigit() and 5 <= int(secs) <= 120 else 30
        print(f"Looking for cells for {secs_n} s ...")
        scan = m.scan(secs_n)
        for c in scan.cells[:8]:
            print(f"    4G {c[0]:<10} band {c[1]:<3} RSRP {g(c[2])}  RSRQ {g(c[3])}")
        print(f"    5G cells seen: {len(scan.nr_cells)}")
        full = not a.check and ask("Quick (bands seen) or Full (every band)? q/f", "q") == "f"
        cells = a.check or ask("Also try locking to the 3 strongest cells? y/n", "y") != "n"
        by_speed = a.check or ask("Measure real speed? Uses data: about 125 MB per setting at 100 Mbit/s. y/n", "y") != "n"
        if by_speed and not m.find_servers():
            print("No speed-test server answers; ranking by signal only.")
            by_speed = False
        todo = candidates(scan, cells, full)
        if a.check:
            print(f"\nSpeed-test servers that answer: {len(m.urls)}\nWould test {len(todo)} settings:")
            for c in todo:
                print(f"    {c.label:<34} {c.describe()}")
            print("\nCheck only: nothing was changed.")
            return 0
        print(f"\n{len(todo)} settings to test, usually under a minute each and about 2 minutes for one with no service."
              "\nThe internet drops at every step. Ctrl-C stops and puts your settings back.")
        if ask("Start? y/n", "y") != "y":
            return 0
        m.save()
        res: List[Result] = []
        for i, c in enumerate(todo, 1):
            print(f"[{i}/{len(todo)}] {c.label} ...", flush=True)
            up, sig = m.apply(c)
            r = Result(c, up, sig, m.measure(5) if up and by_speed else [])
            r.score = score(r)
            res.append(r)
            print(f"      {'no connection' if not up else (f'{r.speed:.0f} Mbit/s, ' if by_speed else '') + f'RSRP {g(sig.rsrp)}, RSRQ {g(sig.rsrq)}, {g(sig.bw or None)} MHz, {sig.rat}'}")
        res = rank(res, by_speed)
        table(res, 0, by_speed)
        if not res[0].up or (by_speed and res[0].speed <= 0):
            print("Nothing worked well enough to choose from.")
            return 1
        menu(m, res, by_speed)
    except (KeyboardInterrupt, EOFError):
        print("\nStopped.")
        code = 130
    except (RuntimeError, ValueError, OSError) as e:
        print(f"\nError: {e}")
        code = 1
    finally:
        if m.changed:
            print("Putting the original settings back (up to 2 minutes, do not close this window) ...")
            try:
                print("Done." if m.restore() else "Settings are back, but there is no connection yet.")
            except (KeyboardInterrupt, RuntimeError, OSError) as e:
                print(f"Could not restore: {e or 'interrupted'}\nRun this again: it puts them back first. "
                      "Or: panel > Network > Interfaces > wan > Carrier > Before auto-tune > Restore")
                code = 1
    return code


if __name__ == "__main__":
    sys.exit(main())
