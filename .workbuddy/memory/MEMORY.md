# 项目长期约定（用户明示）

## 成片默认回存到用户指定文件夹（2026-12-31 起）
- 用户每次会在提示词中给出一个新建文件夹的绝对路径（如 `D:\workbuddy\246`），素材与交付都在其中。
- 渲染完成后**默认**把成片复制一份到该文件夹：`<文件夹>/<job_name>_1080x1920.mp4`，并校验与母版一致。
- 实现：`scripts/render_video.py` 的 `resolve_deliver_copy_dir()` —— 优先 job 字段 `deliver_copy_dir`，否则取 `input_video`（项目外绝对路径）所在目录；项目内 `production/raw_footage/` 不复制。
- 生成分镜单时：`input_video` 写该文件夹素材绝对路径，并加 `"deliver_copy_dir": "<文件夹绝对路径>"`。

## 触发词「请剪辑」（2026-12-31 起）
- 用户发 `X:/XXXX/XXX，请剪辑`（文件夹绝对路径 + 请剪辑）即一键启动：读文件夹 → 模式 C 解析供稿（一字不改）+ 声学对时 → 写 job（input_video 引用文件夹素材绝对路径、deliver_copy_dir=该文件夹）→ 预检 → 导出并打开剪映草稿**待命**（默认不渲染）。
- 收到「渲染」才出片并自动回存一份到该文件夹；已固化进 `music-style-analyst` 与 `video-producer` 两份 SKILL 的描述触发词与专属小节，以及 `README.md`。
