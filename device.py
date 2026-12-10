"""Acquisizione seriale, aggregazione e storico delle misure."""
from __future__ import annotations

import csv
import io
import math
import re
import threading
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta

import serial
from serial.tools import list_ports


SPL = re.compile(r"\[SPL:\s*([0-9]+(?:[.,][0-9]+)?)\s*dB\]", re.I)
BAUDRATE = 115200
SHORT_WINDOWS = {5: "5 minuti", 15: "15 minuti", 60: "1 ora"}
SPL_WINDOWS = {1: "1 minuto", **SHORT_WINDOWS}
HOURLY_WINDOWS = {1440: "1 giorno", 4320: "3 giorni", 10080: "7 giorni"}
DAILY_WINDOWS = {10080: "7 giorni", 21600: "15 giorni", 43200: "30 giorni"}
SERIAL_LOG_LIMIT = 1000


@dataclass
class Value:
    timestamp: datetime
    db: float
    seconds: int


@dataclass
class Monitor:
    low: float = 80.0
    high: float = 100.0
    period: int = 300
    port: str | None = None
    latest: float | None = None
    raw: deque[tuple[datetime, float]] = field(default_factory=deque)
    base: deque[Value] = field(default_factory=deque)
    hourly: deque[Value] = field(default_factory=deque)
    daily: deque[Value] = field(default_factory=deque)
    _serial_log: deque[tuple[int, str]] = field(default_factory=lambda: deque(maxlen=SERIAL_LOG_LIMIT))
    _log_sequence: int = 0
    _buffer: list = field(default_factory=list)
    _hour: list = field(default_factory=list)
    _day: list = field(default_factory=list)
    _base_start: datetime | None = None
    _hour_start: datetime | None = None
    _day_start: datetime | None = None
    _serial: serial.Serial | None = None
    _stop: threading.Event = field(default_factory=threading.Event)
    _lock: threading.RLock = field(default_factory=threading.RLock)

    @staticmethod
    def laeq(values: list[float]) -> float:
        return 10 * math.log10(sum(10 ** (x / 10) for x in values) / len(values))

    @staticmethod
    def merge(values: list[Value]) -> float:
        duration = sum(x.seconds for x in values)
        return 10 * math.log10(sum(10 ** (x.db / 10) * x.seconds for x in values) / duration)

    def configure(self, low: float, high: float, period: int) -> None:
        if low >= high:
            raise ValueError("La soglia 1 deve essere minore della soglia 2")
        with self._lock:
            self.low, self.high = low, high
            if period != self.period:
                self.period, self._base_start = period, None
                self._buffer.clear()

    def add(self, db: float, at: datetime | None = None) -> None:
        at = at or datetime.now()
        with self._lock:
            self.latest = db
            self.raw.append((at, db))
            if self._base_start is None:
                self._base_start = at
            self._buffer.append(db)
            if (at - self._base_start).total_seconds() >= self.period:
                item = Value(self._base_start, self.laeq(self._buffer), self.period)
                self.base.append(item)
                self._buffer.clear(); self._base_start = at
                self._add_hour(item)
            self._prune_history(at)

    def _prune_history(self, now: datetime) -> None:
        cutoff = now - timedelta(minutes=max(SPL_WINDOWS))
        while self.raw and self.raw[0][0] < cutoff:
            self.raw.popleft()
        for history, windows in (
            (self.base, SHORT_WINDOWS), (self.hourly, HOURLY_WINDOWS), (self.daily, DAILY_WINDOWS),
        ):
            cutoff = now - timedelta(minutes=max(windows))
            while history:
                oldest = history[0]
                if oldest.timestamp + timedelta(seconds=oldest.seconds) > cutoff:
                    break
                history.popleft()

    def _add_hour(self, item: Value) -> None:
        if self._hour_start is None: self._hour_start = item.timestamp
        self._hour.append(item)
        if (item.timestamp - self._hour_start).total_seconds() + item.seconds >= 3600:
            result = Value(self._hour_start, self.merge(self._hour), 3600)
            self.hourly.append(result); self._hour.clear(); self._hour_start = item.timestamp
            self._add_day(result)

    def _add_day(self, item: Value) -> None:
        if self._day_start is None: self._day_start = item.timestamp
        self._day.append(item)
        if (item.timestamp - self._day_start).total_seconds() + item.seconds >= 86400:
            self.daily.append(Value(self._day_start, self.merge(self._day), 86400))
            self._day.clear(); self._day_start = item.timestamp

    def connect(self, port: str) -> None:
        self.disconnect()
        connection = serial.Serial(port, BAUDRATE, timeout=1)
        with self._lock:
            self._serial, self.port = connection, port
            self._stop.clear()
        threading.Thread(target=self._reader, daemon=True).start()

    def disconnect(self) -> None:
        self._stop.set()
        with self._lock:
            connection, self._serial, self.port = self._serial, None, None
        if connection and connection.is_open: connection.close()

    def _reader(self) -> None:
        while not self._stop.is_set():
            try:
                with self._lock: connection = self._serial
                if not connection: return
                line = connection.readline().decode(errors="ignore").rstrip("\r\n")
                if line:
                    with self._lock:
                        self._log_sequence += 1
                        self._serial_log.append((self._log_sequence, line))
                match = SPL.search(line)
                if match: self.add(float(match.group(1).replace(",", ".")))
            except (serial.SerialException, OSError):
                self.disconnect(); return

    def serial_log_since(self, sequence: int) -> list[tuple[int, str]]:
        with self._lock:
            return [entry for entry in self._serial_log if entry[0] > sequence]

    def clear_measurements(self) -> None:
        with self._lock:
            self.latest = None
            self.raw.clear()
            self.base.clear()
            self.hourly.clear()
            self.daily.clear()
            self._buffer.clear()
            self._hour.clear()
            self._day.clear()
            self._base_start = None
            self._hour_start = None
            self._day_start = None

    def snapshot(self):
        with self._lock:
            self._prune_history(datetime.now())
            return self.latest, self.port, self.low, self.high, list(self.raw), list(self.base), list(self.hourly), list(self.daily)

    def csv(self) -> bytes:
        with self._lock:
            self._prune_history(datetime.now())
            raw = list(self.raw)
            rows = [("LAeqT", x) for x in self.base] + [("LAeq 1h", x) for x in self.hourly] + [("LAeq giornaliero", x) for x in self.daily]
        out = io.StringIO(newline=""); writer = csv.writer(out, delimiter=";")
        writer.writerow(["timestamp", "aggregazione", "laeq_dB", "durata_s", "spl_dB"])
        for timestamp, db in raw:
            writer.writerow([timestamp.isoformat(sep=" ", timespec="microseconds"), "SPL grezzo", "", "", str(db).replace(".", ",")])
        for name, item in rows:
            writer.writerow([item.timestamp.strftime("%Y-%m-%d %H:%M:%S"), name, f"{item.db:.2f}".replace(".", ","), item.seconds, ""])
        return out.getvalue().encode("utf-8-sig")


def available_ports(): return {p.device: f"{p.device} - {p.description}" for p in list_ports.comports()}
