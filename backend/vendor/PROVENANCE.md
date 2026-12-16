# Vendor 来源与许可

- `pyicloud_ipd/`、`foundation/`：取自 icloud_photos_downloader **v1.35.0**
  （commit `01c5beeee5d428dca5bccab2353a7d2226b52988`）的 `src/` 目录。
- 许可：MIT（见 LICENSE.icloudpd；原始版权归 The iCloud Photo Downloader Authors）。
- 未做任何修改。升级流程：替换目录 + 更新本文件 commit + 跑全量回归
  （`uv run pytest`）。
- 不直接 vendor `icloudpd` CLI 层 —— 我们仅复用 API 层（pyicloud_ipd），
  CLI 编排（authentication.py/download.py 逻辑）由本项目 Adapter 重实现。
