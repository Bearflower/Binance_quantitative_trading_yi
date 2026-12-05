# AI Tuner 采集告警及资产身份修复

状态：已完成生产部署及五层验收。下方首次预检阻断保留为历史记录，最终结果见末尾。
开发基线：`35d10cb3`，独立分支 `codex/ai-tuner-collector-diagnostics-20261205`。

## 修复范围

1. `inspection_log_severity.py` 精确识别资金费采集器的 `Funding schedule refresh attempt [1-3]/3 ...` 裸消息，分类为 warning。原 collector 只会以 info/warning 发出这种消息。显式 ERROR 优先；裸异常、未知格式和最终失败仍按错误处理。巡检仍可看到重试警告，不屏蔽真实缺槽。
2. `shared/utils.py` 的重试、耗尽和不可重试分支均记录 `error_type`，空消息显示为 `TimeoutError()` 等异常类实例形式。异常原有非空消息原样保留；不变更重试次数、退避、限流、下单或风控。不能用裸 `TimeoutError` 兜底：巡检上游的旧正则会过滤 `error=TimeoutError`，从而漏掉最终失败；已增加防回归测试。
3. 资产登记增加 XLMUSDT→`stellar` 和 ZROUSDT→`layerzero`，保留原有 100 项登记。XLM 按 Stellar 原生 lumen 识别，不将 CoinGecko 列出的 wrapped 平台地址当作原生资产合约；ZRO Ethereum 合约为 `0x6985884c4392d348587b19cb9eaaf157f13271cd`，与 Binance 公告链接和 CoinGecko 一致。CMC 尚无成对报价资格证据，保持禁用；不声称完成双供应商校准。

## 来源

