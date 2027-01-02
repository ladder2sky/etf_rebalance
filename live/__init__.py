"""半自动化实盘交易支撑层（设计文档 ``SEMI_AUTO_TRADING_DESIGN.md``）。

本包承载实盘（``run_id='live'``）所需的基础能力，与离线回测解耦：

- :mod:`live.realtime` —— 实时行情适配器（新浪 → 腾讯 → AKShare 多源回退，§5.2）；
- :mod:`live.corporate` —— 复权事件（现金分红 / 份额拆分）检测（§3.5）。

后续阶段将在此基础上补充 MCP 工具（§10）与 D1 账本通道（§7/§8）。
"""
