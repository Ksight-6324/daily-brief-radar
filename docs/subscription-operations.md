# 订阅版运行与验收

## 当前实现

订阅版沿用 Python 采集与摘要，使用 FastAPI、原生网页、SQLite、支付宝当面付和 Resend。数据与发送任务保存在共享持久数据库，生成器按日期及早／晚版次冻结有可用来源的主题内容。

网页提供全部 16 个主题，支持零至全部选择、全选与清空，偏好影响排序。每天北京时间 08:00 发布早报、20:00 发布晚报，使用 Asia/Shanghai。免费试读三封，每封成功提交给服务商后计一次，宽限三天。周付 3 元对应 7 天，月付 9.9 元对应 30 天，季付 29 元对应 90 天，年付 99 元对应 365 天，按 UTC 时长计算。

## 本地准备

在仓库根目录执行，建议使用 Python 3.11 以上版本。

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements-dev.txt
Copy-Item .env.example .env
```

编辑 `.env`。CLI、网页服务和 `run_all.py` 会读取当前工作目录下的文件，进程环境变量优先。

| 变量 | 配置内容 |
| --- | --- |
| `BRIEF_MODE` | `subscription` |
| `BRIEF_DB_PATH` | 本地可用 `var/brief.db`，线上使用持久磁盘绝对路径 |
| `PUBLIC_BASE_URL` | 本地可用 `http://127.0.0.1:8000`，线上填写公开 HTTPS 域名 |
| `BRIEF_TOKEN_SECRET` | 稳定随机值，至少 32 字符。留空时自动生成数据库旁的 `.db.key` |
| `RESEND_API_KEY` | Resend API 密钥 |
| `RESEND_FROM` | 已验证域名下的发件地址，例如 `Brief <brief@example.com>` |
| `DEEPSEEK_API_KEY` | 现有摘要程序使用的 API 密钥，也支持已有的 `LLM_*` 配置 |
| `ALIPAY_APP_ID` | 已开通当面付应用的 app ID |
| `ALIPAY_SELLER_ID` | 实际收款商户 seller ID |
| `ALIPAY_PRIVATE_KEY` | 应用 RSA 私钥 PEM，换行可以写为字面量 `\n` |
| `ALIPAY_PUBLIC_KEY` | 支付宝 RSA 公钥 PEM |
| `ALIPAY_SANDBOX` | `1` 使用沙箱网关，`0` 使用生产网关 |
| `BRIEF_TIP_CODE_DIR` | 打赏收款码图片目录，默认数据库旁的 `tip-codes/`（容器内 `/data/tip-codes`）。放 `alipay.png`、`wechat.png`（也接受 .jpg/.jpeg/.webp），不要提交到 Git |
| `BRIEF_FREE_ACCESS` | `1` 表示收款尚未开通：已确认读者免费收到全部简报，不扣试读，不发续费提醒。开通支付宝收款前删除，并改写服务条款第 3 节的免费期说明 |
| `CONTACT_EMAIL` | 隐私政策与服务条款页公布的联系邮箱，用于接收查看、副本、删除和退款请求 |
| `OPERATOR_NAME` | 隐私政策与服务条款页显示的运营者名称，可留空 |

确认 `.env`、数据库和密钥被 Git 忽略。SQLite、API、worker、scheduler 必须共用同一磁盘上的同一数据库文件。备份使用 SQLite 备份接口或停机后的一致性副本，同时备份 `.db.key`。恢复时保留相同令牌密钥。

## 启动三个进程

先初始化数据库。

```powershell
python -m subscription.cli init
```

已有 v1、v2 数据库会在启动时自动事务升级到 v3（v3 新增 `login_link` 邮件类型，重建发送表并保留全部记录）。升级前停止旧版进程并备份数据库及令牌密钥，再启动新版 API、worker 和 scheduler。升级保留订单、有效期、偏好及历史快照，将旧快照标记为 legacy。旧日报的 pending／failed 任务转 skipped，sending 转 needs_review，需核对服务商记录。新期号分别使用 `YYYY-MM-DD/morning` 和 `YYYY-MM-DD/evening`。

三个终端均在仓库根目录、相同虚拟环境运行。

```powershell
# 终端一，网页与 API
python -m uvicorn web.app:create_app --factory --host 127.0.0.1 --port 8000 --no-access-log

# 终端二，发送 worker
python -m subscription.cli worker --watch

# 终端三，每分钟扫描，恢复当前早／晚报窗口的任务
python -m subscription.cli schedule --watch
```

打开 `http://127.0.0.1:8000`。正式上线时由反向代理提供 HTTPS，并通过进程管理器守护上述进程。one-click 退订请求的查询参数含管理凭证，代理访问日志应隐藏查询参数。

