"""Windows desktop application for viewing and controlling a wired oscilloscope."""

from __future__ import annotations

from ipaddress import IPv4Address
import math
import queue
import re
import sys
from threading import Lock
import time

import numpy as np
from PyQt5 import QtCore, QtGui, QtWidgets as Qt

from siglent_scope import ScpiProtocolError, ScopeError, Settings, Waveform, connect_scope


COLORS = ["#ffcc68", "#55d6ea", "#ed8ed4", "#82dca4"]
TRIGGER_STATES = {
    "TRIG'D": "已触发", "AUTO": "自动扫描", "READY": "等待触发",
    "ARM": "准备触发", "STOP": "已停止", "ROLL": "滚动",
}
TRIGGER_MODES = [("自动", "AUTO"), ("正常", "NORM"), ("单次", "SING")]

STYLE = """
QWidget { background: #0c1420; color: #e7eff8; font: 13px "Microsoft YaHei UI"; }
QLabel { background: transparent; }
QLabel#title { font-size: 23px; font-weight: 700; }
QLabel#subtle { color: #8fa5bc; }
QLabel#section { font-size: 15px; font-weight: 700; }
QLabel#metric { color: #f2f7ff; font: 19px "Cascadia Mono", "Consolas"; }
QFrame#card { background: #121e2d; border: 1px solid #233549; border-radius: 10px; }
QFrame#card QWidget { background: transparent; }
QFrame#divider { color: #273a50; }
QLabel#connection { padding: 5px 9px; border-radius: 5px; font-weight: 600; }
QLabel#connection[online="true"] { background: #183833; color: #9ae6ca; }
QLabel#connection[online="false"] { background: #233247; color: #bbccdf; }
QLineEdit, QComboBox, QFrame#card QLineEdit, QFrame#card QComboBox {
    background: #0e1826; color: #e7eff8; border: 1px solid #30465e;
    border-radius: 6px; padding: 5px 8px; min-height: 20px;
    selection-background-color: #275e70;
}
QComboBox::drop-down { width: 23px; border: 0; }
QComboBox QAbstractItemView { background: #142236; color: #e7eff8; selection-background-color: #24455f; }
QLineEdit:focus, QComboBox:focus { border-color: #6ecfd0; }
QLineEdit:disabled, QComboBox:disabled { color: #70849a; }
QPushButton {
    background: #1a2b3e; border: 1px solid #30465e; border-radius: 6px;
    min-height: 20px; padding: 5px 12px; font-weight: 600;
}
QPushButton:hover { background: #253e55; }
QPushButton:pressed, QPushButton:checked { background: #274c58; border-color: #78cbd1; }
QPushButton#step { padding: 3px; font-size: 16px; }
QPushButton#primary { background: #75d4c7; border-color: #75d4c7; color: #102521; }
QPushButton#primary:hover { background: #9ae6d9; }
QPushButton:disabled, QPushButton#primary:disabled {
    background: #172432; border-color: #27384a; color: #7890a5;
}
QCheckBox { spacing: 6px; }
QCheckBox:disabled { color: #7890a5; }
QScrollArea { border: 0; }
QToolTip { background: #1c2c40; color: #f2f7ff; border: 1px solid #476079; padding: 3px; }
"""


def time_units(seconds: float) -> tuple[float, str]:
    for multiplier, unit in ((1, "s"), (1e3, "ms"), (1e6, "µs"), (1e9, "ns")):
        if seconds * multiplier >= 0.9999:
            return multiplier, unit
    return 1e12, "ps"


def format_time(seconds: float) -> str:
    multiplier, unit = time_units(abs(seconds))
    return f"{seconds * multiplier:.4g} {unit}"


def format_rate(value: float, unit: str) -> str:
    for factor, prefix in ((1e9, "G"), (1e6, "M"), (1e3, "k"), (1, "")):
        if value >= factor or factor == 1:
            return f"{value / factor:.4g} {prefix}{unit}"


def parse_time(text: str) -> float:
    match = re.fullmatch(r"\s*([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)\s*(s|ms|us|µs|μs|ns|ps)?\s*",
                         text, re.IGNORECASE)
    if not match:
        raise ValueError("请输入有效的时基，例如 5 µs、1 ms 或 5e-6 s")
    multiplier = {None: 1, "s": 1, "ms": 1e-3, "us": 1e-6, "µs": 1e-6,
                  "μs": 1e-6, "ns": 1e-9, "ps": 1e-12}
    value = float(match[1]) * multiplier[match[2].lower() if match[2] else None]
    if not math.isfinite(value) or value <= 0:
        raise ValueError("时基必须为正数")
    return value


