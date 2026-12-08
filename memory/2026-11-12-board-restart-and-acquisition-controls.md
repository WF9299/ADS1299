# 板子硬重启自动恢复与采集控制设计（2026-11-12）

- 用户确认Wi-Fi已能接入，但Monitor运行时板子电源/EN重启后无法重连，必须重启Monitor。已定位并修复TcpReceiver单客户端recv超时无限continue：硬重启不发FIN可遗留半开连接，新的TCP排队建立但无法accept/读取。
- 已部署实际工程D:/Project/ADS1299EEG/ADS1299_TONG_V2_P的5文件：firmware/tools/p300_monitor.py、p300_marker_client.py、firmware/README.md、tests/test_p300_direct_wifi.py、新增tests/test_p300_board_restart.py。保留昨日时钟恢复与其他未提交改动，源SHA256保护和备份在规划工程tmp/board-restart-recovery-20261112/original。
- TcpReceiver idle_timeout_s默认10秒，自accept/最后完整有效批次计时，收零碎字节不延长期限。期限到关闭旧连接发peer断开reason和LISTENING后继续accept，监听端口/接收epoch不重建。健康流不被排队连接抢占。10秒只清理旧连接，不是完整重连时长承诺。
- P300MarkerClient记录已匹配回复的ESP t3，回退视为重启，清空RTT历史、device_restarts加1，重新有效校时/时间锚。保持<=10ms、最小RTT+2ms判据与固件时间戳前置，不改固件、不用到达时间冒充采集时间。
- 旧代码复现旧连接不关闭时只收stream111、不收新222。新增5个底层测试旧4失败，修复全通过；再加1个Qt新stream回归。实际目录完整160项通过，diff check通过。Windows短sleep取整可能15.6ms，测试模拟将额外时间计为设备处理、留4ms网络RTT，不修改生产判据。未真实开关/EN重启板子，交付为主机模拟验收。需重启Monitor一次载入，无需烧录。
- 用户同时询问Wi-Fi寄存器配置，确认按功能扩展并回读验证，明确新增“采样率”和“采集通道启停”；其他功能作用也需解释。现有Wi-Fi已支持统一PGA、BIAS开关/掩码、内部短接及阻抗等受控动作，没有任意地址寄存器编辑。
- 新功能设计docs/superpowers/specs/2026-11-12-c5-acquisition-controls-design.md，仅规划仓库本地提交8cdec72；等待用户批准，尚未实施。brainstorming明确Only proceed once the user approves。推荐A250/500/1000SPS，默认重启1000/8路，USB/Wi-Fi统一控制与回读失败回滚，至少一路。方案B加2000需带宽和实板验收，不把芯片250–16k全档当当前SPI1MHz系统能力。
- 新控制真实板端CHnSET.PD=1/MUX=001，与HTTP重映射不同。保持20×8槽位二进制及物理0xff，另传active_channel_mask；停用槽位0并标停用，排除质量/参考/SSVEP。JSON/CSV/HTTP元数据和特殊复制后的逻辑掩码需联动，不能仅改GUI或丢列。
- 关闭通道同步剔除BIAS参与；重新启用不自动加入；若BIAS开启而最后参与通道也要关闭则拒绝，提示先改BIAS。记录/HTTP停止后互斥应用；既有统一增益/SRB1/4.5V参考保持。
- 当前阻抗数学/窗固定1000SPS，需诊断临时1000并恢复用户rate/mask/gain/BIAS；正常/错误/恢复所有路径消除硬编码。20样本批次250/500/1000分别80/40/20ms，现25ms合包等待保持，低速可提前发不满组完整帧，UI按实际速率算组周期。
- 未来候选：逐通道增益、MUX正常/内部短接/内部测试、SRB1/SRB2参考路由、导联/阻抗策略、内部测试信号频幅；需区分现支持和待开发，参考/时钟源不默认开放。当前只承诺用户点名两项。
- 所有日志/memory/凭据/原始数据保持本地，不公开提交。产品代码本轮未提交或推送。
