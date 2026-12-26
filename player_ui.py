"""FrameSeat's Qt chrome. The video surface and frame processing stay independent."""
from PySide6.QtCore import Qt, QSize, QRectF, QByteArray
from PySide6.QtGui import (QColor, QIcon, QPainter, QPen, QPixmap, QRadialGradient, QFont)
from PySide6.QtSvg import QSvgRenderer
from PySide6.QtWidgets import (
    QWidget, QLabel, QVBoxLayout, QHBoxLayout, QComboBox, QPushButton, QSlider,
    QProgressBar, QCheckBox, QScrollArea, QSizePolicy, QButtonGroup
)

MINT = "#67e5c1"
GLYPHS = {
    "brand": '<path fill="#69ebc2" stroke="none" d="M5 2h20l-3.6 5H1.5zM5 10h13.5L15 15H9L4 22H0L1 16z"/>',
    "cast": '<path d="M3 8V5a1 1 0 0 1 1-1h16a1 1 0 0 1 1 1v13a1 1 0 0 1-1 1h-6M3 11a9 9 0 0 1 9 9M3 15a5 5 0 0 1 5 5M3 19v1h1"/>',
    "mirror": '<rect x="3" y="4" width="14" height="11" rx="2"/><path d="M7 18h4m-2-3v3"/><rect x="13" y="10" width="9" height="10" rx="1.5" fill="#14171e"/>',
    "settings": '<path d="M3 7h4m5 0h9M3 17h10m5 0h3"/><circle cx="9.5" cy="7" r="2.5"/><circle cx="15.5" cy="17" r="2.5"/>',
    "volume": '<path d="M3 9h4l5-4v14l-5-4H3zM16 9a4 4 0 0 1 0 6m3-9a8.3 8.3 0 0 1 0 12"/>',
    "mute": '<path d="M3 9h4l5-4v14l-5-4H3zM16 10l5 5m0-5-5 5"/>',
    "full": '<path d="M3 9V4h5m8 0h5v5M3 15v5h5m8 0h5v-5"/>',
    "stats": '<path d="M4 19v-5m5 5V9m5 10V5m5 14V8"/>',
    "refresh": '<path d="M20 10a8 8 0 1 0-2 8m2-14v6h-6"/>',
    "close": '<path d="m6 6 12 12M18 6 6 18"/>',
    "video": '<rect x="2" y="5" width="20" height="13" rx="2"/><path d="M9 21h6"/>',
    "chevron": '<path d="m6 9 6 6 6-6"/>',
    "play": '<path d="M7 4v16l12-8z"/>',
    "port": '<path d="M3 7h18v7l-4 4H7l-4-4zM7 11h10"/>',
}


def pixmap(name, size=20, color="#d7dce5"):
    svg = (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 26 24" fill="none" '
           f'stroke="{color}" stroke-width="1.85" stroke-linejoin="round" stroke-linecap="round">'
           + GLYPHS[name] + '</svg>')
    pm = QPixmap(size * 2, size * 2)
    pm.fill(Qt.transparent)
    painter = QPainter(pm)
    QSvgRenderer(QByteArray(svg.encode())).render(painter)
    painter.end()
    pm.setDevicePixelRatio(2.)
    return pm


