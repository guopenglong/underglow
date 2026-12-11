# underglow-relay

把小米「底盘灯」（`xiaomi.carlight`）搬到局域网里自己控制：iPhone 用**快捷指令**发一条 HTTP 就能开关灯、换灯效，也可以在手机网页上调色。

不需要 root、不需要抓包、不需要改车机，登录一次小米账号即可长期使用。

```bash
docker pull guopl66/underglow-xiaomi:latest
```

---

## 能力清单

- **4 种灯效**：常亮 / 呼吸慢 / 呼吸快 / 跑马灯
- **HS 调色盘**：色相 = 角度，饱和度 = 半径，外加独立明度滑条
- **11 个预设色**：与原 App 完全一致
- **亮度** 0–100
- **夜间自动**：按经纬度算日落，白天不亮灯
- **保活**：定期「先关后开」，让车上的模块不休眠（默认关闭）
- **超速关灯**：车速超过阈值自动关灯，回落并稳定数秒后恢复
- **扫码登录**：米家 App 扫一扫，登录态落盘，重启容器不用重扫

---

## 架构

```
iPhone 快捷指令 ──HTTP──▶ 本服务（Docker） ──RC4+签名──▶ api.io.mi.com ──▶ 底盘灯
                              │
                              └── 保存 serviceToken / did / 亮度 / 颜色 / 灯效
```

本服务只做两件事：把简单的 HTTP 请求翻译成米家云端的加密 MIoT 调用；把登录态和用户偏好持久化到 `./data`。

跑马灯是个例外：它由**服务端**每秒下发一次颜色，所以容器必须常开。

---

## 目录结构

```
underglow-relay/
├── app.py               # Flask：网页 + 快捷指令 API + 灯效/跑马灯 + 日落/保活/超速
├── miot.py              # 小米登录 / RC4 / 签名 / MIoT 属性读写
├── templates/index.html # 手机网页控制台（扫码、灯效、色轮、明度、预设）
├── Dockerfile
├── docker-compose.yml
├── requirements.txt
├── .env.example
├── .dockerignore
├── .gitignore
├── .gitattributes
└── data/                # 运行时生成：session.json / settings.json
```

---

## 快速开始

**前提**：一台常开的机器（Mac / NAS / 树莓派 / 软路由），装好 Docker。

### 方式一：直接用现成镜像（推荐）

镜像已发布到 Docker Hub：**`guopl66/underglow-xiaomi`**

```bash
docker run -d --name underglow-relay \
  -p 8787:8787 \
  -e RELAY_TOKEN=改成你自己的口令 \
  -e LAT=39.9042 \
  -e LON=116.4074 \
  -v "$PWD/data:/data" \
  --restart unless-stopped \
  guopl66/underglow-xiaomi:latest
```

或者写成 `docker-compose.yml`：

```yaml
services:
  underglow-relay:
    image: guopl66/underglow-xiaomi:latest
    container_name: underglow-relay
    restart: unless-stopped
    ports:
      - "8787:8787"
    environment:
      TZ: Asia/Shanghai
      RELAY_TOKEN: ${RELAY_TOKEN:-}
      LAT: ${LAT:-39.9042}
      LON: ${LON:-116.4074}
      DATA_DIR: /data
    volumes:
      - ./data:/data
```

然后 `docker compose up -d`（用现成镜像时**不要**加 `--build`）。

- **架构限制**：目前只提供 `linux/amd64`。群晖 / 树莓派等 arm64 设备会报 `exec format error`，请改用方式二在本机构建，或用 `buildx` 自行出双架构镜像。
- **升级**：`docker pull guopl66/underglow-xiaomi:latest` → `docker compose up -d`，`data/` 里的登录态会保留。
- **`RELAY_TOKEN` 必须自己传**。镜像内默认为空，而代码里 `RELAY_TOKEN` 为空等于**不鉴权**。

### 方式二：从源码构建

```bash
cd underglow-relay
cp .env.example .env
# 编辑 .env，至少改 RELAY_TOKEN，顺手把 LAT / LON 改成你所在城市
docker compose up -d --build      # 新版 Docker Desktop
# 或：docker-compose up -d --build   # 旧版 compose
docker compose logs -f
```

> **从旧版升级**：重新 `up -d --build` 即可，`data/` 里的登录态和设置会保留。

### 两种方式都要做的

打开 `http://<这台机器的局域网 IP>:8787/?token=你的RELAY_TOKEN`：

- **Mac 查 IP**：`ipconfig getifaddr en0`
- **群晖 / NAS / 树莓派**：路由器后台看，或 `hostname -I`

