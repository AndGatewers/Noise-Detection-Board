"""Dashboard NiceGUI per il monitoraggio del rumore da porta seriale."""
from __future__ import annotations

import csv
import io
import math
import os
import re
import threading
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

import serial
from nicegui import app, ui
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
            :root {
                --dashboard-unit: min(1vw, 1.65dvh);
                --dashboard-gap: clamp(6px, var(--dashboard-unit), 22px);
                --dashboard-header: clamp(36px, calc(3.8 * var(--dashboard-unit)), 88px);
            }
            body { background: #edf3f4; color: #172d35; }
            .nicegui-content:has(> .dashboard) { padding: 0; gap: 0; }
            .top {
                background: #102e36; color: white;
                height: var(--dashboard-header);
                padding: 0 var(--dashboard-gap);
            }
            .dashboard {
                display: grid;
                grid-template-columns: minmax(0, 1fr) minmax(0, 3fr);
                width: 100%;
                height: calc(100dvh - var(--dashboard-header));
                padding: var(--dashboard-gap);
                gap: var(--dashboard-gap);
            }
            .controls {
                display: flex; flex-direction: column; min-width: 0;
                gap: var(--dashboard-gap);
            }
            .dashboard-card {
                padding: var(--dashboard-gap);
                gap: calc(var(--dashboard-gap) * 0.6);
                border-radius: var(--dashboard-gap);
            }
            .surface { border: 1px solid #d5e2e5; box-shadow: none; }
            .panel-title { font-size: 1rem; font-weight: 700; }
            .monitor-panel {
                background: linear-gradient(120deg, #24313d, #3c4c58);
                color: white;
            }
            .monitor-panel.spl-green { background: linear-gradient(120deg, #123828, #205d3b); }
            .monitor-panel.spl-amber { background: linear-gradient(120deg, #4a2d0b, #814b10); }
            .monitor-panel.spl-red { background: linear-gradient(120deg, #511e25, #872e37); }
            .monitor-label { color: #f0f3f5; font-weight: 600; }
            .value { font-size: clamp(1.75rem, calc(4.5 * var(--dashboard-unit)), 6rem); font-weight: 700;
                     line-height: 1.05; font-variant-numeric: tabular-nums; }
            .zone { border-radius: 999px; padding: 6px 12px; font-weight: 700; }
            .chart-grid {
                display: grid; min-width: 0; min-height: 0; gap: var(--dashboard-gap);
                grid-template: repeat(2, minmax(0, 1fr)) / repeat(2, minmax(0, 1fr));
            }
            .chart-card {
                display: grid; min-width: 0; min-height: 0;
                grid-template-rows: auto minmax(0, 1fr);
            }
            .chart-canvas { width: 100%; height: 100%; min-width: 0; min-height: 0; }
        </style>
    """)
    with ui.header().classes("top items-center justify-between"):
        with ui.row().classes("items-center gap-3"):
            ui.icon("graphic_eq").classes("text-teal-2 text-2xl")
            ui.label("Noise Detection Board").classes("text-lg font-bold")
            ui.label("v1.0").classes("text-sm text-teal-2")
        state = ui.label("● Disconnesso").classes("text-grey-4")
    with ui.element("main").classes("dashboard"):
        with ui.element("aside").classes("controls"):
            with ui.card().classes("dashboard-card monitor-panel shadow-none") as monitor_panel:
                ui.label("Livello istantaneo SPL").classes("monitor-label")
                current = ui.label("--,- dB").classes("value")
                zone = ui.label("In attesa di campioni").classes("zone bg-grey-3 text-grey-8 self-start")
            with ui.card().classes("dashboard-card surface"):
                with ui.row().classes("w-full items-center justify-between"):
                    ui.label("Connessione seriale").classes("panel-title")
                    ui.label(f"{BAUDRATE} baud").classes("text-sm text-grey-7")
                selector = ui.select(available_ports(), label="Porta COM").props("outlined dense").classes("w-full")
                with ui.row().classes("items-center gap-2"):
                    connect = ui.button("Connetti", icon="link").props("unelevated dense no-caps").classes("px-2")
                    disconnect = ui.button("Disconnetti", icon="link_off").props("flat dense color=negative no-caps").classes("px-2")
            with ui.card().classes("dashboard-card surface"):
                ui.label("Impostazioni di misura").classes("panel-title")
                with ui.element("div").classes("grid w-full grid-cols-2 gap-3"):
                    low = ui.number("Soglia 1 [dB]", value=80, min=0, max=160).props("outlined dense").classes("min-w-0")
                    high = ui.number("Soglia 2 [dB]", value=100, min=0, max=160).props("outlined dense").classes("min-w-0")
                    integration_periods = {60: "1 minuto", **{minutes * 60: f"{minutes} minuti" for minutes in range(2, 11)}}
                    period = ui.select(
                        integration_periods, value=300, label="Tempo di integrazione (T)",
                    ).props("outlined dense").classes("col-span-2 min-w-0")
            with ui.column().classes("mt-auto w-full gap-2"):
                ui.button("Mostra log", icon="terminal").props(
                    'href="/log" target="_blank" rel="noopener" outline color=primary no-caps',
                ).classes("w-full")
                clear_charts = ui.button("Pulisci grafici", icon="cleaning_services").props(
                    "outline color=primary no-caps",
                ).classes("w-full")
                ui.button(
                    "Esporta CSV", icon="download",
                    on_click=lambda: ui.download(monitor.csv(), "noise_export.csv", "text/csv"),
                ).props("outline color=primary no-caps").classes("w-full")
                ui.button("User Manual", icon="menu_book").props(
                    'href="/manual/index.html" target="_blank" rel="noopener" flat color=primary no-caps',
                ).classes("mt-3 w-full")

        def make_chart(
            title: str, color: str, windows: dict[int, str],
            *, live: bool = False, default_window: int | None = None,
        ):
            with ui.card().classes("dashboard-card surface chart-card"):
                with ui.row().classes("w-full items-center justify-between gap-2"):
                    ui.label(title).classes("panel-title")
                    window = ui.select(
                        windows, value=min(windows) if default_window is None else default_window,
                        label="Finestra temporale",
                    ).props("outlined dense").classes("w-40 max-w-full")
                series = {
                    "type": "line", "data": [], "smooth": True, "showSymbol": True,
                    "symbolSize": 5, "lineStyle": {"width": 2},
                }
                if not live:
                    series["itemStyle"] = {"color": color}
                chart = ui.echart({
                    "animation": not live,
                    "color": [color],
                    "tooltip": {"trigger": "item" if live else "axis", "confine": True},
                    "grid": {"left": 42, "right": 28, "top": 26, "bottom": 48},
                    "xAxis": {"type": "time" if live else "category", "name": "Data / ora", "nameLocation": "middle",
                              "nameGap": 26, "axisLabel": {"hideOverlap": True}, "data": []},
                    "yAxis": {"type": "value", "name": "Livello [dB]", "min": 0, "max": 120,
                              "splitLine": {"lineStyle": {"color": "#e6eef0"}}},
                    "series": spl_series([], (monitor.low, monitor.high)) if live else [series],
                }).classes("chart-canvas")
                return chart, window
        with ui.element("div").classes("chart-grid"):
            raw_chart, raw_window = make_chart("SPL in tempo reale", "#0d827b", SPL_WINDOWS, live=True)
            base_chart, base_window = make_chart("LAeq,cycle", "#0d6b66", SHORT_WINDOWS, default_window=60)
            hourly_chart, hourly_window = make_chart("LAeq 1 ora", "#1565c0", HOURLY_WINDOWS)
            daily_chart, daily_window = make_chart("LAeq giornaliero", "#f59e0b", DAILY_WINDOWS)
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
        if latest is None:
            text, css, panel_color = "In attesa di campioni", "bg-grey-3 text-grey-8", ""
        elif latest < first:
            text, css, panel_color = "● ZONA VERDE - sotto soglia 1", "bg-green-1 text-positive", "spl-green"
        elif latest < second:
            text, css, panel_color = "● ZONA AMBRA - attenzione", "bg-amber-1 text-amber-10", "spl-amber"
        else:
            text, css, panel_color = "● ZONA ROSSA - soglia 2 raggiunta", "bg-red-1 text-negative", "spl-red"
        zone.text = text
        zone.classes(replace=f"zone {css} self-start")
        monitor_panel.classes(remove="spl-green spl-amber spl-red", add=panel_color)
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
        now = datetime.now()
        cutoff = now - timedelta(minutes=raw_window.value)
        raw_values = [(timestamp, db) for timestamp, db in raw if cutoff <= timestamp <= now]

        def visible_laeq(values: list[Value], minutes: int) -> list[tuple[datetime, float]]:
            cutoff = now - timedelta(minutes=minutes)
            return [
                (item.timestamp, item.db) for item in values
                if item.timestamp <= now and item.timestamp + timedelta(seconds=item.seconds) > cutoff
            ]

        update_chart(raw_chart, raw_values, thresholds=(first, second))
        update_chart(base_chart, visible_laeq(base, base_window.value))
        update_chart(hourly_chart, visible_laeq(hourly, hourly_window.value))
        update_chart(daily_chart, visible_laeq(daily, daily_window.value))
        new_ports = available_ports()
        if new_ports != selector.options: selector.options = new_ports; selector.update()
    def clear_chart_view():
        monitor.clear_measurements()
        refresh()

    clear_charts.on_click(clear_chart_view)
    ui.timer(1.0, refresh)

@ui.page("/log", title="Log seriale · Noise Detection Board")
def serial_log_page():
    ui.add_head_html("""
        <style>
            .serial-log .q-scrollarea__bar--v {
                width: 10px;
                background: #334155;
            }
            .serial-log .q-scrollarea__thumb--v {
                width: 10px;
                background: #94a3b8;
                border-radius: 5px;
            }
        </style>
    """)
    with ui.column().classes("w-full gap-3"):
        ui.label("Log seriale").classes("text-xl font-bold")
        status = ui.label("In attesa di dati dalla seriale").classes("text-grey-7")
        output = ui.log(max_lines=SERIAL_LOG_LIMIT).props("visible").classes(
            "serial-log w-full bg-slate-950 text-slate-100 font-mono text-sm rounded-lg",
        ).style("height: calc(100dvh - 7rem)")

    sequence = 0

    def refresh_log():
        nonlocal sequence
        lines = monitor.serial_log_since(sequence)
        if lines:
            for _, line in lines:
                output.push(line, classes="pl-3 pr-6 whitespace-pre-wrap break-words")
            sequence = lines[-1][0]
            status.text = f"Ultime {SERIAL_LOG_LIMIT} righe disponibili"

    refresh_log()
    ui.timer(0.5, refresh_log)


app.add_static_files("/manual", Path(__file__).resolve().parent / "manual")


def run_dashboard() -> None:
    if os.name != "nt":
        ui.run(title="Noise Detection Board", favicon="🎚️", reload=False)
        return

    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    create_mutex = kernel32.CreateMutexW
    create_mutex.argtypes = (wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR)
    create_mutex.restype = wintypes.HANDLE
    close_handle = kernel32.CloseHandle
    close_handle.argtypes = (wintypes.HANDLE,)
    close_handle.restype = wintypes.BOOL

    already_exists = 183  # ERROR_ALREADY_EXISTS
    mutex = create_mutex(None, False, r"Local\Gatewers.NoiseDetectionBoard")
    error = ctypes.get_last_error()
    if not mutex:
        raise ctypes.WinError(error)
    try:
        if error == already_exists:
            raise SystemExit("Noise Detection Board è già in esecuzione.")
        ui.run(title="Noise Detection Board", favicon="🎚️", reload=False)
    finally:
        close_handle(mutex)


if __name__ == "__main__":
    run_dashboard()
