# ADS1299运行时统一PGA增益

用户已批准统一8路的1/2/4/6/8/12/24倍硬件增益，实际实现位于D:/Project/ADS1299_TONG_V2_P。固件2.3.0，Monitor入口“连接/配网 → ADS1299硬件增益（统一8路）”。

- 默认12倍；RAM保留正常模式目标，重连/USB-Wi-Fi切换/BIAS操作保留，板子重启恢复12倍。用户没有要求逐通道或永久保存。
- 修改前停止记录及HTTP，与其他诊断互锁。暂停、清缓冲、逐CHnSET回读、丢弃200个过渡样本、新stream配置先于数据。失败回滚，回滚失败锁定暂停。
- 内部短接与阻抗固定12倍，结束恢复正常目标及BIAS；短接TCP需受控重连更新实际诊断量程，不能因该重连触发自动退出短接。
- 控制消息16/17；14已被TIME_ANCHOR使用，原草案14/15在全局检查后纠正。配置新增gain_control/gain_verified，pga_gain为当前真实量程。
- Monitor区分草稿、寄存器确认和权威数据配置；换算始终按数据段配置。JSONL显式保存units/vref_v/pga_gain；HTTP保持微伏及真实量程，外部量程变化结束记录/推送并清窗。SSVEP原有量程切换清窗兼容已验证。
- 验证：Monitor110项、SSVEP54项、主机C协议通过。含生产C函数故障注入、各通道读写失败、BIAS保持、短接恢复及35组阻抗正常/失败恢复。ESP-IDF6.0.2构建2.3.0成功，实板仍待烧录验证。
- 交付包：outputs/ssvep_realtime/pga-gain-2.3.0/c5-ads1299-2.3.0-gain.zip；含bootloader/分区/应用与flash_args、中文烧录说明和manifest。应用1055968字节，SHA256 3ebfa40752d13c97d474b70d858eb870a2286433b6deec93afa6441c7fee209c。

用户后续明确要求提交并推送，增益功能产品源码、测试和中文说明已发布到GitHub https://github.com/WF9299/ADS1299 的main。日志/记忆继续仅本地保存，延续此前公开范围。设计与计划在本项目docs/superpowers。新功能所用增益公式不会消除50/100Hz干扰，也不能替代电极/参考质量排查。

用户补充要求同步原GitLab；本功能已同时发布到GitHub main和GitLab codex/usb-provisioning-dual-transport，读取远端确认内容一致。GitLab main未合并开发分支。内部对话记录与memory仍仅本地保存。