服务自带健康检查（每 30 秒打一次 `/healthz`），`docker compose ps` 显示 `healthy` 即正常。

---

## 首次登录

1. 网页点「扫码登录」，会显示一张小米登录码（有效期约 5 分钟）。
2. 打开**米家 App** → 右上角「扫一扫」→ 确认登录。
3. 登录成功后自动拉设备列表，并选中型号以 `xiaomi.carlight` 开头的底盘灯。
4. 如果自动没选中（多台设备、或型号不在预期内），手动选：

```bash
# 看这台账号下都有什么设备
curl "http://IP:8787/api/devices?token=TOKEN"

# 手动指定 did
curl -X POST "http://IP:8787/api/device?token=TOKEN" \
     -H 'Content-Type: application/json' \
     -d '{"did":"123456789","name":"我的底盘灯","model":"xiaomi.carlight.v1"}'
```

登录态保存在 `data/session.json`，容器重启不用重新扫码。

**换账号**：网页「退出账号」或 `POST /api/logout`，然后重新扫码。

---

## 网页控制台

打开 `http://IP:8787/?token=TOKEN`，从上到下依次是：

| 区块 | 作用 |
|---|---|
| 电源 | 大圆按钮，点一下开关灯；旁边显示设备名、did、亮/灭、当前灯效、白天/夜间 |
| 灯效 | 4 个分段按钮，点一下立即生效（会开灯） |
| 亮度 | 滑条，松手即下发；灯灭时只保存不点亮 |
| 调色盘 | 色轮拖拽选色相/饱和度，明度滑条，点「保存并应用」下发 |
| 预设色 | 11 个圆点，点一下即应用（会开灯） |
| 自动化与设备 | 保活、超速关灯、超速阈值、did、重新识别设备、退出账号 |
| 运行日志 | 最近 20 条操作记录，排查问题先看这里 |

页面每 15 秒自动刷新一次状态；色轮正在拖动时不会被自动刷新覆盖。

---

## 灯效与调色盘

4 个灯效对应设备属性：

| 灯效 | effect | `2/6` 灯效开关 | `2/7` 快/慢 |
|---|---|---|---|
| 常亮 | 0 | false | 0 |
| 呼吸慢 | 4 | true | 0 |
| 呼吸快 | 5 | true | 1 |
| 跑马灯 | 3 | true | 1 |

- **呼吸慢 / 呼吸快**是设备原生灯效，只下发一次参数，之后由固件自己跑。
- **跑马灯** = 设备原生「呼吸快」+ 服务端每秒把色相 +60°（6 个主色循环）后只下发颜色 `2/4`。
  所以跑马灯**依赖本服务持续运行**；服务停了，灯会停在最后一个颜色继续呼吸，不会报错。
- **调色盘**是 HS 色轮（色相 = 角度、饱和度 = 半径）+ 明度滑条，取色后点「保存并应用」。
  如果当前是跑马灯，应用自定义颜色会自动切回常亮（和原 App 行为一致）。
- **11 个预设色**与原 App 完全一致，点一下即应用（会开灯）。

---


## iPhone 快捷指令

> iOS 的「蓝牙」自动化**只有「连接时」触发，没有「断开时」**（Apple 官方文档）。
> 所以：**上车开灯用蓝牙触发，下车关灯用家里 Wi-Fi / NFC / 定时。**

### 1）上车自动开灯（仅夜间）

快捷指令 → 自动化 → `+` → **蓝牙** → 选择车机 → 立即运行 → 添加操作「获取 URL 内容」：

```
http://192.168.1.10:8787/on?night=1&token=你的TOKEN
```

方法 `GET`。`night=1` 表示服务端按日落判断，白天不会亮。

### 2）下车自动关灯（连上家里 Wi-Fi）

自动化 → **无线局域网** → 选家里 Wi-Fi → 「获取 URL 内容」：

```
http://192.168.1.10:8787/off?token=你的TOKEN
```

也可以用 **NFC** 标签（车库出口贴一张）或**定时**（每天 23:30）。

### 3）Siri 手动开关

新建快捷指令「打开底盘灯」→「获取 URL 内容」`/on?token=...` → 添加到 Siri。
再说「关闭底盘灯」对应 `/off`。两个快捷指令都可以加到主屏小组件。

### 4）用快捷指令切灯效

```
http://IP:8787/effect/steady?token=TOKEN        # 常亮
http://IP:8787/effect/breath-slow?token=TOKEN   # 呼吸慢
http://IP:8787/effect/breath-fast?token=TOKEN   # 呼吸快
http://IP:8787/effect/marquee?token=TOKEN       # 跑马灯
```

