# 金融人格测试

一个完整可运行的金融人格测试网站：参与者答完 49 题后，服务器按最新规则计分并判定金融人格；作答保存在 SQLite 中，管理员可以在简单后台下载逐份数据与汇总统计。项目基于原始单页题目重建，后端只依赖 Python 标准库。

## 功能

- 49 道测试题目：金融素养、金钱观与行为、财务幸福感、个人背景。
- 服务端统一计分与判定，结果页干净展示：
  - 你的金融人格 + 两个附加标签。
  - 对应人格解读与建议。
  - 基于财务幸福感总分的简短点评。
  - 六项得分明细。
- 固定结果 Cookie：同一浏览器只保留一份结果，刷新或再次打开自动恢复；再次提交不会新增记录。清除站点 Cookie 或使用无痕窗口可以重新填写。
- 测试顶部用一条进度条代替四段 Part 导航。
- 管理后台：提交列表、全选、删除选中、单人 CSV、统计 CSV。
- 后台在线查看每份测试：完整人格结果、解读建议、六项得分和 49 题原始答案。
- 后台实时统计：勾选记录后，KPI、环形图、得分条形图、标签分布和维度统计表即时更新为所选样本；未勾选时显示全部。
- 统计和 CSV 由服务器从原始答案重新计算，旧记录也会按当前规则计算。

## 计分规则

### A 部分：金融素养（0–5 分）

每题只有完全匹配选项文本才得分，不依赖选项顺序或索引；比较时会忽略大小写和空白。

- A6 / A1：多于 102 元人民币（More than RMB102）
- A7 / A2：比今天更少（Less than today）
- A8 / A3：错误（False）
- A9 / A4：将会下降（They will fall）
- A10 / A5：正确（True）

### B 部分：李克特 5 分量表

- 金钱价值观：B1–B5 直接求和，5–25 分。
- 金钱态度：B6–B9 直接求和，B10 反向计分（1↔5、2↔4、3 不变），5–25 分。
- 主动金融行为：B11–B21 直接求和，11–55 分。
- AI 理财接纳度：B22–B26 直接求和，5–25 分。

### C 部分：财务幸福感

C1–C9 每题为 1–10 分；C8、C9 选择 N/A 时不计入总分，其余题目直接相加，总分 0–90 分。

### 主人格判定

| 主动金融行为 | 金钱价值观 | 主人格 |
|---|---|---|
| ≥ 34 | ≥ 16 | 财富进取型 |
| ≥ 34 | ≤ 15 | 稳健规划型 |
| ≤ 33 | ≥ 16 | 随性消费型 |
| ≤ 33 | ≤ 15 | 焦虑保守型 |

### 附加标签与财务幸福感点评

- AI 理财接纳度 ≥16：`AI理财爱好者`，否则 `传统理财偏好者`。
- 金融素养 ≥4：`金融知识扎实`；=3：`金融知识中等`；≤2：`金融知识待提升`。
- 财务幸福感总分：≥60 `财务幸福感良好`；30–59 `存在小幅财务压力`；0–29 `财务压力偏高`。

> 财务幸福感的三档阈值在 `app.py` 中由 `FWB_HIGH_MIN`、`FWB_MEDIUM_MIN` 定义，容易调整。

## 与原始 HTML 的关系

题目、选项和测试内容沿用原始页面。相对原始版本：

- 旧版五类画像匹配替换为上面定义的四类金融人格、标签和文案。
- 顶部四个 Part 中文标题换成进度条。
- 移除第三方 Make Webhook 和提交后自动下载本地 CSV，改为本项目后端保存和后台下载。
- 新增服务端计分、固定结果 Cookie、SQLite 存储、后台登录、全选/删除和统计导出。

原始 Webhook 地址和任何服务器凭据都不会进入本仓库。

## 项目结构

```text
.
├── app.py                 后端：HTTP 服务 + SQLite + 计分 + 后台 + CSV
├── static/index.html      测试前端（单文件，无外部依赖）
├── static/title-font.woff2               标题字体子集
├── static/FONT-LICENSE-NotoSerifSC.txt   标题字体许可
├── questions.json         题目元数据（校验、正确选项文本、B10 反向标记、统计使用）
├── Dockerfile
├── compose.yaml           本地演示用 Compose 配置
├── .env.example           环境变量示例
├── LICENSE                MIT
└── README.md
```

后端只使用 Python 标准库，不需要安装第三方 Python 包。

