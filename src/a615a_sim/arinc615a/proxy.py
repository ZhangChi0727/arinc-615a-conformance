"""Independent UDP network impairment proxy & wire-tap logger (Process 2 of CR-2026-036).

Provides:
- ``ImpairmentChannel``: stochastic one-way delay, jitter, heavy-tail spike, and
  Gilbert-Elliott burst-loss model shared identically between Track 1 (real UDP proxy)
  and Track 2 (calibrated virtual-clock execution).
- ``UdpImpairmentProxy``: standalone OS process listening on ``127.0.0.1`` that
  forwards real UDP frames between the isolated Client Adapter (Process 3) and the
  IUT Target Server (Process 1) while writing an immutable Wire-Tap JSONL transcript
  for the Independent Oracle.
"""

from __future__ import annotations

import argparse
import json
import random
import socket
import struct
import threading
import time
from pathlib import Path

from .catalog import IMPAIRMENT_PROFILES, ImpairmentProfile


def _precise_sleep_ms(ms: float) -> None:
    """Sub-millisecond sleep avoiding Windows 15.625 ms timer quantization."""
    if ms <= 0.0:
        return
    target_ns = time.perf_counter_ns() + int(ms * 1_000_000)
    if ms > 22.0:
        time.sleep((ms - 20.0) / 1000.0)
    while time.perf_counter_ns() < target_ns:
        pass


class ImpairmentChannel:
    """Bidirectional network impairment model (delay, jitter, burst loss, heavy tail)."""

    def __init__(self, profile: ImpairmentProfile, seed: int = 42) -> None:
        self.profile = profile
        self._rng = random.Random(seed)
        self._in_burst = False

    def sample_one_way(self) -> tuple[bool, float]:
        """Return ``(dropped, delay_ms)`` for one packet traversal."""
        p = self.profile
        # Gilbert-Elliott 2-state burst loss model
        if self._in_burst:
            if self._rng.random() < 0.45:
                self._in_burst = False
        elif p.burst_prob > 0.0 and self._rng.random() < p.burst_prob:
            self._in_burst = True

        drop_p = min(0.55, p.loss_prob * 4.0) if self._in_burst else p.loss_prob
        if self._rng.random() < drop_p:
            return True, 0.0

        # Bounded Fränzle-compatible jitter for nominal/bounded profiles;
        # unbounded heavy-tail spikes only when heavy_tail_prob > 0 (stress profile).
        jitter = self._rng.gauss(0.0, p.jitter_std_ms)
        if p.heavy_tail_prob <= 0.0:
            cap = 2.0 * p.jitter_std_ms
            jitter = max(-cap, min(cap, jitter))
        delay = max(0.5, p.one_way_delay_ms + jitter)
        if p.heavy_tail_prob > 0.0 and self._rng.random() < p.heavy_tail_prob:
            delay += self._rng.uniform(0.5 * p.heavy_tail_ms, p.heavy_tail_ms)
        return False, delay


class UdpImpairmentProxy:
    """Real UDP proxy forwarding frames between client and target with wire-tap logging."""

    def __init__(
        self,
        target_addr: tuple[str, int],
        profile: ImpairmentProfile,
        listen_host: str = "127.0.0.1",
        listen_port: int = 0,
        seed: int = 42,
        time_scale: float = 1.0,
        tap_log_path: str | Path | None = None,
    ) -> None:
        self.target_addr = target_addr
        self.channel = ImpairmentChannel(profile, seed=seed)
        self.time_scale = max(0.0, time_scale)
        self.tap_log_path = Path(tap_log_path) if tap_log_path else None
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self._sock.bind((listen_host, listen_port))
        self._sock.settimeout(0.2)
        self._running = False
        self._client_addr: tuple[str, int] | None = None
        self._lock = threading.Lock()
        self._tap_seq = 0

    @property
    def addr(self) -> tuple[str, int]:
        a = self._sock.getsockname()
        return (str(a[0]), int(a[1]))

    def _log_tap(self, direction: str, raw: bytes, dropped: bool, delay_ms: float, t_in_ns: int) -> None:
        if self.tap_log_path is None:
            return
        opcode = struct.unpack("!H", raw[2:4])[0] if len(raw) >= 4 else -1
        with self._lock:
            self._tap_seq += 1
            rec = {
                "tap_seq": self._tap_seq,
                "direction": direction,
                "t_in_ns": t_in_ns,
                "t_out_ns": time.perf_counter_ns(),
                "delay_ms": round(delay_ms, 3),
                "dropped": dropped,
                "length": len(raw),
                "opcode": opcode,
            }
            with self.tap_log_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(rec) + "\n")

    def _forward_async(self, raw: bytes, dst: tuple[str, int], direction: str, t_in_ns: int) -> None:
        dropped, delay_ms = self.channel.sample_one_way()
        if not dropped and delay_ms > 0.0 and self.time_scale > 0.0:
            _precise_sleep_ms(delay_ms * self.time_scale)
        self._log_tap(direction, raw, dropped, delay_ms, t_in_ns)
        if not dropped and self._running:
            try:
                self._sock.sendto(raw, dst)
            except OSError:
                pass

    def serve_forever(self) -> None:
        if self.tap_log_path is not None:
            self.tap_log_path.parent.mkdir(parents=True, exist_ok=True)
            self.tap_log_path.write_text("", encoding="utf-8")
        self._running = True
        while self._running:
            try:
                raw, src = self._sock.recvfrom(65535)
            except socket.timeout:
                continue
            except OSError:
                break
            t_in_ns = time.perf_counter_ns()
            if b"__PROXY_SHUTDOWN__" in raw:
                self._running = False
                break
            if src == self.target_addr:
                if self._client_addr is not None:
                    threading.Thread(
                        target=self._forward_async,
                        args=(raw, self._client_addr, "IUT->CLIENT", t_in_ns),
                        daemon=True,
                    ).start()
            else:
                self._client_addr = src
                threading.Thread(
                    target=self._forward_async,
                    args=(raw, self.target_addr, "CLIENT->IUT", t_in_ns),
                    daemon=True,
                ).start()

    def stop(self) -> None:
        self._running = False
        self._sock.close()


def main() -> int:
    parser = argparse.ArgumentParser(description="Independent UDP impairment proxy & wire-tap")
    parser.add_argument("--listen-host", default="127.0.0.1")
    parser.add_argument("--listen-port", type=int, default=0)
    parser.add_argument("--target-host", default="127.0.0.1")
    parser.add_argument("--target-port", type=int, required=True)
    parser.add_argument("--profile", default="P_DEV_MID", choices=sorted(IMPAIRMENT_PROFILES))
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--time-scale", type=float, default=1.0)
    parser.add_argument("--tap-log", default="")
    parser.add_argument("--ready-file", default="")
    args = parser.parse_args()

    proxy = UdpImpairmentProxy(
        target_addr=(args.target_host, args.target_port),
        profile=IMPAIRMENT_PROFILES[args.profile],
        listen_host=args.listen_host,
        listen_port=args.listen_port,
        seed=args.seed,
        time_scale=args.time_scale,
        tap_log_path=args.tap_log or None,
    )
    if args.ready_file:
        with open(args.ready_file, "w", encoding="utf-8") as fh:
            json.dump({"host": proxy.addr[0], "port": proxy.addr[1], "profile": args.profile}, fh)
    try:
        proxy.serve_forever()
    finally:
        proxy.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
