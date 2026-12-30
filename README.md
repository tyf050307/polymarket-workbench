# Polymarket 研究与模拟交易工作台

> **禁止商用 · 保留所有权利**：公开源代码不代表授予商业使用许可。未经权利人书面授权，不得将本项目用于商业用途。

一个面向单用户的本地工具：查看 Polymarket 市场与订单簿，用 AI 生成可回溯的概率预测，跟踪预测校准表现，并在模拟盘验证交易想法。后端使用 FastAPI 和 SQLite，前端无需 Node 构建。

- **市场研究**：市场搜索、事件与子盘口、订单簿、价格走势。
- **AI 预测**：可选 DeepSeek 概率分析、规则解读、联网引用和校准记分。
- **模拟交易**：策略实验室、模拟账本、订单和风控记录；不使用真实资金。

## Windows：双击启动

1. 安装并打开 [Docker Desktop for Windows](https://docs.docker.com/desktop/setup/install/windows-install/)（在 Windows 上运行 Docker 容器的工具），确认使用 Linux 容器。
2. 把 ZIP **完整解压**，双击项目根目录的 `Start-Windows.bat`。不需要另装 Python、Node.js，也不用手动创建 `.env`。第一次构建需要联网，可能要等几分钟。
3. 启动后会在默认浏览器打开工作台并自动填入口令。进入「交易」页后，先点「从 Polymarket 刷新热门市场」。只看市场不需要钱包或 DeepSeek Key。

![从解压目录双击 Start-Windows.bat 启动](docs/images/start-windows.svg)

![打开工作台后，在交易页刷新热门市场](docs/images/first-screen.png)

如果 Windows 拦截下载来的 PowerShell 脚本，可使用下面的 Docker 命令手动启动，无需改系统执行策略。停止服务时，在项目目录运行 `docker compose down`；数据会保留。

## 其他系统或手动启动：Docker

1. 安装 Docker 和 Docker Compose v2，在项目目录将 `.env.example` 复制为 `.env`。
2. 在 `.env` 中填入一段自行生成的随机长字符串作为 `UI_ACCESS_TOKEN`。查看公开行情和使用模拟盘不需要钱包私钥。需要 AI 功能时再填写 `DEEPSEEK_API_KEY`，相关调用可能产生费用。
3. 执行：

   ```sh
   docker compose up -d --build
   ```

4. 打开 <http://127.0.0.1:8890>，在页面顶部保存访问口令，再刷新市场。如果改过 `APP_PORT`，访问对应端口。

默认直接访问外部 API，不依赖本机代理软件；如部署环境确实需要代理，在 `.env` 中设置容器可访问的 `HTTP_PROXY` / `HTTPS_PROXY`。请遵守适用地区的法律及平台条款。SQLite 数据保存在 Docker 命名卷，`docker compose down` 不会删除数据，`docker compose down -v` 会删除。

## 按用途填写 `.env`

在项目根目录修改 **`.env`**，不是 `.env.example`。用 Windows 启动器的人先双击启动一次，脚本会生成这个文件；手动部署的人按上面的步骤复制模板。用记事本编辑时，确认文件名不是 `.env.txt`。只改已有的对应行，不要把配置粘贴到网页的「本地访问口令」输入框。

| 你想做什么 | 需要填什么 |
| --- | --- |
| 查看市场、使用不调用 AI 的策略和模拟盘 | 不用填 DeepSeek Key 或钱包。`UI_ACCESS_TOKEN` 是本地操作口令，Windows 启动器会自动生成。 |
| 使用 AI 预测或 AI 模拟交易 | 填 `DEEPSEEK_API_KEY`；钱包留空即可。 |
| 查看自己在 Polymarket 的公开持仓 | 只填 `POLY_FUNDER_ADDRESS`，不用填私钥，也不用开启实盘。 |

### 接入 DeepSeek（可选）

1. 登录 [DeepSeek API 控制台](https://platform.deepseek.com/api_keys)，在 API Keys 页面创建密钥。API 调用可能产生费用，网页聊天账户能用不代表 API 有可用额度。
2. 在 `.env` 找到 `DEEPSEEK_API_KEY=`，把密钥粘贴在等号后面。`DEEPSEEK_BASE_URL` 和 `DEEPSEEK_MODEL` 保持默认即可。
3. 保存后重新双击 `Start-Windows.bat`，或在项目目录运行 `docker compose up -d` 让容器读取新配置。先刷新市场，再到「AI 预测」选一个盘口，点「生成预测」。看到一条新的预测记录，就说明模型调用已跑通。如果提示鉴权失败，检查 Key 和保存位置；如果提示余额不足，检查 DeepSeek API 账户额度。

### 查看公开持仓（可选）

在 `.env` 的 `POLY_FUNDER_ADDRESS=` 后填入 **Polymarket 上实际持有仓位的账户地址**（`0x` 开头）。它不一定是登录钱包或用于签名的钱包地址。保存并按上面的方法重新启动，然后在「交易 → 真实账户」点「刷新余额与持仓」。只填地址时，公开持仓可以查询，但 pUSD 现金余额可能无法读取；这不代表地址填错，也不需要为此导入私钥。

`POLY_PRIVATE_KEY`、`POLY_SIGNATURE_TYPE` 和各项实盘开关保持原样。公开版不建议接入真实资金。不要把私钥、API Key 或 `.env` 发到聊天、截图或 GitHub。

## 本地开发与测试

需要 Python 3.12；前端测试另需 Node.js 20 或更新版本。创建并激活虚拟环境后：

```sh
python -m pip install -r requirements.lock
python -m pytest
node --test tests/test_orderbook_panel.cjs
python -m uvicorn app.main:create_app --factory --host 127.0.0.1 --port 8890 --workers 1
```

本机运行同样可以从 `.env.example` 建立 `.env`；不要提交 `.env`。开发配置和接口说明见 [架构](02_TECHNICAL_ARCHITECTURE.md)、[API](04_API_SPECIFICATION.md) 和 [变更记录](CHANGELOG.md)。

## 安全与范围

- 仅供本机单用户使用。**不要映射到公网、放到共享服务器或通过反向代理公开。** 访问口令用于保护变更操作，不是覆盖所有读取接口的登录机制。
- 默认 `READ_ONLY`，实盘开关默认关闭。仓库保留实验性实盘实现，但目前不建议配置真实钱包或用于真实资金；发布版不包含账户实测脚本，也没有自动化实盘承诺。
- AI 输出与历史回测不构成投资建议，也不保证收益。
