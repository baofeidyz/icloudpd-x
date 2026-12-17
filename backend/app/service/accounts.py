"""账号装配域：运行时引导、账号注册/绑定、下载目标解析。"""

from __future__ import annotations

import logging
import os
from pathlib import Path

from sqlalchemy import select

from backend.app.persistence.models import Account, Library, ScanRun, StorageRoot
from backend.app.persistence.repos import get_or_create_library
from backend.app.service.runtime import AccountRuntime

logger = logging.getLogger(__name__)


class AccountsMixin:
    """账号生命周期：bootstrap / add / bind / runtime 解析 / 下载目标路由。"""

    # ---------- 生命周期 ----------

    def bootstrap_account(self, account_key: str = "local", library_id: str = "primary-library") -> None:
        """兼容入口：引导全部持久化账号（旧签名保持可用）。"""
        self.bootstrap_accounts(default_account_key=account_key)

    def bootstrap_accounts(self, default_account_key: str = "local") -> None:
        """多账号引导：为 DB 中每个 Account 装配运行时（库/存储根/适配器）。

        - 无账号时创建默认账号（旧行为，key="local"）。
        - 首个账号沿用 storage_root_id=1 / PHOTOS_DIR（单账号部署零迁移）；
          后续账号各建独立 StorageRoot（PHOTOS_DIR/account-<id>/）。
        - real 适配器按账号惰性实例化（各账号独立会话/cookie 目录）；
          fake/unavailable 共享同一实例。
        """



        with self.session_factory() as session:
            accounts = session.scalars(select(Account).order_by(Account.id)).all()
            if not accounts:
                with self.session_factory() as session_b, session_b.begin():
                    account = Account(opaque_account_key=default_account_key)
                    session_b.add(account)
                    session_b.flush()
                    accounts = [account]
            # 首账号存储根（兼容旧布局）
            first_root = session.get(StorageRoot, self.storage_root_id)
            if first_root is None:
                with self.session_factory() as session_b, session_b.begin():
                    session_b.add(
                        StorageRoot(
                            id=self.storage_root_id,
                            label="photos",
                            root_path=self.storage_root_path,
                        )
                    )

        for index, account in enumerate(accounts):
            runtime = self._ensure_runtime(
                account.id, account.opaque_account_key,
                first=(index == 0),
                display_name=account.display_name,
            )
            self._restore_library_runs(runtime)
            self.account_runtimes[runtime.account_id] = runtime
            self.account_order.append(runtime.account_id)

        primary = self.primary_runtime()
        if primary is not None:
            # 主账号适配器作为容器默认（兼容既有 API/调度器路径）；
            # account_id/library_id/扫描指针为派生 property（primary_runtime 单源），无需镜像
            self.adapter = primary.adapter or self.adapter
            self.adapter_kind = getattr(self.adapter, "kind", self.adapter_kind)

    def _ensure_runtime(
        self, account_id: int, account_key: str, first: bool,
        display_name: str | None = None,
    ) -> AccountRuntime:
        """惰性装配账号运行时；已装配则直接复用。"""
        with self._accounts_lock:
            existing = self.account_runtimes.get(account_id)
            if existing is not None and account_id in self.account_order:
                return existing
            with self.session_factory() as session, session.begin():

                library = get_or_create_library(session, account_id, "primary-library")
                if first:
                    storage_root_id = self.storage_root_id
                else:
                    root = StorageRoot(
                        label=f"account-{account_id}",
                        root_path=f"{self.storage_root_path.rstrip('/')}/account-{account_id}",
                    )
                    session.add(root)
                    session.flush()
                    storage_root_id = root.id
            adapter = self._build_account_adapter(account_id, first=first)
            return AccountRuntime(
                account_id=account_id,
                account_key=account_key,
                adapter=adapter,
                library_external_id=library.external_library_id,
                storage_root_id=storage_root_id,
                display_name=display_name
                or (existing.display_name if existing else None),
                library_runs=dict(existing.library_runs) if existing is not None else {},
            )

    def _restore_library_runs(self, runtime: AccountRuntime) -> None:
        """重启后从 DB 恢复各库扫描指针。

        - last_scan_run_id：每库最新一次 ScanRun（含被中断的 SCANNING ——
          诚实语义：中断扫描的覆盖状态就是"覆盖不确定"）
        - confirmation_run_id：ScanRun 无确认标记列，不可恢复 → None，
          调度器会在任务全部终态后自动补一次确认扫描（自愈）
        """


        with self.session_factory() as session:
            rows = session.execute(
                select(Library.external_library_id, ScanRun.id)
                .join(ScanRun, ScanRun.library_id == Library.id)
                .where(Library.account_id == runtime.account_id)
                .order_by(ScanRun.id.desc())
            ).all()
        seen: dict[str, int] = {}
        for ext_id, run_id in rows:
            if ext_id not in seen:
                seen[ext_id] = run_id
        for ext_id, run_id in seen.items():
            if ext_id in runtime.library_runs:
                continue  # 内存已有指针（运行中装配），绝不回退
            runtime.run_pointers(ext_id)["last_scan_run_id"] = run_id

    def _build_account_adapter(self, account_id: int, first: bool = False):
        """为账号构造适配器：real → 独立实例（独立会话/cookie）；其余共享默认实例。

        首个账号复用容器默认适配器：其会话 cookie 就在部署时的 config_dir 根，
        重建实例会丢失已登录状态（向后兼容单账号部署）。
        """
        if self.adapter_kind != "real" or first:
            return self.adapter

        # 以默认适配器的 config_dir 为基（保持与部署/测试一致的受限目录）；
        # 每账号独立子目录（各自 cookie/密码文件互不可见）
        base = getattr(self.adapter, "config_dir", None) or os.environ.get("CONFIG_DIR", "/config")
        account_config_dir = str(
            Path(base) / "accounts" / str(account_id)
        )
        from backend.app.adapters.icloud.real import RealICloudAdapter

        adapter = RealICloudAdapter(config_dir=account_config_dir)
        adapter.set_metadata_provider(self._resource_metadata_provider)
        # photo_size（按账号）与会话失效 auth 事件：多账号适配器同样接线
        photo_size_setter = getattr(adapter, "set_photo_size_provider", None)
        if callable(photo_size_setter):
            photo_size_setter(self._photo_sizes_for)
        event_hub_setter = getattr(adapter, "set_event_hub", None)
        if callable(event_hub_setter):
            event_hub_setter(self.hub)
        return adapter

    def primary_runtime(self) -> AccountRuntime | None:
        if self.account_order:
            return self.account_runtimes.get(self.account_order[0])
        return None

    def runtime_for(self, account_id: int | None) -> AccountRuntime | None:
        if account_id is None:
            return self.primary_runtime()
        return self.account_runtimes.get(account_id)

    def _rekey_runtime(self, runtime: AccountRuntime, account_key: str, display_name: str) -> None:
        """把默认未命名账号原地改绑为具体 Apple ID（保留适配器会话）。"""
        with self.session_factory() as session, session.begin():
            account = session.get(Account, runtime.account_id)
            if account is not None:
                account.opaque_account_key = account_key
                account.display_name = display_name
        runtime.account_key = account_key
        runtime.display_name = display_name

    def bind_primary_account(self, account_key: str, display_name: str) -> None:
        """主账号尚未绑定 Apple ID 时绑定之（旧 /auth/icloud 登录路径调用）。"""
        runtime = self.primary_runtime()
        if runtime is not None and runtime.display_name is None:
            self._rekey_runtime(runtime, account_key, display_name)

    def add_or_bind_account(self, account_key: str, display_name: str | None = None) -> int:
        """注册新账号；若唯一账号尚未绑定 Apple ID（默认 "local" 账号）则原地绑定。

        原地绑定保留现有适配器实例与其已登录会话（用户可能刚完成 WebUI 登录），
        避免为同一 Apple ID 拆出第二个适配器导致 session 丢失。
        """
        runtimes = [self.account_runtimes[a] for a in self.account_order]
        if len(runtimes) == 1 and runtimes[0].display_name is None:
            self._rekey_runtime(runtimes[0], account_key, display_name or "account")
            return runtimes[0].account_id
        return self.add_account(account_key, display_name)

    def add_account(self, account_key: str, display_name: str | None = None) -> int:
        """注册新 Apple 账号（认证流程经 /api/v1/accounts/{id}/icloud 续接）。"""

        with self.session_factory() as session, session.begin():
            existing = session.scalars(
                select(Account).where(Account.opaque_account_key == account_key)
            ).first()
            if existing is not None:
                account_id = existing.id
            else:
                account = Account(
                    opaque_account_key=account_key, display_name=display_name
                )
                session.add(account)
                session.flush()
                account_id = account.id
        if account_id not in self.account_order:
            runtime = self._ensure_runtime(
                account_id, account_key, first=not self.account_order,
                display_name=display_name,
            )
            with self._accounts_lock:
                self.account_runtimes[runtime.account_id] = runtime
                self.account_order.append(runtime.account_id)
            if len(self.account_order) == 1 and runtime.adapter is not None and self.adapter_kind == "real":
                # 首个真实账号注册后其适配器接管容器默认（显式行为，非别名）
                self.adapter = runtime.adapter
        return account_id

    def account_storage_root(self, account_id: int) -> int:
        runtime = self.account_runtimes.get(account_id)
        return runtime.storage_root_id if runtime else self.storage_root_id

    def resolve_download_target(self, resource) -> tuple[object, int]:
        """按资源所属账号解析 (adapter, storage_root_id)；布局根（个人/共享独立目录）优先。"""

        with self.session_factory() as session:
            library = session.get(Library, resource.library_id)
            aid = library.account_id if library else None
        runtime = self.account_runtimes.get(aid) if aid is not None else None
        adapter = runtime.adapter or self.adapter if runtime is not None else self.adapter
        fallback_root = runtime.storage_root_id if runtime is not None else self.storage_root_id
        layout_root = self._library_storage_root(resource)
        return adapter, (layout_root if layout_root is not None else fallback_root)
