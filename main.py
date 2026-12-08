"""Dashboard NiceGUI per il monitoraggio del rumore da porta seriale."""
from __future__ import annotations

import csv
import io
import math
import re
import threading
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime

import serial
from nicegui import ui
from serial.tools import list_ports

SPL = re.compile(r"\[SPL:\s*([0-9]+(?:[.,][0-9]+)?)\s*dB\]", re.I)
BAUDRATE = 115200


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
    raw: deque = field(default_factory=lambda: deque(maxlen=1800))
    base: deque = field(default_factory=lambda: deque(maxlen=1500))
    hourly: deque = field(default_factory=lambda: deque(maxlen=1000))
    daily: deque = field(default_factory=lambda: deque(maxlen=730))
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
                match = SPL.search(connection.readline().decode(errors="ignore"))
                if match: self.add(float(match.group(1).replace(",", ".")))
            except (serial.SerialException, OSError):
                self.disconnect(); return

    def snapshot(self):
        with self._lock:
            return self.latest, self.port, self.low, self.high, list(self.raw), list(self.base), list(self.hourly), list(self.daily)

    def csv(self) -> bytes:
        with self._lock: rows = [("LAeqT", x) for x in self.base] + [("LAeq 1h", x) for x in self.hourly] + [("LAeq giornaliero", x) for x in self.daily]
        out = io.StringIO(newline=""); writer = csv.writer(out, delimiter=";")
        writer.writerow(["timestamp", "aggregazione", "laeq_dB", "durata_s"])
        for name, item in rows:
            writer.writerow([item.timestamp.strftime("%Y-%m-%d %H:%M:%S"), name, f"{item.db:.2f}".replace(".", ","), item.seconds])
        return out.getvalue().encode("utf-8-sig")


monitor = Monitor()
def available_ports(): return {p.device: f"{p.device} - {p.description}" for p in list_ports.comports()}


def spl_series(points: list[tuple[float, float]], thresholds: tuple[float, float]) -> list[dict]:
    colors = ("#15803d", "#d97706", "#dc2626")
    bands = [[], [], []]
    samples = []
    previous = None
    for time, db in points:
        band = sum(db >= threshold for threshold in thresholds)
        samples.append({"value": [time, db], "itemStyle": {"color": colors[band]}})
        if previous is not None:
            left_time, left_db, left_band = previous
            step = 1 if band > left_band else -1
            while left_band != band:
                threshold = thresholds[left_band if step == 1 else left_band - 1]
                fraction = (threshold - left_db) / (db - left_db)
                crossing = left_time + fraction * (time - left_time)
                bands[left_band].extend(([crossing, threshold], [crossing, None]))
                left_band += step
                bands[left_band].append([crossing, threshold])
        bands[band].append([time, db])
        previous = time, db, band

    series = [
        {
            "id": f"spl-band-{index}", "type": "line", "data": data,
            "showSymbol": False, "silent": True, "connectNulls": False,
            "lineStyle": {"color": color, "width": 2},
            "areaStyle": {"color": color, "opacity": 0.24, "origin": "start"},
        }
        for index, (color, data) in enumerate(zip(colors, bands))
    ]
    series.append({
        "id": "spl-samples", "name": "SPL", "type": "scatter", "data": samples,
        "symbolSize": 5, "emphasis": {"scale": False}, "z": 4,
    })
    return series


