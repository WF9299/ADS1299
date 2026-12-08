# C5 2.5.0采集控制、自检与导联一致性（2026-11-13）

- 实际C5产品：D:/Project/ADS1299EEG/ADS1299_TONG_V2_P。规划工作区D:/Project/260720SSVEP_DISPLAY_JD不是当前C5代码；产品有大量此前未提交工作，本轮保留。
- 用户已批准采样率/板端通道方案A以及自检推荐A，要求一并加入；不再需要设计确认。
- 连接/配网新增采集配置：250/500/1000 SPS、CH1–8板端PD/MUX启停，至少一路。默认重启1000/FF，运行时配置不写NVS；USB/Wi-Fi统一带CRC/请求ID/stream约束和幂等缓存控制，回读/回滚、ACK丢失查询收敛。修改前停止正式记录/HTTP。
- 关闭通道从正常BIAS掩码移除，重新启用不自动加回；不隐式关闭BIAS最后参与通道。内部短接/阻抗/新内部信号临时1000SPS/12倍，退出恢复正常rate/mask/gain/BIAS。
- 固定20点×8物理槽位/帧保持兼容；关闭槽为0，active_channel_mask贯穿JSONL/CSV/HTTP/显示/质量/重参考/CCA。CSV末尾追加掩码。HTTP每包200点，低采样率时长变为800/400ms；特殊复制另带source_active_channel_mask和映射后有效掩码，拒绝关闭的复制源。SSVEP掩码/采样率变化重积窗口。
- 新自检页：内部0.9765625/1.953125 Hz方波、DC和CAL_AMP1×/2×，原内部短接页保留。约8.2秒连续原始数据，独立于显示滤波/CAR；频率、稳健P-P、DC、平台残差、削顶及相对通道一致性。方波残差过大/平台尖刺不能PASS。仅链路自检，不宣称绝对幅值标定或电极接触通过。诊断批次不进入正式记录/HTTP，输出会话保留，恢复后继续。
- 异常断开恢复正常；受控重连诊断允许最多10秒离线等待，避免遗留内部测试。已配置但数据未确认时不宣称配置成功；回滚失败暂停并显示未知。
- DC导联5次20ms间隔，4/5一致才确认开/闭，2/3分歧标“不确定”，从有效掩码/BIAS推荐排除。SDATAC读状态但不STOP转换，比较器持续工作。原31.25Hz工频谐波联合分离、逐通道质量、6/24nA增强保留，默认无需10k/47k工具。
- 37文件SHA256基线保护、备份和部署，原始备份/基线/manifest/日志在规划工程tmp/acquisition-controls-20261112。最终实际工程176项主机（含生产C寄存器/回滚、USB/UDP/Qt/诊断隔离）和55项SSVEP通过，diff check通过。ESP-IDF6.0.2完整C5构建2.5.0成功，1073488字节，分区余66%；界面实际离屏渲染检查完成。
- 固件包：实际产品firmware/build/releases/2.5.0，含应用、bootloader、分区表、flasher_args、manifest、README_烧录说明.md；app SHA256 85949ee7c07d332a1024e73041959f44ad64006f784c9c29e81abe9ff36828bf。三个偏移0x2000/0x8000/0x10000。未烧录实板、未进行硬件验收，未提交/推送产品。需烧录配套新固件并重启Monitor。
- Windows深暂存目录构建mbedTLS遇到MAX_PATH，改工作区短目录b5成功；ccache工具路径补齐且仅构建环境禁用缓存，不改全局Git或系统网络。完成后构建缓存移入暂存目录归档，未来从实际源码按正常idf流程重建，不复用已迁移的绝对路径CMake缓存。
- 设计/计划在docs/superpowers/specs/2026-11-12-c5-{acquisition-controls,internal-self-check}-design.md及plans/2026-11-12-c5-acquisition-controls-plan.md。