class ScopeWorker(QtCore.QThread):
    connecting = QtCore.pyqtSignal(str)
    connected = QtCore.pyqtSignal(str, str, str, str)
    disconnected = QtCore.pyqtSignal(str)
    settings_ready = QtCore.pyqtSignal(object)
    waveform_ready = QtCore.pyqtSignal(int, int, object, str)
    applied = QtCore.pyqtSignal(str, bool)
    channel_applied = QtCore.pyqtSignal(int, bool, bool)

    def __init__(self, previous: str, parent=None):
        super().__init__(parent)
        self.commands = queue.Queue()
        self.previous = previous
        self.selection_lock = Lock()
        self.selection = (0, 1)

    def submit(self, command, value=None) -> None:
        self.commands.put((command, value))

    def choose_channel(self, channel: int) -> int:
        with self.selection_lock:
            revision, previous = self.selection
            if previous != channel:
                self.selection = (revision + 1, channel)
            return self.selection[0]

    def selected_channel(self) -> tuple[int, int]:
        with self.selection_lock:
            return self.selection

    def run(self) -> None:
        scope = None
        settings = None
        address = None
        wants_connection = False
        connection_at = 0.0
        settings_at = 0.0
        empty_selection = None
        read_after = 0.0
        retry = False
        try:
            while True:
                try:
                    command, value = self.commands.get(timeout=0.04 if scope else 0.15)
                except queue.Empty:
                    command, value = "", None
                if command == "quit":
                    return
                if command == "disconnect":
                    wants_connection = False
                    message = "已断开连接"
                    if scope:
                        try:
                            scope.close()
                        except (ScopeError, OSError) as error:
                            message = f"已断开。波形传输设置恢复失败：{error}"
                        scope = None
                    self.disconnected.emit(message)
                    continue
                if command == "connect":
                    address, wants_connection, retry = value, True, False
                    connection_at = 0
                if not scope:
                    if not wants_connection or time.monotonic() < connection_at:
                        continue
                    try:
                        scope = connect_scope(address, self.previous if address is None else None,
                                              self.connecting.emit)
                        settings = scope.settings()
                    except (OSError, ScopeError, ValueError) as error:
                        if scope:
                            scope.close(restore=False)
                            scope = None
                        self.disconnected.emit(f"{error}。等待重连…" if retry else str(error))
                        wants_connection = retry
                        connection_at = time.monotonic() + 3
                        continue
                    self.previous = scope.ip
                    if self.selected_channel()[1] not in settings.channels:
                        self.choose_channel(1)
                    empty_selection = None
                    retry = True
                    settings_at = time.monotonic() + 0.8
                    self.connected.emit(scope.ip, scope.model, scope.firmware, scope.transport_name)
                    self.settings_ready.emit(settings)
                try:
                    if command == "channel_enabled":
                        number, enabled = value
                        settings = scope.set_channel_enabled(number, enabled)
                        settings_at = time.monotonic() + 0.8
                        empty_selection = None
                        self.settings_ready.emit(settings)
                        self.channel_applied.emit(number, enabled, settings.channels[number].enabled)
                        continue
                    if command in ("apply", "step"):
                        number, adjustment = value
                        if command == "step":
                            settings, errors = scope.apply(number, {}, step=adjustment)
                        else:
                            settings, errors = scope.apply(number, adjustment)
                        settings_at = time.monotonic() + 0.8
                        empty_selection = None
                        self.settings_ready.emit(settings)
                        self.applied.emit("；".join(errors) if errors else "设置已写入并读回确认", not errors)
                        continue
                    now = time.monotonic()
                    if now >= settings_at:
                        settings = scope.settings()
                        self.settings_ready.emit(settings)
                        settings_at = time.monotonic() + 0.8
                    selection = self.selected_channel()
                    revision, channel = selection
                    if selection == empty_selection and now < read_after:
                        continue

                    def still_requested():
                        return selection == self.selected_channel() and self.commands.empty()

                    if not still_requested():
                        continue
                    selected = settings.channels[channel]
                    waveform = None
                    note = ""
                    if selected.enabled:
                        try:
                            waveform = scope.read_waveform(channel, selected.unit, still_requested=still_requested)
                        except ScpiProtocolError:
                            raise
                        except ScopeError as error:
                            note = str(error)
                    if still_requested():
                        self.waveform_ready.emit(revision, channel, waveform, note)
                        if waveform is None:
                            empty_selection = selection
                            read_after = time.monotonic() + 0.18
                except (ScopeError, OSError, ValueError) as error:
                    self.disconnected.emit(f"连接中断，正在等待重连。{error}")
                    scope.close(restore=False)
                    scope = None
                    connection_at = time.monotonic() + 0.5
        finally:
            if scope:
                try:
                    scope.close()
                except (OSError, ScopeError):
                    pass


