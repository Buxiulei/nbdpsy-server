# nbdpsy-api 上线 Checklist

配合 `README.md` 的部署叙述使用。本文件是**可勾选的操作清单 + 首跑验证 + 红线**。逐项打钩再上线。

## 0. 前置环境

- [ ] 机器有 **Xvfb**（`which Xvfb`；发布/检测用 Camoufox 走 `:99` 虚拟屏）。
- [ ] Python 3.11+；建好项目 venv：`python3 -m venv .venv && .venv/bin/pip install -U pip`。
- [ ] `.venv/bin/pip install -r requirements.txt`（含 `camoufox==0.4.11`；视频能力另含 `dashscope`/`yt-dlp`/`numpy`/`pydub`）。
- [ ] **拉 Camoufox 浏览器体**：`.venv/bin/python -m camoufox fetch`（首次必须，单测不需要但真发布需要）。
- [ ] 如需处理视频，用 `which ffmpeg ffprobe` 确认系统已安装这两个工具。下载转码、配音拼轨、烧字幕和成片编码都会用到。
- [ ] **视频 still_image 渲染复用宿主 Playwright chromium**（`playwright==1.60.0` 已在 requirements）：首次 `.venv/bin/python -m playwright install chromium`（remake 的标题/文字卡截图用；不开 remake 可不装）。
- [ ] 反向代理已就绪，能把 `PUBLIC_BASE_URL` 代到本机 `API_PORT`。

## 1. 配置 `.env`（照 `.env.example` 全部字段，现 53 项）

- [ ] **`SECRET_KEY`** 设为**非默认**的高熵值。**这是硬闸**：`DEBUG=False` 且 `SECRET_KEY` 仍是默认值 `change-me-...` 时进程启动即 fail-fast 退出（防止用源码公开的 key 加密全量 cookie）。**一旦设定不可再改**——换 key 会让存量 cookie 全部解不出且静默返空。
- [ ] **`ROOT_ADMIN_APIKEY`** 设好（引导管理员的 apikey）。留空则启动时随机生成并在日志打印一次——生产建议显式设，别漏看日志。
- [ ] **`PUBLIC_BASE_URL`** = 对外访问地址（插件下载 URL、`GET /api/extension` 都用它）。
- [ ] `DATABASE_URL`（默认 SQLite `./data/nbdpsy.db`）、`DATA_DIR`、`UPLOAD_DIR`、`API_HOST/API_PORT`、`XVFB_DISPLAY=:99`。
- [ ] `PUBLISH_CONCURRENCY`（默认 2）、`PUBLISH_RETRY_SCHEDULE`（120,600,1800）、`PUBLISH_JOB_TIMEOUT`（600s）。
- [ ] `COOKIE_CHECK_INTERVAL`：默认 `0`=关闭周期巡检（按需 on-demand `POST /api/accounts/{id}/cookie-checks`）；设正整数秒才起后台巡检。**新号转正不依赖它**——见下条。
- [ ] `ONBOARDING_CHECK_INTERVAL`（默认 300 秒，0=关）/ `ONBOARDING_CHECK_RETRY_HOURS`（默认 1 小时）：新号接入调度，给「有 cookie 但仍 `cookie_status='unknown'`」的号自动排**一次**检测，转 valid 后引导链（历史笔记入台账 + newcomer 补量）接管。**关掉它，新号就只能靠人工 POST 一次 cookie-checks 才转得正**。
- [ ] `DEBUG=False`（生产）。

## 2. 起服务

- [ ] 选择一种启动方式。标准部署按[双单元部署手册](deployment.md)第 2 节安装并启动 `nbdpsy-api` 和 `nbdpsy-worker`，无需再执行 `scripts/run.sh`。
- [ ] 仅在本地或单进程 `all` 模式下使用 `bash scripts/run.sh`。它依次启动 Xvfb、运行 `alembic upgrade head`、打包 `DATA_DIR/extension.zip` 并启动 uvicorn。也可单独执行 `bash scripts/xvfb.sh start` 或 `bash scripts/xvfb.sh status`。
- [ ] 探活：`curl -s $PUBLIC_BASE_URL/healthz` 返回 `{"ok":true}`。
- [ ] 用 `.venv/bin/alembic heads` 确认当前版本只有一个迁移 head。

## 2b. 视频调度

视频搬运、再制作和修订任务由 `VideoScheduler` 消费。同一数据库只运行一个视频调度器。
两种模式都将视频处理与 API 进程隔离，单独重启 API 不会中断视频处理。

| 部署模式 | 视频调度入口 | 查看日志 |
|---|---|---|
| 标准双单元 | `nbdpsy-worker` 已包含调度器，勿另启独立视频单元 | `journalctl -u nbdpsy-worker -f` |
| 单进程 `all` | 需要视频能力时另启 `nbdpsy-video-worker`，否则视频任务将停在 `queued` | `journalctl -u nbdpsy-video-worker -f` |

- [ ] 在启动调度器前确认 API 侧已执行 `alembic upgrade head`，建好 `video_jobs` 和 `psych_glossary`。API 和调度器应使用相同的 `DATABASE_URL`、`DATA_DIR` 和相关凭据。
- [ ] **系统依赖**：`ffmpeg`/`ffprobe` 已装（§0）；`dashscope`/`yt-dlp`/`numpy`/`pydub` 已随
  `requirements.txt` 装入 venv。remake 的 still_image 截图另需 Playwright chromium（§0）。
