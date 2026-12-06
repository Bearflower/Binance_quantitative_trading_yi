# UID 连接预热不覆盖后续重连

预热同一 HTTP session 可以避免首次冷连接消耗签名窗口，但连接可能被服务端关闭或强制重新建立。若仍在 aiohttp 获取连接前签名，后续 DNS/TCP/TLS/连接池等待依旧会令签名过期。不能据“已预热”断言所有后续请求都使用热连接。

仅在独立只读 UID session 使用连接就绪后的发送钩子，为三个固定身份/权限 GET 端点重新生成 timestamp/HMAC；校验同源、唯一参数和原始签名存在，拒绝写请求、跨域和非白名单。保留 UID、账户模式、权限核验、接收窗口及正常失败告警。必须用本地真实 HTTP + force_close 每请求建连的测试，同时核对 HMAC，而不只 mock 签名函数。升级 aiohttp 时需重跑该真实传输测试。

发布须按各前身做确定性窄补丁，不能统一文件覆盖：AI 生产变体还包含 MissingCutoverAnchors 分类处理。固定原文件 SHA、派生 SHA/MD5，并验证移除本次 helper/调用后逐字节还原旧文件，避免丢失已有生产修复。

[完整核查及上线证据](../../reports/2026-12-06-uid-reconnect-signing.md)。