class WaveformPlot(Qt.QWidget):
    def __init__(self):
        super().__init__()
        self.setMinimumSize(480, 245)
        self.frame: Waveform | None = None
        self.settings: Settings | None = None
        self.channel = 1
        self.message = "等待连接示波器"

    def paintEvent(self, _event):
        painter = QtGui.QPainter(self)
        painter.fillRect(self.rect(), QtGui.QColor("#0d1724"))
        plot = QtCore.QRectF(65, 13, max(1, self.width() - 86), max(1, self.height() - 54))
        painter.fillRect(plot, QtGui.QColor("#101d2b"))
        for index in range(11):
            x = plot.left() + plot.width() * index / 10
            painter.setPen(QtGui.QColor("#3c5268" if index == 5 else "#24364a"))
            painter.drawLine(QtCore.QLineF(x, plot.top(), x, plot.bottom()))
        for index in range(9):
            y = plot.top() + plot.height() * index / 8
            painter.setPen(QtGui.QColor("#3c5268" if index == 4 else "#24364a"))
            painter.drawLine(QtCore.QLineF(plot.left(), y, plot.right(), y))
        if self.frame is None or self.settings is None:
            painter.setPen(QtGui.QColor("#94a9bf"))
            painter.drawText(plot, int(QtCore.Qt.AlignCenter), self.message)
            return

        frame = self.frame
        channel = self.settings.channels[self.channel]
        span = max(self.settings.timebase * 10, float(frame.seconds[-1]) + frame.interval * frame.sample_step)
        multiplier, unit = time_units(span / 10)
        height = 8 * channel.scale
        bottom = -channel.offset - height / 2
        painter.setFont(QtGui.QFont("Consolas", 9))
        painter.setPen(QtGui.QColor("#9bb1c8"))
        for index in (0, 2, 4, 6, 8, 10):
            x = plot.left() + plot.width() * index / 10
            painter.drawText(QtCore.QRectF(x - 24, plot.bottom() + 4, 48, 18),
                             int(QtCore.Qt.AlignCenter), f"{index * span * multiplier / 10:.3g}")
        for index in (0, 2, 4, 6, 8):
            y = plot.bottom() - plot.height() * index / 8
            value = bottom + height * index / 8
            painter.drawText(QtCore.QRectF(0, y - 8, 60, 16),
                             int(QtCore.Qt.AlignRight | QtCore.Qt.AlignVCenter), f"{value:.3g} {frame.unit}")
        painter.setFont(QtGui.QFont("Microsoft YaHei UI", 9))
        painter.drawText(QtCore.QRectF(plot.left(), plot.bottom() + 21, plot.width(), 19),
                         int(QtCore.Qt.AlignCenter), f"记录时间 ({unit})")
        if len(frame.volts) < 2:
            return
        samples = self.draw_indices(frame.volts, max(1, int(plot.width())))
        xs = plot.left() + frame.seconds[samples] * plot.width() / span
        ys = plot.bottom() - (frame.volts[samples] - bottom) * plot.height() / height
        painter.setClipRect(plot)
        painter.setRenderHint(QtGui.QPainter.Antialiasing, True)
        painter.setPen(QtGui.QPen(QtGui.QColor(COLORS[self.channel - 1]), 1.65))
        painter.drawPolyline(QtGui.QPolygonF([QtCore.QPointF(x, y) for x, y in zip(xs, ys)]))

    @staticmethod
    def draw_indices(values: np.ndarray, pixels: int) -> np.ndarray:
        if len(values) <= 2 * pixels:
            return np.arange(len(values))
        size = math.ceil(len(values) / pixels)
        full = len(values) // size
        groups = values[:full * size].reshape(full, size)
        low = groups.argmin(axis=1)
        high = groups.argmax(axis=1)
        starts = np.arange(full) * size
        first, second = starts + np.minimum(low, high), starts + np.maximum(low, high)
        return np.r_[np.column_stack((first, second)).ravel(), np.arange(full * size, len(values))]


def label(text: str, style: str = "") -> Qt.QLabel:
    widget = Qt.QLabel(text)
    widget.setObjectName(style)
    return widget


