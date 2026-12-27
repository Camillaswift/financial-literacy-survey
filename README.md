# 金融素养与财务幸福感问卷网站

基于原始单页问卷重建的完整可运行版本：保留原问卷的计分、金融属性画像、结果解读与建议，同时增加服务器端数据保存和一个尽量简单的数据后台。

## 功能

- 49 道问卷题目：金融素养、金钱观与行为、财务幸福感、个人背景。
- 参与者提交后即时得到结果：
  - 六项得分：金融素养、金钱价值观、金钱态度、金融行为、AI 使用、财务幸福感。
  - 五种金融属性画像之一，附像素形象、中英文画像解读与建议。
  - 分享结果、重新填写、学术免责声明。
- 问卷顶部的四段 Part 导航改为一条进度条，按已答题数更新。
- 提交数据保存到服务器 SQLite，同一页面重复提交不会产生重复记录。
- 后台登录后可以：
  - 查看提交列表，支持全选和删除选中记录（删除前二次确认）。
  - 下载所选记录的单人 CSV。
  - 下载统计 CSV；勾选时统计所选记录，未勾选时统计全部。
  - 统计包含选项人数与占比、量表有效样本数、N/A 数、均值、样本标准差、最小值、最大值，以及六项得分和画像分布。

## 与原始 HTML 的关系

原始页面中的题目、选项、计分函数、画像匹配和结果页内容都保留了下来。与原始单文件版本相比：

- 去掉了第三方 Make Webhook，改为提交到本项目自带的后端。
- 去掉了提交后在浏览器自动下载 CSV 的行为，改由后台下载。
- 顶部四个 Part 中文标题换成进度条。
- 新增服务端存储、后台登录、列表、全选、删除和统计导出。

原始 Webhook 地址和任何服务器凭据都不会进入本仓库。

## 项目结构

```text
.
├── app.py                 后端：HTTP 服务 + SQLite + 后台 + CSV
├── static/index.html      问卷前端（单文件，无外部依赖）
├── questions.json         题目元数据（服务端校验与统计使用）
├── Dockerfile
├── compose.yaml           本地演示用 Compose 配置
├── .env.example           环境变量示例
├── LICENSE                MIT
└── README.md
```

后端只使用 Python 标准库，不需要安装第三方 Python 包。

## 用 Docker Compose 快速启动

```bash
cp .env.example .env
# 编辑 .env，修改后台账号和密码
docker compose up -d --build
```

- 问卷页面：http://127.0.0.1:8080/
- 后台页面：http://127.0.0.1:8080/admin/
- 后台入口也在问卷页面左下角。

数据保存在 `./data/survey.db`。备份时备份整个 `data/` 目录即可。

`compose.yaml` 为了本地 HTTP 调试设置了 `SURVEY_COOKIE_SECURE: "0"`，且只把端口绑定在 127.0.0.1。部署到公网时请放在 HTTPS 反向代理后面，并删除该设置（或设为 `"1"`），让后台 Cookie 只通过 HTTPS 发送。

## 不用 Docker 启动

需要 Python 3.10 及以上版本（Docker 镜像使用 3.12）。Linux / macOS 示例：

```bash
export SURVEY_ADMIN_USER=admin
export SURVEY_ADMIN_PASSWORD=change-this-password
export SURVEY_DB=./data/survey.db
export SURVEY_COOKIE_SECURE=0
python app.py
```

Windows PowerShell：

```powershell
$env:SURVEY_ADMIN_USER='admin'
$env:SURVEY_ADMIN_PASSWORD='change-this-password'
$env:SURVEY_DB='./data/survey.db'
$env:SURVEY_COOKIE_SECURE='0'
python app.py
```

直接运行 `python app.py` 时不会自动读取 `.env`，需要像上面这样把环境变量传进去。生产环境不要把 `SURVEY_COOKIE_SECURE` 设为 0。

## 环境变量

后台用户名和密码必须设置，没有默认值：

| 变量 | 说明 |
|---|---|
| `SURVEY_ADMIN_USER` | 后台登录账号 |
| `SURVEY_ADMIN_PASSWORD` | 后台登录密码 |
| `SURVEY_DB` | SQLite 路径，容器内默认 `/data/survey.db` |
| `SURVEY_SESSION_SECONDS` | 后台会话有效秒数，默认 12 小时 |
| `SURVEY_COOKIE_SECURE` | 默认 `1`；仅本地 HTTP 调试时设为 `0` |
| `PORT` | 容器内监听端口，默认 `8080` |

请使用强密码，并确保 `.env`、数据库文件和备份不被提交到 Git。

## 后台下载规则

- **下载选中单人数据**：必须先勾选记录，CSV 一人一行，包含提交编号、服务器接收时间、全部答案、六项得分和画像。
- **下载统计**：勾选时统计所选记录，未勾选时统计全部记录。
- 两种 CSV 都使用 UTF-8 BOM，可以让 Excel 正确识别中文。
- 删除只删除数据库中的提交，不会影响问卷题目或其他配置；删除后不可恢复。

## 安全说明

- 后台密码由服务端校验，不存在于公开页面或前端 JavaScript 中。
- 后台登录使用随机会话 Cookie（HttpOnly、SameSite=Lax；公网 HTTPS 下带 Secure）。
- 删除操作使用会话内 CSRF 令牌。
- 压缩请求体并校验问卷字段，后端会拒绝格式不完整或选项非法的提交。
- 这是一个面向学术问卷的轻量项目，没有多管理员、找回密码或审计日志等功能。公网部署仍应自行做好 HTTPS、反向代理和主机安全。

## License

[MIT](LICENSE)
