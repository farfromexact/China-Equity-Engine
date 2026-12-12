# China Equity Engine

本仓库保存本机官方 WindPy 提取的 A 股研究数据。历史基线截止北京时间 2026-12-01，覆盖主要指数、全 A 个股与广度、申万行业、真实股指期货、会员持仓、ETF、两融、期权和跨资产。初始研究包使用 35 只宽基 ETF 的期末固定样本。历史重建、有效样本和字段缺口见 [质量报告](wind_market_pack_20261201/quality_report.md)。

## 当前数据

<!-- data-go-status -->

指数日线最近交易日 **2026-12-11**。增量清单含 **220** 个有效分区。按模块和源日期计，部分取得 3 项，待披露或待收盘 3 项，无权限或不可用 9 项。

<!-- /data-go-status -->

逐模块的实际源日期、有效行数、字段覆盖和待补原因见[增量清单](data/manifest.json)。

## Radar 读取

固定本仓库的一个 Git 提交，在该提交并行读取[统一小清单](data/chat/radar_manifest.json)和[A 股摘要正文](data/chat/radar_screen.json)。核对小清单的 `schema_version=1`、`domain=equity`、交易日及 `screen.bytes`、`screen.sha256`。SHA-256 按仓库中的 UTF-8 文件原始字节计算。原生清单的 `artifacts.equity_screen` 也登记正文路径和哈希。旧提交可按原生增量清单及历史 Parquet 清单读取原件。

小清单的 `trade_date` 与正文的 `as_of_trade_date` 相同，取有有效境内市场分区的最近交易日。各块另列实际 `source_date`。现有日线记录提供交易日期和取得时间，市场快照时刻 `as_of` 为 `null`。每块的 `acquired_at_bjt` 和 `acquired_at_basis` 说明源数据取得时间及依据。发布提交何时首次对读端可见，由读端记录。

| 正文位置 | 读取内容 |
| --- | --- |
| `indices.rows[]` | 指数代码、名称、收盘点位、当日涨跌幅和换手率。两项比率的单位均为百分数。 |
| `breadth.row` | `ALL_A` 成员数、成交及有效涨跌样本数、上涨／下跌／平盘家数和成交额（元）。 |
| `style.row` | 中证 1000 减沪深 300 的 1、5、20 日收益差（百分点），逐项与有效指数分区核对。 |
| `drilldown` | `sector_rotation`、`etf_flow`、`margin_financing` 的覆盖、披露状态和原件位置。 |
| `stock_screen` | [全 A 逐股筛选](data/chat/radar_stock_candidates.json)的路径、字节数和 SHA-256。包含实际有效样本、行业和市值可比覆盖、历史窗口、筛选门槛、正负异常线索及逐股文本分片。 |

逐股筛选随现有手动发布离线生成。先核对筛选正文的 `trade_date`、`status`、`breadth_check` 和 `coverage`。按每条线索的 `csv_path`、`csv_line` 可直接读取并复算个股行值。全体证券（含停牌和缺行业者）按代码排列在 `row_parts` 登记的 UTF-8 CSV 中，第一行为字段名，空字段表示缺值。同日修订和多终端合并均重新计算。历史原件和各文本分片附带 SHA-256，旧提交可沿当批增量或基线清单读取 Parquet。公司公告及投资判断由读端独立研究。

各块保留 `status`、`reason`、`coverage` 和 `gaps`。字段覆盖计数在 `coverage.observed`，对应分母在 `coverage.selected_rows`。原件使用 `source.path`（仓库根目录相对路径）及 `source.sha256`。当天缺失值使用 `null`。待披露或缺分区时，`previous_available` 可指向上期分区，携带上期源日期与状态。新日期、同日修订及多终端合并均由发布器按最终清单生成这对文件。可离线执行 `python -B data.py validate --full`，验证 Parquet 并从有效原件重建、比对摘要和两处登记。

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

1. 每台终端先读取 `origin/main` 的最新提交和增量清单，再核对交易日历、模块覆盖和披露状态。远端已覆盖本轮且本机无待发布数据时，完成核对后直接结束。遇到尚未核实的新日期时先向 Wind 查询交易日历。
2. 使用本机官方 WindPy 按模块和源日期写入 Parquet。指数、期指和 ETF 日线按缺失代码和字段选择请求次数更少的 WSD 形状。批量请求使用同一源日期、同一字段和最多 200 个代码，并为有效字段保存回执编号和取得时间。全 A 股 WSS 继续按 500 个代码分批。晚披露、部分覆盖和权限限制保存在清单里。
3. 对候选提交中的新增或变化分区及派生结果回读校验，包括路径、SHA-256、源日期、行数、主键和字段覆盖。Git 对象和校验条件相同的分区复用本机校验证据。增量清单、Radar 摘要和本页“当前数据”随有效 Parquet 一起提交。工作区内的其他编辑和本机原始回执均保留。
4. 推送到 `origin/main`，然后读取远端提交号确认结果。推送中断后，可用 `.\data.cmd publish` 沿用本机已有数据并重试发布。

