"""Contiguous raw internal-source diagnostics, independent of display filtering."""
import numpy as np
from .p300_common import codes_to_uv


class InternalSignalAnalyzer:
    def __init__(self, count=8192):
        self.count = count
        self.reset()

    def reset(self):
        self.values = np.empty((0, 8))
        self.stream = self.next_seq = None
        self.config = {}

    def ingest(self, batch, config):
        if batch.config_id != 3 or config.get("sample_rate_hz",1000) != 1000:
            self.reset()
            return
        if self.stream != batch.stream_id or self.next_seq != batch.start_seq:
            self.reset()
        self.config = dict(config)
        self.stream = batch.stream_id
        self.next_seq = (batch.start_seq+len(batch.samples)) & 0xffffffff
        values = codes_to_uv(batch.samples,config.get("vref_v",4.5),config.get("pga_gain",12))
        self.values = np.concatenate((self.values,values))[-self.count:]

    def snapshot(self):
        if len(self.values) < self.count:
            return {"ready":False,"status":f"积累原始自检数据：{len(self.values)}/8192 点"}
        frequency_code = self.config.get("test_frequency_code",1)
        expected = {0:.9765625,1:1.953125,3:0.0}.get(frequency_code)
        if expected is None or self.config.get("acquisition_verified") is not True:
            return {"ready":False,"status":"设备未确认内部测试配置"}
        vref = self.config.get("vref_v",4.5)
        nominal = vref*1e6/2400*(1+self.config.get("test_amplitude_code",0))
        fullscale = vref*1e6/self.config.get("pga_gain",12)
        low, high = np.percentile(self.values,[10,90],axis=0)
        pp = high-low
        median_pp = max(float(np.median(pp)),1e-12)
        median_dc = max(float(np.median(np.abs(np.mean(self.values,axis=0)))),1e-12)
        rows=[]
        for ch in range(8):
            x=self.values[:,ch]
            mean=float(np.mean(x))
            clipped=bool(np.any(~np.isfinite(x)) or np.any(np.abs(x)>=.98*fullscale))
            frequency=None
            if expected:
                middle=(high[ch]+low[ch])/2
                edges=np.flatnonzero((x[:-1]<middle) & (x[1:]>=middle))+1
                if len(edges)>1:
                    intervals=np.diff(edges)
                    intervals=intervals[intervals>1000/(expected*2)]
                    if len(intervals): frequency=1000/float(np.median(intervals))
                passed=(not clipped and pp[ch]>.2*nominal and .8<=pp[ch]/median_pp<=1.2
                        and frequency is not None and abs(frequency/expected-1)<.03)
                plateau=np.where(x>=middle,high[ch],low[ch])
                residual=float(np.sqrt(np.mean((x-plateau)**2)))
                passed=passed and residual<=max(10,.15*pp[ch])
            else:
                residual=float(np.std(x))
                passed=(not clipped and abs(mean)>.2*nominal and residual<max(10,abs(mean)*.1)
                        and .8<=abs(mean)/median_dc<=1.2)
            rows.append(dict(frequency=frequency,mean=mean,pp=float(pp[ch]),
                residual=residual,clipped=clipped,grade="PASS" if passed else "WARN"))
        return {"ready":True,"rows":rows,"expected_frequency":expected,
                "status":"链路检查通过（非绝对幅值校准）" if all(r["grade"]=="PASS" for r in rows)
                else "部分通道需检查；查看频率、幅度一致性或削顶"}
