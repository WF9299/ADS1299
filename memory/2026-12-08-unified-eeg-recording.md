# Monitor 和实时 CCA 的统一记录

- 2026-12-08 起两端在主仓库根目录 capture 自动记录。用户填被试和项目，文件本机时间命名 YYMMDD_HHMMSS_被试_项目.jsonl，抢占重名加顺序编号，结束时排空后台写入。
- 两端共享 EEG JSONL 记录结构。Monitor 是直接采集，CCA 是实际接收的 HTTP 数据，采集/推送批大小可以不同；要对应物理八路，Monitor 使用原始8通道推送。已保存的文件均可在新版 CCA 回放。
- 通过 Qt 双程序和本机真实 HTTP 验证了无保存弹窗、2,000 个样本一致、Marker/增益/BIAS 字段一致和导入。默认目录 D:/Project/ADS1299EEG/ADS1299_TONG_V2_P/capture。
