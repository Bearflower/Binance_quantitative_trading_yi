# R05 账户切换锚点的财务用途

本次只改本地读路径与合成测试。未连接生产、改库、修改原始金额或发放任何批准。当前没有审定的正式清单，无法据此确认历史两笔锚点。部署时缺少正式材料会阻断跨期换算。旧证据保留原样。

## 读取边界

| 入口 | 允许用途与失败行为 |
| --- | --- |
| `read_anchors` | 保持启动和操作核验契约。历史 UID、清仓证明、恢复清单与运行标记均不能单独授权财务换算。 |
| `read_financial_anchors` 的 `dashboard_returns` | 仅在起点早于切换日时核验。失败保留实时净值，收益率与跨币种盈亏不可用。 |
| `dashboard_history` | 双期都存在时才请求核验。失败丢弃跨期拼接，仅返回经典期内已有日终快照。单一期内的原生序列不受影响。 |
| `profit_scaling` | 另核本次签名 UID。失败不读取或更新旧 ATH 和经典 ATH，不发提取建议。UID 冲突仍报错，缺证输出待补。 |
| `_run_reconstructed` | 任一重建变量存在即走原独立重建核验，空值、残缺或失败都不回落到双锚点缩放。保留重建专用 ATH 规则，不能用于看板跨期换算。 |

看板沿用初始化时的账户模式与签名身份检查。每次跨期读取校验账户、切点、清单 UID、两行 UID 和两个快照的原始 UID，不在看板额外请求签名身份。单条 SELECT 获取两侧原始字段，无逐行查询、拼接不同次读取或复用旧校验缓存。源文件校验在后台线程完成。

## 证据契约

信任起点是由独立审核人在外部受控配置中固定的 `FINANCIAL_ANCHOR_SHA256`。它覆盖 `FINANCIAL_ANCHOR_MANIFEST` 指定的绝对路径文件原始字节。代码不签发凭据，不采信文件自带的摘要或运行容缺的批准。独立审核必须事先核验原始采样的来源、完整性、切换期间资金与观察时点的适用性，并确认每个允许用途。单靠本地 SHA-256 比对无法验证审核人身份，或阻止有权同时改配置和材料的人伪造来源。

清单仅接受 `reviewed_financial_anchors_v1`。需要非空 `approval_ref`、明确授权列表 `purposes`、账户、切点、UID 摘要及 `sources`。两侧各需 `original_snapshot` 等级、精确 `evidence_ref` 和快照字节摘要。同目录按小写 SHA-256 加 `.json` 定位快照，不解析数据库引用为路径。清单限 64 KiB，快照各限 8 MiB，读取普通文件，拒绝末级符号链接、重复键与非有限数。

原始采样包 `native_account_snapshot_v1` 必须含采集时保存的原生账户响应及现货身份、仓位、委托和条件单记录。身份按现有域分隔算法重算 UID 摘要。两侧 UTC 微秒时刻与账本精确相等，PM 严格早于切点，经典可等于切点，未来时刻无效。按下表直接比较十进制金额，拒绝借用另一口径的值、运行恢复材料、声明近似值和派生凭据。不得从数据库的两行反填所谓原始采样。历史只有归一化采集输出时，无法满足此契约。

| 观察 | 原始接口 | 计价 | 权益 | 可用余额 |
| --- | --- | --- | --- | --- |
| `pm_final` | `/papi/v1/account` | USD | `accountEquity` | `totalAvailableBalance` |
| `classic_open` | `/fapi/v3/account` | USDT | `totalMarginBalance` | `availableBalance` |

## 本地验证

使用指定 Python 的 pytest，仅使用临时合成文件和模拟调用。覆盖两侧来源与金额、错误时区和边界、错误用途与等级、替换文件、重新固定摘要后内容仍冲突、看板收益与历史换算、缺证不触碰 ATH、独立重建失败不回落。相关测试见 `tests/test_accounting/test_financial_anchors.py`、`test_account_mode_cutover.py`、`tests/test_ai_tuner_mvp/test_profit_extraction_digest.py` 和 `test_profit_reconstruction.py`。本地未接入独立 PostgreSQL，未验证现场证据或切换流程。
