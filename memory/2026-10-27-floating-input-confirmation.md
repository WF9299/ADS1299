# 2026-10-27 悬空输入确认：解释此前100Hz/削顶记录时优先使用

用户明确确认：本轮CH1/CH2/CH4/CH5/CH6的采集电极、CH3的Ag/AgCl电极，以及REF和BIAS电极，全部未接触人体或任何导电假负载，均悬空；CH7/CH8没有电极。

这是当前诊断的权威测试条件，优先于此前按有效人体连接推测接触不良、REF故障或BIAS抑制不佳的解释。接了电极导线不代表输入具有稳定电位。开路高阻输入会拾噪并受偏置/漏电影响而漂移，BIAS没有经外部导电介质回到输入的有效反馈路径。这些记录不能评价正常EEG/闭环BIAS性能，也不足以判断板子损坏或唯一定位100Hz源。

已核实新增两文件确实配置正确、连续采样且全程配置一致：
- capture_bias3B_gain12.jsonl：15.94秒15940点，BIAS=0x3B verified，gain12。CH3均值换算−364.914mV，7132点负满量程（44.74%）。全段五阶谐波拟合：CH1 50/100Hz=24.661/7.697mV，CH3=14.707/6.366mV。
- capture_bias3B_gain6.jsonl：10.72秒10720点，BIAS=0x3B verified，gain6。CH3均值换算−693.191mV，3512点达到新的−750000.0894µV负满量程（32.76%）。CH1 50/100Hz=28.278/15.902mV，CH3=63.166/21.471mV。
- 原capture.jsonl为BIAS FF/gain12，CH3负满量程47.02%。改变掩码/增益没有解决开路状态，幅值前后变化不用于断言设置使性能变差。

下一步先运行Monitor内部短接自检，验证ADC/采集链路在该配置的噪声及CH3是否解除满量程；通过后，用具有确定差分与合法共模的导电假负载测试外部电极/REF/BIAS链路。不要继续按悬空记录去优化BIAS掩码/滤波，也不要求直接接人体排故。内部短接通过不能单独证明外部REF/BIAS正常。

三组对照图/完整指标：D:/Project/260720SSVEP_DISPLAY_JD/outputs/diagnostics/2026-10-27-mains-comparison/comparison.png、comparison.json；conditions.json记录用户确认的全悬空条件。仅分析及本地归档，未改产品、设备设置或公开数据。

资料：TI ADS1299 Rev.C https://www.ti.com/lit/ds/symlink/ads1299.pdf （高输入阻抗/偏置电流、PGA共模范围、BIAS共模反馈）。

最新实测：用户上传当前内部短接截图，config_id=2、8路总体PASS。各路RMS0.318–0.336µV；CH3 RMS0.318µV、峰峰值2.325µV、50Hz0.012µV。支持ADC与数字采集链路在内部短接配置正常，外部REF/BIAS仍未验证。下一步建议无人台架外部短接基线：R8为±2.5V供电，板上隔离模拟侧AGND为合法共模0V；CH1–CH6及REF各经10kΩ接同一AGND节点，BIAS输出不接此节点。上电后正常模式、实际12倍、关闭BIAS并回读disabled/0x00，记录10秒到独立capture_external_short_gain12.jsonl；仅评价已接假负载通道。该步先验证外部输入和REF，BIAS驱动回路随后另测。不能把内部PASS表述为整块板/外部链路已全验证。

用户补充约束：当前不具备断电接线条件。因此不强推AGND电阻接线方案，提供保留原插头、电极端接入盐水假负载的替代。CH1–CH6/REF/BIAS接触面接同一导电介质（塑料容器、生理盐水），板子和连接器保持干燥，采集电极接触面互不直接接触；正常模式gain6、BIAS开启0x3B verified，稳定10–20秒后记录10秒capture_saline_bias3B_gain6.jsonl，仅看有负载CH1–CH6。注意该盐水方案用BIAS建立共模，必须开启BIAS，不能照搬AGND电阻方案的BIAS关闭设置。若电极端同样不可操作，外部链路只能暂缓，已完成内部PASS仍有效。此方案尚未执行。参考Brain Products官方：https://pressrelease.brainproducts.com/keeping-active-electrodes-fit-and-well/ 。
