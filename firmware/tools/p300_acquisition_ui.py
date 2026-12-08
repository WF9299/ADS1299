"""Acquisition configuration and internal-source pages sharing one controller."""
import time
import numpy as np
from PyQt5 import QtWidgets
import pyqtgraph as pg
from .p300_config_control import ConfigClient, RATES
from .p300_internal_signal import InternalSignalAnalyzer


class AcquisitionPanel(QtWidgets.QGroupBox):
    def __init__(self, owner):
        super().__init__("ADS1299 采集配置",owner)
        self.owner=owner
        self.client=None
        self.waiting=None
        self.deadline=0
        self.config={}
        grid=QtWidgets.QGridLayout(self)
        self.rate=QtWidgets.QComboBox()
        for rate in RATES:self.rate.addItem(f"{rate} SPS",rate)
        self.rate.setCurrentIndex(2)
        grid.addWidget(QtWidgets.QLabel("待应用采样率"),0,0)
        grid.addWidget(self.rate,0,1)
        self.query=QtWidgets.QPushButton("查询实际")
        self.apply=QtWidgets.QPushButton("应用并回读")
        grid.addWidget(self.query,0,2);grid.addWidget(self.apply,0,3)
        self.checks=[]
        for ch in range(8):
            box=QtWidgets.QCheckBox(f"CH{ch+1}");box.setChecked(True)
            grid.addWidget(box,1+ch//4,ch%4);self.checks.append(box)
        self.actual=QtWidgets.QLabel("实际配置：未知")
        self.status=QtWidgets.QLabel("应用前停止记录和 HTTP；至少保留一路。重启恢复默认配置。")
        for label in (self.actual,self.status):label.setWordWrap(True)
        grid.addWidget(self.actual,3,0,1,4);grid.addWidget(self.status,4,0,1,4)
        self.query.clicked.connect(lambda:self.start())
        self.apply.clicked.connect(self.apply_settings)

    def safe(self):
        w=self.owner
        return (w.connected and w.peer_ip and self.config.get("acquisition_control") is True
                and not w.acquisition_pending and not w.bias_pending and not w.gain_pending
                and not w.tx_pending and not w.impedance_active and not w.self_test_pending
                and not w.restore_failed)

    def refresh(self):
        w=self.owner
        if w.acquisition_pending and time.monotonic()>self.deadline:
            w.acquisition_pending=False;self.waiting=None
            self.status.setText("未收到匹配的数据配置；请查询实际或重新连接。")
        safe=bool(self.safe())
        normal=self.config.get("config_id",1)==1
        self.query.setEnabled(safe)
        self.apply.setEnabled(safe and normal and w.has_valid_eeg and w.writer is None and w.http_sender is None)
        for widget in (self.rate,*self.checks):widget.setEnabled(not w.acquisition_pending)
        if hasattr(w,"signal_panel"):w.signal_panel.refresh_controls()

    def apply_settings(self):
        if not self.apply.isEnabled():return
        mask=sum(1<<i for i,c in enumerate(self.checks) if c.isChecked())
        if not mask:self.status.setText("至少启用一个采集通道。");return
        self.start(dict(mode=0,rate=self.rate.currentData(),mask=mask,amplitude=0))

    def start(self,target=None):
        if not self.safe():return
        w=self.owner
        if target is not None:
            target={**target,"stream_id":int(self.config.get("stream_id",0))}
            if not target["stream_id"]:self.status.setText("缺少有效数据会话，请等待数据配置。");return
        if self.client:self.client.stop();self.client.join()
        self.client=ConfigClient(w.peer_ip,exchange=w._control_exchange())
        w.acquisition_pending=True;self.waiting=None;self.deadline=time.monotonic()+15
        self.status.setText("正在应用并回读配置…" if target else "正在查询设备实际配置…")
        self.client.start(w.events,w.active_receiver_epoch,target=target)
        self.refresh();w._update_record_controls()

    def handle(self,event):
        if event.get("source") is not self.client:return
        w=self.owner
        if "error" in event:
            w.acquisition_pending=False;self.status.setText("配置未确认："+event["error"]);self.refresh();return
        r=event["result"];target=event.get("target")
        matches=(not target or (r.mode==(0 if target["mode"]==4 else target["mode"])
            and (target["mode"]!=0 or (r.rate==target["rate"] and r.mask==target["mask"]))
            and (target["mode"] not in (1,2,3) or r.amplitude==target["amplitude"])))
        if r.status or not r.verified or not matches:
            w.acquisition_pending=False
            self.status.setText(f"配置未应用：状态 {r.status}；请核对通道与 BIAS 参与掩码。")
            if r.status==5:w.restore_failed=True
            self.refresh();return
        if r.config_id==1:
            w.bias_actual_mask=r.normal_bias;w.bias_power_supported=True
            w.bias_actual_label.setText(f"设备实际：0x{r.normal_bias:02X}（采集配置回读）")
            if target and target["mode"]==0:
                w._set_bias_checkbox_mask(r.normal_bias if r.normal_bias else w.bias_draft_mask & r.normal_mask)
        self.actual.setText(f"设备回读：{r.rate} SPS | 掩码 0x{r.mask:02X} | PGA {r.gain} 倍 | config {r.config_id}")
        if target:
            self.waiting=(r.stream_id,r.config_id,r.rate,r.mask)
            self.status.setText("寄存器回读通过；等待匹配的新数据配置…")
            self.update_config(self.config)
        else:
            w.acquisition_pending=False;self.status.setText("查询完成：设备已回读确认。")
        self.refresh()

    def update_config(self,config):
        self.config=dict(config)
        if config.get("acquisition_control"):
            rate=config.get("sample_rate_hz",1000);mask=config.get("active_channel_mask",255)
            self.actual.setText(f"实际：{rate} SPS | 掩码 0x{mask:02X} | config {config.get('config_id',1)} | "
                                +( "已回读" if config.get("acquisition_verified") else "未验证"))
        else:self.actual.setText("当前固件未提供采集配置控制；升级固件后可用。")
        if self.waiting:
            current=(config.get("stream_id"),config.get("config_id",1),config.get("sample_rate_hz",1000),config.get("active_channel_mask",255))
            if current==self.waiting and config.get("acquisition_verified") is True:
                self.waiting=None;self.owner.acquisition_pending=False
                self.status.setText("配置已生效，寄存器与数据配置一致。")
        self.refresh()

    def stop(self):
        if self.client:self.client.stop();self.client.join()
        self.client=None;self.waiting=None;self.owner.acquisition_pending=False


class InternalSignalPage(QtWidgets.QWidget):
    def __init__(self,owner):
        super().__init__(owner);self.owner=owner;self.analyzer=InternalSignalAnalyzer()
        layout=QtWidgets.QVBoxLayout(self)
        row=QtWidgets.QGridLayout();self.mode=QtWidgets.QComboBox();self.amplitude=QtWidgets.QComboBox()
        for label,value in (("内部方波 1.953125 Hz",2),("内部方波 0.9765625 Hz",1),("内部直流",3)):self.mode.addItem(label,value)
        self.amplitude.addItem("幅度 1×（VREF/2400）",0);self.amplitude.addItem("幅度 2×",1)
        self.start=QtWidgets.QPushButton("开启内部测试");self.stop=QtWidgets.QPushButton("停止自检并恢复正常")
        for i,item in enumerate((self.mode,self.amplitude,self.start,self.stop)):row.addWidget(item,i//2,i%2)
        layout.addLayout(row)
        self.start.clicked.connect(self.begin)
        self.stop.clicked.connect(lambda:owner.acquisition_panel.start(dict(mode=4,rate=0,mask=0,amplitude=0)))
        short=QtWidgets.QPushButton("查看原内部短接检测页")
        short.clicked.connect(lambda:owner.tabs.setCurrentIndex(2));layout.addWidget(short)
        self.status=QtWidgets.QLabel("等待内部测试；诊断原始数据不进入正式记录或 HTTP。")
        self.status.setWordWrap(True);layout.addWidget(self.status)
        self.channel=QtWidgets.QComboBox()
        for i in range(8):self.channel.addItem(f"CH{i+1}",i)
        layout.addWidget(self.channel)
        self.plot=pg.PlotWidget(background="k");self.plot.setLabel("left","原始电压",units="µV")
        self.plot.setMinimumHeight(150);self.plot.setMaximumHeight(200)
        self.plot.getAxis("left").enableAutoSIPrefix(False)
        self.plot.setLabel("bottom","时间",units="s");self.curve=self.plot.plot(pen="#50ffff")
        layout.addWidget(self.plot)
        self.table=QtWidgets.QTableWidget(8,7)
        self.table.setMinimumHeight(230)
        self.table.setHorizontalHeaderLabels(["通道","频率 Hz","P-P µV","DC µV","残差 µV","削顶","链路判定"])
        self.table.setToolTip("P-P为10%/90%分位差；残差为相对高/低平台的RMS，DC模式为标准差。")
        self.table.horizontalHeader().setSectionResizeMode(QtWidgets.QHeaderView.Stretch)
        layout.addWidget(self.table)
        note=QtWidgets.QLabel("内部测试绕过外部电极；结果用于内部链路检查，不能替代电极接触测试或绝对幅值校准。")
        note.setWordWrap(True);layout.addWidget(note)

    def refresh_controls(self):
        w=self.owner;p=w.acquisition_panel;active=p.config.get("config_id")==3
        safe=bool(p.safe() and p.config.get("internal_signal_control"))
        self.start.setEnabled(safe and p.config.get("config_id",1)==1 and w.has_valid_eeg)
        self.stop.setEnabled(safe and active)
        self.mode.setEnabled(not active and not w.acquisition_pending)
        self.amplitude.setEnabled(not active and not w.acquisition_pending)

    def begin(self):
        if self.start.isEnabled():
            self.analyzer.reset()
            self.owner.acquisition_panel.start(dict(mode=self.mode.currentData(),rate=1000,mask=255,amplitude=self.amplitude.currentData()))

    def ingest(self,batch,config):
        self.analyzer.ingest(batch,config)
        self.last_batch_time=time.monotonic()

    def refresh_metrics(self):
        w=self.owner
        if w.model.last_config_id!=3 or not w.connected:
            self.curve.clear();self.table.clearContents()
            self.status.setText("等待内部测试；诊断原始数据不进入正式记录或 HTTP。")
            return
        if time.monotonic()-getattr(self,"last_batch_time",0)>2:
            self.table.clearContents()
            self.status.setText("内部测试数据已超时；暂停判定，等待连续数据。")
            self.analyzer.reset()
            return
        a=self.analyzer;snapshot=a.snapshot()
        self.status.setText("内部测试信号，非EEG｜"+snapshot["status"])
        if len(a.values):self.curve.setData((np.arange(len(a.values))-len(a.values)+1)/1000,a.values[:,self.channel.currentData()])
        if not snapshot["ready"]:
            self.table.clearContents()
            return
        for i,r in enumerate(snapshot["rows"]):
            cells=[f"CH{i+1}","--" if r["frequency"] is None else f"{r['frequency']:.5f}",
                   f"{r['pp']:.2f}",f"{r['mean']:.2f}",f"{r['residual']:.2f}","是" if r["clipped"] else "否",r["grade"]]
            for j,text in enumerate(cells):self.table.setItem(i,j,QtWidgets.QTableWidgetItem(text))
