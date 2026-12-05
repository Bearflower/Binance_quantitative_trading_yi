# 离线镜像导入校验必须显式设置应用根目录

采集诊断首个构建Run47522880638中，dashboard-api镜像已正常构建，离线源码/导入校验失败。其WorkingDir是嵌套看板目录，`python -c`的sys.path不含`/app`，因此找不到实际存在的shared.utils。

只在发布校验器生成的隔离Python进程中添加`sys.path.insert(0, '/app')`；不修改应用镜像的WorkingDir、运行环境或依赖。以独立子进程、嵌套cwd、移除PYTHONPATH的测试先复现再修正。使用失败CI实际dashboard镜像digest在`--network none --read-only`容器中验证新校验器，通过。

该情况不能通过跳过导入校验或降低发布门禁解决。首次Run未对生产执行任何实例替换；后续需要重新构建并重新做五层验收。
