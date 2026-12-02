# 经典账户缩量试跑日报仍使用 PM 判据

日期：2026-12-02（北京时间）。用户原日报：btc_eth_aggressive、政策 revision 5，收入窗口 2026-11-30T16:00:00Z 至 2026-12-01T16:00:00Z，报告 ID `00852ae7e9c24eefbd4023a76c35ebd0418d63b100953e20e82c91d3c63d5e60`。

## 根因与修复

`assess_snapshot` 只接受回撤状态 VERIFIED 及 PM 保证金来源 signed:/papi/v1/um/account，导致生产已核验的经典账户状态 VERIFIED_WITH_ACCEPTED_HISTORY 和 signed:/fapi/v2/account 被误拒。

采集器现显式记录 account_mode，评估器按模式校验来源。经典回撤仅在账户身份相同、双方模式均为 classic、financial_evidence_verified=True、无已知违规时接受经典就绪状态；已知违规优先 SAFETY_REVIEW。保证金符号全集与金额门禁不变。评估、归档及通知增加 entry_activity_reasons，日通知去重也包含具体原因。

## 真实剩余缺口

原始日报 entry_activity.reasons 为 missing_protocol_cutover：虽然已核1笔入场成交和1单，但全日覆盖False。生产有1条捕获边界、7条已审定协议；其中激进策略仅5261、7462两条，覆盖截止1795104000000（北京时间11月20日零点），与目标日窗无交集。其他5条为HRS有限扫描窗口。

捕获触发器仍在、存在成交和当前代码受控，都不足以证明目标历史日窗所有入场路径及币种范围连续覆盖。未倒填审定证明，未修改覆盖门槛、原始事实、风险政策、期限、额度或自动分配授权。需要补齐该日窗对应运行版本及配置、所有实际入场路径的审定证明，才能再判断整体通过；当前保留 BLOCKED_DATA。

## 验证和上线

新增测试先复现2处误判；定向196 passed、6 skipped（需专用测试数据库的既有测试），compileall和diff检查通过。主干并发报表契约v2更新后，两个夹具改为引用REPORT_VERSION，无收入逻辑修改。

发布源码 `4efba78f4405b64e39c57a9a571f6885b7836f42`，通过 main → [GitHub Actions 46851188738](https://github.com/Bearflower/Binance_quantitative_trading_yi/actions/runs/46851188738) → GHCR → 服务器。以现存AI Tuner/HRS精确镜像最小覆盖reduced_trial.py，保留其他任务修复。AI Tuner 17:30:23、HRS 17:31:01启动；DEPLOY_ID=00000101。两容器关键文件MD5均 cd1ca55e5c690dd94fa5e95a67676689，五层验证通过，K线监控健康，其他运行容器身份和启动时间不变。前、切换前、后权限审计均通过（1357对象、issues=[]）。旧实例保留并登记退役。

17:34只读复核原日窗：净收入仍 -0.43665738 USDT，报告ID不变，source_errors=[]；两项误判消失，仅 entry_activity_unverified / missing_protocol_cutover 保留。实际签名保证金 VERIFIED，主账户回撤 VERIFIED_WITH_ACCEPTED_HISTORY。复核使用当前实时持仓与回撤、原日窗收入和成交，符合既有日报组合口径，未把当前保证金冒充历史保证金。原日报字节SHA256仍 894b1a1170faffe86b89d796f493f8ce4ec8a077de589601b5f4ec8d2224c191。

复核辅助脚本最初使用DATABASE_PASSWORD，而应用实际使用配置中的DB_PASSWORD，初次在连接前退出；已改为解析应用配置，并用asyncpg启动参数强制只读及SHOW核验，随后复核成功。该辅助脚本不进入策略镜像，不发通知，不修改日报。

精简证据：`docs/reports/ai-tuner-trial-classic-20261202/{verified,recheck}.json`。生产完整私有证据：`/root/trading_system/.releases/trial-classic-4efba78f4405b64e39c57a9a571f6885b7836f42/`。
