# China Equity Engine

本仓库保存本机官方 WindPy 提取的 A 股研究数据。历史基线截止北京时间 2026-12-01，覆盖主要指数、全 A 个股与广度、申万行业、真实股指期货、会员持仓、ETF、两融、期权和跨资产。初始研究包使用 35 只宽基 ETF 的期末固定样本。历史重建、有效样本和字段缺口见 [质量报告](wind_market_pack_20261201/quality_report.md)。

## 当前数据

<!-- data-go-status -->

指数日线最近交易日 **2026-12-02**。增量清单含 **39** 个有效分区。按模块和源日期计，部分取得 0 项，待披露或待收盘 3 项，无权限或不可用 2 项。

<!-- /data-go-status -->

逐模块的实际源日期、有效行数、字段覆盖和待补原因见[增量清单](data/manifest.json)。

## 数据位置

| 内容 | 仓库相对位置 |
|---|---|
| 已校验历史 Parquet | [wind_market_pack_20261201/parquet](wind_market_pack_20261201/parquet/README.md) |
| 逐模块、逐列类型和实际覆盖区间 | [基线清单](wind_market_pack_20261201/parquet/manifest.json) |
| 原始股票级行情与两融 | `wind_market_pack_20261201/parquet/stock_daily/trade_date=YYYY-MM-DD/` |
| 本次 CSV、Excel 与 Wind 回执 | 本机 `wind_market_pack_20261201/` 及其 `process/raw/` |
| 手动增量发布的日期分区 | `data/<module>/trade_date=YYYY-MM-DD/` |
| 增量状态、有效分区版本和每列覆盖 | [data/manifest.json](data/manifest.json) |

历史基线有 48 个数据集和 11,129 个有实际日期的分区。13 张主表有 454,663 行，另有 3,830,066 个逐股交易日。每个历史分区都完成全量回读比对。公开版本包含程序、说明和已校验的 Parquet。本机保留原始回执、CSV 和 Excel 导出件。独立取数包入口是 [fetch_wind_market_pack.py](wind_market_pack_20261201/fetch_wind_market_pack.py)。

## 手动采集与自动推送

在本项目发送 `data go`，或在已登录官方 Wind 终端的机器上从仓库根目录运行下列命令。一次前台运行完成采集、校验和推送。

```powershell
.\data.cmd go
```

1. 每台终端先读取 `origin/main` 的最新提交和增量清单，再核对交易日历、模块覆盖和披露状态。远端已覆盖当前可取得的数据时，直接结束，行情请求为零。遇到尚未核实的新日期时先向 Wind 查询交易日历。
2. 使用本机官方 WindPy 采集，按模块和源日期写入 Parquet。可用结果先发布，晚披露、部分覆盖和权限限制保存在清单里，供下次手动补采。
3. 校验清单引用的分区路径、SHA-256、行数和主键，将新增的有效 Parquet、增量清单及本页“当前数据”一起提交。程序保留工作区内的其他编辑，原始 Wind 回执、凭据、虚拟环境及 CSV、Excel 导出件留在本机。
4. 推送到 `origin/main`，然后读取远端提交号确认结果。内容一致时复用已有提交。推送中断后，可用 `.\data.cmd publish` 单独校验并重试发布，沿用本地已有数据。

多个地点共用这份清单。`partial` 表示仍有可补的缺口，其他终端可接着补。`deferred` 记录上次实际核对的北京时间日期和收盘阶段，同一阶段的重复启动直接复用。下一阶段会重新检查晚披露项。换用拥有资讯权限的终端，或已知供应商在同一阶段补发数据时，可以定向运行 `.\data.cmd go --date YYYY-MM-DD --modules 模块名 --retry-pending`。不同终端同时写入不同模块或日期时，发布入口按模块和日期合并清单。同一分区出现相互矛盾的观测值时，保留本机提交并报告具体日期。

查看采集计划和离线全库校验可分别运行以下命令。

```powershell
.\data.cmd plan
.\data.cmd validate --full
```

Windows 使用本项目的 `.venv`。其他终端可用 Python 3.12 安装 `requirements.txt`，通过 `WIND_PYTHON_DIR` 指定当地安装的官方 WindPy，并运行 `./data.sh go` 或 `python -B data.py go`。各地使用北京时间和同一个 `origin/main`。当天收盘前只处理此前已收盘的 A 股日线，分钟线与期权盘口保留实际时刻。逐股行情沿用历史库已经验证的五列 WSS 口径，按证券补缺，零成交的均价留空。研究包中的历史退市分钟线、较早分类截面和在岸人民币停更点继续按质检记录处理。

ETF 份额与净值、会员榜及两融余额分别检查披露状态。部分结果按模块写入，后续手动启动会重新处理待补项。无历史资讯权限时保留 Wind 返回原因。收盘后的单次运行不会等待供应商更新。首次研究包保留原日期，后续更正及新增日期写入自己的 `data/`，通过 `Store.frame(module, day)` 取得最新有效分区。新收据存于本机 `local/receipts/`。本仓库和商品仓库分别运行。

```python
from equity_store import Store

store = Store()
contracts = store.frame("futures_daily", "2026-12-01")
print(contracts[["wind_code", "close", "oi"]])
```

例如 `.\data.cmd plan --modules etf_flow,margin_financing` 查看资金类缺口。定向日期使用 `--date YYYY-MM-DD`。每次采集均由使用者手动启动，滚动指标读取本地分区计算。历史包按需导出 Excel 的方式见[读取说明](wind_market_pack_20261201/parquet/README.md)。
