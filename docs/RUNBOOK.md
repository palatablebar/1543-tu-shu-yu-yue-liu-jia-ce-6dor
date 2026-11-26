# RESERVES运行手册

更换班次或复算派单时使用。先确认 `/health` 返回 `ok`，再检查以下入口和凭证中的 `run_id`。

| 文档或路由 | 用途 |
|---|---|
| `sample_data/hold_slips_sample.json` | 同时提供拟合、校准、回放和当班的样例 |
| `GET /api/shelfhold/overview` | 默认额度和样例处置 |
| `POST /api/shelfhold/run` | 用 `capacity` 和 `strategy` 调整派单，也可同时提供 `records` 与 `as_of` |
| `GET /api/shelfhold/stages/<环节>` | 样例的分环节核对，可传相同额度、策略 |

导入 JSON 对象时 `records` 为 1–2500 条单据，`as_of` 为整数工日；默认第 96 日。额度接受 1–60，策略接受 `balanced` 或 `focus`。入站异常保留于第一环节。整批缺少成熟窗口时响应 422 并给出原因。

```sh
docker compose exec -T app python -m shelfhold.entry evaluate --input sample_data/hold_slips_sample.json --capacity 9
```

## 候补晋级册与下班交接

班结后用 `handover` 子命令生成《候补晋级册》、导出裁决依据并做原子交接；样例见 `sample_data/shift_handover_sample.json`。

```sh
python -m shelfhold.entry handover \
  --input sample_data/shift_handover_sample.json \
  --store /tmp/shelfhold-handover \
  --output-basis /tmp/basis.json
```

无状态 HTTP：`POST /api/shelfhold/handover/adjudicate` 提交 `orders`/`waitlist`/`capacity`/`as_of`，返回 `book` 与 `basis`；`GET /api/shelfhold/handover/policy` 返回裁决规则。班结后补到的回执只会进入下一班 `pending.jsonl` 待核队列，不会改写 `current.json`；切换失败用 `recover()` 从最近提交或审计快照恢复旧版，`reconcile()` 对账。


在网页筛选单号、作业区或原因，点击结果中的单号查看完整字段与处置证据。下载 JSON 可检视结果、对照原始资料摘要和模型特征版本。
