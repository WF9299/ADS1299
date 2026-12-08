# 10k星形假负载与0.5Hz频谱显示

- 用户将CH1–CH8、REF(SRB1)、BIAS各串10kΩ并汇到同一节点。实际增益12倍，BIAS掩码F0，FF视觉相似；当前条件取代早先人体gain2/3F，不可混用。F0选CH5–8派生BIAS；BIASOUT仍驱动公共节点。该接法是零差分基准负载，不是真实头模，也不能据此期待每路阻抗读数恰好10kΩ。
- 上图RAW_FULL/2秒，CH3交流主峰56Hz/.11µV，DC−43.28µV，纵轴手动1µV使DC出界；状态LISTENING、SPS0、数据年龄507582ms，是断线后旧窗口。不可把该图作为当前在线采样质量证明，不可用.11µV单谱点推断全带RMS。
- 权威代码D:/Project/ADS1299EEG/ADS1299_TONG_V2_P/firmware/tools/p300_monitor.py _refresh_spectrum：RAW_FULL保留均值，乘np.hanning后rFFT；其他模式FFT先减均值。窗口跟随波形1/2/5秒。谱幅值是µV单边峰值，非PSD/RMS。
- 重要诊断：纯恒定−43.28µV，用当前算法2秒/1000SPS时DC43.28、首格0.5Hz43.312461µV；5秒时首格0.2Hz43.292984µV。不是实测交流源，是Hann窗DC响应。主峰文字排除<=.5Hz不影响绘制此峰。
- 减均值消掉常量但不消掉慢漂移；数值示例20µV线性变化/2秒减均值后0.5Hz4.774981µV，线性去趋势可消除此示例。不能把所有低频峰都归于软件，真实接触/公共参考/偏置/温漂仍可能存在。
- 先恢复新数据；保持负载/增益/BIAS不变，比较RAW_FULL与RAW、2秒与5秒。峰随首格1/T移动支持DC窗效应；确认真实0.5Hz需更长记录及稳定重复周期。当前未修改FFT或滤波行为。
- 扩展电子头模：在单个输入支路与公共节点之间用浮地/隔离微伏差分源注入可控信号；仅驱动所有端口共享节点会大部被差分抵消。已有AD9959输出/衰减/接地和CSR状态尚不能假定验证。皮肤接触用Rs+(Rp||Cp)，TI示例51kΩ||47nF；示例值不代表用户实际头皮。不强迫恢复之前暂停的盐水实验。
- 依据：NumPy Hann定义 https://numpy.org/doc/stable/reference/generated/numpy.hanning.html；SciPy有限窗口/泄漏 https://docs.scipy.org/doc/scipy/tutorial/signal.html#spectral-analysis；TI ADS1299 https://www.ti.com/lit/ds/symlink/ads1299.pdf 。本次只读分析+离线数值复算，未改产品代码/设备，日志/记忆仅本地不公开推送。