多个地点共用这份清单。`partial` 表示部分覆盖，`deferred` 表示待披露。成功核对后记录北京时间日期和收盘阶段，其他终端在同一阶段复用该结果。下一阶段再查晚披露项。换用拥有资讯权限的终端，或已知供应商在同一阶段补发数据时，可以定向运行 `.\data.cmd go --date YYYY-MM-DD --modules 模块名 --retry-pending`。不同终端同时写入不同模块或日期时，发布入口按模块和日期合并清单。同一分区出现相互矛盾的观测值时，保留本机提交并报告具体日期。

### 自动查漏补缺

每次 `go` 先按清单检查缺失分区和延期模块，再从本地已同步的 Parquet 核对最近 20 个交易日的关键字段，包括旧版标为 `complete` 的分区和窗口内的基线。指定 `--date` 可单查更早的日期。以下规则也用于 `plan`。

- 逐股检查已有行情的证券总市值和涨跌停标记。对有行情或有效成分的申万行业，检查涨跌幅、成交额和换手率。
- 期权逐标的检查未到期合约的收盘价、成交量、持仓量和风险字段。以有成交且价格有效的合约为分母，Wind 隐含波动率覆盖低于 90%，或任一 Delta、Gamma、Vega、Theta 覆盖低于 95% 时，定向补查该标的对应字段。无成交且缺收盘价的合约在跨日后再核对一次，保留仍未提供的价格和零散无解的 IV 空值。覆盖率按实际值展示。
- 期指检查真实合约结算价和 5 分钟、30 分钟持仓。旧分区只有 `oi` 时，核对其他周期及收盘持仓后本地补入 `position`。两列都有值且冲突时停止合并。
- WSS 按缺失字段组合和证券代码分批，保留原有观测，新增字段记录独立回执编号和取得时间。修订分区写入 `data/` 并重算相关广度、市值分组、两融、行业排名及后续滚动窗口、期权到期日和行权价分析。清单一次切换到修订后的分区。未取得的观测留空并按规则重查，原始历史包保持不变。

查看采集计划和离线全库校验可分别运行以下命令。

```powershell
.\data.cmd plan
.\data.cmd validate --full
```

`go`、`publish` 和 `validate` 在本机 `data/_local/timings.jsonl` 记录分段耗时。模块耗时包含模块内派生计算，派生步骤也有独立记录。Wind 按接口记录实际 SDK 请求、缓存命中和因权限或额度跳过的请求。`validate --full` 独立逐项校验历史基线和增量，并重建核对 Radar。

Windows 使用本项目的 `.venv`。其他终端可用 Python 3.12 安装 `requirements.txt`，通过 `WIND_PYTHON_DIR` 指定当地安装的官方 WindPy，并运行 `./data.sh go` 或 `python -B data.py go`。各地使用北京时间和同一个 `origin/main`。当天收盘前只处理此前已收盘的 A 股日线，分钟线与期权盘口保留实际时刻。逐股行情沿用历史库已经验证的五列 WSS 口径，按证券补缺，零成交的均价留空。研究包中的历史退市分钟线、较早分类截面和在岸人民币停更点继续按质检记录处理。

ETF 份额与净值、会员榜及两融余额分别检查披露状态。部分结果按模块写入，后续手动启动会重新处理待补项。无历史资讯权限时保留 Wind 返回原因。收盘后的单次运行不会等待供应商更新。首次研究包保留原日期，后续更正及新增日期写入自己的 `data/`，通过 `Store.frame(module, day)` 取得最新有效分区。新收据存于本机 `local/receipts/`。本仓库和商品仓库分别运行。

```python
from equity_store import Store

store = Store()
contracts = store.frame("futures_daily", "2026-12-01")
print(contracts[["wind_code", "close", "oi"]])
```

例如 `.\data.cmd plan --modules etf_flow,margin_financing` 查看资金类缺口。定向日期使用 `--date YYYY-MM-DD`。每次采集均由使用者手动启动，滚动指标读取本地分区计算。历史包按需导出 Excel 的方式见[读取说明](wind_market_pack_20261201/parquet/README.md)。
