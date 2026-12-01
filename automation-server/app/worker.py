import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path
from .config import settings
from .executor import AccountExecutor
from .models import TaskStore
from .panel_client import PanelClient
from .queue import TaskQueue
from .notifier import notify_account_event
from .mail_recovery import BillionMailClient
from scripts.controlled_recover import load_or_create_escrow, generate_recovery_password
from scripts.controlled_security_rollback import run_controlled_security_rollback
from scripts.controlled_email_recovery import run_controlled_email_password_change


class Worker:
    def __init__(self, store: TaskStore, queue: TaskQueue):
        self.store, self.queue = store, queue
        self.panel, self.executor = PanelClient(), AccountExecutor()

    async def run_one(self, account_id: int):
        token = await self.queue.acquire_lock(account_id, settings.account_lock_ttl)
        if not token:
            self.store.log(account_id, "run", "skipped", "相同账号任务正在执行")
            return
        refresh = asyncio.create_task(self._refresh_lock(account_id, token))
        try:
            await self._run_locked(account_id, token)
        finally:
            refresh.cancel()
            await asyncio.gather(refresh, return_exceptions=True)
            await self.queue.release_lock(account_id, token)

    async def _run_locked(self, account_id: int, lock_token: str | None = None):
        row = self.store.get(account_id)
        if row and row["status"] == "disabled":
            return
        self.store.upsert(account_id, "running", "任务执行中")
        interval = 60
        escrow_path = None
        run_info = {}
        try:
            info = await self.panel.task_info(account_id)
            if not info.get("enable", True):
                self.store.upsert(account_id, "disabled", "管理站任务已停用")
                self.store.log(account_id, "run", "skipped", "管理站任务已停用")
                return
            if info.get('schedule', {}).get('active'):
                from .feature_runner import FeatureRunner
                await FeatureRunner(self).run(account_id, info, lock_token=lock_token)
                return
            interval = max(int(info.get("check_interval", 60)), 1)
            run_info = dict(info)
            directory = Path(settings.database_path).parent / 'scheduled-password-escrow'
            if list(directory.glob(f'account-{account_id}-*.secret')):
                await self.panel.disable_account(info['username'])
                message = '存在未核验的改密候选，账号已停用，需人工确认'
                self.store.upsert(account_id, 'failed', message)
                self.store.log(account_id, 'run', 'failed', message)
                return
            def prepare_password():
                nonlocal escrow_path
                if escrow_path is None and list(directory.glob(f'account-{account_id}-*.secret')):
                    raise RuntimeError('unresolved_password_escrow')
                escrow_path, candidate = load_or_create_escrow(
                    directory, account_id, generate_recovery_password,
                )
                return candidate
            run_info['_prepare_password'] = prepare_password
            # 定时检测救援邮箱：发现 Apple 的“恢复以前的安全设置”邮件时，先于登录
            # 检查主动触发关闭双重认证，而不是依赖登录挑战的 two_factor 判定。
            mailbox_rollback = False
            if run_info.get("enable_auto_disable_two_factor"):
                mailbox_rollback = await self._mailbox_has_security_rollback(account_id, info)
            if mailbox_rollback:
                ok, message, password, error_code = await self._auto_disable_two_factor(account_id, info)
                profile_payload = None
            else:
                ok, message, password, error_code, profile_payload = await self.executor.run(run_info)
                if not ok and error_code == "two_factor" and run_info.get("enable_auto_disable_two_factor"):
                    ok, message, password, error_code = await self._auto_disable_two_factor(account_id, info)
                    profile_payload = None
                elif (not ok and error_code in {"password_invalid", "locked"}
                      and not run_info.get('_mutation_started')
                      and self._email_recovery_available(run_info, "email_unlock" if error_code == "locked" else "email_password")):
                    recovery_info = {**run_info, '_recovery_reason': error_code}
                    ok, message, password, error_code = await self._auto_email_recovery(account_id, recovery_info)
                    profile_payload = None
            if escrow_path and run_info.get('_mutation_started') and not ok:
                await self.panel.disable_account(info['username'])
                message += '；改密结果需人工确认，候选密码已保留，账号已停用'
            notification_result = await notify_account_event(
                str(info.get("username") or ""), "自动化任务", ok, message,
                state=str(error_code or ("normal" if ok else "unknown")),
                bot_token=str(info.get("tg_bot_token") or ""), chat_id=str(info.get("tg_chat_id") or ""),
                notify_mode=str(info.get("tg_notify_mode") or "all"),
            )
            if notification_result != "sent":
                status = "skipped" if notification_result == "not_configured" else "failed"
                if notification_result == "filtered":
                    status = "skipped"
                    detail = "Telegram 通知已按策略跳过"
                else:
                    detail = f"Telegram 通知未发送：{notification_result}"
                self.store.log(account_id, "notify", status, detail)
            if info.get("proxy_id"):
                try:
                    if error_code == "proxy_error":
                        await self.panel.report_proxy_error(int(info["proxy_id"]))
                    else:
                        await self.panel.report_proxy_success(int(info["proxy_id"]))
                except Exception as exc:
                    self.store.log(account_id, "proxy", "failed", type(exc).__name__)
            if error_code == "proxy_unavailable":
                next_run = (datetime.now(timezone.utc) + timedelta(seconds=settings.proxy_retry_seconds)).isoformat()
                self.store.upsert(account_id, "failed", message, next_run)
                self.store.set_retry_count(account_id, 0)
                self.store.log(account_id, "run", "skipped", message)
                return
            await self.panel.report(info["username"], ok, message, password, profile=profile_payload)
            if escrow_path and (ok or not run_info.get('_mutation_started')):
                escrow_path.unlink(missing_ok=True)
            delay = settings.proxy_retry_seconds if error_code == "proxy_error" else interval * 60
            next_run = (datetime.now(timezone.utc) + timedelta(seconds=delay)).isoformat()
            self.store.upsert(account_id, "success" if ok else "failed", message, next_run)
            self.store.set_retry_count(account_id, 0 if ok else 1)
            self.store.log(account_id, "run", "success" if ok else "failed", message)
        except Exception as exc:
            if escrow_path:
                # Preserve the candidate even when the report or freeze request
                # fails. Never automatically replay a possibly submitted change.
                try:
                    await self.panel.disable_account(run_info['username'])
                except Exception:
                    pass
                message = '改密流程中断，候选密码已保留，需人工确认'
                self.store.upsert(account_id, 'failed', message)
                self.store.log(account_id, 'run', 'failed', message)
                return
            row = self.store.get(account_id)
            retries = int(row["retry_count"] or 0) + 1 if row else 1
            terminal = retries >= settings.max_retries
            status = "failed" if terminal else "pending"
            next_run = (datetime.now(timezone.utc) + timedelta(minutes=interval)).isoformat() if terminal else None
            self.store.upsert(account_id, status, str(exc), next_run)
            self.store.set_retry_count(account_id, retries)
            self.store.log(account_id, "run", "failed", str(exc))
            await notify_account_event("", "自动化任务异常", False, type(exc).__name__)
            if status == "pending":
                await asyncio.sleep(min(2 ** retries, 30))
                await self.queue.put(account_id)

    async def _mailbox_has_security_rollback(self, account_id: int, info: dict) -> bool:
        """Whether the rescue mailbox holds a recent, *unprocessed* Apple 2FA rollback email.

        Apple delivers the “恢复以前的安全设置” message when two-factor
        authentication is enabled.  Polling the owned mailbox lets the worker
        disable 2FA proactively on its periodic cycle without waiting for the
        login challenge to be classified.

        The rollback message stays in the mailbox long after its one-time link
        has been consumed.  Only a brand-new message (the newest eligible one
        that has not yet been processed) is a signal: once the newest message
        has been acted on, any older message is stale and must not re-trigger.
        """
        mailbox = info.get("email_recovery") if isinstance(info.get("email_recovery"), dict) else {}
        if not mailbox.get("configured"):
            return False
        expected_account = str(info.get("username") or "")
        not_before = datetime.now(timezone.utc) - timedelta(days=14)
        try:
            link = await BillionMailClient().find_link(
                mailbox, "security_rollback", not_before, expected_account=expected_account,
            )
        except Exception:
            return False
        if link is None:
            return False
        return link.message_id not in self.store.rollback_seen_message_ids(account_id)

    async def _auto_disable_two_factor(self, account_id: int, info: dict):
        """Freeze the account and restore Apple's prior security settings.

        Prefer the matching enrollment email, then the authorized official
        birthday/security-question route. Unconfirmed changes keep the account
        frozen; only a confirmed recovery can restore scheduling.
        """
        username = str(info.get("username") or "")
        try:
            await self.panel.disable_account(username)
        except Exception as exc:
            self.store.log(account_id, "two_factor", "failed", f"自动关闭双重认证前冻结失败: {type(exc).__name__}")
            return False, "检测到双重认证，但冻结账号失败，未自动关闭", None, "auto_disable_freeze_failed"
        self.store.upsert(account_id, "running", "账号已冻结，正在通过恢复邮件关闭双重认证")
        try:
            result = await run_controlled_security_rollback(account_id, store=self.store)
        except Exception as exc:
            self.store.log(account_id, "two_factor", "failed", f"自动关闭双重认证异常: {type(exc).__name__}")
            return False, "检测到双重认证，但自动关闭执行异常，账号已冻结", None, "auto_disable_two_factor_failed"
        if result.get("status") == "success":
            self.store.log(account_id, "two_factor", "success", "检测到双重认证并已自动关闭")
            return True, "检测到双重认证并已自动关闭，账号已恢复", None, None
        code = str(result.get("error_code") or result.get("stage") or "auto_disable_two_factor_failed")
        stage = str(result.get("stage") or "")
        missing_link = (code in {"security_rollback_previous_attempt_unconfirmed", "recovery_email_timeout"}
                        and stage in {"mailbox_lookup", "mailbox_wait"} and not result.get("job_ids"))
        expired_link = code == "security_rollback_link_expired" and stage == "security_rollback"
        if (missing_link or expired_link or (code == "mailbox_config_invalid" and stage == "preflight")) and "account_login" in (info.get('recovery_methods') or []):
            fresh = await self.panel.task_info(account_id)
            if (fresh.get('username') == username and fresh.get('enable_auto_disable_two_factor')
                    and "account_login" in (fresh.get('recovery_methods') or [])):
                self.store.upsert(account_id, 'running', '正在通过生日和密保验证关闭双重认证')
                identity_result = await run_controlled_security_rollback(account_id, store=self.store, identity_recovery=True)
                if identity_result.get('status') == 'success':
                    self.store.log(account_id, 'two_factor', 'success', '已通过生日和密保验证关闭双重认证并核验新密码')
                    return True, '已通过身份验证关闭双重认证，新密码已同步并通过重新登录核验', None, None
                identity_code = str(identity_result.get('error_code') or 'security_identity_recovery_failed')
                if identity_code != 'unknown_phone_recovery_unavailable':
                    message = f'双重认证身份恢复未完成（{identity_code}），账号已冻结'
                    self.store.log(account_id, 'two_factor', 'failed', message)
                    return False, message, None, identity_code
        if (missing_link or expired_link) and self._email_recovery_available(info):
            fresh = await self.panel.task_info(account_id)
            if (fresh.get('username') == username and fresh.get('enable_auto_disable_two_factor')
                    and self._email_recovery_available(fresh)):
                self.store.log(account_id, "two_factor", "pending", "无可用回退邮件，转入已授权的邮件重设密码流程")
                info['_two_factor_recovery_path'] = 'email_password'
                return await self._auto_email_recovery(account_id, {**fresh, '_recovery_reason': 'two_factor'})
        message = f"检测到双重认证，但自动关闭未完成（{code}），账号已冻结"
        self.store.log(account_id, "two_factor", "failed", message)
        return False, message, None, code

    def _email_recovery_available(self, info: dict, method: str = "email_password") -> bool:
        """Whether a failed password login can be recovered through the owned mailbox."""
        methods = set(info.get("recovery_methods") or [])
        mailbox = info.get("email_recovery") if isinstance(info.get("email_recovery"), dict) else {}
        return method in methods and bool(mailbox.get("configured"))

    async def _auto_email_recovery(self, account_id: int, info: dict):
        """Freeze the account and reset the Apple password through the rescue mailbox.

        This runs fail-closed: the account is frozen before the reset starts and
        remains frozen whenever the mailbox reset cannot be confirmed, so a
        wrong-password account is never silently re-enabled.
        """
        username = str(info.get("username") or "")
        reason = {'locked': '账号安全锁定', 'two_factor': '双重认证回退邮件不可用'}.get(
            info.get('_recovery_reason'), '密码校验失败')
        if info.get('_recovery_reason') == 'locked':
            fresh = await self.panel.task_info(account_id)
            if (not fresh.get('enable') or fresh.get('username') != username
                    or not self._email_recovery_available(fresh, 'email_unlock')):
                return False, "账号安全锁定，邮件解锁已关闭或邮箱配置不可用", None, "locked"
        try:
            await self.panel.disable_account(username)
        except Exception as exc:
            self.store.log(account_id, "email_recovery", "failed", f"自动找回密码前冻结失败: {type(exc).__name__}")
            return False, f"{reason}，且冻结账号失败，未自动找回密码", None, "email_recovery_freeze_failed"
        self.store.upsert(account_id, "running", "账号已冻结，正在通过救援邮箱找回密码（可能等待验证码或邮件）")
        try:
            result = await run_controlled_email_password_change(
                account_id, Path("/data/recovery-escrow"),
                panel=self.panel, account_client=self.executor.client, mailbox_client=BillionMailClient(),
            )
        except Exception as exc:
            self.store.log(account_id, "email_recovery", "failed", f"自动找回密码异常: {type(exc).__name__}")
            return False, f"{reason}，自动找回密码执行异常，账号已冻结", None, "auto_email_recovery_failed"
        if result.get("status") == "success":
            self.store.log(account_id, "email_recovery", "success", "已通过救援邮箱自动找回密码")
            return True, f"{reason}，已通过救援邮箱重设密码并确认登录正常", None, None
        code = str(result.get("error_code") or result.get("stage") or "auto_email_recovery_failed")
        # A concrete phone-confirmation page is detected before any password
        # submission. Reuse the official identity route and the escrow candidate,
        # rather than treating a two-factor recovery page as a missing mailbox.
        if code == 'recovery_phone_confirmation_required' and result.get('stage') == 'email_request':
            fresh = await self.panel.task_info(account_id)
            if (fresh.get('username') == username and fresh.get('enable_auto_disable_two_factor')
                    and 'account_login' in (fresh.get('recovery_methods') or [])):
                self.store.upsert(account_id, 'running', 'Apple 要求确认电话号码，正在通过生日和密保恢复')
                identity = await run_controlled_security_rollback(
                    account_id, panel=self.panel, account_client=self.executor.client,
                    store=self.store, identity_recovery=True,
                )
                if identity.get('status') == 'success':
                    message = '已通过生日和密保关闭双重认证，新密码已同步并通过重新登录核验'
                    self.store.log(account_id, 'email_recovery', 'success', message)
                    return True, message, None, None
                identity_code = str(identity.get('error_code') or 'security_identity_recovery_failed')
                message = f'Apple 电话号码确认后的身份恢复未完成（{identity_code}），账号已冻结'
                self.store.log(account_id, 'email_recovery', 'failed', message)
                return False, message, None, identity_code
            message = 'Apple 要求确认电话号码；生日/密保恢复或自动关闭双重认证未授权，账号已冻结'
            self.store.log(account_id, 'email_recovery', 'failed', message)
            return False, message, None, code
        if info.get('_recovery_reason') == 'two_factor' and code in {'two_factor', 'recovery_wait_required', 'recovery_email_unavailable'}:
            requirements = {
                'two_factor': 'Apple 仍要求受信任设备或电话号码验证，当前邮箱无法单独完成恢复',
                'recovery_wait_required': 'Apple 要求通过官方账户恢复流程并等待审核',
                'recovery_email_unavailable': 'Apple 未提供可用的邮箱重设入口',
            }
            message = requirements[code] + '，账号已停用，需完成官方验证'
            self.store.log(account_id, 'email_recovery', 'failed', message)
            return False, message, None, 'two_factor_verification_required'
        message = f"{reason}，邮件恢复未完成（{code}），账号已冻结"
        self.store.log(account_id, "email_recovery", "failed", message)
        return False, message, None, code

    async def _refresh_lock(self, account_id: int, token: str):
        while True:
            await asyncio.sleep(max(settings.account_lock_ttl // 3, 10))
            if not await self.queue.extend_lock(account_id, token, settings.account_lock_ttl):
                return

    async def loop(self):
        while True:
            item = await self.queue.pop()
            if item:
                await self.run_one(int(item["account_id"]))
