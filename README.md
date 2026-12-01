# MuseStudio-AI

<div align="center">

**微信公众号「固定人设小绿书」全自动化创作与发布工作台**
*Consistent AI Persona Lookbook & WeChat Xiaolvshu Automation Studio powered by Volcengine Ark*

[![Python](https://img.shields.io/badge/Python-3.10%2B-3776AB?logo=python&logoColor=white)](#)
[![FastAPI](https://img.shields.io/badge/FastAPI-Web%20Studio-009688?logo=fastapi&logoColor=white)](#)
[![Volcengine Ark](https://img.shields.io/badge/Volcengine-Seedream%20%2B%20Seed%20VLM-141413)](#)
[![WeChat](https://img.shields.io/badge/WeChat-Xiaolvshu%20API-07C160?logo=wechat&logoColor=white)](#)

</div>

---

## ✨ 核心亮点

- **🧬 多锚点组 × 4 视角锁脸锁身材**
  - 每套人设由 **正脸 + 侧脸 A + 侧脸 B + 全身身材** 4 张基准图与各自独立提示词锁定，确保长期生成穿搭图时五官、骨相、身高体重比例高度一致。
  - 内置 3 套可切换人设模板预设（`御姐风 175cm/100斤`、`对镜挡脸极长腿风`、`日常甜酷 166cm/45kg`），支持网页端自由切换与一键新建人设组。
- **🎨 高定极简本地 Web 工作台（零外部 CDN 依赖）**
  - **提示词出图双模式**：支持 **AI 套图策划模式**（一句话灵感自动拆解多张分镜 + 小绿书文案）与 **原提示词直出模式**（不改写 Prompt 直接锁锚点生图）。
  - **实时终端日志 & 3:4 精选画廊**：生成过程实时推流日志，成片以 4 列 3:4 画报网格展示并附带悬浮毛玻璃质检分数标签，支持一键复制文案与直接打开本地保存目录。
  - **历史作品库 & 可视化管理**：支持关键词/人设筛选历史产出、单张替换锚点图、在线编辑 `persona` 与穿搭池。
- **🛡️ 多模态视觉自动质检 & 防 AI 味后处理**
  - 调用视觉大模型（`Doubao-Seed-2.1-lite`）将每张成片与 4 张基准图并排对比，从 **脸部一致、身材一致、真实感（防磨皮假脸）、合规性** 四个维度打分，不达标自动修正重抽。
  - 自动裁剪为微信公众号小绿书最优 `1080×1440`（3:4）竖图，叠加轻微手机颗粒感并清除 AI 生成元数据。
- **📢 公众号草稿箱自动对接 + 定时巡检**
  - 已认证公众号自动上传素材并创建 `newspic`（图片消息 / 小绿书）草稿；可选配置每日定时任务与飞书群 Webhook 审核提醒。

---

## 🏗️ 系统架构

```mermaid
flowchart LR
    A["1. 选择人设锚点组<br/>(4视角基准 + 固定描述)"] --> B["2. 创作策划<br/>(AI分镜文案 / 原Prompt直出)"]
    B --> C["3. 多参考生图引擎<br/>(Volcengine Seedream)"]
    C --> D["4. VLM 多模态质检<br/>(脸部/身材/真实感/合规)"]
    D -->|不达标自动重抽| C
    D -->|通过| E["5. 3:4后处理 & 归档<br/>(1080×1440 + 去元数据)"]
    E --> F["6. 本地预览 / 微信草稿箱 / 飞书提醒"]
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
- `ARK_API_KEY`：火山方舟控制台获取的 API Key
- `ARK_IMAGE_MODEL`：生图模型 ID（如 `doubao-seedream-4-0-20260415` 或 `doubao-seedream-5-5-261028`）
- `ARK_LLM_MODEL`：多模态文案与质检模型 ID（如 `doubao-seed-2-1-lite-260915`）
- *可选*：`WECHAT_APP_ID` / `WECHAT_APP_SECRET`（已认证公众号自动存草稿）、`FEISHU_WEBHOOK_URL`（飞书通知）

### 3. 初始化人设锚点图（首次运行）

```powershell
# 为默认锚点组生成 4 张固定基础图（正脸 + 双侧脸 + 全身身材）
python step1_init_persona.py --force

# 或指定任意组 ID 初始化（也可直接传入参考图 --seed-images）
python step1_init_persona.py --group yujie_175_50kg --force
```

### 4. 启动本地 Web 工作台（推荐）

Windows 用户直接双击根目录下的 **`启动工作台.bat`**，或在终端执行：

```powershell
python start_studio.py
```

浏览器会自动打开工作台（默认 `http://127.0.0.1:8765`）。

---

## 💻 命令行模式（适合服务器 / 定时脚本）

```powershell
# 使用当前默认锚点组自动不撞衫策划并生成一套 4 张图
python step2_run_daily.py

# 指定锚点组与穿搭主题
python step2_run_daily.py --group yujie_175_50kg --theme "深咖色双排扣西装短裙 + 透肉黑丝，现代公寓穿衣镜前"

# 原提示词直出模式（不经大模型改写，直接生成 2 张）
python step2_run_daily.py --group mirror_longlegs_masked --raw-prompt "你的完整提示词" --count 2

# 跳过自动质检以加快生成速度
python step2_run_daily.py --no-qa

# 开启每天固定时间自动运行
python step2_run_daily.py --schedule 09:30
```

---

## 📁 项目结构

```text
MuseStudio-AI/
├── web_app.py                  # FastAPI Web 工作台后端与定时调度服务
├── web/index.html              # 极简画报风格单页前端（零外部 CDN 依赖）
├── start_studio.py             # 一键查找可用端口并启动浏览器
├── 启动工作台.bat              # Windows 双击快捷启动脚本
├── step0_fuse_face.py          # 可选：多张参考人脸融合生成基础脸模板
├── step1_init_persona.py       # 初始化指定锚点组的 4 张基础基准图
├── step2_run_daily.py          # 每日生图、VLM 质检、归档与微信草稿主流程
├── persona.json                # 默认人设档案与穿搭池配置
├── src/
│   ├── anchor_groups.py        # 多锚点组存储与提示词模板管理
│   ├── ark_client.py           # 火山方舟 Seedream 生图与 VLM 质检封装
│   ├── image_postprocess.py    # 3:4 竖图裁切、颗粒感处理与元数据清理
│   └── publisher.py            # 微信公众号小绿书草稿 API 与飞书通知
├── assets/anchor_groups/       # 预置人设锚点组配置模板（group.json）
├── .env.example                # 环境变量模板
└── requirements.txt            # Python 依赖清单
```

---

## ⚖️ 隐私与合规说明

- 仓库默认通过 `.gitignore` 严格忽略 `.env`、`output/`、`data/` 及本地图片素材，避免泄露个人密钥与参考图片。
- 公开发布 AI 生成图文内容时，请遵守微信公众号等目标平台的 AI 内容标识与社区规范，切勿冒充真实自然人或发布违规内容。
