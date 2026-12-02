# 市值历史配置挂载覆盖新镜像

2026-12-02，完整保留线上 94 个身份并新增六项的镜像，CI 46834846597 构建和离线摘要均通过。生产切换后的真实文件核验仍失败，控制器停止并将 HRS、市值服务全部恢复原实例/原镜像；rollback.json failures=[]，两者健康且重启次数为零。

根因：市值服务有一条额外只读 bind：`.releases/inspection-market-cap-188476d0.../services/market_cap/assets.json` → `/app/services/market_cap/assets.json`。基础 compose 源码没有该挂载。原样克隆 HostConfig 会继续遮蔽镜像配置，不能仅凭 CI 或镜像内文件宣告上线。

处理：在发布计划登记精确 source、target、容器身份，使用既有 `build_container_body(..., source_removals=...)` 只移除该旧只读文件挂载，让 CI 镜像的完整 100 项配置生效。缓存 `/data`、环境、权限、其余挂载保持原样。候选创建前检查剩余 bind/structured mount 不得覆盖本次文件或其父目录。来源漂移、改成读写或重复挂载均阻断，不使用宽泛删除规则。

验证：先观察四个缺失能力失败，再实现；新增五个挂载回归及十个运行时安全回归通过。首次发布失败实例保留，后续需登记其回退生命周期，避免日志巡检把已停失败候选当现役服务。