可以一个场景配「夜间上车 → 跑马灯」，另一个配「白天上车 → 常亮」。

### 5）让快捷指令自己判断成功/失败

给 URL 加 `&fmt=text`，接口只回纯文本 `OK` 或 `FAIL: 原因`，方便「如果」分支：

```
http://IP:8787/on?token=TOKEN&fmt=text
```

### 6）可选：保活

原 App 的「每 160 秒先关后开」会明显增加云端请求，默认关闭。需要时：

```
http://IP:8787/keepalive/1?token=TOKEN
```

### 注意事项

- 快捷指令里**不要写 `localhost`**，手机上的 `localhost` 是手机自己。
- 首次调用时 iOS 可能弹「允许访问本地网络」，要允许；否则一直超时。
- 手机和服务器必须在同一个 Wi-Fi，且路由器没开 AP 隔离。

---

### 预设色顺序（与原 App 一致）

| # | 名称 | Hex |
|---|---|---|
| 0 | 晶莹白雪 | `FFFFFF` |
| 1 | 极光幻黄 | `E6C8B2` |
| 2 | 温暖香橙 | `EBAE55` |
| 3 | 璀璨洋红 | `E5908E` |
| 4 | 沙粉流金 | `FDC0A1` |
| 5 | 冷杉丛林 | `29D7A1` |
| 6 | 清澈海蓝 | `0AF5E0` |
| 7 | 卡布里蓝 | `2CD9FF` |
| 8 | 静谧星蓝 | `4A79FF` |
| 9 | 迷幻紫雾 | `8F6BFF` |
| 10 | 日出丹霞 | `F20000` |

---
## 配置项

见 `.env.example`。常用：

| 变量 | 默认 | 说明 |
|---|---|---|
| `RELAY_TOKEN` | 空 | 接口口令，**强烈建议设置**；为空则不做鉴权 |
| `LAT` / `LON` | 北京 `39.9042` / `116.4074` | 日落判断坐标，改成你所在城市 |
| `UTC_OFFSET` | `8` | 时区偏移（小时） |
| `DEFAULT_BRIGHTNESS` | `60` | 默认亮度 |
| `DEFAULT_COLOR` | `16777215` | 默认白色（0xFFFFFF） |
| `KEEPALIVE` | `0` | 是否默认开启保活 |
| `NIGHT_START` / `NIGHT_END` | 空 | 用固定时段替代日落，如 `18:30` / `06:30`；两个都填才生效 |
| `DATA_DIR` | `./data`（容器内 `/data`） | 登录态与设置的落盘目录 |
| `MI_UID` / `MI_SSECURITY` / `MI_SERVICE_TOKEN` / `MI_DEVICE_ID` / `MI_DID` | 空 | 预置登录态，跳过扫码 |

运行时偏好（亮度、颜色、灯效、保活、超速阈值）存在 `data/settings.json`，改 `.env` 不会覆盖已有设置。

---

## 本地开发（不走 Docker）

```bash
pip install -r requirements.txt
export RELAY_TOKEN=devtoken          # Windows: set RELAY_TOKEN=devtoken
python app.py                        # 监听 0.0.0.0:8787（可用 PORT 改）
```

`app.py` 直接跑的是 Flask 开发服务器，够调试用。生产环境走 `Dockerfile` 里的 gunicorn（1 worker + 8 threads，因为跑马灯和保活是进程内线程，**不要开多 worker**）。

> gunicorn 不支持 Windows，本机调试请用 `python app.py`。

---

## 自己构建镜像 / 发布到 Docker Hub

```bash
# 构建
docker build -t guopl66/underglow-xiaomi:1.0.1 .

# 同步 latest 标签
docker tag guopl66/underglow-xiaomi:1.0.1 guopl66/underglow-xiaomi:latest

# 登录（密码栏粘贴 Access Token，需要 Read & Write 权限）
docker login -u guopl66

# 推送
docker push guopl66/underglow-xiaomi:1.0.1
docker push guopl66/underglow-xiaomi:latest
```

> **镜像名必须带账号名。** `docker push underglow-xiaomi` 会被补全成
> `docker.io/library/underglow-xiaomi`，而 `library/` 是官方镜像保留命名空间，
> 必然返回 `denied: requested access to the resource is denied`。
> Docker Desktop 的 Push 按钮同理——它推的是本地 tag 原名。

双架构（NAS / 树莓派）：

```bash
docker buildx build --platform linux/amd64,linux/arm64 \
  -t guopl66/underglow-xiaomi:latest --push .
```

