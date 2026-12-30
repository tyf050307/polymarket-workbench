# 变更记录

## 公开版整理

- 以本地市场研究、AI 预测和模拟交易为主；不包含账户实测脚本及原始材料。
- Docker 默认直连，使用命名卷持久化 SQLite，容器健康检查不经代理。
- 修复手动市场翻译接口的 `UnboundLocalError`，并添加回归测试。
- 新增 Windows 双击启动入口：首次生成本地口令、启动 Docker Compose，并在服务就绪后打开浏览器；README 新增图解。
- 在 README 和配置模板中补充按用途配置指南，区分本地操作口令、DeepSeek API Key 和只读持仓地址。