调度器在北京时间 08:00 至 20:00 前检查当天早报，在 20:00 至次日零点前检查当天晚报。缺少时调用现有 `run_all.py` 订阅入口，采集各主题候选并生成快照，已有快照直接扫描入队。失败五分钟后重试，在当前窗口恢复时补扫。跨入晚报窗口后生成晚报，早报已经入队的任务仍按原期号重试。为避免生成耗时拖慢发送，调度器在 07:30 和 19:30 提前生成并冻结当期快照，但入队只在 08:00 和 20:00 之后进行，因此邮件在整点开始发送。提前生成失败时每四分钟重试，到点后的补扫仍会再次尝试生成。队列处理和服务商耗时仍会影响最终到达邮箱的时间。

## 人工执行命令

```powershell
# 申请确认邮件，需由收件人完成确认
python -m subscription.cli register you@example.com --preferences markets,ai

# 按北京时间当前窗口采集、生成、冻结和入队
python run_all.py

# 已有 daily_brief.md 时按其 SLOT 手动冻结与入队
python -m subscription.cli --edition morning publish
# 晚报使用 --edition evening

# 扫描已有当天快照及续费提醒
python -m subscription.cli scan

# 尝试处理一个发送任务
python -m subscription.cli worker --once

# 查看队列状态和未匹配支付数量
python -m subscription.cli status
```

`daily_brief.md` 必须有北京当天的 `DATE|||YYYY-MM-DD`，以及 `SLOT|||morning` 或 `SLOT|||evening`。`SECTION` 使用 `subscription/store.py` 中的主题键，至少有一个有效主题，每条采用现有六字段格式 `来源|||标题|||链接|||标签|||摘要|||为什么重要`。支持已有的 `ai_feeds`、`ai_tech` 和 `history_news` 别名，以及旧版 `noon` 输入。显式早晚版次冲突会拒绝发布。

快照冻结后禁止覆盖。后续所有用户及失败重试使用同一期快照，偏好仅调整板块排序。当前按收件人提交独立 outbox 任务，保留个人管理链接与幂等键。分组批量投递属于后续扩展。邮件前三条主展示，其余保留在“其他值得一扫”折叠区，纯文本包含全部可用主题。折叠显示效果需在目标邮件客户端验收。

## 支付验收

1. 配置支付宝当面付应用、公钥和商户信息，网站使用可访问的 HTTPS 域名。
2. 异步通知地址为 `https://你的域名/api/payments/alipay/notify`，由预下单请求携带。
3. 从确认邮件进入管理页，创建套餐订单。核验周付实付为 3.00 元，支付成功增加 7 天。系统把订单号写入 `out_trade_no`，保存支付宝收款 URL 并生成真实二维码。
4. 验签后的成功通知检查应用、收款方、金额与唯一交易流水，在同一事务更新订单和订阅。重复通知应得到 `success`，到期时间保持一致。
5. 无法匹配的已验签交易保存在 `orders.status='unmatched'`。每周核对处理并保留支付审计记录。

退款保留 `refunded` 状态。退款处理接口、退款确认邮件及运营后台仍待后续实现，当前如需退款须通过支付宝商户后台人工处理并审核记录。订阅到期时间必须由订单推导，禁止直接修改 `expires_at`。

## 邮件验收与队列处理

确认发件域名和所需 DNS 记录后，使用自己的真实邮箱完成申请、确认、发布、接收、管理及退订。测试重复扫描、重复 worker 与退订后的已入队任务。

队列 `success` 表示 Resend 接受请求。是否进入收件箱、退信和投诉需要结合 Resend 控制台检查，目前尚未接入服务商投递事件 webhook。

每个任务保存完整发送载荷和幂等键，最多尝试六次。首次尝试超过 23 小时仍未确认成功的任务转入 `needs_review`。人工核对服务商记录后再决定处置，保留原任务与幂等键以便追溯。达到六次的 `failed` 任务保留记录供排查。

worker 在最终资格检查及 HTTP 请求期间持有 SQLite 写锁，请求超时配置为 15 秒，用于串行化退订、试读计数与投递。当前实现面向早期规模，大规模发送需要重新评估锁持有时间与吞吐。

已实现 T-7、T-3、T-1、到期、宽限结束及试读结束引导，每个续费周期独立去重。退订同时使旧确认链接失效，恢复须重新申请并确认，保留已用试读期数。网页提供通用版排序选项。

## 测试与交付边界

```powershell
python -m unittest discover -s tests -v
python -m compileall -q subscription web tests fetchers/fetch_category_news.py
node --check web/static/app.js
git diff --check
```

