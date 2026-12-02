# MuseStudio-AI

<div align="center">

**固定人设小绿书 · 多租户商业化 AI 创作与场景换装工作台**
*Multi-User AI Persona Lookbook, 3-Mode Outfit/Scene Swap, Real-Time Billing & Alipay Recharge Studio powered by Volcengine Ark*

[![Python](https://img.shields.io/badge/Python-3.10%2B-3776AB?logo=python&logoColor=white)](#)
[![FastAPI](https://img.shields.io/badge/FastAPI-Web%20Studio-009688?logo=fastapi&logoColor=white)](#)
[![SQLite](https://img.shields.io/badge/SQLite-WAL%20Ledger-003B57?logo=sqlite&logoColor=white)](#)
[![Volcengine Ark](https://img.shields.io/badge/Volcengine-Seedream%20%2B%20Seed%20VLM-141413)](#)
[![Alipay](https://img.shields.io/badge/Alipay-RSA2%20Pay-1677FF)](#)
[![WeChat](https://img.shields.io/badge/WeChat-Xiaolvshu%20API-07C160?logo=wechat&logoColor=white)](#)

</div>

---

## ✨ 核心亮点

- **🧬 多锚点组 × 4 视角锁脸锁身材**
  - 每套人设由 **正脸 + 侧脸 A + 侧脸 B + 全身身材** 4 张基准图与各自独立提示词锁定，确保长期生成穿搭图时五官、骨相、身高体重比例高度一致。
  - 内置 3 套可切换人设模板预设（`御姐风 175cm/100斤`、`对镜挡脸极长腿风`、`日常甜酷 166cm/45kg`），支持网页端自由切换与一键新建人设组。
- **🪄 三模式人物 · 穿搭 · 场景无痕融合（`换背景 / 换穿搭`）**
  - **仅换背景（`bg_only`）**：保留源人物身份、身高比例与全身穿搭，自动裁掉手机截图黑边并抹除目标图原人物与水印后，将人物无缝迁入新场景并补全地面接触阴影与环境暖冷光。
  - **人不变·换穿搭（`outfit_only`）**：严格锁死源人物动作与原图环境不变，支持上传穿搭参考图或输入文字描述一键换装。
  - **换穿搭+换背景（`both`）**：同步结合源人物姿态、目标新穿搭与目标新场景三要素重光照融合，可选去除贴纸并自动执行四维多模态视觉质检（人物 / 穿搭 / 背景 / 真实度）与不达标自动重抽。
- **🎨 高定极简本地 Web 工作台（零外部 CDN 依赖）**
  - **提示词出图双模式**：支持 **AI 套图策划模式**与 **原提示词直出模式**，实时推流执行日志与预估费用；成片以 3:4 画报网格展示并支持一键存公众号草稿。
  - **历史作品库 & 可视化管理**：按登录账号隔离个人作品，支持单批次费用角标、关键词检索与锚点微调。
- **📊 Token 用量统计 & 模型动态切换**
  - 支持在创作前单次切换生图模型 / 文案质检模型、在设置页一键同步火山方舟可用模型列表并切换 `.env` 默认配置。
  - 提供按**全部 / 今日 / 按天 / 按月**筛选的 KPI 汇总、14 天 / 12 月柱状趋势图、各模型消耗拆分以及按批次/逐条调用明细。
- **🔐 多用户账号登录、支付宝充值与余额精确扣费**
  - 内置轻量级 **SQLite (`data/muse_studio.db`)** 账本（整数 micro-CNY 精确记账），支持用户注册、个人昵称/密码修改、多设备会话管理。
  - **实时预检与余额拦截**：创作前与每次调用火山方舟接口前自动校验账户余额，余额不足返回 `402` 并引导前往支付宝充值。
  - **支付宝对接 & 账单对账中心**：完整支持 **RSA2 签名电脑网站支付（`alipay.trade.page.pay`）**、异步回调验签（`/api/alipay/notify`）、主动查单（`alipay.trade.query`）以及未配置商户密钥时的 **本地测试收银台 (`mock_test`)**；支持按类型/日期/关键词筛选流水与 **UTF-8 CSV 对账单导出**。
- **👑 超级管理员控制台**
  - **模型计费管理**：独立配置每个生图 / 文本模型的**按张 / 按 Token / 混合计费**单价与启停状态，也可新增自定义模型 ID。
  - **用户独立计费与审计**：实时监控每位用户的余额、充值、消费、生图与 Token 量，支持为单用户设置独立**计费折扣倍率 (`discount_rate`)**、手动调账、重置密码、订单审核入账与一键查看单用户审计详情。
- **🛡️ 多模态视觉质检 & 公众号自动化**
  - `Doubao-Seed-2.1-lite` 自动对比检查脸部/身材/服装/真实感/合规性，后处理统一裁剪为 `1080×1440`（3:4）并去除 AI 生成元数据；支持微信 `newspic` 草稿箱、每日定时调度与飞书群通知。

---

## 🏗️ 系统架构

```mermaid
flowchart TB
    U["用户浏览器<br/>(登录 / 创作 / 换穿搭换背景 / 钱包 / 超管台)"] --> AUTH["FastAPI 鉴权与余额预检<br/>(SQLite Session + HTTP 402 余额拦截)"]
    AUTH --> STUDIO["提示词出图流程<br/>(多锚点组 + AI策划/直出)"]
    AUTH --> SWAP["三模式场景融合<br/>(仅换背景 / 换穿搭 / 双替换)"]
    AUTH --> WALLET["钱包与账单中心<br/>(RSA2 支付宝 / 模拟收银台 / CSV 导出)"]
    STUDIO --> ARK["火山方舟引擎<br/>(Seedream 生图 + Seed VLM 质检)"]
    SWAP --> ARK
    ARK -->|真实 Token 与生图张数| LEDGER["SQLite 账本与扣费<br/>(单价 × 用户折扣倍率 micro-CNY)"]
    WALLET -->|幂等入账| LEDGER
    ARK -->|3:4 后处理 & 归档| OUT["本地输出 / 历史作品库 / 微信草稿箱 / 飞书"]
```

---

## 🚀 快速开始

### 1. 克隆仓库并安装依赖

```bash
git clone https://github.com/Asenli/MuseStudio-AI.git
cd MuseStudio-AI
pip install -r requirements.txt
```

### 2. 配置环境变量

复制配置模板并填入你的火山方舟 API Key：

```powershell
copy .env.example .env
```

编辑 `.env`（**切勿提交到公开仓库**）：
- **火山方舟必填**：
  - `ARK_API_KEY`：火山方舟控制台获取的 API Key
  - `ARK_IMAGE_MODEL`：默认生图模型 ID（如 `doubao-seedream-4-0-20260415` 或 `doubao-seedream-5-5-261028`）
  - `ARK_LLM_MODEL`：默认多模态文案/质检模型 ID（如 `doubao-seed-2-1-lite-260915`）
- **初始超级管理员账号**（首次启动初始化 `data/muse_studio.db` 时生效）：
  - `ADMIN_USERNAME`（默认 `admin`） / `ADMIN_PASSWORD`（默认 `admin123456`，登录后可在右上角「账户管理」随时改密）
- **支付宝收款配置**（可选；未填写密钥时自动开启 `mock_test` 本地测试收银台）：
  - `ALIPAY_MODE`（`mock_test` / `sandbox` / `official`）、`ALIPAY_APP_ID`、`ALIPAY_PRIVATE_KEY`、`ALIPAY_PUBLIC_KEY`、`ALIPAY_NOTIFY_URL`、`ALIPAY_RETURN_URL`
- **发布与通知（可选）**：`WECHAT_APP_ID`、`WECHAT_APP_SECRET`、`FEISHU_WEBHOOK_URL`

### 3. 初始化人设锚点图（首次使用提示词出图时）

```powershell
# 为默认锚点组生成 4 张固定基础图（正脸 + 双侧脸 + 全身身材）
python step1_init_persona.py --force

# 指定组 ID 或临时指定生图模型
python step1_init_persona.py --group yujie_175_50kg --image-model doubao-seedream-4-0-20260415 --force
```

### 4. 启动 Web 工作台（推荐）

Windows 用户直接双击根目录下的 **`启动工作台.bat`**，或在终端执行：

```powershell
python start_studio.py
```

浏览器会自动打开工作台（默认 `http://127.0.0.1:8765`），使用 `admin` / `admin123456` 登录即可体验完整功能；新注册的普通用户默认余额为 `¥0.0000`，可在「用量与钱包」充值后使用。

---

## 💻 命令行模式（适合服务器 / 定时脚本）

```powershell
# 使用当前默认锚点组自动不撞衫策划并生成一套 4 张图
python step2_run_daily.py

# 指定锚点组、主题并临时切换本次模型
python step2_run_daily.py --group yujie_175_50kg --image-model doubao-seedream-4-0-20260415 --llm-model doubao-seed-2-1-lite-260915 --theme "深咖色双排扣西装短裙 + 透肉黑丝，现代公寓穿衣镜前"

# 原提示词直出模式（不经大模型改写，直接生成 2 张）
python step2_run_daily.py --group mirror_longlegs_masked --raw-prompt "你的完整提示词" --count 2

# 跳过自动质检 / 开启每天定时运行
python step2_run_daily.py --no-qa
python step2_run_daily.py --schedule 09:30
```

---

## 📁 项目结构

```text
MuseStudio-AI/
├── web_app.py                  # FastAPI Web 工作台、多用户鉴权、计费钱包、支付宝回调与超管后台
├── web/index.html              # 极简画报风格单页前端（零外部 CDN 依赖）
├── start_studio.py             # 一键查找可用端口并启动浏览器
├── 启动工作台.bat              # Windows 双击快捷启动脚本
├── step0_fuse_face.py          # 可选：多张参考人脸融合生成基础脸模板
├── step1_init_persona.py       # 初始化指定锚点组的 4 张基础基准图
├── step2_run_daily.py          # 每日生图、VLM 质检、归档与微信草稿主流程
├── persona.json                # 默认人设档案与穿搭池配置
├── src/
│   ├── database.py             # SQLite WAL 多用户账本、模型定价、折扣计费与账单流水查询
│   ├── alipay_service.py       # 支付宝 RSA2 电脑网站支付签名、异步回调验签与查单服务
│   ├── usage_tracker.py        # 模型用量统计聚合（按用户/模型/日/月/批次）
│   ├── scene_swap.py           # 三模式换背景 / 换穿搭融合与净背景提取流水线
│   ├── anchor_groups.py        # 多锚点组存储与提示词模板管理
│   ├── ark_client.py           # 火山方舟 Seedream 生图、VLM 质检、余额前检与用量采集
│   ├── image_postprocess.py    # 截图黑边裁切、3:4 竖图规范化、颗粒感与元数据清理
│   └── publisher.py            # 微信公众号小绿书草稿 API 与飞书通知
├── assets/anchor_groups/       # 预置人设锚点组配置模板（group.json）
├── .env.example                # 环境变量模板（含火山方舟 / 管理员 / 支付宝配置项）
└── requirements.txt            # Python 依赖清单
```

---

## ⚖️ 隐私与合规说明

- 仓库默认通过 `.gitignore` 严格忽略 `.env`、`output/`、`data/`（含 SQLite 数据库 `muse_studio.db`）及本地图片素材，避免泄露个人密钥、商户私钥与参考图片。
- 公开发布 AI 生成图文内容时，请遵守微信公众号等目标平台的 AI 内容标识与社区规范，切勿冒充真实自然人或发布违规内容。
