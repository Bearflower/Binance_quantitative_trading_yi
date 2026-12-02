# 2026 年 12 月 2 日巡检剩余错误处理

时间均为北京时间。稳定状态复跑退出码为 0，共 116 项正常、3 项提醒、0 项异常。CPU 五秒平均 71.62%，其中 I/O 等待 6.26%；磁盘 76.6%，剩余约 14 GB。

## 已处理

- HRS 普通拒绝投影会错误进入临时历史缺口授权核验，因缺少账本段身份报 ValueError，形成 hrs_equity_denial_not_persisted。本次仅对已经 ready、且全部拒绝理由属于指定历史回撤锁的结果核验该授权。仓位冲突、日损拒绝及正常放行保持原结果，拒绝状态可正常写入。真实 PostgreSQL 集成测试覆盖了存在段级临时授权时的仓位冲突拒绝。
- HRS 观察探针直接使用含 schema 查询参数的数据库 URL，PostgreSQL 拒绝这个启动参数。宿主观察入口将其转换为 search_path，保留其他连接参数和既有只读事务。实际边界查询验证成功，仍保留 12 月 1 日首扫描缺失的数据提醒。
- BTC/XAU 调度原有 ProtectSystem=strict，上午加入的共享锁不可写。已配置精确文件 ReadWritePaths，并用 tmpfiles 保证开机建锁；在原安全边界下验证锁访问通过。
- 多次已验证发布留下的旧实例补齐完整身份和退役记录。最终清单为 32 个在役、18 个在场退役实例。服务器巡检加入共享发布锁，避免一轮巡检跨越容器切换而产生旧实例未运行误报。
- PostgreSQL 四条已验证的旧诊断错误按容器 ID、完整日志行 SHA-256 和验证凭据单列历史提醒。新时间戳、不同容器或其他错误仍按原规则报异常。日志和原始失败记录保留。

## 发布与验收

修复提交 ffc3faf5，运行核验默认值修正提交 9bcfca70。专用 CI Run 46828298321 成功，600 项测试通过、63 项因 CI 缺少本机 PostgreSQL 工具等条件跳过；本机另完成真实 PostgreSQL 权限和权益服务验证。生产权限审计 1357 对象无问题。

HRS 修复按 push main、CI 构建、GHCR、宿主 pull 和限定切换上线，发布编号 00000201。容器健康、镜像身份与创建时间、VERSION、关键文件 MD5 和启动日志均核验通过。发布时其余 31 个在役实例身份和启动时间未变。

之后另一个网格修复聊天发布了 8c21e2c8 后继版本，同时重建 HRS。再次核验该后继版本健康，temporary_gap_waiver.py 的 MD5 仍为 a9c481343514145b00756c736d2caf1e，继承本次修复，新启动后没有拒绝投影发布错误。当前 HRS 与网格均健康，K 线监控健康。

首次发布因 Docker 将 OomKillDisable=false 回读为 null，被严格运行配置检查拦住，已完整回退。补充等价默认值校验及安全边界测试后重试通过。后一次尝试也曾被其他发布持有的部署锁拦住，未切换容器，等待锁释放后继续。

## 保留的提醒与业务状态

- 磁盘在 70% 提醒线以上、80% 告警线以下。
- 4 条旧 PostgreSQL 诊断错误保留为经核验的历史提醒。
- 2 项已归档失败保留原因，包括 11 月 27 日预检和本次完整回退的首次发布。
- HRS 验收来源正常，业务验收仍为 PENDING。新权益投影持续刷新，ready=true、allowed=false，理由为 inception_segment_drawdown_latched。真实回撤风控继续阻止新开仓。
- 晨间错峰和后台资源预算的完整效果待 12 月 3 日采样，不能由本次白天采样推断。

## 证据

CI https://github.com/Bearflower/Binance_quantitative_trading_yi/actions/runs/46828298321

生产私有资料目录 /root/trading_system/.releases/patrol-errors-9bcfca703ccc44afb9b9e1ca2116cbcadf936c84，含 verified.json、independent-post-verification.json、later-successor-preserves-fix.json、diagnostic-corrections-proof.json 及 host-inspection-stable-final.txt。宿主历史事件配置为 /root/inspection/resolved-diagnostic-events.json，代码为 /root/inspection/inspection_event_history.py。
