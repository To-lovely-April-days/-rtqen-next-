# goose 对接试验（验完可以删）

- `fake_model.py`：假模型，装成公司模型的接口。
- `fake_tools.py`：假的管家工具（一个「查资料」）。
- `probe.mjs`：直接用 WebSocket 连 `goose serve`，把来回每一条记到 `frames-*.jsonl`。

结果写在 `docs/goose实跑结果.md`。