- [ ] **仅在 `all` 模式需要视频时**，确认 `nbdpsy-worker` 已停用，将 `deploy/systemd/nbdpsy-video-worker.service` 拷到
  `/etc/systemd/system/`，执行 `systemctl daemon-reload` 和 `systemctl enable --now nbdpsy-video-worker`。
  该单元运行 `.venv/bin/python -m app.video.worker`，独立视频进程用无头 Chromium 截图。
- [ ] **AI 凭据齐**：`.env` 里 `DASHSCOPE_API_KEY`（ASR/翻译/LLM/VL 四能力共用）与
  `DOUBAO_TTS_APPID`/`DOUBAO_TTS_TOKEN`（配音）已填；缺则对应阶段 job 落 failed（error 可见）。
- [ ] 按上表查看对应单元日志。用 `GET /api/video/jobs/{job_id}` 查看已有任务是否从 `queued` 转入 `running` 或完成。
  需要新建搬运测试时，用 `POST /api/video/jobs` 提交 YouTube 链接。产物在 `DATA_DIR/uploads/video/{id}-{hmac}/out/`，经 `/uploads/video/…` 直链。
- [ ] **并发**：`VIDEO_WORKER_CONCURRENCY` 默认 1（单机 CPU 编码 1 足够，排队语义与源一致）；
  阶段内心跳 300s（`VIDEO_HEARTBEAT_INTERVAL`）、僵死判定 900s（`VIDEO_STALE_TIMEOUT`）超阈从
  首个未完成阶段续跑。改配置后按[部署手册](deployment.md)第 3 节检查在途任务并重启对应单元。
  `scripts/check_no_inflight.sh` 只检查发布和浏览器任务，视频任务和即梦片段需另查。

## 3. 首跑验证（**本 build 未对真 XHS 账号跑过，务必走一遍**）

- [ ] **远程 agent 连通**：用某 operator 的 apikey（`Authorization: Bearer <key>`）探 manifest:
  `curl -s -o /dev/null -w "%{http_code}" -H "Authorization: Bearer $KEY" $PUBLIC_BASE_URL/api/manifest`
  期望 `200`,响应体 `endpoints` 应有 36 条(含 6 个 `/api/video/*`);`GET /healthz`/`GET /api/whoami` 通。
- [ ] **建 operator + 授权**：admin apikey 调 `POST /api/operators`（记下一次性明文 apikey）→ `POST /api/operators/{id}/grants`。
- [ ] **装插件登录**：`GET /api/extension` → 下载 → chrome://extensions 开发者模式加载已解压目录 → 填 `serverUrl`(=PUBLIC_BASE_URL) 与 operator apikey → **勾选"在无痕模式下启用"**（MV3 限制，manifest 声明不了）→ 隐身窗口人工完成登录+验证 → cookie 自动推回。
- [ ] **验 cookie**：`POST /api/accounts/{id}/cookie-checks` **异步**——立即返 `check_id`，随后用 `GET /api/cookie-checks/{check_id}` 轮询到终态 `valid`/`invalid`/`captcha`/`error`。`valid` 附回填资料；`error` 是浏览器启动失败等基础设施故障（**不写回、保留原状态**，不等于 cookie 真失效——首跑盯一下）。
- [ ] **试发一条**：`POST /api/publish-jobs` → 轮询 `GET /api/publish-jobs/{job_id}` 到 `published`。**盯发布确认**：成功页只停 ~3s，代码已做"确认即立即收口"防重复发帖——首跑确认不出现重复发帖。
- [ ] **权限隔离**：换一个无该号 access 的 operator，确认 `POST /api/publish-jobs`/`GET /api/accounts/{id}/cookies` 对该号抛 403。

## 4. 运维红线 / 已知边界

- [ ] **同账号禁并发发布**（Camoufox/Firefox 单写锁）——队列已做 per-account 互斥，别绕过直接并发同号。
- [ ] **发布走服务器 IP**：账号在服务器 IP + 固定指纹上被操作；对新 IP 敏感的号首登可能触发验证（插件在住宅浏览器登录，操作在服务端，IP 不一致是既有现实）。
- [ ] **改代码/prompt 后必须重启** uvicorn（进程启动时加载模块）。
- [ ] **改 `.env`/config 后必须重启**（pydantic 启动锁定字段）。
- [ ] **Camoufox profile 锁**：崩溃残留 `lock`/`.parentlock` 会让下次启动死等——`profile_guard` 已在每次启动前清锁 + 杀孤儿（argv 精确匹配，不误杀兄弟号）。
- [ ] **备份**：`SECRET_KEY` 与 `DATABASE_URL` 指向的库一起备份（cookie 加密绑定 SECRET_KEY）。
- [ ] **不做的事**：本服务**不含**任何"去 AI 水印 / 洗图 / 绕过 AI 检测"能力，图片字节原样上传。这是设计红线，勿自行加装。

## 5. 回滚

- [ ] 保留上一个可用 commit tag；回滚 = `git checkout <tag>` + `alembic downgrade`（如涉及迁移）+ 重启。SQLite 库文件单独快照。
