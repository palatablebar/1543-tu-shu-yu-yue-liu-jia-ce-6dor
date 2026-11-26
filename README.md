# 图书预约留架册

借阅台当班员用这套工作台处理图书待取右截尾估计与留架释放。进入工作台可调整本班复核额度，查看每张预约单的预测、命中规则和处置，导出单班可复算记录。

## 本地运行

```sh
docker compose up -d --build
```

访问 `http://127.0.0.1:18642`。样例是可复算的模拟班次，涵盖正常历史、较迟回执、最新冲突版、缺测单和临时分区。

```sh
docker compose exec -T app python -m shelfhold.entry evaluate --capacity 8 --strategy focus
docker compose exec -T app pytest -q
docker compose down --remove-orphans
```

班结时另可生成交给下一班的《候补晋级册》：按“已核实取件迹象 + 承诺窗”保护留架，仅对“预测跨过释放线且无未核实回执”的单释放，并导出裁决依据；班结后回执只入下一班待核，同单重跑/恢复不重复占容量，交接原子切换、失败回滚旧版，覆盖前完整快照进审计，清册可对账。

```sh
python -m shelfhold.entry handover --input sample_data/shift_handover_sample.json --output-basis /tmp/basis.json
```

[字段和时间窗](docs/SPEC.md) · [模块与回归表](docs/DEPTH.md) · [HTTP 与自备数据](docs/RUNBOOK.md)
