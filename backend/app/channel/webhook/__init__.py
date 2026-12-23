"""Webhook 通知渠道：在「备份完成」等阶段向用户指定的 HTTP 端点发请求。

模块划分：
- models：端点配置（持久化形态）+ 校验 + 掩码
- templating：{{var}} 模板渲染（URL / header / body 全位置）
- mtphotos：MT Photos 图库扫描预设（GET /gallery/scan/{id}）
- channel：WebhookChannel（Channel 实现，独立投递线程，慢端点不阻塞其他渠道）

子模块按需显式导入（不在包初始化时 re-export）：
channel 依赖 models/mtphotos，包级导入会让「只取模板函数」的调用方
被迫拉起整个渠道依赖链。
"""
