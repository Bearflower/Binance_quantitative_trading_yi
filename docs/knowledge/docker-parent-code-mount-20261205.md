# 父目录代码挂载会覆盖镜像更新

采集诊断第二轮镜像全部验证通过后，服务器stage拒绝MTPCS方向影子实例：其只读`/app/shared`父目录挂载会遮蔽镜像中的utils.py。此时尚未替换任何生产实例，已仅清理本次4个从未启动的created候选。

处理：只为该明确登记实例建立新的版本化只读共享目录。旧树固定摘要、无符号链接，完整复制110个文件；只替换本次utils.py，其余109个文件逐项保留。clone仅更换已核实bind source，target/ro/环境/其他挂载不变；旧目录不改动，回退继续引用旧目录。

stage保存完整entries和树摘要；activate在停止任何原实例前验证新旧树，verify_current/finalize再次验证。不能仅校验镜像内文件或utils.py，否则其他业务文件漂移可能逃过验收。

Docker实际运行配置可能是`HostConfig.Binds`字符串，也可能是`HostConfig.Mounts`结构数组。该实例采用后者；发布前必须读取真实格式验证，而不能只从统一的inspect.Mounts推断配置表示。两种表示均须唯一匹配已登记source/target，只读属性及其他选项保持不变。新校验器已对全部20个真实配置执行纯clone预检（不创建/停止实例）。
