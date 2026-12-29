# 首包：只读资源基线与增长对比

状态：总体方向已获用户授权开始实施；本工作包R2，仅新增只读运维工具，不改变交易/财务/政策/调度。整体交易重构仍属R3，详细域设计与独立复核尚未放行。

目标：交付可在Linux服务器通过stdin一次性运行的stdlib工具，以及本机离线对比能力。原始输出保存本机Git忽略的data/review_exports，不装常驻服务、不发消息、不清理或重启。

文件所有权：实现者仅负责scripts/ops/resource_baseline.py和tests/test_scripts/test_resource_baseline.py；集成负责人负责本设计、现场盘点与报告。保留其他参与者修改，不提交或推送。

## 契约

- CLI：sample默认仅读本机/proc和文件系统；可显式开启Docker白名单探测。compare读取两份sample JSON并输出差异。JSON schema_version=1，记录UTC观测起止、boot_id、CPU数、实际单调时间跨度、complete/failures及分项可用性。
- 主机：/proc/meminfo区分MemAvailable/Swap、/proc/stat总CPU和I/O等待、/proc/vmstat换页增量、PSI原始支持状态、指定挂载点的statvfs字节/inode。不自动扫描全盘，不运行du/prune/vacuum/drop_caches。
- Docker只允许固定argv的ps和字段投影inspect，不允许raw inspect/.Config.Env/命令参数/健康日志；每个容器记录id、PID、started_at、restart count、OOMKilled和limit。通过/proc/PID/cgroup解析cgroup v2或v1的内存/CPU/OOM计数；不存在、不支持、权限不足分别标未知，不能零填充。
- 两次CPU观测必须校验boot/id/PID开始时点/计数未回退。容器CPU明确single_core_percent及host_capacity_percent。短采样只反映该区间，不据此宣称全天CPU下降。
- 同主机boot下的compare输出可用内存/swap/磁盘差值、按同一容器身份计算CPU和OOM增量。容器重建、进程重启、boot变化、挂载身份不同、计数重置或缺项明确不可比。growth仅为带观测跨度的区间变化，不自动判泄漏或无业务量依据预测日耗尽。
- interval、mount、命令timeout、输出字节上限均由CLI显式配置并校验有限正值，不能NaN/inf。命令执行不启shell，bounded读取stdout/stderr并超限终止，异常不输出原始stderr/密钥。
- 默认仅stdout JSON，stderr最多固定分类错误；禁止远端持久写入、外部HTTP、导入业务入口、读取.env。sample局部失败保留已取得字段并返回complete=false；参数/输入格式错误非零退出且无traceback。

## 实现与验证顺序

1. 先写fixture测试并实际观察失败，覆盖CPU口径、boot/重启/计数回退、内存缓存区分、挂载口径、cgroup v1/v2、缺文件/权限拒绝和保密字段不输出。
2. 实现最小采样、命令白名单、错误/输出边界及离线compare；只读fixture测试不连接生产。
3. 加入CLI成功/失败和子进程超时/输出超限测试，明确partial不能等价于通过。可使用pytest，不能只测试mock调用次数。
4. 运行定向回归、语法和diff检查；由未参与实现者做需求对照和代码审查，修复后重测。
5. 集成负责人在生产一次性以stdin运行并将结果存本机，核对现有资源基线；无安装/写配置/定时任务。采样局限写入报告。

首包基线：隔离工作树HEAD8b07cfec；python3现有pytest8.4.2可用，相关container inventory基线10passed。完整交易套件非本工具的通过凭据，后续R3代码另锁定Python/真实PG环境。
