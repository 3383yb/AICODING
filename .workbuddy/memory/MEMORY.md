# 项目长期约定（用户明示）

## 成片默认回存到用户指定文件夹（2026-12-31 起）
- 用户每次会在提示词中给出一个新建文件夹的绝对路径（如 `D:\workbuddy\246`），素材与交付都在其中。
- 渲染完成后**默认**把成片复制一份到该文件夹：`<文件夹>/<job_name>_1080x1920.mp4`，并校验与母版一致。
- 实现：`scripts/render_video.py` 的 `resolve_deliver_copy_dir()` —— 优先 job 字段 `deliver_copy_dir`，否则取 `input_video`（项目外绝对路径）所在目录；项目内 `production/raw_footage/` 不复制。
- 生成分镜单时：`input_video` 写该文件夹素材绝对路径，并加 `"deliver_copy_dir": "<文件夹绝对路径>"`。