自动化测试使用临时 SQLite、本地 HTTP 邮件替身及临时 RSA 密钥，覆盖真实 CLI/API、签名验证、周付金额与期限、交易幂等、并发续费、快照、重试、租约恢复、试读与退订、全部主题、北京时间早晚窗口及事务迁移回滚。

浏览器验收覆盖桌面 1440 像素、手机 390 像素、窄屏 320 像素，以及申请、显式确认、管理、偏好、通用版和退订。首页新闻卡片明确标记为结构预览。真实 AI 采集质量、支付宝沙箱与生产收款、Resend 实际收件箱送达和公网部署需要相应账号与基础设施后继续验收。

本地测试结果与执行记录见 `docs/implementation.md`。共享开发规则见仓库根目录 `AGENTS.md`。

## 部署与运维文档

- 三个常驻进程的守护、健康检查、升级、数据与日志保存规范：`docs/deployment.md`。
- SPF、DKIM、DMARC 配置与检查：`docs/email-domain-setup.md`。
- 运维命令：`backup --to 目录 [--keep-days 30]` 备份并删除超期备份，`prune [--days 30]` 清除旧邮件正文并合并 WAL，`check` 健康检查（有错误时退出码为 1），`check-dns [域名]` 检查发信域名记录。

## 个人主页与登录

- `/manage` 是读者的个人主页，显示订阅状态与下一封发送时间、所关注内容、推送板块编辑、续费和退订。`/login` 通过邮箱获取登录链接，无需密码。
- 登录链接来自邮件。每封简报、确认邮件和续费提醒中的“管理”链接同样可以进入。登录状态保存在读者自己的浏览器中，退出登录会清除。
- `POST /api/login` 对任何邮箱返回相同提示。只有已确认且仍订阅的账户会收到邮件，链接一小时内有效。该邮件走同一个 outbox，需要 worker 运行。
- `GET /api/feed` 读取已冻结的快照。试读、付费或宽限期内的读者可看近 14 期，其余读者只能看最新一期。
- 邮件中所选主题全部展开并排在最前，其余放入“其他值得一扫”。未选择主题时使用通用版三条必知。
- worker 先处理确认、登录和续费类邮件，再处理批量简报。

## 用户数据存储与数据库搭建

### 存在哪里

用户注册后，数据写入服务器上的一个 SQLite 文件，路径由 `BRIEF_DB_PATH` 指定，本地默认 `var/brief.db`。同目录会出现两个运行时文件：`brief.db-wal` 与 `brief.db-shm`（WAL 日志，不要单独删除）。令牌签名密钥来自 `BRIEF_TOKEN_SECRET`，未设置时保存为 `brief.db.key`。数据库、密钥、`.env` 和 `backups/` 都被 `.gitignore` 排除，不会进入 Git。

网页、调度器和 worker 三个进程连接同一个文件，不存在单独的“数据库服务”。

### 存了什么

| 表 | 内容 | 个人信息 |
| --- | --- | --- |
| `subscribers` | 邮箱、状态、所选主题、剩余试读、确认与退订时间、令牌随机数 | 邮箱、偏好 |
| `orders` | 订单号、套餐、金额、支付宝交易号、收款链接 | 交易号 |
| `subscriptions` | 到期时间，只能由已付款订单推导 | 无 |
| `daily_issue` | 每期冻结的内容快照，所有人共用 | 无 |
| `delivery_log` | 每封邮件的收件人、完整正文、状态、重试次数、服务商邮件 ID | 邮箱、阅读内容 |
| `renewal_reminders` | 每个续费周期已发的提醒 | 无 |
| `request_limits` | 限流计数，键里是邮箱或 IP 的 SHA-256 哈希 | 哈希值 |

没有保存的内容：**密码**（登录靠邮件里的签名链接，系统里没有密码字段）、银行卡或支付宝账号（只保存支付宝返回的交易号）。读者的登录令牌由服务器用密钥现算现验，服务器不存令牌本身，浏览器把它保存在自己的 localStorage 里。

### 怎么搭建

SQLite 随 Python 自带，不需要安装数据库软件。

1. 选一块会保留数据的磁盘，建立目录并收紧权限，例如 `/var/lib/brief`（Linux 上 `chmod 700`）。
2. 配置环境变量，写入服务器上的 `.env` 或进程管理器：
   - `BRIEF_DB_PATH=/var/lib/brief/brief.db`
   - `BRIEF_TOKEN_SECRET=` 一个至少 32 字符的随机值，可用 `python -c "import secrets; print(secrets.token_hex(32))"` 生成，生成后单独备份。
