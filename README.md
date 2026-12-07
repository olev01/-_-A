# AI 新闻简报 Agent

在网页填写邮箱，保存身份或职业角色、关注话题和关键词，订阅每日中文 AI 新闻简报。每条新闻包含摘要、入选理由和来源链接。网页实时接收简报，也可以查看历史或立即生成一份。

演示录屏约 44 秒，展示订阅设置、工具调用和简报历史。录屏使用模拟模型和示例新闻。[查看演示录屏（MP4）](demo/ai-briefing-demo.mp4)

## 5 分钟启动

准备 Git 和 Python 3.11 或更高版本。生成真实简报需要 [DeepSeek API 密钥](https://platform.deepseek.com/api_keys)。项目依赖见 `requirements.txt`，仅使用 Python 标准库。

### Windows

在 PowerShell 中克隆项目并执行一键启动命令。

```powershell
git clone https://github.com/olev01/-_-A.git ai-news-briefing
cd .\ai-news-briefing
powershell -NoProfile -ExecutionPolicy Bypass -File .\setup.ps1 -Start
```

首次运行时按提示输入密钥。脚本会检查 Python 版本，创建本机 `.env` 并启动应用。省略 `-Start` 可只配置。没有密钥时，可直接运行 `python app.py` 浏览网页和保存偏好。

Git 克隆超时时，可以在仓库的 **Code → Download ZIP** 下载代码，解压后从项目目录执行同一条启动命令。

### macOS 和 Linux

```sh
git clone https://github.com/olev01/-_-A.git ai-news-briefing
cd ai-news-briefing
cp .env.example .env
```

在 `.env` 填写 `DEEPSEEK_API_KEY`，然后运行 `python3 app.py`。

### 生成第一份简报

1. 打开 [本机简报页面](http://127.0.0.1:8765)，输入用来接收简报的邮箱。
2. 在订阅偏好填写可选的「身份（职业角色）」和感兴趣的话题、关键词，然后保存。话题和关键词留空时会从综合 AI 新闻中选取报道。
3. 点击「立即生成」，在简报历史中查看摘要、原文链接和投递状态。

## 配置与数据库

- 密钥使用 `DEEPSEEK_API_KEY` 和 `SMTP_PASSWORD` 环境变量。应用启动时也会从本机 `.env` 载入配置。仓库中的 `.env.example` 是可复制的空密钥模板。
- 默认模型是 `deepseek-flash`，接口地址是 `https://api.deepseek.com`。可用 `DEEPSEEK_MODEL` 和 `DEEPSEEK_BASE_URL` 修改。环境里的非空 DeepSeek 配置优先于 `.env`。
- 应用启动时按 [schema.sql](schema.sql) 初始化 SQLite，自动补齐旧数据库中的身份列。数据默认保存在 `data/briefings.sqlite3`，可通过 `BRIEFING_DATA_DIR` 修改。如已安装 SQLite CLI，可用 `sqlite3 example.sqlite3 ".read schema.sql"` 单独验证建表脚本。

邮箱用于定位本机订阅工作区和接收简报。输入同一邮箱可重新进入对应工作区。应用监听 `127.0.0.1`，适合本机使用。

## 生成和推送

- 定时任务默认每天北京时间 **08:00** 执行，可用 `BRIEFING_TIME` 修改。请保持 `python app.py` 运行。若当天错过时间，服务在当天重新启动后会补排一次。每天每个订阅仅有一次定时任务，遇到临时网络或新闻源故障时当天最多重试两次。手动生成可以重复执行。
- 已打开的页面通过 Server-Sent Events 接收更新。页面关闭后，生成的简报也会留在 SQLite 历史中。
- 每次生成会在数据目录下创建一个独立的 `briefing-<任务编号>-<随机后缀>/` 工作目录。控制台会打印完整路径，任务结束后文件会保留，便于查看模型整理的笔记。数据目录默认为 `data/`，可通过 `BRIEFING_DATA_DIR` 修改。

工作目录中的 `artifacts/` 保存程序记录的任务资料。模型通过 `write_file` 编写的笔记会放在其他路径，文件名和数量由模型决定。

| 过程文件 | 内容 |
| --- | --- |
| `artifacts/input.json` | 本次任务的日期、身份、话题和关键词 |
| `artifacts/sources.json` | 本轮检索取得的新闻标题、摘要、来源、时间和链接，按链接去重 |
| `artifacts/tool_calls.jsonl` | 每次实际执行的工具、轮次、耗时、参数摘要和结果摘要，每行一条记录 |
| `artifacts/briefing.json` | 成功生成的完整结构化简报，与历史中保存的内容一致 |
| `artifacts/briefing.md` | 便于直接阅读的简报，包含摘要、入选理由和原文链接 |
| `artifacts/status.json` | 任务开始和结束时间、完成状态及失败原因 |

输入和过程记录会在运行中保存。任务失败时可以查看已保留的资料和失败原因，成功后会生成两个简报文件。

### 邮件推送

配置有效的 SMTP 并开启邮件推送后，应用可以把新生成的简报发送到订阅邮箱。浏览器关闭后，只要应用仍在运行，就能继续收取每日邮件。

1. 参照 [.env.example](.env.example)，在本机 `.env` 或系统环境变量中设置 `SMTP_HOST` 和 `SMTP_FROM`，并按邮箱服务商的要求设置 `SMTP_PORT` 和 `SMTP_SECURITY`。如需认证，请同时设置 `SMTP_USERNAME` 和 `SMTP_PASSWORD`，后者填写服务商要求的 SMTP 密码或授权码。
2. 重启应用，在网页订阅偏好中勾选「同时发送到邮箱」并保存。需要每天自动发信时，同时勾选「启用每日订阅」。
3. 点击「立即生成」测试一份新简报，邮件投递状态会显示在简报历史中。

## Agent 如何工作

开始时，Python 把简报日期、用户填写的身份、关注话题、关键词和工具定义交给模型。话题和关键词用于筛选新闻，身份用于调整摘要的解读角度和相关性说明。模型决定搜索词、工具调用顺序及次数，并用 `finish_briefing` 结束。Python 执行工具，把结果交回模型并校验最终链接。

在前台运行应用时，控制台会记录模型实际调用的工具。每次调用会显示任务编号、轮次、参数摘要和耗时。成功时会显示目录项数、读写大小、匹配数或新闻条数等结果摘要，失败时会显示原因。参数摘要用长度、数量和命令类别表示输入。

日常生成时，模型会选用完成当前任务所需的工具。要在一次任务里查看五个文件和 Shell 工具，请在网页点击「工具演示」。模型会在当次任务的工作目录中整理检索资料，自行决定调用顺序和参数。五个工具各成功运行至少一次后，才可提交简报。演示简报通过网页推送，控制台会显示每次调用的结果。

| 工具 | 用途 |
| --- | --- |
| `search_news(query, limit, lookback_days)` | 检索近期 AI 新闻，包括发布方 RSS、科技媒体 RSS 和新闻搜索 |
| `list_dir(path)` | 列出本次任务的工作目录 |
| `read_file(path)` | 读取工作目录内的文件 |
| `search_content(keyword, dir)` | 在工作目录按关键词查找文件内容 |
| `write_file(path, content)` | 保存本次任务的中间资料 |
| `bash(command)` | 在工作目录运行受限的只读文件查询命令 |
| `finish_briefing(headline, overview, items)` | 提交简报，引用链接必须来自本轮检索 |

模型至少要成功检索一次才能提交。若没有符合偏好的报道，可以生成一份说明原因的空简报。若检索源或模型调用失败，历史会显示失败原因，可手动重试。

[DeepSeek 函数调用文档](https://api-docs.deepseek.com/guides/tool_calls/)