> 双架构构建需要能拉到两种架构的基础镜像。国内网络下先把 `Dockerfile` 第一行
> 换成镜像加速地址，推完再改回来。

**推之前确认没带凭据**：

```bash
docker run --rm --entrypoint sh guopl66/underglow-xiaomi:latest -c \
  'ls /data; grep -rEl "RELAY_TOKEN=[^\"]|MI_SSECURITY=[^\"]" /app; echo 扫描结束'
```

`data/` 是 bind mount，登录态写在宿主磁盘，不进镜像；`.dockerignore` 已排除
`data/`、`.env`、`.workbuddy-ai/`。唯一会破坏这个隔离的操作是 `docker commit`
一个跑过的容器——不要那么做。

---

## 常见问题

**401 unauthorized**
URL 里的 `token` 和 `.env` 的 `RELAY_TOKEN` 不一致。注意改完 `.env` 要 `docker compose up -d` 重建容器才生效。

**二维码 5 分钟后失效**
重新点「扫码登录」。登录码由小米服务端下发，超时时间约 300 秒。

**登录后提示「没找到底盘灯」**
设备不在该小米账号下，或型号不是 `xiaomi.carlight`。用 `/api/devices` 看实际列表后手动选 did。

**云端无响应 / 设备离线**
车上的模块休眠或离线，和原 App 一样要求设备在线。可以开保活让它保持唤醒（代价是云端请求变多）。

**灯效没反应 / 老固件**
服务会先按新版参数（含 `2/6`、`2/7`）下发，失败后自动退回旧参数重试一次，日志里会出现「灯效参数下发失败，尝试兼容模式」。

**跑马灯不动**
跑马灯靠服务端每秒下发颜色。确认容器没被暂停、日志里没有「跑马灯下发失败」；`/api/state` 里 `marquee` 应为 `true`。

**超速关灯不动作**
服务本身读不到 GPS，需要客户端持续调用 `/speed/<km/h>`。另外 iOS 网页定位在局域网 HTTP 下会被系统限制（需要 HTTPS 安全上下文），别指望网页直接拿到车速。

**Mac 睡眠后快捷指令失败**
Docker Desktop 会随睡眠暂停。要么在「电池 / 节能」里禁止睡眠，要么把服务放到 NAS / 树莓派 / 软路由上（更稳）。

**手机连不上**
确认 iPhone 和服务器在同一 Wi-Fi、路由器没开 AP 隔离、Mac 防火墙放行 8787；快捷指令里不要写 `localhost`。

**`docker compose build` 拉基础镜像超时**
Docker Hub 在国内经常连不上。两条路：

1. **干脆不构建**，直接用现成镜像 —— 把 `docker-compose.yml` 的 `build: .` 换成
   `image: guopl66/underglow-xiaomi:latest`，然后 `docker compose up -d`。
2. **换镜像加速地址** —— 把 `Dockerfile` 第一行改掉：

```dockerfile
FROM docker.1ms.run/library/python:3.12-slim
```

> Windows 上如果 BuildKit 报 `failed to fetch anonymous token ... Bad Gateway`，
> 可以先用加速站把基础镜像拉下来、打上官方 tag，再用旧构建器跳过远程元数据查询：
>
> ```bash
> docker pull docker.1ms.run/library/python:3.12-slim
> docker tag docker.1ms.run/library/python:3.12-slim python:3.12-slim
> DOCKER_BUILDKIT=0 docker build --no-cache -t guopl66/underglow-xiaomi:latest .
> ```

**`docker push` 报 `denied: requested access to the resource is denied`**
九成是镜像名没带账号名，被推到了 `docker.io/library/`。重新 `docker tag
你的账号/仓库名:tag` 再推；若确认带了账号仍被拒，检查 token 是否有
**Read & Write** 权限。

---

## 安全建议

- **一定设置 `RELAY_TOKEN`**。不设等于内网任何人都能开关你的灯，还能看到账号状态。
- token 走 URL query，会留在快捷指令、浏览器历史和反代日志里。只在内网用；要暴露到公网，请套一层 HTTPS 反代并加 IP 白名单。
- `data/session.json` 和 `.env` 里的 `MI_*` 都是账号凭据，别提交到 git、别随便分享容器镜像。
- 本服务只操作一个设备、只暴露有限的属性写入接口，没有任意转发能力——但拿到 token 就能控制灯，按密码对待。
- 公开镜像 `guopl66/underglow-xiaomi` 已逐层核查：`/app` 只有源码，`/data` 为空，`Env` 里没有 `RELAY_TOKEN` / `MI_*`，无白化残留。拉下来直接用即可，不需要担心带别人的凭据。