class Choice(QComboBox):
    def __init__(self, label):
        super().__init__()
        self.setAccessibleName(label)
        self.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.setMinimumContentsLength(1)
        self.setFixedHeight(34)
        self._arrow = pixmap('chevron', 16, '#a1a9b9')

    def paintEvent(self, event):
        super().paintEvent(event)
        p = QPainter(self)
        if not self.isEnabled():
            p.setOpacity(.4)
        p.drawPixmap(self.width()-23, (self.height()-16)//2, self._arrow)
        p.end()

    def showPopup(self):
        width = max([self.fontMetrics().horizontalAdvance(self.itemText(i))
                     for i in range(self.count())] + [0])
        self.view().setMinimumWidth(min(520, max(self.width(), width+40)))
        super().showPopup()


class Readout(QLabel):
    """Elide long diagnostics without expanding the window or losing the full tooltip."""
    def __init__(self, text=''):
        super().__init__(text)
        self.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.setObjectName('readout')

    def setText(self, text):
        super().setText(text)
        self.setToolTip(text)

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setPen(QColor('#b1bac9'))
        painter.drawText(self.rect(), Qt.AlignRight | Qt.AlignVCenter,
                         self.fontMetrics().elidedText(self.text(), Qt.ElideRight, self.width()))
        painter.end()


class Standby(QWidget):
    """Quiet empty state. Hidden as soon as a real frame reaches the preview."""
    def __init__(self, owner):
        super().__init__(owner._gl)
        self.owner = owner
        self.setAttribute(Qt.WA_TransparentForMouseEvents)
        self.setAttribute(Qt.WA_OpaquePaintEvent)
        self.cable = pixmap("port", 34, MINT)

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        cx, cy = self.width()/2, self.height()/2
        grad = QRadialGradient(cx, cy-32, max(280, self.height()*.78))
        grad.setColorAt(0, QColor("#132426"))
        grad.setColorAt(.48, QColor("#0d141a"))
        grad.setColorAt(1, QColor("#090c11"))
        p.fillRect(self.rect(), grad)
        p.setPen(QColor(130, 185, 189, 32))
        for x in range(int(cx)%26, self.width(), 26):
            for y in range(int(cy)%26, self.height(), 26):
                p.drawPoint(x, y)
        p.translate(cx, cy - 35)
        p.setPen(QPen(QColor("#31474a"), 1))
        p.setBrush(QColor("#152b2b"))
        p.drawRoundedRect(QRectF(-31,-28,62,56), 16,16)
        p.drawPixmap(-17,-17,self.cable)
        p.setPen(QPen(QColor("#5fc5aa"), 1.7))
        for d in (-1,1):
            for e in (-1,1):
                p.drawLine(62*d,35*e,52*d,35*e)
                p.drawLine(62*d,35*e,62*d,25*e)
        connected = bool(self.owner._vid_combo.currentData())
        text = "等待影像訊號" if connected else "選擇擷取裝置"
        hint = ("請檢查 HDMI 訊號與擷取格式" if connected else "連接擷取卡後，在裝置設定中重新掃描")
        for y, size, weight, color, message in [(68,19,600,"#edf5fa",text),(97,13,400,"#95a6b5",hint)]:
            font = QFont(self.font())
            font.setPixelSize(size)
            font.setWeight(QFont.Weight(weight))
            p.setFont(font)
            p.setPen(QColor(color))
            p.drawText(QRectF(-cx, y-16, 2*cx, 30), Qt.AlignCenter, message)
        p.end()


THEME = """
QMainWindow, QDialog, QWidget#central { background: #090c11; }
QWidget { color: #e5e9f1; font-family: 'Segoe UI', 'Microsoft JhengHei UI'; font-size: 13px; }
QWidget#header, QWidget#dock, QDialog { background: #14171e; }
QWidget#header { border-bottom: 1px solid #292e37; }
QWidget#dock { border-top: 1px solid #292e37; }
QLabel { background: transparent; border: none; }
QLabel#brand { font-size: 20px; font-weight: 700; color: #f4f6fe; }
QLabel#section { font-size: 14px; font-weight: 600; color: #f3f5fb; }
QLabel#caption { color: #9ca7b9; font-size: 12px; }
QLabel#readout { font-size: 12px; }
QWidget#line { background: #303540; }
QPushButton, QComboBox, QLineEdit { background: #20252e; border: 1px solid #323946;
    padding: 0 10px; min-height: 30px; border-radius: 7px; }
QPushButton:hover, QComboBox:hover { background: #2a303b; border-color: #465063; }
QPushButton:focus, QComboBox:focus, QLineEdit:focus { border-color: #4cae99; }
QPushButton:disabled, QComboBox:disabled, QCheckBox:disabled { color: #757e8f; }
QPushButton#quiet, QComboBox#source { background: transparent; border-color: transparent; }
QPushButton#quiet:hover, QComboBox#source:hover { background: #242a34; }
QPushButton#action { background: #68e4c1; color: #09221f; font-weight:600; border-color: #68e4c1; }
QPushButton#action:hover { background: #92efcf; }
QPushButton:pressed, QPushButton:checked, QPushButton#quiet:checked { background: #203f3b; color: #79ebce; border-color:#305750; }
QComboBox { padding-right: 22px; }
QComboBox::drop-down { width: 20px; border: none; background: transparent; }
QComboBox::down-arrow { image:none; }
QComboBox QAbstractItemView { background: #1d222b; color:#dfe5ec; border: 1px solid #363d4c;
    selection-background-color: #254840; selection-color:#88efd6; padding: 4px; outline:0; }
QComboBox QAbstractItemView::item { min-height: 28px; padding: 4px 10px; }
QWidget#segment { background: #0d1016; border: 1px solid #2a303b; border-radius: 9px; }
QPushButton#rate { color: #a4adbc; font-size: 12px; font-weight: 600; background: transparent;
    min-height: 26px; border: 0; border-radius: 6px; padding: 0 9px; }
QPushButton#rate:hover { background:#222a35; color: white; }
QPushButton#rate:checked { background:#2c3742; color:#86f2cf; }
QPushButton#rate:disabled { color:#687181; }
QScrollArea#drawer, QWidget#panel { background: #171b23; border: none; }
QScrollArea#drawer { border-left: 1px solid #2c323d; }
QScrollBar:vertical { background:#171b23; width:6px; }
QScrollBar::handle:vertical { background:#414959; border-radius:3px; min-height: 30px; }
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height:0; }
QSlider::groove:horizontal { height:4px; background:#363e4d; border-radius:2px; }
QSlider::sub-page:horizontal { background:#68e4c1; border-radius:2px; }
QSlider::handle:horizontal { background:#e6fff6; width:12px; margin:-4px 0; border-radius:6px; }
QCheckBox { color:#bbc4d4; spacing:8px; }
QCheckBox::indicator { width:14px; height:14px; border:1px solid #566072; border-radius:4px; }
QCheckBox::indicator:checked { background:#65deb9; border:1px solid #65deb9; }
QToolTip { background:#272d38; color:#f3f6fb; border:1px solid #434d5e; padding:5px; }
"""



def label(text, role="caption"):
    widget = QLabel(text)
    widget.setObjectName(role)
    return widget


def button(name, caption, tip, callback, style="quiet", tint="#d9e0eb"):
    b = QPushButton(caption)
    b.setObjectName(style)
    b.setToolTip(tip)
    b.setAccessibleName(tip)
    b.setCursor(Qt.PointingHandCursor)
    b.setFixedHeight(34)
    if not caption:
        b.setFixedWidth(36)
    if name:
        b.setIcon(QIcon(pixmap(name, 20, tint)))
        b.setIconSize(QSize(20, 20))
    if callback:
        b.clicked.connect(callback)
    return b


def line(vertical=False):
    rule = QWidget()
    rule.setObjectName("line")
    if vertical:
        rule.setFixedSize(1, 20)
    else:
        rule.setFixedHeight(1)
    return rule


def row(panel, margins=(0,0,0,0), gap=8):
    layout = QHBoxLayout(panel) if panel is not None else QHBoxLayout()
    layout.setContentsMargins(*margins)
    layout.setSpacing(gap)
    return layout


def build(win, root):
    win.setStyleSheet(THEME)
    win.setWindowIcon(QIcon(pixmap('brand', 32)))
    win.centralWidget().setObjectName("central")
    win._advanced = QWidget()
    win._advanced.setObjectName("header")
    top = row(win._advanced, (17,10,14,10), 7)
    mark = QLabel()
    mark.setPixmap(pixmap('brand', 28))
    top.addWidget(mark)
    top.addWidget(label('FrameSeat', 'brand'))
    top.addSpacing(11)
    top.addWidget(line(True))
    top.addSpacing(4)
    win._vid_combo = Choice('視訊裝置')
    win._vid_combo.setObjectName('source')
    win._vid_combo.setMinimumWidth(110)
    win._vid_combo.setMaximumWidth(345)
    win._vid_combo.currentTextChanged.connect(win._vid_combo.setToolTip)
    top.addWidget(win._vid_combo, 5)
    top.addStretch(1)
    win._mirror_btn = button('mirror','第二螢幕','副畫面  F9',win._toggle_mirror)
    win._lan_btn = button('cast','內網串流','分享至瀏覽器  F10',win._open_lan)
    win._settings_btn = button('settings','裝置設定','視訊、畫質與音訊設定',None,'action','#102c2b')
    win._settings_btn.setCheckable(True)
    for b in (win._mirror_btn, win._lan_btn, win._settings_btn):
        top.addWidget(b)
    root.addWidget(win._advanced)

    win._status = QLabel()
    win._status.setWordWrap(True)
    win._status.setStyleSheet('background:#192630;color:#c2d6df;padding:7px 16px;font-size:12px')
    win._status.hide()
    win._telemetry = win._settings.value('hdr/telemetry', False, type=bool)
    root.addWidget(win._status)

    center = row(None, gap=0)
    root.addLayout(center, 1)
    win._stage = QVBoxLayout()
    win._stage.setSpacing(0)
    center.addLayout(win._stage, 1)
    win._bar = QScrollArea()
    win._bar.setObjectName('drawer')
    win._bar.setWidgetResizable(True)
    win._bar.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
    win._bar.setFixedWidth(332)
    panel = QWidget()
    panel.setObjectName('panel')
    win._bar.setWidget(panel)
    center.addWidget(win._bar)
    win._settings_btn.toggled.connect(win._bar.setVisible)
    win._bar.hide()
    form = QVBoxLayout(panel)
    form.setContentsMargins(18,14,18,18)
    form.setSpacing(10)

    def section(name, title, first=False):
        if not first:
            form.addSpacing(5)
            form.addWidget(line())
            form.addSpacing(4)
        r = row(None)
        ic = QLabel()
        ic.setPixmap(pixmap(name, 19, MINT))
        r.addWidget(ic)
        r.addWidget(label(title,'section'))
        r.addStretch()
        if first:
            r.addWidget(button('close','','關閉設定',win._settings_btn.click))
        form.addLayout(r)

    def field(title, combo):
        r = row(None)
        caption = label(title)
        caption.setFixedWidth(64)
        r.addWidget(caption)
        r.addWidget(combo, 1)
        form.addLayout(r)
        return combo

    def choice(title, items, key, default):
        combo = Choice(title)
        for text, value in items:
            combo.addItem(text, value)
        combo.setCurrentIndex(max(0, combo.findData(win._settings.value(key, default))))
        return field(title, combo)

    section('port', '擷取訊號', True)
    win._res_combo = field('解析度', Choice('解析度'))
    win._fmt_combo = field('影像格式', Choice('影像格式'))
    win._fps_combo = field('擷取 FPS', Choice('擷取 FPS'))
    win._mode_source = label('')
    win._mode_source.setWordWrap(True)
    form.addWidget(win._mode_source)
    r = row(None)
    r.addWidget(button('refresh','重新掃描','重新列出視訊裝置',win._rescan,'base'))
    r.addWidget(button(None,'重新連線','以目前模式重新開啟',win._restart_capture,'base'))
    form.addLayout(r)

    section('video', '播放與色彩')
    win._preset = choice('播放模式', [('自訂設定',''), ('SDR 原畫','sdr'), ('SDR 補幀 60','sdr60'),
                              ('SDR 補幀 120','sdr120'), ('HDR 原畫','off'),
                              ('HDR 補幀 60','60'), ('HDR 補幀 120','120')], 'hdr/preset', '')
    win._hdr_mode = choice('HDR 輸出', [('自動','auto'), ('原生 HDR','native'),
                                     ('轉 SDR','sdr')], 'hdr/output','auto')
    win._hdr_input = choice('輸入色彩', [('依裝置標記','auto'), ('PS5 HDR10／裝置色階','ps5'),
                          ('指定 PQ 限幅','limited'), ('指定 PQ 全幅','full')], 'hdr/input','auto')
    win._quality = choice('補幀品質', [('建議檔位','recommended'), ('效能（Low）','low'),
                         ('均衡（Medium）','medium'), ('高品質（High）','high')], 'vfg/quality', 'recommended')
    win._quality.setToolTip('建議檔位會在 60 fps 使用 High，在 120 fps 和自動模式使用 Medium。')
    win._deband_cb = QCheckBox('平滑色帶')
    win._deband_cb.toggled.connect(win._on_deband)
    form.addWidget(win._deband_cb)

    section('volume','音訊')
    win._ain_combo = field('輸入', Choice('音訊輸入'))
    win._aout_combo = field('輸出', Choice('音訊輸出'))
    for combo in (win._ain_combo,win._aout_combo):
        combo.currentTextChanged.connect(combo.setToolTip)
    win._level_bar = QProgressBar()
    win._level_bar.setFixedHeight(5)
    win._level_bar.setRange(0,100)
    win._level_bar.setTextVisible(False)
    field('電平',win._level_bar)
    r = row(None)
    r.addWidget(label('音訊延遲'))
    win._delay_slider = QSlider(Qt.Horizontal)
    win._delay_slider.setRange(-100,400)
    win._delay_slider.setToolTip('可減少補幀補償，總延遲最低為零。')
    win._delay_slider.valueChanged.connect(win._on_delay)
    win._delay_lbl = label('0 ms')
    win._delay_lbl.setFixedWidth(52)
    win._delay_lbl.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
    r.addWidget(win._delay_slider, 1)
    r.addWidget(win._delay_lbl)
    form.addLayout(r)
    form.addStretch()

    win._confirm_hdr = button(None,'PS5 已輸出 HDR10 · 開啟 HDR','確認來源已在輸出 PQ 後再使用',
                              win._open_confirmed_hdr,'base')
    root.addWidget(win._confirm_hdr)
    win._confirm_hdr.hide()

    win._dock = QWidget()
    win._dock.setObjectName('dock')
    controls = row(win._dock, (14,10,14,10), 9)
    root.addWidget(win._dock)
    win._audio_btn = button('mute','','擷取卡聲音開關',win._toggle_audio)
    win._audio_btn.setCheckable(True)
    win._audio_btn.toggled.connect(lambda on: win._audio_btn.setIcon(
        QIcon(pixmap('volume' if on else 'mute',20,MINT if on else '#bcc5d4'))))
    controls.addWidget(win._audio_btn)
    win._vol_slider = QSlider(Qt.Horizontal)
    win._vol_slider.setRange(0,200)
    win._vol_slider.setValue(100)
    win._vol_slider.setFixedWidth(98)
    win._vol_slider.setAccessibleName('音量')
    win._vol_slider.valueChanged.connect(win._on_volume)
    win._vol_lbl = label('100%')
    win._vol_lbl.setFixedWidth(40)
    controls.addWidget(win._vol_slider)
    controls.addWidget(win._vol_lbl)
    controls.addWidget(line(True))
    controls.addSpacing(4)
    win._fg_caption = label('播放')
    controls.addWidget(win._fg_caption)
    win._fg = QComboBox(win._dock)
    win._fg.hide()
    segment = QWidget()
    segment.setObjectName('segment')
    seg = row(segment, (4,4,4,4), 3)
    win._rate_group = QButtonGroup(win)
    for index, (text, value, hint) in enumerate([('原畫','off','F5'), ('60 fps','60','F6'),
                                                ('120 fps','120','F7'), ('自動','auto','依 GPU 負載調整')]):
        win._fg.addItem(text,value)
        b = button(None,text,hint,None,'rate')
        b.setFixedHeight(27)
        b.setCheckable(True)
        win._rate_group.addButton(b,index)
        seg.addWidget(b)
    win._rate_group.idClicked.connect(win._fg.setCurrentIndex)
    win._fg.currentIndexChanged.connect(lambda i: win._rate_group.button(i).setChecked(True) if i >= 0 else None)
    win._rate_group.button(0).setChecked(True)
    controls.addWidget(segment)
    win._info = Readout('等待訊號…')
    controls.addWidget(win._info,1)
    win._stats_btn = button('stats','','效能資訊  F8',win._toggle_metrics)
    win._stats_btn.setCheckable(True)
    win._stats_btn.setChecked(win._telemetry)
    controls.addWidget(win._stats_btn)
    controls.addWidget(button('full','','全螢幕  F11',win._toggle_fullscreen))


def update_controls(win):
    win._rate_group.button(max(0,win._fg.currentIndex())).setChecked(True)
    for b in win._rate_group.buttons():
        b.setEnabled(win._fg.isEnabled())
    if not win._saved_capture:
        note = 'GC553G2 · 包含未列舉的 MJPEG 模式' if win._vid_combo.currentData() else '尚未選取裝置'
        win._mode_source.setText('正在讀取裝置…' if win._probe else win._mode_note or note)
    win._vid_combo.setToolTip(win._vid_combo.currentText())
    win._audio_btn.setEnabled(win._ain_combo.currentData() is not None)
    win._vid_combo.setAccessibleDescription('選擇 HDMI 擷取卡或相容的視訊來源')