主标题和人格名称使用自托管的 [Noto Serif SC](https://fonts.google.com/noto/specimen/Noto+Serif+SC)（SIL OFL 1.1）子集字体，只包含标题所需的约 50 个字形；许可文本在 `static/FONT-LICENSE-NotoSerifSC.txt`。

## 用 Docker Compose 快速启动

```bash
cp .env.example .env
# 编辑 .env，修改后台账号和密码
docker compose up -d --build
```

- 测试页面：http://127.0.0.1:8080/
- 后台页面：http://127.0.0.1:8080/admin/
- 后台入口也在测试页面左下角。

数据保存在 `./data/survey.db`。备份时备份整个 `data/` 目录即可。

`compose.yaml` 为了本地 HTTP 演示设置了 `SURVEY_COOKIE_SECURE: "0"`，且只把端口绑定在 127.0.0.1。部署到公网时请放在 HTTPS 反向代理后面，并删除该设置（或设为 `"1"`），让后台会话 Cookie 和结果 Cookie 只通过 HTTPS 发送。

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
| `SURVEY_RESULT_SECONDS` | 参与者结果 Cookie 有效秒数，默认 365 天 |
| `SURVEY_COOKIE_SECURE` | 默认 `1`；仅本地 HTTP 调试时设为 `0` |
| `PORT` | 容器内监听端口，默认 `8080` |

请使用强密码，并确保 `.env`、数据库文件和备份不被提交到 Git。

## 数据接口与 CSV

- `POST /api/submit`：提交原始答案；客户端带 `submission_token` 防止重复写入。成功后返回结果，并设置 `survey_result` Cookie。
- `GET /api/result`：按 `survey_result` Cookie 返回已保存的结果；没有结果时返回 `result: null`。
- `GET /admin/api/analysis`：管理后台实时统计；可带多个 `id` 参数只统计所选记录，不带时统计全部。
- `GET /admin/api/submissions/<id>`：管理后台查看单份提交的结果和全部原始答案。
- `GET /admin/export/selected.csv?id=...`：导出所选提交，一人一行。
- `GET /admin/export/stats.csv`：带 `id` 时统计所选记录，不带时统计全部。
- `POST /admin/delete`：需要管理员会话和 CSRF 令牌。

单人明细 CSV 列依次包含：

1. `submission_id`、`received_at`（服务器时间，UTC+8）。
2. 全部原始作答：`A1`–`A5`、`B1`–`B26`、`C1`–`C9`、`D1`–`D9`。
3. 六项得分：`scoreFinLit`、`scoreMoneyValue`、`scoreMoneyAttitude`、`scoreFinancialBehavior`、`scoreAIAcceptance`、`scoreFinancialWellbeing`。
4. 结果标签：`personality`、`tagAI`、`tagFinLit`、`fwbComment`。

B、C 是数值；A、D 是选项文本。文件为 UTF-8 BOM，一人一行，可直接导入 SPSS 等统计软件。统计 CSV 另外包含每题选项分布、量表均值/样本标准差/最小值/最大值和新结果标签分布。

后台实时统计完全由原生 CSS/JavaScript 绘制，不依赖外部图表库：包含当前样本数、平均财务幸福感、财务幸福感良好占比、财富进取型占比四个 KPI 卡片；主人格和财务幸福感两个环形图；六项得分平均表现条形图；AI 理财与金融素养标签分布；以及满分、均值、样本标准差、最小值、最大值维度表。

## 安全说明

- 后台密码由服务端校验，不存在于公开页面或前端 JavaScript 中。
- 后台会话 Cookie：HttpOnly、SameSite=Lax；公网 HTTPS 下带 Secure。
- 结果 Cookie 随机、持久、HttpOnly、SameSite=Lax；只能通过 Cookie 查询自己的结果，不使用可枚举的自增编号。
- 删除操作使用会话内 CSRF 令牌，删除前前端二次确认。
- 后端会校验所有测试字段、选项文本、数值范围和 Cookie 令牌；结果分数完全由服务端重新计算。
- 固定结果 Cookie 是浏览器级别的防重复提交，不是实名身份系统；清除 Cookie 或换浏览器后可以再次作答。
- 这是面向学术研究的轻量测试项目，没有多管理员、找回密码或审计日志等功能。公网部署仍应自行做好 HTTPS、反向代理和主机安全。

## License

[MIT](LICENSE)
