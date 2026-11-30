---
schema_version: "1.3"
metadata:
  author_name: CapEval
  difficulty: easy
  category: file-processing
  tags: [csv, tsv]
agent:
  timeout_sec: 120
verifier:
  timeout_sec: 30
  sandbox_mode: separate
  network_mode: no-network
sandbox:
  cpus: 1
  memory_mb: 1024
  network_mode: no-network
---

## prompt

请读取 `/app/data/orders.csv`，按 SKU 汇总订单数量，并将结果写入 `/app/output/totals.tsv`。

文件使用 UTF-8 编码，以制表符分隔两列。表头是 `sku` 和 `quantity`。每个 SKU 占一行，按 SKU 升序排列，数量写成十进制整数。
