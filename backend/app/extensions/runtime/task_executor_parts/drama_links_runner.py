"""v2.66.0: 追剧多链接/零链接自动搜源、115 单集多链补存队列消费与结果树合并。"""

from __future__ import annotations

import json
import logging
import re
from datetime import datetime, timedelta, timezone
from typing import Any

from treelib import Tree

from app.core.errors import bad_request
from app.extensions.runtime.adapter_registry import AdapterRegistry
from app.extensions.runtime.drama_executor import SkipTask
from app.extensions.runtime.execution_log import ExecutionLog
from app.models.task import Task
from app.models.task_execution import TaskExecution
from app.services.drama_share_autoupdate import is_115_auto_update_task, resolve_drama_shareurl_update
from app.services.task_share_links import (
    STATUS_INVALID,
    STATUS_OK,
    load_share_links,
    mark_link_status,
    pick_run_link_candidates,
)

SHARE_LINK_STAGES = {"share_parse", "get_stoken", "fetch_share_items"}
logger = logging.getLogger(__name__)


def _te_mod():
    from app.extensions.runtime import task_executor

    return task_executor


class TaskDramaLinksMixin:
    def _prepare_zero_link_drama_backfill(
        self,
        *,
        task: Task,
        task_data: dict[str, Any],
        log: ExecutionLog,
        persist_execution: bool,
    ) -> tuple[bool, TaskExecution | None]:
        """INV-07: 零链接追剧任务必须在选账号适配器前先完成自动搜源回填，避免无链接时误报「没有可用的驱动账号」。"""
        is_drama_task = str(task_data.get("task_type") or "drama").strip().lower() in ("drama", "generic", "")
        if not is_drama_task:
            return False, None

        task_id = int(getattr(task, "id", 0) or 0)
        payload_urls = task_data.get("shareurls")
        if task_id <= 0 and isinstance(payload_urls, list) and payload_urls:
            candidates = list(dict.fromkeys(str(x or "").strip() for x in payload_urls if str(x or "").strip()))
        else:
            candidates = pick_run_link_candidates(task)
        active_url = str(task_data.get("shareurl") or "").strip()
        if not candidates and active_url:
            candidates = [active_url]
        if candidates:
            return False, None

        task_data["_zero_link_backfill_attempted"] = True
        log.set_stage("auto_search_backfill")
        log.section("零链接自动搜源")

        backfill: dict[str, Any] = {}
        if task_id > 0:
            def _run_backfill_tx(db: Session) -> dict[str, Any]:
                db_task = db.get(Task, task_id)
                if db_task is None:
                    return {"updated": False, "reason": "task_not_found"}
                res = _te_mod().resolve_drama_shareurl_update(
                    db,
                    db_task,
                    respect_toggle=False,
                    trigger="task_run",
                )
                return {
                    **(res or {}),
                    "db_shareurl": str(getattr(db_task, "shareurl", "") or "").strip(),
                    "db_account_name": getattr(db_task, "account_name", None),
                    "db_savepath": str(getattr(db_task, "savepath", "") or "").strip(),
                    "db_extra_json": getattr(db_task, "extra_json", None),
                }

            try:
                backfill = self._write_with_session(_run_backfill_tx) or {}
            except Exception as exc:
                log.line(f"WARN: 自动搜源异常 err={exc}")
                backfill = {"updated": False, "reason": f"error:{type(exc).__name__}"}

            new_url = str(backfill.get("new_shareurl") or backfill.get("db_shareurl") or "").strip()
            if new_url:
                task_data["shareurl"] = new_url
                task_data["shareurls"] = [new_url]
                try:
                    task.shareurl = new_url
                except Exception as exc:
                    logger.debug("sync task.shareurl skipped: %s", exc)
                db_acc = str(backfill.get("db_account_name") or "").strip() or None
                if db_acc:
                    task_data["account_name"] = db_acc
                    try:
                        task.account_name = db_acc
                    except Exception as exc:
                        logger.debug("sync task.account_name skipped: %s", exc)
                db_sp = str(backfill.get("db_savepath") or "").strip()
                old_sp = str(task_data.get("savepath") or "").strip()
                if db_sp and db_sp != old_sp:
                    task_data["savepath"] = db_sp
                    try:
                        task.savepath = db_sp
                    except Exception as exc:
                        logger.debug("sync task.savepath skipped: %s", exc)
                    log.line(f"OK: 跨盘自动重锚保存路径 {old_sp} -> {db_sp}")
                db_extra_json = backfill.get("db_extra_json")
                if isinstance(db_extra_json, str) and db_extra_json.strip():
                    try:
                        task.extra_json = db_extra_json
                        parsed_ex = json.loads(db_extra_json)
                        if isinstance(parsed_ex, dict):
                            merged_extra = dict(task_data.get("extra") or {})
                            merged_extra.update(parsed_ex)
                            task_data["extra"] = merged_extra
                    except Exception as exc:
                        logger.debug("sync task.extra_json skipped: %s", exc)
                log.line(f"OK: 自动搜源命中并回填分享链接 {new_url}")
                return True, None

            reason = str(backfill.get("reason") or "no_candidates").strip()
            log.line(f"提示: 暂未搜到可用分享链接（{reason}）")
        else:
            reason = "unsaved_zero_link"
            log.line("提示: 临时运行未填写分享链接")

        auto_search_enabled = bool(((task_data.get("extra") or {}).get("auto_search") or {}).get("enabled"))
        if auto_search_enabled:
            status = "skipped"
            if task_id > 0:
                message = f"暂未搜到可用分享链接（{reason}），等待下轮自动搜源"
            else:
                message = "暂未填写分享链接，请先保存任务后由后台自动搜源"
        else:
            status = "failed"
            message = "没有可用的分享链接"

        log.set_stage("end")
        log.section("程序结束")
        finished_at_local = datetime.now(timezone.utc).replace(tzinfo=None)
        duration_s = (finished_at_local - log.started_at).total_seconds()
        log.line(f"状态: {status}")
        log.line(f"运行时长: {duration_s:.2f}s")
        execution = TaskExecution(
            task_id=task_id,
            status=status,
            started_at=log.started_at,
            finished_at=finished_at_local,
            message=message,
            stage="auto_search_backfill",
            run_log=log.render(),
            adapter_snapshot=json.dumps({}, ensure_ascii=False),
            plugins_snapshot=json.dumps([], ensure_ascii=False),
        )
        if not persist_execution:
            execution.id = 0
            return False, execution
        self._persist_execution_detached(execution)
        return False, execution

    def _execute_drama_all_links(
        self,
        *,
        task: Task,
        task_data: dict[str, Any],
        adapter: Any,
        log: ExecutionLog,
        persist_execution: bool,
    ) -> Tree:
        task_id = int(getattr(task, "id", 0) or 0)
        persist_links = bool(persist_execution and task_id > 0)

        payload_urls = task_data.get("shareurls")
        if task_id <= 0 and isinstance(payload_urls, list) and payload_urls:
            candidates = list(dict.fromkeys(str(x or "").strip() for x in payload_urls if str(x or "").strip()))
        else:
            candidates = pick_run_link_candidates(task)
        active_url = str(task_data.get("shareurl") or "").strip()
        if not candidates:
            candidates = [active_url] if active_url else []
        if not candidates and task_id > 0 and not task_data.get("_zero_link_backfill_attempted"):
            # F-073: 零链接任务执行时先尝试即时自动搜源回填链接（兜底直调路径）
            log.set_stage("auto_search_backfill")
            log.section("零链接自动搜源")
            try:
                backfill = self._write_with_session(
                    lambda db: resolve_drama_shareurl_update(db, db.get(Task, task_id), respect_toggle=False)
                    if db.get(Task, task_id) is not None
                    else {"updated": False}
                )
                new_url = str((backfill or {}).get("new_shareurl") or "").strip()
                if new_url:
                    candidates = [new_url]
                    active_url = new_url
                    task_data["shareurl"] = new_url
                    log.line(f"OK: 自动搜源命中并回填分享链接 {new_url}")
                else:
                    log.line(f"提示: 暂未搜到可用分享链接（{backfill.get('reason') or 'no_candidates'}）")
            except Exception as exc:
                log.line(f"WARN: 自动搜源异常 err={exc}")
        if not candidates:
            if bool((task_data.get("extra") or {}).get("auto_search", {}).get("enabled")):
                raise SkipTask("暂未搜到可用分享链接，等待下轮自动搜源")
            raise bad_request("TASK_SHAREURL_INVALID", "没有可用的分享链接")

        total = len(candidates)
        
        original_startfid = str(task_data.get("startfid") or "").strip()

        # 本次运行前已是 invalid 的链接：全部链接都失效时 pick_run_link_candidates 会回退为重试活跃链接，
        # 仅对「本次新失效」的链接发通知，避免同一条失效链接每轮调度重复推送
        previously_invalid: set[str] = set()
        if task_id > 0:
            try:
                previously_invalid = {
                    str(x.get("url") or "").strip()
                    for x in load_share_links(task)
                    if str(x.get("status") or "") == STATUS_INVALID
                }
            except Exception:
                previously_invalid = set()

        trees: list[Tree] = []
        summaries: list[str] = []
        transfer_total = 0
        changed_dirs: list[str] = []
        history_entries: list[Any] = []
        ok_count = 0
        last_exc: Exception | None = None
        last_stage = ""
        last_message = ""
        newly_invalid_links: list[dict[str, str]] = []
        round_saved_ep_keys: set[str] = set()

        for index, url in enumerate(candidates, start=1):
            task_data["shareurl"] = url
            task_data["_failover_attempted"] = index
            task_data["quality_saved_ep_keys"] = set(round_saved_ep_keys)
            is_active_link = bool(active_url) and url == active_url
            task_data["startfid"] = original_startfid if is_active_link else ""
            if total > 1:
                log.set_stage("execute_drama")
                log.section(f"分享链接 {index}/{total}")
                log.line(f"链接: {url}")
                if original_startfid and not is_active_link:
                    log.line("说明: 非主链接不应用起始文件（startfid 仅对主链接有效）")
            try:
                tree = self._execute_drama_task(adapter, task_data, log)
            except SkipTask:
                raise
            except Exception as exc:
                stage = log.stage or "unknown"
                message = str(exc).strip() or type(exc).__name__
                last_exc, last_stage, last_message = exc, stage, message
                if stage in SHARE_LINK_STAGES and persist_links:
                    try:
                        self._write_with_session(
                            lambda db: mark_link_status(
                                db, task_id, url, status=STATUS_INVALID, reason=f"阶段={stage}：{message}"
                            )
                        )
                    except Exception:
                        logger.warning("标记失效链接状态失败 task_id=%s url=%s", task_id, url)
                    if url not in previously_invalid:
                        newly_invalid_links.append({"url": url, "reason": f"阶段={stage}：{message}"})
                log.line(f"FAIL: 阶段={stage} {message}")
                if index < total:
                    log.line("继续处理下一条链接")
                continue

            ok_count += 1
            trees.append(tree)
            if isinstance(getattr(tree, "_quality_state", None), dict):
                task_data["quality_state"] = getattr(tree, "_quality_state")
            for epk in (getattr(tree, "_quality_saved_ep_keys", None) or ()):
                epk_str = str(epk or "").strip()
                if epk_str:
                    round_saved_ep_keys.add(epk_str)
            count = int(getattr(tree, "_transfer_count", 0) or 0)
            transfer_total += count
            for item in (getattr(tree, "_changed_relative_dirs", None) or []):
                if item not in changed_dirs:
                    changed_dirs.append(item)
            raw_entries = getattr(tree, "_transferred_history_entries", None)
            if isinstance(raw_entries, list):
                history_entries.extend(raw_entries)
            if total > 1:
                log.line(f"OK: 本链接新增 {count} 个文件")
                summaries.append(f"【链接 {index}/{total}】{url}\n{str(tree)}")
            if persist_links:
                try:
                    self._write_with_session(lambda db: mark_link_status(db, task_id, url, status=STATUS_OK))
                except Exception:
                    logger.warning("标记可用链接状态失败 task_id=%s url=%s", task_id, url)

        ctx = {
            "trees": trees,
            "summaries": summaries,
            "transfer_total": transfer_total,
            "changed_dirs": changed_dirs,
            "history_entries": history_entries,
            "ok_count": ok_count,
            "last_exc": last_exc,
            "last_stage": last_stage,
            "last_message": last_message,
            "newly_invalid_links": newly_invalid_links,
            "round_saved_ep_keys": round_saved_ep_keys,
        }
        self._consume_pending_episode_share_queue(
            task=task,
            task_id=task_id,
            task_data=task_data,
            adapter=adapter,
            log=log,
            persist_links=persist_links,
            ctx=ctx,
        )
        return self._merge_drama_link_trees(
            task=task,
            task_id=task_id,
            task_data=task_data,
            total=total,
            log=log,
            ctx=ctx,
        )

    def _consume_pending_episode_share_queue(
        self,
        *,
        task: Task,
        task_id: int,
        task_data: dict[str, Any],
        adapter: Any,
        log: ExecutionLog,
        persist_links: bool,
        ctx: dict[str, Any],
    ) -> None:
        trees = ctx["trees"]
        summaries = ctx["summaries"]
        changed_dirs = ctx["changed_dirs"]
        history_entries = ctx["history_entries"]
        round_saved_ep_keys = ctx["round_saved_ep_keys"]
        transfer_total = int(ctx["transfer_total"])
        ok_count = int(ctx["ok_count"])
        # v2.61.3 (WP-2.2): 消费 115 单集多链补存队列（升序有界 <=6 条/次，跳过已入库与 >7 天过期项，单条异常不死锁队列）
        extra_for_q = task_data.get("extra") if isinstance(task_data.get("extra"), dict) else {}
        raw_ep_queue = extra_for_q.get("pending_episode_share_queue")
        if isinstance(raw_ep_queue, list) and raw_ep_queue:
            now_q_utc = datetime.now(timezone.utc)
            expire_cutoff = now_q_utc - timedelta(days=7)
            valid_queue_items: list[dict[str, Any]] = []
            for q_it in raw_ep_queue:
                if not isinstance(q_it, dict):
                    continue
                q_url = str(q_it.get("url") or "").strip()
                if not q_url:
                    continue
                q_at_raw = str(q_it.get("queued_at") or "").strip()
                if q_at_raw:
                    try:
                        q_dt = datetime.fromisoformat(q_at_raw.replace("Z", "+00:00"))
                        if q_dt.tzinfo is None:
                            q_dt = q_dt.replace(tzinfo=timezone.utc)
                        if q_dt < expire_cutoff:
                            continue
                    except ValueError:
                        logger.debug("pending_episode_share_queue parse queued_at skipped: %s", q_at_raw)
                try:
                    q_sn = max(1, int(q_it.get("season") or 1))
                    q_ep = max(0, int(q_it.get("episode") or 0))
                except (TypeError, ValueError):
                    q_sn, q_ep = 1, 0
                valid_queue_items.append({**q_it, "url": q_url, "season": q_sn, "episode": q_ep})

            valid_queue_items.sort(key=lambda item: (int(item["season"]), int(item["episode"])))
            remaining_queue = list(valid_queue_items)

            def _extract_known_se_pairs() -> set[tuple[int, int]]:
                pairs: set[tuple[int, int]] = set()
                for key_item in (task_data.get("library_existing_episodes") or ()):
                    if isinstance(key_item, (list, tuple)):
                        if len(key_item) >= 3 and str(key_item[0]) == "se":
                            s1, s2 = str(key_item[1]).strip(), str(key_item[2]).strip()
                            if s1.isdigit() and s2.isdigit():
                                pairs.add((int(s1), int(s2)))
                        elif len(key_item) == 2:
                            s1, s2 = str(key_item[0]).strip(), str(key_item[1]).strip()
                            if s1.isdigit() and s2.isdigit():
                                pairs.add((int(s1), int(s2)))
                for epk_s in round_saved_ep_keys:
                    m_se = re.search(r"S(\d+)E(\d+)", str(epk_s or ""), re.I)
                    if m_se:
                        pairs.add((int(m_se.group(1)), int(m_se.group(2))))
                return pairs

            def _persist_pending_queue(new_q: list[dict[str, Any]], *, new_active_url: str = "") -> None:
                extra_for_q["pending_episode_share_queue"] = list(new_q)
                if not new_q:
                    extra_for_q.pop("pending_episode_share_queue", None)
                if not persist_links or task_id <= 0:
                    return
                try:
                    def _write_q(db: Session) -> None:
                        t_row = db.get(Task, task_id)
                        if t_row is None:
                            return
                        try:
                            ex_obj = json.loads(t_row.extra_json) if t_row.extra_json else {}
                        except (TypeError, ValueError):
                            ex_obj = {}
                        if not isinstance(ex_obj, dict):
                            ex_obj = {}
                        if new_q:
                            ex_obj["pending_episode_share_queue"] = list(new_q)
                        else:
                            ex_obj.pop("pending_episode_share_queue", None)
                        t_row.extra_json = json.dumps(ex_obj, ensure_ascii=False)
                        if new_active_url:
                            from app.services.task_share_links import replace_active_link

                            replace_active_link(db, t_row, new_active_url, source="auto_search")

                    self._write_with_session(_write_q)
                except Exception as pq_exc:
                    logger.warning("持久化单集补存队列失败 task_id=%s err=%s", task_id, pq_exc)

            # 若过期项已被过滤，先落一次清理态
            if len(remaining_queue) != len(raw_ep_queue):
                _persist_pending_queue(remaining_queue)

            max_queue_consume = 6
            consumed_q = 0
            last_succeeded_queue_url = ""
            while remaining_queue and consumed_q < max_queue_consume:
                q_item = remaining_queue.pop(0)
                consumed_q += 1
                q_sn = int(q_item["season"])
                q_ep = int(q_item["episode"])
                q_url = str(q_item["url"])
                known_se = _extract_known_se_pairs()
                if q_ep > 0 and (q_sn, q_ep) in known_se:
                    log.line(f"SKIP: 单集补存队列 S{q_sn:02d}E{q_ep:02d} 已在媒体库或本轮已存，跳过")
                    _persist_pending_queue(remaining_queue)
                    continue
                log.set_stage("execute_drama")
                log.section(f"单集队列补存 S{q_sn:02d}E{q_ep:02d} ({consumed_q}/{min(len(valid_queue_items), max_queue_consume)})")
                log.line(f"链接: {q_url}")
                task_data["shareurl"] = q_url
                task_data["startfid"] = ""
                task_data["quality_saved_ep_keys"] = set(round_saved_ep_keys)
                try:
                    q_tree = self._execute_drama_task(adapter, task_data, log)
                except SkipTask as q_skip:
                    log.line(f"SKIP: 单集队列 S{q_sn:02d}E{q_ep:02d} 跳过：{q_skip}")
                    _persist_pending_queue(remaining_queue)
                    continue
                except Exception as q_exc:
                    log.line(f"WARN: 单集队列 S{q_sn:02d}E{q_ep:02d} 失败，继续下一条：{q_exc}")
                    logger.warning("单集补存队列消费失败 task_id=%s S%02dE%02d url=%s err=%s", task_id, q_sn, q_ep, q_url, q_exc)
                    _persist_pending_queue(remaining_queue)
                    continue

                ok_count += 1
                trees.append(q_tree)
                last_succeeded_queue_url = q_url
                if isinstance(getattr(q_tree, "_quality_state", None), dict):
                    task_data["quality_state"] = getattr(q_tree, "_quality_state")
                for epk in (getattr(q_tree, "_quality_saved_ep_keys", None) or ()):
                    epk_str = str(epk or "").strip()
                    if epk_str:
                        round_saved_ep_keys.add(epk_str)
                if q_ep > 0:
                    round_saved_ep_keys.add(f"S{q_sn:02d}E{q_ep:02d}")
                q_cnt = int(getattr(q_tree, "_transfer_count", 0) or 0)
                transfer_total += q_cnt
                for item_dir in (getattr(q_tree, "_changed_relative_dirs", None) or []):
                    if item_dir not in changed_dirs:
                        changed_dirs.append(item_dir)
                q_hist = getattr(q_tree, "_transferred_history_entries", None)
                if isinstance(q_hist, list):
                    history_entries.extend(q_hist)
                summaries.append(f"【队列 S{q_sn:02d}E{q_ep:02d}】{q_url}\n{str(q_tree)}")
                log.line(f"OK: 单集队列 S{q_sn:02d}E{q_ep:02d} 完成（新增 {q_cnt} 个文件）")
                _persist_pending_queue(remaining_queue, new_active_url=last_succeeded_queue_url)

            if last_succeeded_queue_url:
                task_data["shareurl"] = last_succeeded_queue_url
                try:
                    task.shareurl = last_succeeded_queue_url
                except Exception as set_exc:
                    logger.debug("sync in-memory task.shareurl skipped: %s", set_exc)

        ctx["transfer_total"] = transfer_total
        ctx["ok_count"] = ok_count

    def _merge_drama_link_trees(
        self,
        *,
        task: Task,
        task_id: int,
        task_data: dict[str, Any],
        total: int,
        log: ExecutionLog,
        ctx: dict[str, Any],
    ) -> Tree:
        trees = ctx["trees"]
        summaries = ctx["summaries"]
        transfer_total = int(ctx["transfer_total"])
        changed_dirs = ctx["changed_dirs"]
        history_entries = ctx["history_entries"]
        ok_count = int(ctx["ok_count"])
        last_exc = ctx["last_exc"]
        last_stage = str(ctx["last_stage"] or "")
        last_message = str(ctx["last_message"] or "")
        newly_invalid_links = ctx["newly_invalid_links"]
        round_saved_ep_keys = ctx["round_saved_ep_keys"]
        # 在 not trees 提前抛异常之前先落存，使「全部链接失败」的执行也能带上失效链接明细
        setattr(task, "_runtime_invalid_links", newly_invalid_links)
        setattr(task, "_runtime_link_total", total)
        setattr(task, "_runtime_link_ok_count", ok_count)

        if not trees:
            log.set_stage(last_stage or "execute_drama")
            raise last_exc if last_exc is not None else RuntimeError("没有可用的分享链接")

        if total > 1:
            log.set_stage("execute_drama")
            log.section("多链接汇总")
            log.line(f"链接数: {total}  成功: {ok_count}  失败: {total - ok_count}")
            log.line(f"本次新增文件合计: {transfer_total}")
            if last_message and ok_count < total:
                log.line(f"最后一条失败原因: 阶段={last_stage} {last_message}")

        # 以首个成功的 tree 为载体，合并全部链接的结果，
        # 使下游（插件触发、通知、lsdir 定向刷新、联动同步、转存历史）拿到的是汇总结果
        merged = trees[0]
        setattr(merged, "_transfer_count", transfer_total)
        setattr(merged, "_changed_relative_dirs", changed_dirs)
        if history_entries:
            setattr(merged, "_transferred_history_entries", history_entries)
        if len(summaries) > 1:
            setattr(merged, "_combined_summary", "\n\n".join(summaries))
        merged_partial_reason = next((getattr(t, "_partial_reason", None) for t in trees if getattr(t, "_partial_reason", None)), None)
        merged_partial_message = next((getattr(t, "_partial_message", None) for t in trees if getattr(t, "_partial_message", None)), None)
        merged_missing_episodes: list[str] = []
        merged_risk_count = 0
        merged_risk_names: list[str] = []
        merged_waiting_ep_keys: set[str] = set()
        merged_saved_ep_keys: set[str] = set(round_saved_ep_keys)
        merged_quality_dirty = False
        merged_quality_state = None
        merged_upgrade_count = 0
        merged_upgraded_details: list[dict[str, Any]] = []
        for t in trees:
            for ep in (getattr(t, "_missing_episodes", None) or []):
                if ep not in merged_missing_episodes:
                    merged_missing_episodes.append(ep)
            merged_risk_count += int(getattr(t, "_risk_file_count", 0) or 0)
            for rn in (getattr(t, "_risk_file_names", None) or []):
                if rn not in merged_risk_names:
                    merged_risk_names.append(rn)
            for wk in (getattr(t, "_quality_waiting_ep_keys", None) or ()):
                wk_str = str(wk or "").strip()
                if wk_str:
                    merged_waiting_ep_keys.add(wk_str)
            for sk in (getattr(t, "_quality_saved_ep_keys", None) or ()):
                sk_str = str(sk or "").strip()
                if sk_str:
                    merged_saved_ep_keys.add(sk_str)
            if bool(getattr(t, "_quality_state_dirty", False)):
                merged_quality_dirty = True
            if isinstance(getattr(t, "_quality_state", None), dict):
                merged_quality_state = getattr(t, "_quality_state")
            merged_upgrade_count += int(getattr(t, "_quality_upgrade_count", 0) or 0)
            raw_up = getattr(t, "_quality_upgraded_details", None)
            if isinstance(raw_up, list):
                merged_upgraded_details.extend(raw_up)
        effective_merged_waiting = merged_waiting_ep_keys - merged_saved_ep_keys
        merged_quality_waiting = len(effective_merged_waiting)
        if isinstance(merged_quality_state, dict) and merged_saved_ep_keys:
            from app.services.drama_quality_policy import prune_quality_state

            merged_quality_state = prune_quality_state(
                merged_quality_state,
                saved_ep_keys=merged_saved_ep_keys,
                now_utc=task_data.get("quality_now_utc"),
            )
        setattr(merged, "_partial_reason", merged_partial_reason)
        setattr(merged, "_partial_message", merged_partial_message)
        setattr(merged, "_missing_episodes", merged_missing_episodes)
        setattr(merged, "_risk_file_count", merged_risk_count)
        setattr(merged, "_risk_file_names", merged_risk_names)
        setattr(merged, "_quality_waiting_count", merged_quality_waiting)
        setattr(merged, "_quality_waiting_ep_keys", sorted(effective_merged_waiting))
        setattr(merged, "_quality_saved_ep_keys", sorted(merged_saved_ep_keys))
        setattr(merged, "_quality_state_dirty", merged_quality_dirty)
        setattr(merged, "_quality_upgrade_count", merged_upgrade_count)
        setattr(merged, "_quality_upgraded_details", merged_upgraded_details)
        if merged_quality_state is not None:
            setattr(merged, "_quality_state", merged_quality_state)
        return merged

    def _attach_link_runtime_meta(self, execution: Any, task: Any) -> None:
        """把多链接与画质等待/洗版运行明细搬到 execution，供通知层（build_task_section）读取。"""
        raw = getattr(task, "_runtime_invalid_links", None)
        setattr(execution, "_invalid_links", list(raw) if isinstance(raw, list) else [])
        setattr(execution, "_link_total", int(getattr(task, "_runtime_link_total", 0) or 0))
        setattr(execution, "_link_ok_count", int(getattr(task, "_runtime_link_ok_count", 0) or 0))
        rt_tree = getattr(task, "_runtime_tree", None)
        waiting_count = int(getattr(rt_tree, "_quality_waiting_count", 0) or 0) if rt_tree is not None else 0
        waiting_eps = list(getattr(rt_tree, "_quality_waiting_ep_keys", None) or []) if rt_tree is not None else []
        upgrade_count = int(getattr(rt_tree, "_quality_upgrade_count", 0) or 0) if rt_tree is not None else 0
        raw_upgrades = getattr(rt_tree, "_quality_upgraded_details", None) if rt_tree is not None else None
        upgraded_details = [dict(x) for x in raw_upgrades if isinstance(x, dict)] if isinstance(raw_upgrades, list) else []
        deadlines: dict[str, str] = {}
        q_state = getattr(rt_tree, "_quality_state", None) if rt_tree is not None else None
        if isinstance(q_state, dict):
            pending_map = q_state.get("pending_episodes")
            if isinstance(pending_map, dict):
                for ep_k, entry in pending_map.items():
                    if isinstance(entry, dict) and entry.get("wait_deadline"):
                        deadlines[str(ep_k)] = str(entry.get("wait_deadline"))
        setattr(execution, "_quality_waiting_count", waiting_count)
        setattr(execution, "_quality_waiting_ep_keys", waiting_eps)
        setattr(execution, "_quality_upgrade_count", upgrade_count)
        setattr(execution, "_quality_upgraded_details", upgraded_details)
        setattr(execution, "_quality_pending_deadlines", deadlines)