- [Stellar 官方 FAQ](https://stellar.org/faq)：原生资产 lumen/XLM。
- [Binance ZRO 上币公告](https://www.binance.com/en/support/announcement/detail/28a21b10ed23416386b40d263b71cd99)：ZRO/USDT 与合约链接。
- CoinGecko 官方 API `coins/stellar`、`coins/layerzero` 的身份和 Binance ticker，以及 `coins/markets` 的实际公开报价。
- `tests/fixtures/market_cap/identity_xlm_zro_20261205.json` 留存抓取时间、URL、原始响应摘要与身份投影；同目录 gzip 留存原始公开响应，可重新计算 SHA-256。不是账户数据或历史回测补值。

## 验证

Python 3.12.13：完整本次相关回归 **328 passed、1 skipped**。跳过项为未显式配置一次性本地 PostgreSQL 的仓库集成测试；本轮未发送测试消息。
测试包含异常空消息/恢复/耗尽、旧裸类名过滤兼容、分类边界、完整资金费回归、请求预算、只读客户端、市值身份及 fetch→collect→cache/无重复请求。
`compileall`、`git diff --check` 通过。独立复审在相同 Python 环境复核 147 项通过，无 P0/P1 阻断。
生产 `scripts/database_permissions.py audit --env prod` 返回 `ok=true, issues=[]`；manifest 摘要与本地一致。未执行数据库 DDL/DML 或权限变更。

## 历史发布阻断及后续任务（首次预检）

只读预检见 [preflight.json](collector-diagnostics-20261205/preflight.json)。
首次预检时 `trading_system-grid-executor` 为 unhealthy；心跳新鲜，但 `state=LOCKED / risk_status=EXIT_LOCKED / stream_ready=false`。该业务风控锁不能为日志修复清除。
本次改动涉及共享模块，生产依赖实例需要一起进行版本范围核验和重建。生产现场还存在未合入统一源码的后继镜像，不可直接用旧源码全量覆盖。保留现有镜像基线、环境、挂载及业务修复是发布前提。

- 待办一：按网格现有流程核实并处理 EXIT_LOCKED 的触发原因；本任务不放宽风控或假造 healthy。
- 待办二：门禁恢复后，重新采集当前镜像/文件摘要，建立精确 overlay 发布清单；重建共享模块依赖实例，HRS 与市值服务带上新增登记；主机巡检的 severity 模块也必须原子同步并比对摘要，不能仅更换容器。
- 待办三：重跑权限审计及健康预检，通过 Actions 构建并拉取镜像；完成容器、镜像、VERSION/DEPLOY_ID、文件摘要、业务日志五层验证，另核对 kline-monitor。
- 待办四：观察资金费的后续自然槽位以及快照的新自然时间桶，确认 XLM/ZRO 得到真实正值和正确来源。不得补写既往缺失桶，不得把这次映射登记当作历史覆盖率已经通过。

首次交付使用 `[skip ci]` 仅同步源代码，避免在健康门禁未通过时触发默认全量部署。后续必须另行完成上述部署与验收，不以源码推送代替生产生效。


## 最终发布与验收

- 运行提交：`c7d71547ae643820b392f776215c1b35d7c15428`；原业务修复提交 `08fd7d5a`。Actions [47540333092](https://github.com/Bearflower/Binance_quantitative_trading_yi/actions/runs/47540333092) 成功，运行序号 7，`DEPLOY_ID=00000701`。
- 20 个实例使用各自生产后继镜像的不可变 digest 作基线，只覆盖获批文件；保留已有业务补丁、环境、挂载与风控规则。没有用旧源码全量覆盖生产。生产权限审计上线前后均通过，1371 个对象、issues=[]。
- 本次完整回归 404 passed、1 skipped（未配置一次性本地 PostgreSQL）；独立复审意见落实后无阻断。此前 dashboard 校验工作目录、只读源码父挂载、HRS boot 身份及安静服务证据问题均已针对性修正；两轮实际激活被验收拦截后自动回退成功，未当作成功发布。
- 最终 activation=complete；20 个新实例全部 healthy、restart_count=0。五层独立核验包含容器状态、镜像 ID/创建时间、CI 写入的 SHA/DEPLOY_ID、每个覆盖文件 MD5/SHA256、真实业务日志或对应真实业务输出，见 [five-layers.json](collector-diagnostics-release-20261205/five-layers.json)。
- 主机巡检模块已原子同步并核对摘要；精确重试消息为 warning，显式 ERROR 和裸 TimeoutError 仍为 error，见 [host-severity.json](collector-diagnostics-release-20261205/host-severity.json)。
- 市值服务 health/collect 验证 XLM=`stellar`、ZRO=`layerzero`、真实 CoinGecko 正值、无 proxy/缺失；HRS acceptance 新报告 coherent=true、financial READY、performance_accepted=false；方向影子实例自然新增 17:00 UTC 小时的 10 个完整组合，固定 profile 未变，见 [business-evidence.json](collector-diagnostics-release-20261205/business-evidence.json)。没有在服务器执行回测或手造小时记录。
- 6 个策略/风控核心文件摘要保持不变，12 个受保护实例没有重建；kline-monitor healthy。资金费从 16:20 到 17:05 UTC 的 10 个闭合五分钟槽位全部 success，0 缺失、0 失败，见 [business-preservation.json](collector-diagnostics-release-20261205/business-preservation.json)。
- 当前时点正常运行 snapshot once：47 requested、46 complete、0 failed、1 missing。ZRO 当前真实市值已落库；XLM 当前未进入该轮 universe，接口报价已验证，保留旧缺失历史，见 [current-snapshot-quotes.json](collector-diagnostics-release-20261205/current-snapshot-quotes.json)。不回填历史、不据此宣称历史覆盖率或 AI Tuner 资格考试通过。

### 留存待办

- `OUSDT` 为本次当前采集唯一市值缺失项，需独立核实原生资产身份、报价来源与资格证据后再登记；本次不猜测其 provider ID，不用其他资产/代理值代替。
- 后续自然时间桶持续观察 XLM/ZRO；只记录实际在 universe 内的新证据。网络瞬时重试仍可能发生；最终失败、真实缺槽与未知异常继续告警。本次解决分类、空异常诊断与已核实资产身份，不承诺外部网络永不超时。
