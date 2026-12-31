# ai：盘后结果的 AI 分析与多语言翻译（S19 / S20 / S22 / S23）

网站发布成功后，从已公开的网站数据生成一份资料包，发给 Claude（允许联网搜索），随后可选调用 Gemini 翻译为英文、法文、日文，结果随网站发布到 `data/ai.json`，页面为 `#/ai`。只用 Python 标准库。

```
python -m ai prepare --config <配置> [--trial] [--retry]       # 生成资料包
python -m ai analyze --config <配置> [--trial] [--retry]       # 调用 Claude 并保存中文结果
python -m ai translate --config <配置> [--trial] [--date 日期]  # 调用 Gemini 翻译已有中文结果（不调用 Claude）
```

信用利差原值仅用于内部计算。资料包只提供 G2 及三个条件的状态与变化方向。新观察使用 G2（0 或 1），旧 HY_OAS 数值观察不再续判。上一日摘要和行情在组包前隐藏利差数值，禁止重发含旧 HY_OAS 数值规则的资料包。网站发布时也处理旧结果和译文，不回写原文件。

行业日期与记录日不一致时，`analyze` 在放开全局锁后补快版，仅写 AI 资料包。按美东交易日历（含提前收盘）等到收盘后 15 分钟才可取 Yahoo 日线，末日必须为记录日。每只最多两次，总等待上限 60 秒。1 日看拆股调整后的收盘价，22 日及 50/200 日均线偏离用含分红总回报指数。单只失败仅该只缺失，温度和温度变化留缺，晚间行业任务照常运行。

退出码：0 完成或按规则跳过；1 放弃（原因见输出）；2 配置或密钥问题，未发请求。

## 配置

样例见 `deploy/config/ai_local.json.example`。`enabled` 为 `true` 才会调用；`source_dir` 是网站仓库检出；`payload_file` 是存证仓库里的 `attest/rwarn_forward_payloads.jsonl`；`data_dir` 放结果（放在仓库外）；`key_file` 只含密钥一行，权限须为 `600`。

可选块 `translate`：`enabled` 为 `true` 时才会调用 Gemini 翻译；`key_file` 放 Gemini API 密钥一行（`0400`/`0600`）；`model` 默认 `gemini-3.5-flash-lite`，`fallback_model` 默认 `gemini-3.8-flash`（每批最多 15 条，主力遇连接失败/超时/429/5xx/不可解析时立即切备用重试一次；仍失败的批次留到后续轮次补译，最多 6 轮、轮间等 20/40/60/60/60 秒，满 8 分钟不再发新请求；400/401/403/404 立即结束）。没有 `translate` 或 `enabled` 不为 `true` 时不调用，不影响中文分析与发布。

`data_dir` 下：`packages/` 资料包、`attempts/` 调用登记、`raw/` 原始回答、`days/` 成功结果、`i18n/` 译文（记录模型、生成时间、所依据中文结果的 SHA-256；生成器只读 `days/` 与 `i18n/`）、`.ai.lock`、`.translate.lock`。

- 同一记录日成功一次后不再调用 Claude。自动调用只在记录日当天至次日 06:00（美东）。
- 明确未计费的失败删除调用登记，自动调用时限内同日再次发布可自动再试。已计费或无法确定是否计费的失败保留登记，不自动重调，人工核对后用 `analyze --retry`（到下一交易日 09:30 前）。
- `translate` 仅在目标日已有中文结果且某语言缺少译文（或已保存语言仍有 `missing` 缺译文条目）时调用，不翻译历史日期；再次运行时已合格的条目不重译，只补缺译文条目；补译前核对中文结果 SHA-256，不一致时旧译文全部作废重译；每种语言互不影响，失败不影响中文与发布。
- 可选的 `seed.csv` 未随公开源码分发，缺少时只用载荷中可用的观测。

## 本机试跑（Mac）

在仓库（或其工作树）根目录运行，用主仓库已有的 `.venv/bin/python`。

`--trial` 不受时间限制，所有文件只在 `<data_dir>/trial/` 内读写，生成器不读。**真实调用会计费。**

```bash
git clone --depth 1 https://github.com/stonebridgelin/market-weather-web.git ~/mw-ai-trial/web
```
```bash
git clone --depth 1 https://github.com/stonebridgelin/market-weather-site.git ~/mw-ai-trial/site
```

Claude 密钥放进 `~/mw-ai-trial/key`（`chmod 600`），Gemini 密钥放进 `~/mw-ai-trial/gemini_key`（`chmod 600`），配置写到 `~/mw-ai-trial/ai_local.json`：

```json
{"enabled": true,
 "source_dir": "~/mw-ai-trial/web",
 "payload_file": "~/mw-ai-trial/site/attest/rwarn_forward_payloads.jsonl",
 "data_dir": "~/mw-ai-trial/data",
 "key_file": "~/mw-ai-trial/key",
 "translate": {
  "enabled": true,
  "key_file": "~/mw-ai-trial/gemini_key",
  "model": "gemini-3.5-flash-lite",
  "fallback_model": "gemini-3.8-flash"
 }}
```

完整试跑（生成资料包、调用 Claude 分析、调用 Gemini 翻译）：

```bash
"$(git rev-parse --path-format=absolute --git-common-dir)/../.venv/bin/python" -m ai prepare --config ~/mw-ai-trial/ai_local.json --trial
```
```bash
"$(git rev-parse --path-format=absolute --git-common-dir)/../.venv/bin/python" -m ai analyze --config ~/mw-ai-trial/ai_local.json --trial
```
```bash
"$(git rev-parse --path-format=absolute --git-common-dir)/../.venv/bin/python" -m ai translate --config ~/mw-ai-trial/ai_local.json --trial
```

**只对已有的中文结果做翻译（不重新调用 Claude）**：如果 `~/mw-ai-trial/data/trial/days/` 下已有目标日的中文结果，直接执行上面最后一条 `translate` 命令即可；如需翻译指定日期（例如 `2026-12-29`）的已有中文结果，追加 `--date 2026-12-29`：

```bash
"$(git rev-parse --path-format=absolute --git-common-dir)/../.venv/bin/python" -m ai translate --config ~/mw-ai-trial/ai_local.json --trial --date 2026-12-29
```

中文结果在 `~/mw-ai-trial/data/trial/days/`，译文在 `~/mw-ai-trial/data/trial/i18n/`。重跑同一天翻译：先删掉 `trial/i18n/<日期>.json`；整天重跑：先删掉 `trial/` 目录。