3. 初始化：`python -m subscription.cli init`。建表与版本升级是自动的，在一个事务里完成，已有数据保留。网页、worker、调度器启动时也会自动执行。
4. 启动三个进程，确认都读同一个 `BRIEF_DB_PATH`。
5. 用 `python -m subscription.cli status` 查看发送队列状态，或用 `sqlite3` 直接查询，例如 `sqlite3 brief.db "select status, count(*) from subscribers group by status"`。

必须遵守的限制：

- 三个进程要在同一台机器上，数据库放本机磁盘。不要放在网络共享盘上，也不要部署到磁盘会重置的环境，例如无状态的函数计算或免费套餐的临时磁盘，否则重启后用户全部丢失。
- worker 在调用邮件服务商期间持有写锁，发送吞吐与 API 响应时间需按真实批量压测后确认。迁移 PostgreSQL 时，`subscription/store.py`、`subscription/delivery.py` 和 `web/app.py` 的 SQLite 访问均需调整。

### 备份与恢复

```bash
python -m subscription.cli backup --to /path/to/backups
```

该命令使用 SQLite 在线备份，进程运行期间可执行。先写临时副本并验证完整性，再发布带时间戳的 `.db` 和文件密钥副本。成功后默认删除 30 天前的正式备份及崩溃残留临时文件，`--keep-days 0` 可关闭轮换。备份文件含用户邮箱，目录权限 700、文件权限 600，需每日执行并加密复制到独立存储。

恢复前停止 API、worker、scheduler，以及 maintenance/check 服务和定时器，确保全部数据库连接已关闭。Compose 可先停止整套服务。保留当前数据库的一份在线备份，并将旧数据库及其 WAL、SHM 文件一起移到独立故障留存目录，再将已验证的备份放到 `BRIEF_DB_PATH`。恢复对应 `.db.key` 或原来的 `BRIEF_TOKEN_SECRET`，核对数据目录属主和权限后启动服务。密钥不一致会使已发出的管理与退订链接失效，已删除账号须按删除记录重新处理。

恢复验收至少核对用户数、付费订单、到期时间、试读余额、退订状态、冻结快照和 delivery_log 幂等记录，并验证原邮件管理链接。重试已有发送任务前核对 Resend 记录，避免恢复到服务商已经接受邮件之前的旧状态后重复发送。重启维护和检查任务，执行 `check --ping` 并确认外部心跳恢复。

### 删除账号

读者在个人主页底部点击“删除账号”，输入自己的邮箱确认后，数据立即清除。运营者收到邮件形式的删除请求时，用 `python -m subscription.cli delete-account 邮箱地址`，效果相同。

- **删除**：邮箱、所选主题、订阅状态与到期时间、邮件发送记录（含正文）、续费提醒记录。旧的管理链接和退订链接随之失效。
- **保留**：付款记录（订单号、金额、支付宝交易号）。订单与读者的关联被置空，只用于对账。另保留一条用服务器密钥对邮箱做 HMAC 得到的标记，无法还原为邮箱，只用来防止“删除再注册”重复领取免费试读，以及不让已被屏蔽的地址通过删除解除屏蔽。
- **限制**：30 分钟内有未支付订单时拒绝删除，避免支付宝收款码仍有效时出现付了款却无法匹配账号的情况。删除后才到达的付款，会记为 `unmatched` 留待人工处理，不会延长任何订阅。
- **未用完的订阅天数不会自动退款**，页面已提示。退款目前需要在支付宝商户后台人工处理。
- **备份**：已生成的备份文件里仍含有被删除的数据。建议备份只保留固定天数（例如 30 天），并在隐私政策里如实说明。
- 更换 `BRIEF_TOKEN_SECRET` 会使保留的标记失效，防重复试读的效果随之消失。

### 已知缺口

- `prune --days 30` 清除旧的成功／跳过任务正文，保留防重复发送的状态行。失败和待核对任务保留内容，需要人工处置。
- 删除账号凭登录链接加输入邮箱确认，没有再发邮件二次确认。登录链接泄露给他人时，对方可以删除账号。

## 隐私政策页

`/privacy` 由 `web/static/privacy.html` 提供，订阅页的同意文字和页脚都链接到它。联系邮箱和运营者名称不写在页面里，而是来自 `CONTACT_EMAIL` 与 `OPERATOR_NAME`。未配置时页面显示“运营者尚未配置联系邮箱”，公开上线前必须配置。无效的邮箱会被丢弃，不会生成链接。

页面内容与系统实际行为一一对应：收集的字段、不使用 Cookie 与第三方脚本、Resend 与支付宝的角色、删除后保留什么、只退订时保留什么。以后改动数据字段、服务商或保留规则时，同步更新该页面和“更新日期”。

