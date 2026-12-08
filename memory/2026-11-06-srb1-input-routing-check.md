# 正常采集SRB1输入路由核查

- 用户询问当前固件是否SRB1单端采集、是否使用每通道独立差分输入。2026-11-06只读检查实际工程D:/Project/ADS1299EEG/ADS1299_TONG_V2_P。
- ads1299_apply_verified_reference_config_impl正常模式MISC1=0x20并回读：bit5 SRB1=1，公共SRB1路由至各通道反相端。启用通道CHnSET=value=gain_bits，故PD=0、SRB2=0、MUX=000。默认8通道1000SPS、P300_ADS1299_INTERNAL_TEST=0；PGA可运行时改变，不能将CHnSET永远写成0x50来概括所有增益。
- eeg_acq启动/正常恢复路径调用ads1299_apply_normal_config。内部短接诊断临时MISC1=0、MUX=001，退出恢复正常SRB1。内部测试信号配置同样暂关SRB1，但默认采集并未开启该路径。
- 准确术语是公共参考单端/参考导联接法：输入折算CHn=INnP-SRB1；ADS1299前端和ADC内部仍为差分，未设置为各通道独立INnP/INnN电极对。BIAS为共模反馈，不是测量参考REF。
- 依据：ads1299.c正常配置约302–383行，eeg_acq.c正常分派85–99行；TI ADS1299 Rev.C MISC1 bit5（p59）、CHnSET bit3/MUX（p50）、参考导联说明（p68）：https://www.ti.com/lit/ds/symlink/ads1299.pdf 。
- 本轮未改产品代码、未连接COM或烧录；结论针对当前源码配置，未读取板上实时寄存器。日志与记忆仅本地。
