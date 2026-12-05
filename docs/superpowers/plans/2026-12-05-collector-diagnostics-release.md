# AI Tuner 采集诊断及资产映射定向发布

用户持续部署授权及本轮明确部署指令有效。业务修复为08fd7d5a；本轮准备基线e8ad4331，保留其网格绝对USDT门槛及HRS #90后继修复。

## 范围与不可变基线

`deployment/collector-diagnostics/plan.json` 固定20个实际运行实例的前身ID、镜像digest和待替换文件SHA-256。全部base来自Docker RepoDigests，并逐个成功pull、核对Id和RepoDigests；证据在 `docs/reports/collector-diagnostics-release-20261205/base-pulls.json`。
共享utils依赖实例重建，HRS与市值实例更新assets，AI/HRS带上severity。其余代码、环境、数据挂载、命令及风控状态完整保留。独立hrs-research-observer导入研究模块不依赖shared.utils，保持原实例并列入protected核验。

## 实施与门禁

- 新增collector-diagnostics profile复用既有request-budget/UID发布器的stage/activate/rollback/retirement登记，不另造整套发布器。
- CI使用Python3.12验证；登录GHCR后才读取私有base；Dockerfile在COPY前验证旧文件摘要。每份receipt绑定源码SHA、CI确定性DEPLOY_ID、旧镜像和新文件摘要。
- 发布前生产权限审计及各前身healthy、源文件摘要必须通过；staged候选不提前运行。任何漂移或失败阻断，激活失败回退已切换实例。
- 资金费采集器只在五分钟周期第210..225秒替换；只读检查当前槽位success已经落库，查询后再次检查窗口未越界。覆盖最晚120秒启动+90秒采集，并为60秒stop grace及下槽前启动留余量。失败触发已有回退路径。
- 激活成功后原子同步主机 `/root/trading_system/ai_tuner/ops/inspection_log_severity.py`；先核对旧摘要、保存原文件，再验证新摘要及真实重试/最终失败分类。不直接修改巡检忽略正则。

## 验收

逐实例核对状态及RestartCount、镜像Id/Created、VERSION的GIT_SHA/DEPLOY_ID、关键文件MD5和SHA-256、实际启动日志。核验kline-monitor及protected实例未变化；完成旧实例retirement登记。
观察资金费自然新槽及快照自然新时间桶；市值服务只触发两已核实符号的有界批量读取/采集，不写历史快照，不把缓存成功等同历史覆盖通过。更新报告及handoff。

补充：MTPCS方向影子实例存在只读/app/shared父挂载，stage已正确阻断镜像覆盖失效。在计划中登记唯一允许的挂载和旧树摘要；复制新版本目录，只替换utils.py，另外109文件保持不变。激活前和最终验收检查整个新旧树；回退继续引用原目录。不得修改原挂载目录或泛化放行其他代码挂载。

并行244b69b2发布完成后，execution-facts/HRS/hrs-acceptance三个基线重新锁定；专用事实采集镜像仓库随实盘调整，所有20base重新pull并做真实配置clone预检。复用该发布既有generation/collector_idle/HRS fresh rollback保护：只更新已有HRS发布身份字段，不变更业务环境；HRS正向和验收需boot=1、observed>=2、negative=0；原进程已停时以原镜像创建新身份回退，原boot历史保留。失败时严格清理本任务零启动候选并登记被恢复实例接替的旧身份。所有被复用的控制模块纳入bundle摘要并有脱离项目checkout的导入测试。

68尝试因HRS验收服务控制台为空被误拒，已完整回退且无回退失败；连续8个封闭资金费槽位success齐备。后继仅对该文件型服务复核新鲜、完整且financial READY/performance_accepted=False的JSON业务产物，不放过致命错误或使用旧报告；其余服务继续非空日志要求。健康funding的回退也逐轮复查安全窗口，明确故障不受success门禁阻碍，查询错误不伪判故障。fresh HRS身份重新锁定后发布。