上线前由运营者确认的事项：

1. **备份保留期。** `backup` 成功后默认轮换 30 天前的本机备份，定时任务必须持续运行。异地副本需单独配置相同生命周期与加密。
2. **境外传输。** 页面写明 Resend 的服务器可能在境外。请按实际使用的服务商和地区核对这句话。
3. **法律审核。** 本页是按系统实际行为起草的说明，不是法律意见。面向中国大陆用户公开运营前，建议由熟悉个人信息保护法的人审阅，并一并准备服务条款。

## 服务条款页

`/terms` 由 `web/static/terms.html` 提供，订阅页的同意文字和所有页脚都链接到它，联系方式与隐私政策页共用 `CONTACT_EMAIL`、`OPERATOR_NAME`。内容与系统实际规则一致：每日两封、试读 3 封按成功提交计数、四档价格与天数、手动续费不自动扣款、3 天宽限期、提醒邮件节奏、个人主页回看 14 期。自动化测试把页面上的价格、天数、宽限期与代码里的 `PLANS`、`GRACE_DAYS` 对照，规则改了而页面没改会导致测试失败。

以下内容是运营决策，不是系统事实，已按保守默认值起草，上线前请确认或修改：

1. **退款规则。** 现稿为：已开通的订阅一般不退款；重复付款、付款后因我方原因未开通、因我方原因无法服务时退款；我方停止服务时按未使用天数退款；读者自行删除账号不自动退款。退款目前靠支付宝商户后台人工处理。
2. **责任限制。** 现稿把直接损失的赔偿限于读者已付费用，并声明法律不允许排除的责任不在此限。
3. **争议管辖。** 现稿为协商不成向运营者所在地有管辖权的法院起诉，未指定具体法院。
4. **条款变更通知。** 现稿承诺重大变化提前通知。

条款变更时同步更新页面日期。与隐私政策一样，建议在公开运营前请律师审阅。

## 打赏与大哥榜

订阅免费，读者通过 `/support` 页的个人收款码自愿打赏。个人收款码没有回调，网站无法自动识别打赏，大哥榜靠人工对账录入。

**上传收款码**（裁掉真实姓名和手机号，只留二维码）：

```bash
scp alipay.png wechat.png root@服务器:/tmp/
ssh root@服务器 'cd /opt/brief/app && docker compose exec -T api mkdir -p /data/tip-codes && docker compose cp /tmp/alipay.png api:/data/tip-codes/alipay.png && docker compose cp /tmp/wechat.png api:/data/tip-codes/wechat.png'
```

图片在数据卷上，重新部署不会丢失。缺少某张图时，打赏页自动隐藏那一格；两张都没有时显示“收款码即将上线”。

**录入打赏**：对照支付宝或微信账单，把备注里的昵称和金额录入。没有备注的也可以录入为匿名，只用于对账，不上榜。

```bash
docker compose exec -T api python -m subscription.cli tip add --name 老王 --amount 6.66 --channel wechat --date 2026-11-17
docker compose exec -T api python -m subscription.cli tip list
docker compose exec -T api python -m subscription.cli tip remove --id 3
docker compose exec -T api python -m subscription.cli tip remove --name 老王
```

金额单位为元，最多两位小数；`--channel` 取 `alipay`、`wechat` 或 `other`，默认 `alipay`；`--date` 默认北京时间今天。看起来像真实姓名、手机号或不宜公开的备注，不要原样录入，可改为匿名。读者要求撤榜时按昵称删除全部记录。误付、重复付款和未成年人未经同意的打赏，在 30 天内申请可原路退回，退回后删除对应记录。

`CONTACT_EMAIL` 需要配置，打赏页、隐私政策和服务条款都靠它告诉读者如何撤榜和申请退回。

## 暂停每日简报

- 开关是数据库旁的 `PAUSED` 文件（线上为数据卷内 `/data/PAUSED`，可用 `BRIEF_PAUSE_FILE` 改路径）。文件存在即暂停，删除即恢复，无需重启。
- 暂停时 scheduler 不生成、不入队任何一期，部署时短暂启动的 scheduler 也不会发出简报。自检不再报告缺少当期快照，邮件队列与备份检查照常。
- 网站所有页面顶部显示暂停公告，首页订阅表单和“免费订阅”入口隐藏，`/api/subscribe` 返回 503 且不写入数据。往期、洞察、确认、登录、偏好、退订和删除账号照常可用。
- 线上用 `/opt/brief/brief-sending.sh off|on` 切换，脚本同时维护该文件和 scheduler 的启停。
