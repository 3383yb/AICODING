# 音乐短视频风格研究与自动化剪辑工作区

本项目采用 **“音乐分析与编导（`music-style-analyst`）+ 剪辑制作与质检（`video-producer`）”** 双 Skill 分工架构，建议开两个独立对话分别使用，避免主观乐评分析与工程渲染调试相互干扰。

---

## 目录职责一览

```text
d:\projects\music\
├── .agents\skills\
│   ├── music-style-analyst\    # 音乐分析与编导 Skill（懂乐理/批量盲拆/数据归因/出分镜单）
│   └── video-producer\         # 剪辑制作与质检 Skill（按规范渲染/抽帧看图质检）
├── research\                   # 【研究与规范库】
│   ├── reference_videos\       # 放博主的参考视频（如 10 条视频号原视频）
│   ├── channel_data\           # 放微信视频号导出数据（csv/xlsx/json）及 comments\
│   ├── cache\                  # 预处理缓存（抽帧/拼图/切镜/音频曲线/metrics.json）
│   ├── dossiers\               # 每条视频的独立分析档案（不覆盖）与批次汇总报告
│   └── specs\                  # 沉淀出的真相源：style_spec.json + editing_playbook.md
├── jobs\                       # 【交接单】分析助手下发、用户审过、剪辑助手接单（*.json）
├── production\                 # 【产线】
│   ├── assets\                 # 像素级复刻品牌贴图（brand_eyebrow.png / brand_watermark.png）
│   ├── raw_footage\            # 放待剪辑的新演奏视频素材
│   ├── jianying_drafts\        # 剪映 11.2 可编辑草稿留档（同步副本至本机剪映草稿目录）
│   ├── work\                   # 渲染中间层与质检抽帧目录（含 qc_contact_sheet.jpg）
│   └── output\                 # 最终成品视频（1080×1920）
└── scripts\
    ├── preprocess.py           # 预处理脚本（有效画面区切镜检测、2s/5s RMS、增量跳过）
    ├── extract_brand_assets.py # 从参考视频纯黑淡出尾帧提取像素级角标与水印 PNG
    ├── video_common.py         # 公共核心（Job v2.0 规范化、中文避头尾/防孤字排版、图层生成）
    ├── render_video.py         # 统一渲染脚本 v2.0（多片段/硬切/叠化/双色卡/曲式标/歌词/水印淡出）
    ├── export_jianying_draft.py# 剪映 11.2 可编辑草稿生成器（原生文本轨 + 遮罩 + 品牌贴图）
    └── qc_video.py             # 自动多维质检脚本（规格/响度/排版安全区/抽帧拼图/剪映草稿校验）
```

---

## 两类常见操作流

### 1. 上传 10 条博主视频做系统风格分析（使用分析助手对话）
1. 将博主的参考视频放入 `research/reference_videos/`。
2. （可选但推荐）将微信视频号导出的互动数据（点赞、评论、转发、收藏等）直接放入 `research/channel_data/`，评论文件放入 `research/channel_data/comments/`。字段模板可参考 `research/channel_data/metrics_template.csv`（**无需手工改原始表头**）。
3. 指示分析助手按 `music-style-analyst` 的**模式 A**执行：先增量预处理、盲拆逐条建档，再叠加数据归因，最后更新 `research/specs/style_spec.json` 与 `editing_playbook.md`。

手动预处理命令示例：
```powershell
C:\Users\admin\AppData\Local\Programs\Python\Python313\python.exe scripts/preprocess.py --input-dir research/reference_videos --out-dir research/cache --skip-existing
```

### 2. 剪辑一条新的演奏视频（先编导下单 → 后渲染质检）
1. 将新演奏视频放入 `production/raw_footage/`。
2. **分析助手对话**（模式 B）：读取新素材与 `research/specs/` 最新规范，生成单曲分镜单 `jobs/<曲目>.json`。若你已有完整题名/钩子/乐评供稿，改用**模式 C**：只做供稿解析与声学/MIDI 时间节点对齐，文案一字不改。
3. 你审一遍 `jobs/<曲目>.json` 里的掐段时长、标题钩子与每张乐评卡片文案。
4. **剪辑助手对话**（`video-producer`）：读取 `jobs/<曲目>.json` 执行渲染导出并完成抽帧视觉质检，成片输出至 `production/output/`。

手动双轨出片与自动质检命令示例：
```powershell
# 1. 干跑预检（检查素材、字体缺字、孤字换行与安全区）
C:\Users\admin\AppData\Local\Programs\Python\Python313\python.exe scripts/render_video.py --job jobs/bach_badinerie.json --dry-run

# 2. FFmpeg 渲染成片 + 同步生成剪映 11.2 可编辑草稿
C:\Users\admin\AppData\Local\Programs\Python\Python313\python.exe scripts/render_video.py --job jobs/bach_badinerie.json --export-jianying

# 3. 仅导出剪映草稿（独立命令）
C:\Users\admin\AppData\Local\Programs\Python\Python313\python.exe scripts/export_jianying_draft.py --job jobs/bach_badinerie.json

# 4. 自动多维质检 + 抽帧拼图 + 剪映草稿校验
C:\Users\admin\AppData\Local\Programs\Python\Python313\python.exe scripts/qc_video.py --job jobs/bach_badinerie.json --check-jianying
```

---

## 快捷入口：`<文件夹绝对路径>，请剪辑`

每次新建一个素材文件夹（如 `D:/workbuddy/246`，内含演奏视频与供稿文本），直接在对话里发：

```text
X:/XXXX/XXX，请剪辑
```

（路径写文件夹绝对路径，正反斜杠均可；后面可跟「请剪辑」。）系统会自动：

1. 读取该文件夹，识别演奏视频素材与供稿文本（`.txt`/`.md`，含 `（题）`/`（副题）`/`（文）`）；
2. 按**模式 C** 解析供稿（一字不改）并做声学时间节点对齐，先给节点对照表；仅当置信度低/素材缺失才停下询问；
3. 生成 `jobs/<曲目>.json`：`input_video` 直接引用该文件夹素材绝对路径、`deliver_copy_dir` 写该文件夹；成片母版仍落 `production/output/`；
4. 预检 → 导出剪映草稿并同步 → 打开剪映草稿**待命**（默认不渲染）；
5. 你说「渲染」后出片、自动质检，并**自动复制一份成片回该文件夹**（`<job_name>_1080x1920.mp4`）。

规则已写入 `music-style-analyst` 与 `video-producer` 两份 SKILL 的触发词与专属小节，长期生效。