@ui.page("/")
def page():
    ui.colors(primary="#0d6b66", secondary="#1565c0", positive="#15803d", negative="#dc2626")
    ui.add_head_html("""
        <style>
            body { background: #edf3f4; color: #172d35; }
            .top { background: #102e36; color: white; min-height: 64px; }
            .surface { border: 1px solid #d5e2e5; box-shadow: none; }
            .panel-title { font-size: 1rem; font-weight: 700; }
            .monitor-panel {
                background: linear-gradient(120deg, #102e36, #174c51);
                color: white;
                border-radius: 20px;
                min-height: 170px;
            }
            .monitor-label { color: #c4e6e5; font-weight: 600; }
            .value { font-size: clamp(2.6rem, 7vw, 4.5rem); font-weight: 700;
                     line-height: 1.05; font-variant-numeric: tabular-nums; }
            .zone { border-radius: 999px; padding: 6px 12px; font-weight: 700; }
            .chart-grid { display: grid; width: 100%; gap: 16px;
                          grid-template-columns: repeat(auto-fit, minmax(min(100%, 340px), 1fr)); }
            .chart-live { grid-column: 1 / -1; }
            .controls { display: grid; width: 100%; gap: 16px;
                        grid-template-columns: repeat(auto-fit, minmax(min(100%, 420px), 1fr)); }
        </style>
    """)
    with ui.header().classes("top items-center justify-between px-6"):
        with ui.row().classes("items-center gap-3"):
            ui.icon("graphic_eq").classes("text-teal-2 text-2xl")
            ui.label("Noise Detection Board").classes("text-lg font-bold")
        state = ui.label("● Disconnesso").classes("text-grey-4")
    with ui.column().classes("w-full max-w-7xl mx-auto p-3 sm:p-5 gap-4"):
        with ui.card().classes("monitor-panel w-full p-5 sm:p-7 gap-3 shadow-none"):
            with ui.row().classes("w-full items-center justify-between gap-3"):
                ui.label("Livello istantaneo SPL").classes("monitor-label")
                ui.button("Esporta CSV", icon="download", on_click=lambda: ui.download(monitor.csv(), "laeq_export.csv", "text/csv")).props("outline color=white no-caps")
            current = ui.label("--,- dB").classes("value")
            zone = ui.label("In attesa di campioni").classes("zone bg-grey-3 text-grey-8 self-start")
        with ui.element("div").classes("controls"):
            with ui.card().classes("surface min-w-0 rounded-2xl p-4 gap-3"):
                with ui.row().classes("w-full items-center justify-between"):
                    ui.label("Connessione seriale").classes("panel-title")
                    ui.label(f"{BAUDRATE} baud").classes("text-sm text-grey-7")
                selector = ui.select(available_ports(), label="Porta COM").props("outlined dense").classes("w-full")
                with ui.row().classes("items-center gap-2"):
                    connect = ui.button("Connetti", icon="link").props("unelevated no-caps")
                    disconnect = ui.button("Disconnetti", icon="link_off").props("flat color=negative no-caps")
            with ui.card().classes("surface min-w-0 rounded-2xl p-4 gap-3"):
                ui.label("Impostazioni di misura").classes("panel-title")
                with ui.element("div").classes("grid w-full grid-cols-2 gap-3"):
                    low = ui.number("Soglia 1 [dB]", value=80, min=0, max=160).props("outlined dense").classes("min-w-0")
                    high = ui.number("Soglia 2 [dB]", value=100, min=0, max=160).props("outlined dense").classes("min-w-0")
                    period = ui.select({60:"1 minuto",300:"5 minuti",900:"15 minuti",1800:"30 minuti"}, value=300, label="Tempo di integrazione (T)").props("outlined dense").classes("col-span-2 min-w-0")

        def make_chart(title: str, color: str, *, live: bool = False):
            card = ui.card().classes("surface min-w-0 rounded-2xl p-4 gap-1")
            if live:
                card.classes("chart-live")
            with card:
                ui.label(title).classes("panel-title")
                series = {
                    "type": "line", "data": [], "smooth": True, "showSymbol": True,
                    "symbolSize": 5, "lineStyle": {"width": 2},
                }
                if not live:
                    series["itemStyle"] = {"color": color}
                return ui.echart({
                    "animation": not live,
                    "color": [color],
                    "tooltip": {"trigger": "item" if live else "axis", "confine": True},
                    "grid": {"left": 52, "right": 34, "top": 36, "bottom": 62},
                    "xAxis": {"type": "time" if live else "category", "name": "Data / ora", "nameLocation": "middle",
                              "nameGap": 33, "axisLabel": {"hideOverlap": True}, "data": []},
                    "yAxis": {"type": "value", "name": "Livello [dB]", "min": 0, "max": 120,
                              "splitLine": {"lineStyle": {"color": "#e6eef0"}}},
                    "series": spl_series([], (monitor.low, monitor.high)) if live else [series],
                }).classes("w-full h-80" if live else "w-full h-64")
        with ui.element("div").classes("chart-grid"):
            raw_chart = make_chart("SPL in tempo reale", "#0d827b", live=True)
            base_chart = make_chart("LAeq,cycle", "#0d6b66")
            hourly_chart = make_chart("LAeq 1 ora", "#1565c0")
            daily_chart = make_chart("LAeq giornaliero", "#f59e0b")
    def do_connect():
        if not selector.value: ui.notify("Seleziona una porta COM", type="warning"); return
        try: monitor.connect(selector.value); ui.notify(f"Connesso a {selector.value}", type="positive")
        except serial.SerialException as error: ui.notify(f"Connessione non riuscita: {error}", type="negative")
    connect.on("click", lambda _: do_connect())
    disconnect.on("click", lambda _: monitor.disconnect())
    def refresh():
        try: monitor.configure(float(low.value), float(high.value), int(period.value))
        except ValueError as error: ui.notify(str(error), type="warning"); return
        latest, port, first, second, raw, base, hourly, daily = monitor.snapshot()
        current.text = "--,- dB" if latest is None else f"{latest:.1f}".replace(".", ",") + " dB"
        state.text = f"● Connesso: {port}" if port else "● Disconnesso"
        state.classes(replace="text-positive" if port else "text-grey-4")
        if latest is None: text, css = "In attesa di campioni", "zone bg-grey-3 text-grey-8 self-start"
        elif latest < first: text, css = "● ZONA VERDE - sotto soglia 1", "zone bg-green-1 text-positive self-start"
        elif latest < second: text, css = "● ZONA AMBRA - attenzione", "zone bg-amber-1 text-amber-10 self-start"
        else: text, css = "● ZONA ROSSA - soglia 2 superata", "zone bg-red-1 text-negative self-start"
        zone.text = text
        zone.classes(replace=css)
        def update_chart(chart, values, *, thresholds: tuple[float, float] | None = None):
            options = dict(chart.options)
            if thresholds is None:
                options["xAxis"] = {**options["xAxis"], "data": [
                    timestamp.strftime("%d/%m %H:%M:%S") for timestamp, _ in values
                ]}
                options["series"] = [{**options["series"][0], "data": [round(db, 1) for _, db in values]}]
            else:
                points = sorted(
                    ((timestamp.timestamp() * 1000, db) for timestamp, db in values),
                    key=lambda point: point[0],
                )
                red = thresholds[1]
                upper_level = max(red, max((db for _, db in points), default=red))
                options["yAxis"] = {**options["yAxis"], "max": max(120, 10 * math.ceil(upper_level / 10))}
                options["series"] = spl_series(points, thresholds)
            if options != chart.options:
                chart._props["options"] = options
                chart.update()
                if thresholds is not None:
                    chart.run_chart_method("dispatchAction", {"type": "hideTip"})
        raw_values = raw or ([(datetime.now(), latest)] if latest is not None else [])
        update_chart(raw_chart, raw_values, thresholds=(first, second))
        update_chart(base_chart, [(item.timestamp, item.db) for item in base])
        update_chart(hourly_chart, [(item.timestamp, item.db) for item in hourly])
        update_chart(daily_chart, [(item.timestamp, item.db) for item in daily])
        new_ports = available_ports()
        if new_ports != selector.options: selector.options = new_ports; selector.update()
    ui.timer(1.0, refresh)

ui.run(title="Noise Detection Board", favicon="🎚️")
