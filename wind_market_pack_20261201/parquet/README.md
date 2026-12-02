# A 股研究历史基线

本目录为本次提取的 Parquet 主存储。根目录 CSV 和 Excel 为研究导出件。按模块读取 [清单](manifest.json) 可获得主键、列类型、日期轴、实际日期范围、行数和源数据。主行情和衍生指标采用实际源交易日分区，例如 `futures_daily/trade_date=2026-12-01/part-00000.parquet`。境外市场沿用各自的交易日。已按 A 股可用时点对齐的分析使用 `a_date`，公开资料使用披露日，跨期汇总和字典保存在 `reference/`。

- `stock_daily/` 保存逐股行情、两融字段及可取得的当日行业归属，按日核对证券代码唯一性及全 A 分母。历史名单的重建方法在 `universe_basis` 列和包内质量报告中说明。
- 逐股收盘价的连续使用区间从 2024-12-30 起。2026-11-20 至 2026-12-01 的 8 个交易日另有本机 Wind WSS 提取的未复权开盘价 `open`、前收盘价 `pre_close`、成交均价 `vwap`（元/股）、成交量 `volume`（股）和换手率 `turn`（%）。零成交的均价保留为空。通过 `wss_quote_request_id` 可关联[本次 WSS 回执](stock_daily_wss_receipts.json)，`wss_quote_fetched_at_bjt` 为实际取得时间。
- `membership_snapshots/` 只含 Wind 确实返回的当日全 A 或指数成员。`sector_classification_snapshots/` 保存历史行业分类核验截面。实际观察和事后根据两端分类推算的行业统计分别存储。
- `partitions.parquet` 的每一行给出文件、日期、行数、字节数及 SHA-256。`field_coverage.parquet` 按模块、日期和字段记录行数与非空数，可用于查找晚披露数据。仅因没有市场成交、尚未披露或资讯权限不足产生的空值，沿用质量报告的口径。
- `_common_metadata` 保存模块统一的 Arrow 类型。无授权的 Wind 历史资讯保存零行文件，保留可读结构。股票行情时间与请求时间单列，带时区的时间戳使用 `Asia/Shanghai`。

## 读取示例

在包根目录读取 8 天的逐股行情。跨越不同版本的分区时，传入 `_common_metadata` 中的统一列定义，即可读取后来增加的字段。

```python
from pathlib import Path
import pyarrow as pa
import pyarrow.dataset as ds
import pyarrow.parquet as pq

root = Path("parquet/stock_daily")
schema = pq.read_schema(root / "_common_metadata").append(pa.field("trade_date", pa.string()))
stocks = ds.dataset(root, format="parquet", partitioning="hive", schema=schema)
quotes = stocks.to_table(
    columns=["date", "wind_code", "open", "high", "low", "close", "pre_close", "vwap", "volume", "amt", "turn"],
    filter=(ds.field("trade_date") >= "2026-11-20") & (ds.field("trade_date") <= "2026-12-01"),
)
```

以下代码在包根目录执行，查询 2026 年 12 月 1 日的 16 张真实股指期货合约。字段可与根目录 `data_dictionary.csv` 交叉核对。

```python
import pyarrow.dataset as ds

futures = ds.dataset("parquet/futures_daily", format="parquet", partitioning="hive")
rows = futures.to_table(
    columns=["date", "wind_code", "close", "settle", "oi"],
    filter=ds.field("trade_date") == "2026-12-01",
)
print(rows.to_pandas())
```

离线执行 `python -B fetch_wind_market_pack.py export-csv` 可从本基线重新导出 CSV 至包内 `exports/`。执行 `python -B fetch_wind_market_pack.py export-workbook` 可从本基线导出 CSV 和完整工作簿。`parquet` 子命令能从本包的已校验历史明细重建分区。原始 Wind 回执继续保存在包内 `process/raw/`。

China-Equity-Engine 根目录提供 [手动增量入口](../../data.py)。该入口复用本基线和本地新增分区，晚披露字段于后续启动时补齐。见 [A 股仓库使用说明](../../README.md) 与 [交接说明](../process/data_go_handoff.md)。
