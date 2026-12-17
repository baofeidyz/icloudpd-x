"""备份策略（spec §5）：定义哪些资源角色为必需。

默认策略：原始照片、原始视频、Live Photo 必需组件；编辑版本由显式配置决定；
unknown 组件永远不纳入必需集合，但必须暴露（不计入虚假成功）。
策略变更需要重新计算目标集合（policy_version 参与 Reconciler 输入）。
"""

from __future__ import annotations

from dataclasses import dataclass

from .enums import ResourceRole

POLICY_V1 = "policy-v1"


@dataclass(frozen=True, slots=True)
class BackupPolicy:
    version: str
    required_roles: frozenset[ResourceRole]
    optional_roles: frozenset[ResourceRole]

    def is_required(self, role: ResourceRole) -> bool:
        return role in self.required_roles

    def is_known(self, role: ResourceRole) -> bool:
        return role in self.required_roles or role in self.optional_roles


DEFAULT_POLICY = BackupPolicy(
    version=POLICY_V1,
    required_roles=frozenset(
        {ResourceRole.ORIGINAL_IMAGE, ResourceRole.ORIGINAL_VIDEO, ResourceRole.LIVE_MOTION}
    ),
    optional_roles=frozenset(
        {
            ResourceRole.EDITED_IMAGE,
            ResourceRole.EDITED_VIDEO,
            # photo_size 预览级版本：optional，绝不影响「已验证备份」结论
            ResourceRole.MEDIUM_IMAGE,
            ResourceRole.THUMB_IMAGE,
        }
    ),
)
