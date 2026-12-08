# Wi-Fi校时恢复（2026-11-11）

- 用户报告发现192.168.137.67但“校时正在同步；timed out”，经常Wi-Fi关联成功却无EEG。沿用已批准的Wi-Fi直连方案A，修复原重试/恢复/阶段诊断范围，未引入未经同步采集或改变固件协议。
- 权威工程D:/Project/ADS1299EEG/ADS1299_TONG_V2_P，工作区旧P4/旧SSVEP不是目标。已有大量未提交阻抗/滤波/µV工作不得覆盖。
- 固件connect_tcp要求Wi-Fi与s_unix_ready；首建链有效四时间戳测量和TIME_ANCHOR是前置。UI发现只证明收到有效认证请求，不证明发现回复被设备收到或时间锚已应用。未更改固件2.4.0，不降低UDP RTT<=10ms且<=最小值+2ms的质量限制。
- 旧程序已离线复现：一次迟到回复令每次recv错一拍持续不同步；socket创建/连接异常让后台线程退出而Discovery永久复用旧实例；25/15ms RTT被质量拒绝却last_sync_error为空。
- 已部署6文件：firmware/tools/p300_marker_client.py、p300_discovery.py、p300_connection_ui.py；firmware/README.md；tests/test_p300_direct_wifi.py；新增tests/test_p300_wifi_sync.py。
- _receive_sync_reply在同一deadline内跳过旧/重复/损坏回复并匹配seq+t1，检查时间顺序；网络/socket创建错误0.1–1秒退避重建，5次超时后重建UDP源端点以适应地址/路由变化。只对合格测量发送SYNC_RESULT/时间锚；停止中断等待。
- Discovery对认证有效的同IP发现可替换已退出的clock实例；事件附status/error/rtt_us/local_address/running。界面在无EEG时区分UDP超时/网络错误/RTT不合格，并显示实际源地址与UDP1235/热点路由检查提示。保持旧epoch、鉴权和活跃记录/HTTP行为。
- 校时完整链路验收补上真实UDP（含一枚迟到和损坏包）→SYNC_RESULT→TIME_ANCHOR→TCP配置/EEG，旧版本仅模拟校时事件。新增8项；实际目录154项全通过，diff check通过，隐藏Qt界面显式载微软雅黑后已查看。暂存第一次缺SSVEP包、第二次引用工作区旧receiver导致HTTP集成错误，改用实际仓库依赖后5项通过，最终实际目录全套通过；无需改HTTP/SSVEP。
- 通过6文件SHA256基线保护/备份部署，备份在工作区tmp/wifi-sync-recovery-20261111/original；最后只有README措辞微调（发现不代表设备已应用时间锚），不影响测试。重启Monitor生效，无需烧录；未提交推送产品代码。
- 本次只读网络检查时无192.168.137.1热点地址/137段直连路由，对192.168.137.67的5次仅SYNC_REQ请求走10.203.151.253且超时；未发实板SYNC_RESULT/TIME_ANCHOR/Marker。此时没有Monitor1234/1236监听，不能认定与截图现场相同。未改系统网络，未完成实板故障复现，唯一现场原因仍未证实。
- 异步询问失败时LISTENING/TCP/SPS，未收到答案不阻塞已复现的主机修复。若新版仍无数据，根据本机源地址/UDP超时或RTT诊断继续查热点/路由/延迟；不能直接靠放宽精度或绕过时间锚“解决”。
- 日志、memory、凭据、原始实验数据仅本地，不公开提交。

## 迟到回复后的现场复查

- 用户随后回复“Wi-Fi已经连上但没有数据输入”，仍未明确TCP/SPS及是否重启新版；不能据此认定新版修复失败。另已异步询问“尚未重启/重启后仍无数据”，目前未答。
- 本轮只读系统网络API确认无192.168.137.1热点地址，目标192.168.137.67路由仍走WLAN10.203.151.253；3个仅SYNC_REQ探测全部超时。无默认TCP1234/UDP1236监听及p300_monitor Python进程。并行检查曾见的短暂Python UDP连接来自本次探测，不当作用户Monitor证据。
- 建议先开启/核对热点，使用实际工程firmware目录命令python tools/p300_monitor.py --host 0.0.0.0 --port 1234启动新版，选择Wi-Fi后看含自动重试与本机源地址的状态。若重现再按源IP/UDP超时/RTT拒绝区分；当前没有新增代码或系统网络改动，没有实板完整复现。
