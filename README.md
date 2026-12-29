# Tibometer

长期观测 Codex Token 使用量、官方等价 Credits 和订阅额度购买力。

本地保留逐请求用量和额度观测。公开统计仅含真实 UTC 时间的五分钟汇总。缺少官方 Credits 时保留空值，额度百分比和余额不能替代官方等价 Credits。

- [macOS 安装、采集和同步](MAC.md) 提供后台服务与本地预览命令。
- [本地数据协议](SCHEMA.md) 规定 SQLite v1 的字段、时间、身份与去重方式。
- [公开统计协议](TIB-EXPORT-1.md) 规定聚合、隐私检查与跨设备交换格式。

`main` 存放公共协议。平台实现分别在 [dev/mac](https://github.com/Hiroshiprover/tibometer/tree/dev/mac) 和 `dev/windows`。独立的 `data/mac`、`data/windows` 分支只接收审核后的汇总块。默认关闭真实数据发布。