def card() -> tuple[Qt.QFrame, Qt.QVBoxLayout]:
    widget = Qt.QFrame()
    widget.setObjectName("card")
    layout = Qt.QVBoxLayout(widget)
    layout.setContentsMargins(14, 12, 14, 12)
    layout.setSpacing(9)
    return widget, layout


class ParameterCombo(Qt.QComboBox):
    def paintEvent(self, event):
        super().paintEvent(event)
        painter = QtGui.QPainter(self)
        painter.setRenderHint(QtGui.QPainter.Antialiasing)
        color = "#9cb5cc" if self.isEnabled() else "#657d94"
        painter.setPen(QtGui.QPen(QtGui.QColor(color), 1.35))
        x, y = self.width() - 13, self.height() / 2
        painter.drawPolyline(QtGui.QPolygonF([
            QtCore.QPointF(x - 3.5, y - 2), QtCore.QPointF(x, y + 1.5),
            QtCore.QPointF(x + 3.5, y - 2),
        ]))


class ScopeWindow(Qt.QMainWindow):
    def __init__(self, auto_connect=True):
        super().__init__()
        self.setWindowTitle("示波器工作台")
        self.resize(1260, 760)
        self.setMinimumSize(900, 600)
        self.setStyleSheet(STYLE)
        self.config = QtCore.QSettings("ScopeWorkbench", "ScopeWorkbench")
        self.scope_settings: Settings | None = None
        self.channel = 1
        self.selection_revision = 0
        self.pending_channels: dict[int, bool] = {}
        self.dirty = set()
        self.submitted = set()
        self.step_buttons = {}
        self.online = self.busy = self.writing = self.closing = False
        self.last_frame = 0.0
        self.fps = 0.0
        self.last_ip = self.config.value("lastIp", "", type=str)
        self.worker = ScopeWorker(self.last_ip, self)
        self.build()
        self.worker.connecting.connect(self.on_connecting)
        self.worker.connected.connect(self.on_connected)
        self.worker.disconnected.connect(self.on_disconnected)
        self.worker.settings_ready.connect(self.on_settings)
        self.worker.waveform_ready.connect(self.on_waveform)
        self.worker.applied.connect(self.on_applied)
        self.worker.channel_applied.connect(self.on_channel_applied)
        self.worker.finished.connect(self.close)
        self.worker.start()
        if auto_connect and self.last_ip:
            QtCore.QTimer.singleShot(100, lambda: self.start_connection(None))

    def build(self) -> None:
        central = Qt.QWidget()
        self.setCentralWidget(central)
        root = Qt.QVBoxLayout(central)
        root.setContentsMargins(20, 15, 20, 14)
        root.setSpacing(12)

        header = Qt.QHBoxLayout()
        headings = Qt.QVBoxLayout()
        headings.setSpacing(3)
        headings.addWidget(label("示波器工作台", "title"))
        self.device = label("SIGLENT SDS1000X HD · 有线连接", "subtle")
        headings.addWidget(self.device)
        header.addLayout(headings, 1)
        self.connection = label("未连接", "connection")
        header.addWidget(self.connection)
        self.ip = Qt.QLineEdit(self.last_ip)
        self.ip.setPlaceholderText("示波器 IPv4 地址")
        self.ip.setToolTip("填写示波器 LAN 页面显示的 IPv4 地址")
        self.ip.setFixedWidth(156)
        self.ip.returnPressed.connect(self.manual_connection)
        header.addWidget(self.ip)
        self.discover = Qt.QPushButton("自动发现")
        self.discover.clicked.connect(lambda: self.start_connection(None))
        header.addWidget(self.discover)
        self.connect_button = Qt.QPushButton("连接")
        self.connect_button.setObjectName("primary")
        self.connect_button.clicked.connect(self.manual_connection)
        header.addWidget(self.connect_button)
        root.addLayout(header)

        main = Qt.QHBoxLayout()
        main.setSpacing(13)
        root.addLayout(main, 1)
        left = Qt.QVBoxLayout()
        left.setSpacing(11)
        main.addLayout(left, 1)
        plot_card, plot_layout = card()
        left.addWidget(plot_card, 1)
        plot_head = Qt.QHBoxLayout()
        plot_head.addWidget(label("实时波形", "section"))
        plot_head.addStretch()
        self.channel_buttons = {}
        self.channel_group = Qt.QButtonGroup(self)
        for number, color in enumerate(COLORS, 1):
            button = Qt.QPushButton(f"C{number}")
            button.setCheckable(True)
            button.setChecked(number == 1)
            button.setStyleSheet(f"QPushButton:checked {{ color: {color}; }}")
            self.channel_group.addButton(button, number)
            self.channel_buttons[number] = button
            plot_head.addWidget(button)
        self.channel_group.idClicked.connect(self.select_channel)
        plot_layout.addLayout(plot_head)
        self.plot = WaveformPlot()
        plot_layout.addWidget(self.plot, 1)
        self.frame_info = label("等待波形", "subtle")
        plot_layout.addWidget(self.frame_info)

        measurement_row = Qt.QHBoxLayout()
        measurement_row.setSpacing(8)
        self.metrics = {}
        for key, caption in (
            ("frequency", "估算频率"), ("pp", "峰峰值"), ("max", "最大值"),
            ("min", "最小值"), ("mean", "平均值"), ("rms", "有效值"),
        ):
            box, layout = card()
            layout.setSpacing(4)
            layout.addWidget(label(caption, "subtle"))
            value = label("—", "metric")
            layout.addWidget(value)
            self.metrics[key] = value
            measurement_row.addWidget(box, 1)
        left.addLayout(measurement_row)

        side_card, side = card()
        side_card.setFixedWidth(345)
        side.setSpacing(10)
        main.addWidget(side_card)
        side.addWidget(label("测量设置", "section"))
        self.readout = label("采样率 —  ·  触发状态 —", "subtle")
        self.readout.setWordWrap(True)
        side.addWidget(self.readout)
        self.divider(side)

        self.timebase = ParameterCombo()
        self.timebase.setEditable(True)
        self.timebase.setInsertPolicy(Qt.QComboBox.NoInsert)
        self.timebase.addItems([
            format_time(step * 10.0**decade)
            for decade in range(-9, 1) for step in (1, 2, 5)
        ])
        self.timebase.setEditText("")
        self.timebase.setToolTip("每格时间，支持 ps、ns、µs、ms、s")
        self.timebase.lineEdit().textEdited.connect(lambda: self.edited("timebase"))
        self.timebase.activated.connect(lambda _: self.edited("timebase"))
        side.addLayout(self.step_field("水平时基", self.timebase, "/ div", "timebase"))

        self.divider(side)
        switch_row = Qt.QHBoxLayout()
        switch_row.addWidget(label("通道开关"))
        switch_row.addStretch()
        self.channel_switches = {}
        for number in self.channel_buttons:
            switch = Qt.QCheckBox(f"C{number}")
            switch.setAccessibleName(f"C{number} 通道开关")
            switch.setToolTip(f"立即开启或关闭示波器的 C{number}")
            switch.clicked.connect(lambda checked, index=number: self.toggle_channel(index, checked))
            switch_row.addWidget(switch)
            self.channel_switches[number] = switch
        side.addLayout(switch_row)

        self.channel_name = label("C1 通道", "section")
        side.addWidget(self.channel_name)
        self.scale = Qt.QLineEdit()
        self.offset = Qt.QLineEdit()
        self.scale.textEdited.connect(lambda: self.edited("scale"))
        self.offset.textEdited.connect(lambda: self.edited("offset"))
        self.scale_unit = label("V/div", "subtle")
        self.offset_unit = label("V", "subtle")
        side.addLayout(self.step_field("垂直档位", self.scale, self.scale_unit, "scale"))
        side.addLayout(self.step_field("垂直偏移", self.offset, self.offset_unit, "offset"))

        self.divider(side)
        side.addWidget(label("触发", "section"))
        self.trigger_mode = ParameterCombo()
        for name, value in TRIGGER_MODES:
            self.trigger_mode.addItem(name, value)
        self.trigger_mode.activated.connect(lambda _: self.edited("trigger_mode"))
        self.trigger_source = ParameterCombo()
        self.trigger_source.activated.connect(lambda _: self.edited("trigger_source"))
        self.trigger_level = Qt.QLineEdit()
        self.trigger_level.textEdited.connect(lambda: self.edited("trigger_level"))
        self.trigger_level_unit = label("V", "subtle")
        side.addLayout(self.field("触发模式", self.trigger_mode))
        side.addLayout(self.field("触发源", self.trigger_source))
        side.addLayout(self.step_field("触发电平", self.trigger_level, self.trigger_level_unit, "trigger_level"))
        side.addStretch(1)

        help_text = label("− / + 直接写入。手动输入后点「应用设置」。", "subtle")
        help_text.setWordWrap(True)
        side.addWidget(help_text)
        actions = Qt.QHBoxLayout()
        self.reset = Qt.QPushButton("撤销编辑")
        self.reset.clicked.connect(self.cancel_edits)
        actions.addWidget(self.reset)
        self.apply = Qt.QPushButton("应用设置")
        self.apply.setObjectName("primary")
        self.apply.clicked.connect(self.apply_changes)
        actions.addWidget(self.apply, 1)
        side.addLayout(actions)

        self.status = label("插入网线后可自动发现，或输入示波器 IP。", "subtle")
        self.status.setWordWrap(True)
        root.addWidget(self.status)
        self.refresh_controls()

    @staticmethod
    def field(caption, control, suffix=None):
        row = Qt.QHBoxLayout()
        title = label(caption)
        title.setMinimumWidth(62)
        row.addWidget(title)
        row.addWidget(control, 1)
        if suffix:
            row.addWidget(label(suffix, "subtle") if isinstance(suffix, str) else suffix)
        return row

    def step_field(self, caption, control, suffix, key):
        row = self.field(caption, control, suffix)
        buttons = []
        for direction, symbol, verb in ((-1, "−", "减小"), (1, "+", "增大")):
            button = Qt.QPushButton(symbol)
            button.setObjectName("step")
            button.setFixedWidth(28)
            button.setAccessibleName(f"{verb}{caption}")
            button.setToolTip(f"{verb}{caption}并写入示波器")
            button.clicked.connect(lambda _, delta=direction: self.adjust_setting(key, delta))
            row.addWidget(button)
            buttons.append(button)
        self.step_buttons[key] = buttons
        return row

    @staticmethod
    def divider(layout):
        line = Qt.QFrame()
        line.setFrameShape(Qt.QFrame.HLine)
        line.setObjectName("divider")
        layout.addWidget(line)

    def refresh_controls(self):
        editable = self.online and not self.writing
        self.ip.setEnabled(not (self.online or self.busy))
        self.discover.setEnabled(not (self.online or self.busy))
        self.connect_button.setEnabled(self.online or not self.busy)
        self.connect_button.setText("断开" if self.online else "连接")
        self.connection.setText("已连接" if self.online else "连接中" if self.busy else "未连接")
        if self.connection.property("online") != self.online:
            self.connection.setProperty("online", self.online)
            self.connection.style().unpolish(self.connection)
            self.connection.style().polish(self.connection)
        for widget in (self.timebase, self.scale, self.offset, self.trigger_mode):
            widget.setEnabled(editable)
        edge = self.scope_settings and self.scope_settings.trigger_type == "EDGE"
        self.trigger_source.setEnabled(editable and bool(edge))
        self.trigger_level.setEnabled(editable and bool(edge))
        if self.scope_settings:
            channel_enabled = self.scope_settings.channels[self.channel].enabled
            analog_trigger = self.scope_settings.analog_trigger_channel is not None
        else:
            channel_enabled = analog_trigger = False
        available_steps = {
            "timebase": self.scope_settings is not None,
            "scale": channel_enabled, "offset": channel_enabled,
            "trigger_level": analog_trigger,
        }
        for field, buttons in self.step_buttons.items():
            for button in buttons:
                button.setEnabled(editable and available_steps[field] and field not in self.dirty)
        channel_draft = bool(self.dirty.intersection(("scale", "offset")))
        for number, button in self.channel_buttons.items():
            channel = self.scope_settings.channels.get(number) if self.scope_settings else None
            button.setEnabled(self.online and channel is not None and (number == self.channel or not channel_draft))
            if channel is not None:
                message = "通道已开启" if channel.enabled else "通道已关闭"
                if channel_draft and number != self.channel:
                    message = "请先应用或撤销当前通道的垂直设置"
                button.setToolTip(message)
            switch = self.channel_switches[number]
            pending = number in self.pending_channels
            switch.setEnabled(self.online and channel is not None and not pending)
            if not pending:
                switch.setChecked(channel is not None and channel.enabled)
        self.apply.setEnabled(editable and bool(self.dirty))
        self.reset.setEnabled(editable and bool(self.dirty))

    def manual_connection(self):
        if self.online:
            self.connect_button.setEnabled(False)
            self.status.setText("正在断开…")
            self.worker.submit("disconnect")
            return
        try:
            ip = IPv4Address(self.ip.text().strip())
            if ip.is_multicast or ip.is_unspecified or ip.is_loopback or int(ip) == 0xffffffff:
                raise ValueError
        except ValueError:
            self.status.setText("请输入示波器 LAN 页面上的有效 IPv4 地址。")
            return
        self.start_connection(str(ip))

    def start_connection(self, address: str | None):
        if self.online or self.busy or self.closing:
            return
        self.busy = True
        self.refresh_controls()
        self.status.setText("正在查找有线网口…")
        self.worker.submit("connect", address)

    def on_connecting(self, message: str):
        if not self.closing:
            self.busy = True
            self.status.setText(message)
            self.refresh_controls()

    def on_connected(self, ip: str, model: str, firmware: str, method: str):
        self.online, self.busy = True, False
        self.ip.setText(ip)
        self.config.setValue("lastIp", ip)
        self.device.setText(f"SIGLENT {model}  ·  {ip}:5025")
        self.device.setToolTip(f"固件 {firmware} · {method}")
        self.selection_revision, self.channel = self.worker.selected_channel()
        self.channel_buttons[self.channel].setChecked(True)
        self.plot.channel = self.channel
        self.plot.message = "正在读取波形…"
        self.status.setText(f"已通过{method}连接示波器")
        self.refresh_controls()

    def on_disconnected(self, message: str):
        self.online = self.busy = self.writing = False
        self.scope_settings = None
        self.pending_channels.clear()
        self.dirty.clear()
        self.submitted.clear()
        self.status.setText(message)
        self.device.setText("SIGLENT SDS1000X HD · 有线连接")
        self.readout.setText("采样率 —  ·  触发状态 —")
        self.clear_plot("等待连接示波器")
        self.refresh_controls()

    def on_settings(self, settings: Settings):
        self.scope_settings = settings
        self.plot.settings = settings
        self.plot.update()
        channel = settings.channels[self.channel]
        if not channel.enabled:
            waiting = self.pending_channels.get(self.channel) is True
            self.clear_plot(f"正在开启 C{self.channel}…" if waiting else f"C{self.channel} 通道已关闭")
        self.channel_name.setText(f"C{self.channel} 通道")
        self.scale_unit.setText(f"{channel.unit}/div")
        self.offset_unit.setText(channel.unit)
        trigger_channel = settings.analog_trigger_channel
        self.trigger_level_unit.setText(trigger_channel.unit if trigger_channel else "V")
        status = TRIGGER_STATES.get(settings.trigger_status.upper(), settings.trigger_status)
        self.readout.setText(f"{format_rate(settings.sample_rate, 'Sa/s')}  ·  {status}")
        if "timebase" not in self.dirty:
            self.timebase.setEditText(format_time(settings.timebase))
        if "scale" not in self.dirty:
            self.scale.setText(f"{channel.scale:.7g}")
        if "offset" not in self.dirty:
            self.offset.setText(f"{channel.offset:.7g}")
        if "trigger_mode" not in self.dirty:
            self.trigger_mode.setCurrentIndex(next((
                index for index, (_, code) in enumerate(TRIGGER_MODES)
                if settings.trigger_mode.startswith(code)
            ), -1))
        if "trigger_source" not in self.dirty:
            source = settings.trigger_source
            options = [f"C{i}" for i in settings.channels]
            if source and source not in options:
                options.append(source)
            current_options = [self.trigger_source.itemText(i) for i in range(self.trigger_source.count())]
            if current_options != options:
                self.trigger_source.clear()
                self.trigger_source.addItems(options)
            current_source = self.trigger_source.findText(source)
            if current_source != self.trigger_source.currentIndex():
                self.trigger_source.setCurrentIndex(current_source)
        if "trigger_level" not in self.dirty:
            self.trigger_level.setText("" if settings.trigger_level is None else f"{settings.trigger_level:.7g}")
        self.refresh_controls()

    def select_channel(self, channel: int):
        if channel == self.channel:
            return
        self.selection_revision = self.worker.choose_channel(channel)
        self.channel = self.plot.channel = channel
        self.clear_plot(f"正在读取 C{channel}…")
        if self.scope_settings:
            self.on_settings(self.scope_settings)

    def toggle_channel(self, channel: int, enabled: bool):
        if not self.online or channel in self.pending_channels:
            return
        self.pending_channels[channel] = enabled
        self.status.setText(f"正在{'开启' if enabled else '关闭'} C{channel}…")
        self.refresh_controls()
        self.worker.submit("channel_enabled", (channel, enabled))

    def on_channel_applied(self, channel: int, requested: bool, actual: bool):
        self.pending_channels.pop(channel, None)
        state = "开启" if actual else "关闭"
        message = f"C{channel} 已{state}，实机读回确认"
        if requested != actual:
            message = f"C{channel} 开关设置未被采用，实机状态为{state}"
        self.status.setText(message)
        self.refresh_controls()

    def clear_plot(self, message):
        if self.plot.frame is None and self.plot.message == message and self.frame_info.text() == message:
            return
        self.plot.frame = None
        self.plot.message = message
        self.plot.update()
        self.frame_info.setText(message)
        self.last_frame = self.fps = 0.0
        for metric in self.metrics.values():
            metric.setText("—")

    def on_waveform(self, revision: int, channel: int, frame: Waveform | None, note: str):
        if not self.online or revision != self.selection_revision or channel != self.channel or self.scope_settings is None:
            return
        if frame is None:
            if self.pending_channels.get(channel) is True:
                state = "正在开启…"
            elif not self.scope_settings.channels[channel].enabled:
                state = "通道已关闭"
            elif note:
                state = f"暂未取得波形，正在重试。{note}"
            else:
                state = "已开启，等待采集数据…"
            self.clear_plot(f"C{channel} {state}")
            return
        now = time.monotonic()
        if self.last_frame:
            rate = 1 / max(0.001, now - self.last_frame)
            self.fps = 0.75 * self.fps + 0.25 * rate if self.fps else rate
        self.last_frame = now
        self.plot.frame = frame
        self.plot.update()
        self.metrics["frequency"].setText("—" if frame.frequency is None else format_rate(frame.frequency, "Hz"))
        for key, value in (
            ("pp", frame.maximum - frame.minimum), ("max", frame.maximum),
            ("min", frame.minimum), ("mean", frame.mean), ("rms", frame.rms),
        ):
            self.metrics[key].setText(f"{value:.4g} {frame.unit}")
        rate_info = f"  ·  {self.fps:.1f} 帧/s" if self.fps else ""
        sample_info = f"  ·  每 {frame.sample_step:,} 点取 1 点" if frame.sample_step > 1 else ""
        self.frame_info.setText(
            f"采集 {frame.record_points:,} 点  ·  传回 {len(frame.volts):,} 点{sample_info}{rate_info}"
        )

    def edited(self, field: str):
        self.dirty.add(field)
        self.refresh_controls()

    def cancel_edits(self):
        self.dirty.clear()
        if self.scope_settings:
            self.on_settings(self.scope_settings)

    def adjust_setting(self, field: str, direction: int):
        if self.online and not self.writing and field not in self.dirty:
            self.submit_settings("step", (field, direction), {field})

    def apply_changes(self):
        number_fields = {
            "scale": (self.scale, "垂直档位"), "offset": (self.offset, "垂直偏移"),
            "trigger_level": (self.trigger_level, "触发电平"),
        }
        changes = {}
        try:
            for field in self.dirty:
                if field in number_fields:
                    widget, caption = number_fields[field]
                    try:
                        value = float(widget.text().strip())
                        if not math.isfinite(value) or (field == "scale" and value <= 0):
                            raise ValueError
                    except ValueError as error:
                        raise ValueError(f"请输入有效的{caption}数值") from error
                elif field == "timebase":
                    value = parse_time(self.timebase.currentText())
                elif field == "trigger_mode":
                    value = self.trigger_mode.currentData()
                else:
                    value = self.trigger_source.currentText()
                changes[field] = value
        except ValueError as error:
            self.status.setText(str(error))
            return
        self.submit_settings("apply", changes, set(changes))

    def submit_settings(self, command, adjustment, fields):
        self.submitted = fields
        self.writing = True
        self.status.setText("正在写入设置并读回确认…")
        self.refresh_controls()
        self.worker.submit(command, (self.channel, adjustment))

    def on_applied(self, message: str, success: bool):
        self.writing = False
        self.status.setText(message if success else f"设置未完全采用。{message}")
        self.dirty.difference_update(self.submitted)
        self.submitted.clear()
        if self.scope_settings:
            self.on_settings(self.scope_settings)

    def closeEvent(self, event):
        if self.worker.isRunning():
            if not self.closing:
                self.closing = True
                self.setEnabled(False)
                self.status.setText("正在关闭连接…")
                self.worker.submit("quit")
            event.ignore()
            return
        super().closeEvent(event)


def main():
    app = Qt.QApplication(sys.argv)
    app.setApplicationName("示波器工作台")
    window = ScopeWindow()
    window.show()
    sys.exit(app.exec_())


if __name__ == "__main__":
    main()
