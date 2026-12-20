"""CLI entrypoint and interactive Terminal Voice Console for VoicePilot."""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from voicepilot import __version__
from voicepilot.config import (
    PERMISSION_POLICIES,
    save_permission_policy,
    VoicePilotSettings,
    diagnose_providers,
    load_config,
    sync_config_sessions,
)
from voicepilot.models import EffortLevel, InboxItem, Provider, SessionConfig, SessionStatus
from voicepilot.orchestrator import VoicePilotOrchestrator
from voicepilot.store import StateStore, is_pid_alive
from voicepilot.voice import VoiceEngine


# ANSI styling helpers (gracefully disabled when NO_COLOR is set or non-TTY)
def _use_color() -> bool:
    return sys.stdout.isatty() and not os.environ.get("NO_COLOR")


def _c(text: str, code: str) -> str:
    if not _use_color():
        return text
    return f"\033[{code}m{text}\033[0m"


STATUS_BADGES = {
    SessionStatus.IDLE: ("● 空闲", "32"),
    SessionStatus.RUNNING: ("↻ 执行中", "36"),
    SessionStatus.WAITING_APPROVAL: ("⏸ 待拍板", "33"),
    SessionStatus.ERROR: ("✖ 异常", "31"),
}

PROVIDER_LABELS = {
    Provider.ANTIGRAVITY: "Antigravity (agy)",
    Provider.CHATGPT: "ChatGPT / Codex",
    Provider.CLAUDE: "Claude Code",
    Provider.MOCK: "Mock Agent",
}


def _build_orchestrator(
    config_path: Optional[str] = None,
    db_path: Optional[str] = None,
    no_speak: bool = False,
    auto_sync: bool = True,
) -> VoicePilotOrchestrator:
    settings: VoicePilotSettings = load_config(config_path)
    if db_path:
        settings.db_path = db_path
    if no_speak:
        settings.auto_speak = False

    store = StateStore(db_path=settings.db_path)
    if settings.sessions:
        sync_config_sessions(settings, store)

    voice = VoiceEngine(
        tts_engine=settings.tts_engine,
        rate=settings.tts_rate,
        voice=settings.tts_voice,
        stt_engine=settings.stt_engine,
        dry_run=not settings.auto_speak,
    )
    orch = VoicePilotOrchestrator(store=store, settings=settings, voice=voice)
    if auto_sync and not db_path:
        try:
            orch.sync_sessions()
        except Exception:
            pass
    return orch


def _render_unresolved_alert_lines(audit: Dict[str, Any], *, boxed: bool = False) -> List[str]:
    tasks = audit.get("unresolved_tasks") or []
    if not tasks:
        return []
    prefix = "│ " if boxed else ""
    lines: List[str] = []
    header = (
        f"⚠️  未闭环任务告警 (unresolved_tasks={len(tasks)}) — "
        "严禁静默遗忘！请重试或确认后执行 `voxtower resolve`"
    )
    lines.append(f"{prefix}{_c(header, '1;31')}")
    for t in tasks:
        sname = t["session_name"]
        reason = t["reason"]
        err = (t.get("last_error") or "").replace("\n", " ").strip()[:160]
        prompt = (t.get("last_prompt") or "").replace("\n", " ").strip()[:120]
        lines.append(
            f"{prefix}  • [{_c(sname, '1;31')}] reason={reason} | status={t['session_status']} | failed_at={t.get('failed_at') or '-'}"
        )
        if prompt:
            lines.append(f"{prefix}      原指令: {prompt}")
        if err:
            lines.append(f"{prefix}      错误/中断: {err}")
        if t.get("partial_output_preview"):
            preview = t["partial_output_preview"].replace("\n", " ")[:140]
            lines.append(f"{prefix}      中断前输出: {preview}")
        lines.append(f"{prefix}      建议: {t.get('suggested_action') or f'voxtower resolve {sname}'}")
    return lines


def render_dashboard(orch: VoicePilotOrchestrator, last_feedback: Optional[str] = None) -> str:
    audit = orch.audit_unresolved_tasks()
    sessions = orch.list_sessions()
    pending = orch.store.pending_count()
    current: Optional[InboxItem] = orch.store.get_current_reading()
    tts_state = "🔊 开启" if (orch.settings.auto_speak and not orch.voice.dry_run) else "🔇 静音"

    lines: List[str] = []
    unresolved_badge = (
        f" ── ⚠️ 未闭环: {audit['unresolved_count']} 条"
        if audit["has_unresolved"]
        else ""
    )
    header = (
        f"╭─ VoicePilot v{__version__} ── 总控: {orch.settings.orchestrator_provider.value} "
        f"── 语音播报: {tts_state} ── FIFO 待播队列: {pending} 条{unresolved_badge} ─╮"
    )
    lines.append(_c(header, "1;36"))

    if not sessions:
        lines.append("│ 尚未挂载任何项目对话。可用指令添加：                                         │")
        lines.append("│   添加项目 demo 路径 ~/Desktop 使用 antigravity                              │")
        lines.append("│   或命令行: voicepilot add backend --provider chatgpt --dir ~/code/api       │")
    else:
        lines.append(_c("│ [纳管项目对话 Workers]", "1"))
        for idx, s in enumerate(sessions, start=1):
            badge_txt, color = STATUS_BADGES.get(s.status, (s.status.value, "0"))
            badge = _c(f"{badge_txt:<7}", color)
            model_txt = s.model or "default"
            effort_txt = s.effort.value
            proj_short = s.project_dir.replace(str(Path.home()), "~")
            lines.append(
                f"│  [{idx}] {_c(f'{s.name:<12}', '1')} "
                f"{s.provider.value:<12} model={_c(f'{model_txt:<14}', '35')} "
                f"effort={_c(f'{effort_txt:<6}', '33')} {badge}  {proj_short}"
            )

    if audit["has_unresolved"]:
        lines.append("├──────────────────────────────────────────────────────────────────────────────┤")
        lines.extend(_render_unresolved_alert_lines(audit, boxed=True))

    lines.append("├──────────────────────────────────────────────────────────────────────────────┤")
    if current:
        lines.append(
            _c(
                f"│ 📻 当前处理消息 (#{current.id} | {current.session_name} / {current.provider.value} "
                f"| 状态: {current.event_type.value} | 队列剩余: {pending} 条)",
                "1;33",
            )
        )
        lines.append(f"│    摘要: {current.spoken_summary}")
    else:
        if pending > 0:
            lines.append(_c(f"│ 📬 收件箱有 {pending} 条新返回排队中！直接按 [回车] 或输入 n 播报下一条。", "1;32"))
        else:
            lines.append("│ 📭 当前收件箱队列为空。可直接语音/输入派活，例如：")
            lines.append("│    “让 paper 总结目录结构；把 paper 思考强度改成高”")

    if last_feedback:
        lines.append("├──────────────────────────────────────────────────────────────────────────────┤")
        for fb_line in last_feedback.splitlines():
            lines.append(f"│ ⚡ {fb_line}")

    lines.append("├──────────────────────────────────────────────────────────────────────────────┤")
    lines.append(
        "│ 快捷键: [Enter/n] 播报下一条  [s] 跳过  [r] 重念  [d] 展开原文  [m] 静音切换  [q] 退出 │"
    )
    lines.append(_c("╰──────────────────────────────────────────────────────────────────────────────╯", "1;36"))
    return "\n".join(lines)


def cmd_policy(args: argparse.Namespace) -> int:
    try:
        if args.policy != "status":
            save_permission_policy(args.policy, args.config)
        print(f"permission_policy = {load_config(args.config).permission_policy}")
        return 0
    except OSError as exc:
        print(str(exc), file=sys.stderr)
        return 2


def cmd_doctor(_args: argparse.Namespace) -> int:
    print(_c(f"VoicePilot v{__version__} 环境与订阅复用自检 (Doctor)", "1;36"))
    print("─" * 78)
    for h in diagnose_providers(load_config(_args.config)):
        label = PROVIDER_LABELS.get(h.provider, h.provider.value)
        inst = _c("已安装", "32") if h.installed else _c("未检测到 CLI", "33")
        auth = _c(f"已就绪 ({h.auth_method})", "32") if h.authenticated else _c("未登录/未配置", "33")
        print(f"• {label:<20} | 安装: {inst} | 认证: {auth}")
        if h.binary_path:
            print(f"    路径: {h.binary_path}")
        if h.detail:
            print(f"    详情: {h.detail}")
        if h.setup_hint and not h.authenticated:
            print(f"    👉 指引: {h.setup_hint}")
    print("─" * 78)
    tts_ok = Path("/usr/bin/say").exists() or sys.platform != "darwin"
    print(f"• 本地免 Key 语音播报 (TTS): {_c('已就绪 (/usr/bin/say)', '32') if tts_ok else '可用跨平台回退'}")
    return 0


def cmd_sync(args: argparse.Namespace) -> int:
    orch = _build_orchestrator(args.config, args.db, no_speak=True, auto_sync=False)
    info = orch.sync_sessions()
    print(f"🔄 自动扫描完成：发现 {info['discovered_count']} 个本机会话，新接管 {info['adopted_count']} 个，当前共管理 {info['total_sessions']} 个会话。")
    print(render_dashboard(orch))
    return 0


def cmd_add(args: argparse.Namespace) -> int:
    orch = _build_orchestrator(args.config, args.db, no_speak=True)
    session = orch.register_session(
        name=args.name,
        provider=args.provider,
        project_dir=args.dir,
        model=args.model,
        effort=args.effort,
        mode=args.mode,
    )
    print(
        f"✅ 已注册会话 [{session.name}] -> provider={session.provider.value}, "
        f"dir={session.project_dir}, model={session.model or 'default'}, effort={session.effort.value}"
    )
    return 0


def cmd_set(args: argparse.Namespace) -> int:
    orch = _build_orchestrator(args.config, args.db, no_speak=True)
    session = orch.configure_session(
        name=args.name,
        model=args.model,
        effort=args.effort,
        mode=args.mode,
        provider=args.provider,
        project_dir=args.dir,
        reset_session=args.reset,
    )
    print(
        f"✅ 已更新会话 [{session.name}] -> provider={session.provider.value}, "
        f"model={session.model or 'default'}, effort={session.effort.value}, mode={session.mode}"
    )
    return 0


def cmd_list(args: argparse.Namespace) -> int:
    orch = _build_orchestrator(args.config, args.db, no_speak=True)
    if getattr(args, "as_json", False):
        alert = orch.unresolved_alert_payload()
        sessions = [s.to_dict() for s in orch.list_sessions()]
        reading = orch.store.get_current_reading()
        payload = {
            "sessions": sessions,
            "session_count": len(sessions),
            "pending_inbox_count": orch.store.pending_count(),
            "current_reading": reading.to_dict() if reading else None,
            **alert,
        }
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0
    print(render_dashboard(orch))
    return 0


def cmd_audit(args: argparse.Namespace) -> int:
    orch = _build_orchestrator(args.config, args.db, no_speak=True, auto_sync=False)
    audit = orch.audit_unresolved_tasks(session_name=args.session)
    if getattr(args, "as_json", False):
        print(json.dumps(audit, ensure_ascii=False, indent=2))
        return 0

    if not audit["has_unresolved"]:
        scope = f"会话 [{args.session}] " if args.session else "所有会话"
        print(_c(f"✅ 零漏指令审计通过：{scope}均已闭环，无未完结异常/中断任务。", "1;32"))
        return 0

    print("─" * 78)
    for line in _render_unresolved_alert_lines(audit, boxed=False):
        print(line)
    print("─" * 78)
    return 0


def cmd_resolve(args: argparse.Namespace) -> int:
    orch = _build_orchestrator(args.config, args.db, no_speak=True, auto_sync=False)
    if getattr(args, "resolve_all", False):
        result = orch.resolve_all_unresolved_tasks(reason=args.reason)
        if getattr(args, "as_json", False):
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0
        print(
            f"✅ 已将 {result['resolved_count']} 个未闭环任务标记为已解决（剩余未闭环: {result['remaining_unresolved_count']}）。"
        )
        return 0

    if not args.session:
        print("❌ 错误: 请指定要关闭的会话名称，或传入 --all 一次性关闭所有未闭环任务。", file=sys.stderr)
        return 2

    result = orch.resolve_unresolved_task(args.session, reason=args.reason)
    if getattr(args, "as_json", False):
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    resolved = result["resolved"]
    print(
        f"✅ 已关闭会话 [{resolved['session_name']}] 的未闭环异常记录"
        f"（原因: {resolved['reason']}，剩余未闭环: {result['remaining_unresolved_count']}）。"
    )
    return 0


def _parse_iso_utc(ts: str) -> Optional[datetime]:
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except ValueError:
        return None


def _format_duration(seconds: float) -> str:
    secs = max(0.0, float(seconds))
    if secs < 60:
        return f"{secs:.1f}s"
    total = int(secs)
    hours, rem = divmod(total, 3600)
    minutes, sec = divmod(rem, 60)
    if hours > 0:
        return f"{hours}h {minutes:02d}m {sec:02d}s"
    return f"{minutes}m {sec:02d}s"


def cmd_check(args: argparse.Namespace) -> int:
    orch = _build_orchestrator(args.config, args.db, no_speak=True, auto_sync=False)
    audit = orch.audit_unresolved_tasks(session_name=args.session)
    jobs = orch.store.list_inflight_jobs(session_name=args.session, active_only=True)
    now = datetime.now(timezone.utc)

    records: List[Dict[str, Any]] = []
    for job in jobs:
        started_dt = _parse_iso_utc(job.started_at)
        hb_dt = _parse_iso_utc(job.heartbeat_at)
        elapsed_sec = max(0.0, (now - started_dt).total_seconds()) if started_dt else 0.0
        hb_age_sec = max(0.0, (now - hb_dt).total_seconds()) if hb_dt else 0.0
        alive = is_pid_alive(job.worker_pid)
        non_empty_lines = [ln for ln in (job.partial_output or "").splitlines() if ln.strip()]
        latest_progress = "\n".join(non_empty_lines[-5:])[-400:] if non_empty_lines else ""
        records.append(
            {
                "job_id": job.job_id,
                "session_name": job.session_name,
                "prompt": job.prompt,
                "worker_pid": job.worker_pid,
                "alive": alive,
                "status": job.status,
                "started_at": job.started_at,
                "heartbeat_at": job.heartbeat_at,
                "elapsed_sec": round(elapsed_sec, 2),
                "heartbeat_age_sec": round(hb_age_sec, 2),
                "partial_output_len": len(job.partial_output or ""),
                "latest_progress": latest_progress,
            }
        )

    if getattr(args, "as_json", False):
        if audit["has_unresolved"]:
            print(
                json.dumps(
                    {
                        "inflight_jobs": records,
                        "unresolved_count": audit["unresolved_count"],
                        "unresolved_tasks": audit["unresolved_tasks"],
                        "unresolved_warning": audit["unresolved_warning"],
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
        else:
            print(json.dumps(records, ensure_ascii=False, indent=2))
        return 0

    pending = orch.store.pending_count()
    if not records:
        if args.session:
            sess = orch.store.get_session(args.session)
            st = sess.status.value if sess else "unknown"
            print(f"📭 会话 [{args.session}] 当前没有运行中的任务（会话状态: {st}，FIFO 待播队列: {pending} 条）。")
        else:
            print(f"📭 当前没有运行中的任务（FIFO 待播队列: {pending} 条）。")
        if audit["has_unresolved"]:
            print("─" * 78)
            for line in _render_unresolved_alert_lines(audit, boxed=False):
                print(line)
            print("─" * 78)
        return 0

    print(_c(f"🔎 运行中任务巡检（共 {len(records)} 个，FIFO 待播队列: {pending} 条）", "1;36"))
    print("─" * 78)
    for rec in records:
        alive_txt = _c("● 存活", "32") if rec["alive"] else _c("✖ 已退出", "31")
        elapsed_txt = _format_duration(rec["elapsed_sec"])
        hb_txt = _format_duration(rec["heartbeat_age_sec"])
        print(
            f"• [{_c(rec['session_name'], '1')}] job={rec['job_id'][:8]} | "
            f"PID={rec['worker_pid']} ({alive_txt}) | 已运行: {elapsed_txt} | 最近心跳: {hb_txt}前"
        )
        prompt_preview = rec["prompt"].replace("\n", " ")[:120]
        print(f"    指令: {prompt_preview}")
        if rec["latest_progress"]:
            print(f"    最新流式进展 ({rec['partial_output_len']} chars):")
            for line in rec["latest_progress"].splitlines():
                print(f"      │ {line}")
        else:
            print("    最新流式进展: （等待子进程输出中…）")
    if audit["has_unresolved"]:
        print("─" * 78)
        for line in _render_unresolved_alert_lines(audit, boxed=False):
            print(line)
    print("─" * 78)
    return 0


def cmd_send(args: argparse.Namespace) -> int:
    orch = _build_orchestrator(args.config, args.db, no_speak=args.no_speak, auto_sync=False)
    prompt = " ".join(args.prompt).strip()
    if not prompt:
        print("错误: 指令内容不能为空。", file=sys.stderr)
        return 1

    timeout_sec = int(getattr(args, "timeout", 0) or 0)
    if getattr(args, "detach", False):
        session = orch._require_session(args.name)
        detached_cmd: List[str] = [sys.executable, "-m", "voicepilot.cli"]
        if args.config:
            detached_cmd.extend(["--config", args.config])
        if args.db:
            detached_cmd.extend(["--db", args.db])
        if args.no_speak:
            detached_cmd.append("--no-speak")
        detached_cmd.extend(["send", "--wait", "--timeout", str(timeout_sec)])
        if args.announce:
            detached_cmd.append("--announce")
        detached_cmd.extend(["--", session.name, prompt])

        env = dict(os.environ)
        src_dir = str(Path(__file__).resolve().parents[1])
        existing_pp = env.get("PYTHONPATH", "")
        if src_dir not in existing_pp.split(os.pathsep):
            env["PYTHONPATH"] = f"{src_dir}{os.pathsep}{existing_pp}" if existing_pp else src_dir

        popen_kwargs: Dict[str, Any] = {
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.DEVNULL,
            "stderr": subprocess.DEVNULL,
            "close_fds": True,
            "env": env,
        }
        if os.name == "nt":
            popen_kwargs["creationflags"] = (
                getattr(subprocess, "DETACHED_PROCESS", 0)
                | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            )
        else:
            popen_kwargs["start_new_session"] = True

        proc = subprocess.Popen(detached_cmd, **popen_kwargs)
        print(
            f"🚀 已在脱离父窗口进程组后台向 [{session.name}] 派发任务 (worker_pid={proc.pid})。"
        )
        print(
            f"   可用 `voxtower check {session.name}` 查看存活状态与流式进展，完成后将自动推入 FIFO 队列。"
        )
        return 0

    if args.wait:
        item = orch.dispatch(args.name, prompt, wait=True, timeout_sec=timeout_sec)
        assert isinstance(item, InboxItem)
        print(f"✅ [{item.session_name}] 已完成并入队 (#{item.id}, {item.event_type.value}):")
        print(f"   摘要: {item.spoken_summary}")
        if args.announce:
            orch.pop_and_announce()
    else:
        # In single-shot CLI process, wait for completion unless running inside persistent console
        print(f"🚀 正在向 [{args.name}] 发送指令 ({prompt})...")
        item = orch.dispatch(args.name, prompt, wait=True, timeout_sec=timeout_sec)
        assert isinstance(item, InboxItem)
        print(f"📬 已推入 FIFO 语音队列 (#{item.id} | 待处理共 {orch.store.pending_count()} 条)")
        print(f"   口语摘要: {item.spoken_summary}")
    return 0


def cmd_next(args: argparse.Namespace) -> int:
    orch = _build_orchestrator(args.config, args.db, no_speak=args.no_speak, auto_sync=False)
    raw = args.raw or orch.settings.pop_format == "raw"
    if raw:
        orch.settings.pop_format = "raw"
    if args.details:
        cur = orch.store.get_current_reading()
        if not cur:
            res = orch.pop_and_announce(speak=not args.no_speak)
            cur = res[0] if res else None
        if not cur:
            print("📭 当前没有可查看详情的消息。")
            return 0
        if raw:
            sys.stdout.write(cur.raw_output)
            return 0
        print(_c(f"=== #{cur.id} [{cur.session_name} / {cur.provider.value}] 完整输出 ===", "1;36"))
        print(cur.raw_output)
        return 0

    if args.skip:
        res = orch.skip_and_announce(speak=not args.no_speak)
    elif args.repeat:
        res = orch.repeat_current(speak=not args.no_speak)
    else:
        res = orch.pop_and_announce(speak=not args.no_speak)

    if not res:
        print("📭 FIFO 收件箱队列已空，没有待播报的新消息。")
        return 0

    item, announcement = res
    if raw:
        sys.stdout.write(item.raw_output)
        return 0
    print(f"🔊 播报 (#{item.id} | {item.session_name}): {announcement}")
    return 0


def cmd_say(args: argparse.Namespace) -> int:
    orch = _build_orchestrator(args.config, args.db, no_speak=args.no_speak, auto_sync=False)
    utterance = " ".join(args.utterance).strip()
    results = orch.execute_voice_command(
        utterance,
        wait_dispatches=True,
        speak=not args.no_speak,
    )
    print(json.dumps(results, ensure_ascii=False, indent=2))
    return 0


def cmd_console(args: argparse.Namespace) -> int:
    orch = _build_orchestrator(args.config, args.db, no_speak=args.no_speak)

    def _on_arrival(item: InboxItem) -> None:
        # Non-intrusive terminal notification chime/banner when background job completes
        sys.stdout.write(
            f"\n🔔 [新消息入队 #{item.id}] 来自 {item.session_name} ({item.provider.value}) — "
            f"当前待播队列共 {orch.store.pending_count()} 条（按回车按序收听）\n"
        )
        sys.stdout.flush()

    if hasattr(orch, "add_inbox_listener"):
        orch.add_inbox_listener(_on_arrival)
    elif hasattr(orch, "_callbacks"):
        orch._callbacks.append(_on_arrival)

    last_feedback: Optional[str] = "输入自然语言或语音听写指令（例如：“让 paper 检查实验结果；把 paper 思考强度调成高”），直接回车播报队列下一条。"

    try:
        while True:
            print("\n" + render_dashboard(orch, last_feedback=last_feedback))
            try:
                raw = orch.voice.listen_once("🎙️ 指令 (回车=播报下一条, h=帮助, q=退出) > ").strip()
            except (EOFError, KeyboardInterrupt):
                print("\n👋 正在退出 VoicePilot 控制台...")
                break

            if not raw or raw.lower() in {"n", "next"}:
                res = orch.pop_and_announce()
                if res:
                    _, announcement = res
                    last_feedback = f"🔊 {announcement}"
                else:
                    last_feedback = "📭 队列暂无未读新消息。"
                continue

            low = raw.lower()
            if low in {"q", "quit", "exit", "退出"}:
                print("👋 已退出 VoicePilot。")
                break
            if low in {"s", "skip"}:
                res = orch.skip_and_announce()
                last_feedback = f"⏭️ 已跳过上一条。{res[1]}" if res else "⏭️ 已跳过当前消息，队列已空。"
                continue
            if low in {"r", "repeat"}:
                res = orch.repeat_current()
                last_feedback = f"🔁 重播: {res[1]}" if res else "当前没有正在阅读的消息。"
                continue
            if low in {"d", "details"}:
                cur = orch.store.get_current_reading()
                if cur:
                    print(_c(f"\n─── #{cur.id} [{cur.session_name}] 原始完整输出 ───", "1;35"))
                    print(cur.raw_output)
                    print(_c("────────────────────────────────────────────", "1;35"))
                    last_feedback = f"已展开 #{cur.id} [{cur.session_name}] 的完整输出。"
                else:
                    last_feedback = "当前没有正在处理的消息可展开，请先按回车取出队首消息。"
                continue
            if low in {"m", "mute"}:
                orch.voice.dry_run = not orch.voice.dry_run
                orch.settings.auto_speak = not orch.voice.dry_run
                state_str = "静音" if orch.voice.dry_run else "开启语音朗读"
                last_feedback = f"已切换语音状态为：{state_str}"
                continue
            if low in {"h", "help", "帮助"}:
                last_feedback = (
                    "常用语音/文本口令示例：\n"
                    "  • 派活: “让 frontend 检查登录表单；告诉 backend 跑一下单元测试”\n"
                    "  • 调参: “把 backend 的模型改成 o3，思考强度改成高” / “set paper model neon effort xhigh”\n"
                    "  • 审批当前播报项: 直接说 “同意，按方案一修改并跑测试”\n"
                    "  • 队列控制: “下一条” / “跳过” / “重念” / “详细”"
                )
                continue

            results = orch.execute_voice_command(raw, wait_dispatches=False)
            summaries = []
            for r in results:
                msg = r.get("message") or r.get("announcement") or json.dumps(r, ensure_ascii=False)
                summaries.append(str(msg))
                if r.get("action") == "quit":
                    print("👋 已退出 VoicePilot。")
                    return 0
            last_feedback = "\n".join(summaries) if summaries else "指令已执行。"
    finally:
        orch.voice.stop_speaking()
    return 0


def cmd_speak(args: argparse.Namespace) -> int:
    """Persistently toggle automatic local TTS voice readout (`on` | `off` | `status`)."""
    cfg_path = Path(args.config).expanduser() if args.config else (Path.home() / ".voicepilot" / "config.toml")
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    mode = args.state.lower()
    if mode == "status":
        settings = load_config(args.config)
        state_txt = "开启 (语音朗读 + 文本)" if settings.auto_speak else "关闭 (仅接收文本)"
        print(f"🔊 当前语音播报开关状态: {state_txt} ({cfg_path})")
        return 0

    enable = mode in {"on", "true", "1"}
    lines: List[str] = []
    replaced = False
    if cfg_path.is_file():
        for line in cfg_path.read_text(encoding="utf-8", errors="replace").splitlines():
            if line.strip().startswith("auto_speak"):
                lines.append(f"auto_speak = {'true' if enable else 'false'}")
                replaced = True
            else:
                lines.append(line)
    if not replaced:
        lines.insert(0, f"auto_speak = {'true' if enable else 'false'}")
    cfg_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    label = "🔊 已开启自动语音朗读播报" if enable else "🔇 已切换为仅接收文本消息（静音）"
    print(f"{label}（已保存至 {cfg_path}）")
    return 0


def cmd_mcp(args: argparse.Namespace) -> int:
    from voicepilot.mcp_server import run_mcp_server

    run_mcp_server(db_path=args.db, config_path=args.config)
    return 0


def cmd_mcp_http(args: argparse.Namespace) -> int:
    from voicepilot.mcp_server import run_mcp_http_server

    run_mcp_http_server(host=args.host, port=args.port, db_path=args.db, config_path=args.config)
    return 0


_CROSS_PLATFORM_SKILL_FALLBACK = """---
name: voicepilot
description: >-
  Use when the user wants to use the current conversation as a VoxTower /
  VoicePilot cross-agent master console to discover, open, configure, dispatch
  tasks across Antigravity, ChatGPT/Codex, and Claude Code, audit unresolved
  failures, and read results one-by-one from the strict FIFO inbox queue.
---

# VoxTower (VoicePilot) Master Console Skill

## Zero-Dropped-Instructions Protocol (严格指令对账铁律)

- 任何因为超时、配额限制、上下文压缩（compaction）或异常中断进入 `error` 状态或崩溃恢复（`crash_recovered`）的后台会话，**绝不允许被静默遗忘**。
- 每次唤醒、上下文压缩恢复、派发新任务前，以及每次调用 `voicepilot_pop_inbox` / `voxtower next` 时，必须核查返回中的 `unresolved_tasks` 字段，或主动运行 `voicepilot_audit` / `voxtower audit`。
- 发现 `unresolved_tasks` 非空时，必须根据 `last_prompt` 与 `last_error` 主动重试恢复，或如实向用户汇报并在用户确认放弃/已处理后执行 `voicepilot_resolve` / `voxtower resolve <session> --reason "..."`。
"""


def _render_cross_platform_skill(skill_src: Path, rules_src: Path) -> str:
    """Build the SKILL.md installed for Codex / Claude Code with Zero-Dropped-Instructions rules."""
    if skill_src.is_file():
        content = skill_src.read_text(encoding="utf-8")
    else:
        content = _CROSS_PLATFORM_SKILL_FALLBACK

    if "unresolved_tasks" not in content and rules_src.is_file():
        rules_body = rules_src.read_text(encoding="utf-8").strip()
        content = f"{content.rstrip()}\n\n{rules_body}\n"
    return content


def cmd_install_plugin(_args: argparse.Namespace) -> int:
    import shutil as _shutil
    import subprocess as _sp

    repo_root = Path(__file__).resolve().parents[2]
    launcher = str(repo_root / "voicepilot")
    py_bin = sys.executable or "python3"
    src_plugin = repo_root / "antigravity-plugin"
    src_rules = src_plugin / "rules"
    skill_src = src_plugin / "skills" / "voicepilot" / "SKILL.md"

    # 1. Antigravity Plugin + Rules + MCP
    dst_plugin = Path.home() / ".gemini" / "config" / "plugins" / "voicepilot"
    dst_plugin.parent.mkdir(parents=True, exist_ok=True)
    if dst_plugin.exists():
        _shutil.rmtree(dst_plugin)
    _shutil.copytree(src_plugin, dst_plugin)
    dst_rules = dst_plugin / "rules"
    if src_rules.is_dir():
        dst_rules.mkdir(parents=True, exist_ok=True)
        for rule_file in src_rules.iterdir():
            if rule_file.is_file():
                _shutil.copy2(rule_file, dst_rules / rule_file.name)
    mcp_cfg = {
        "mcpServers": {
            "voicepilot-mcp": {
                "command": py_bin,
                "args": [launcher, "mcp"],
            }
        }
    }
    (dst_plugin / "mcp_config.json").write_text(
        json.dumps(mcp_cfg, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    print(f"✅ [Antigravity] 已安装原生插件与 MCP 服务: {dst_plugin}")
    if dst_rules.is_dir():
        print(f"✅ [Antigravity] 已同步防漏规则目录: {dst_rules}")

    rendered_skill = _render_cross_platform_skill(skill_src, src_rules / "AGENTS.md")

    # 2. ChatGPT / OpenAI Codex MCP + Skill (lets ChatGPT/Codex command Antigravity & Claude too!)
    codex_skill_dst = Path.home() / ".codex" / "skills" / "voicepilot"
    try:
        codex_skill_dst.mkdir(parents=True, exist_ok=True)
        (codex_skill_dst / "SKILL.md").write_text(rendered_skill, encoding="utf-8")
        print(f"✅ [ChatGPT / Codex] 已安装总控 Skill: {codex_skill_dst / 'SKILL.md'}")
    except OSError:
        pass

    codex_bin = _shutil.which("codex") or (
        "/opt/homebrew/bin/codex" if Path("/opt/homebrew/bin/codex").exists() else None
    )
    if codex_bin:
        try:
            _sp.run([codex_bin, "mcp", "remove", "voicepilot"], stdin=_sp.DEVNULL, capture_output=True, timeout=5)
            proc = _sp.run(
                [codex_bin, "mcp", "add", "voicepilot", "--", py_bin, launcher, "mcp"],
                stdin=_sp.DEVNULL,
                capture_output=True,
                text=True,
                timeout=8,
            )
            if proc.returncode == 0:
                print("✅ [ChatGPT / Codex] 已注册 `voicepilot` MCP Server（现在在 ChatGPT/Codex 会话里也可直接反向指挥其他平台！）")
        except Exception:
            pass

    # 3. Claude Code Skill + MCP
    claude_skill_dst = Path.home() / ".claude" / "skills" / "voicepilot"
    try:
        claude_skill_dst.mkdir(parents=True, exist_ok=True)
        (claude_skill_dst / "SKILL.md").write_text(rendered_skill, encoding="utf-8")
        print(f"✅ [Claude Code] 已安装总控 Skill: {claude_skill_dst / 'SKILL.md'}")
    except OSError:
        pass

    # Restart any running persistent `voicepilot mcp` process so MCP hosts spawn fresh code immediately
    try:
        _sp.run(["pkill", "-f", "voicepilot mcp"], stdin=_sp.DEVNULL, capture_output=True, timeout=3)
    except Exception:
        pass

    return 0


def cmd_wait(args: argparse.Namespace) -> int:
    """Event-driven watcher: returns immediately as soon as at least `min_items` pending items arrive."""
    orch = _build_orchestrator(args.config, args.db, no_speak=True, auto_sync=False)
    deadline = time.monotonic() + float(args.timeout)
    target_count = max(1, int(args.count))
    while time.monotonic() < deadline:
        cnt = orch.store.pending_count()
        if cnt >= target_count:
            print(f"📬 收到新返回消息：当前 FIFO 队列共有 {cnt} 条待播报消息。")
            return 0
        time.sleep(0.35)
    cnt = orch.store.pending_count()
    print(f"⏱️ 等待达到上限 ({args.timeout}s)，当前 FIFO 队列共有 {cnt} 条待播报消息。")
    return 0


def cmd_install_mcp(_args: argparse.Namespace) -> int:
    repo_root = Path(__file__).resolve().parents[2]
    launcher = repo_root / "voicepilot"
    entry = {
        "mcpServers": {
            "voicepilot": {
                "command": "python3",
                "args": [str(launcher), "mcp"],
            }
        }
    }
    print(_c("将以下配置加入 Antigravity / Claude Code 的 MCP 配置，即可在主对话（含原生 Voice Mode）直接语音指挥多平台会话：", "1;36"))
    print(json.dumps(entry, indent=2, ensure_ascii=False))
    print("\n或者在终端一键挂载到 Antigravity:")
    print(_c(f"  agy mcp add voicepilot -- python3 {launcher} mcp", "1;32"))
    return 0


def cmd_demo(args: argparse.Namespace) -> int:
    """Run an instant multi-project FIFO queue & model/effort tuning walkthrough."""
    demo_db = args.db or "/tmp/voicepilot_demo.db"
    if Path(demo_db).exists() and not args.db:
        Path(demo_db).unlink()
    orch = _build_orchestrator(db_path=demo_db, no_speak=args.no_speak)

    print(_c("🎬 启动 VoicePilot 多项目跨平台调度与严格 FIFO 语音队列演示...", "1;36"))
    orch.register_session("ecoxplain", "mock", "~/Desktop/EcoXplain", model="carbon", effort="medium", extra={"delay_sec": 0.15})
    orch.register_session("api_chatgpt", "mock", "~/Desktop/proxy-lab", model="o3", effort="high", extra={"delay_sec": 0.05})
    orch.register_session("ui_claude", "mock", "~/Desktop/jiaxin2006.github.io", model="sonnet", effort="low", extra={"delay_sec": 0.10})

    print("1️⃣ 同时向 3 个不同项目文件夹并发下发任务（注意 api_chatgpt 耗时最短将最先完成）...")
    orch.dispatch("ecoxplain", "整理实验对比指标，完成后请确认是否生成图表？", wait=False)
    orch.dispatch("api_chatgpt", "排查代理连接池超时问题", wait=False)
    orch.dispatch("ui_claude", "优化首页移动端排版", wait=False)
    orch.wait_all(timeout=5.0)

    print(f"\n2️⃣ 后台全部返回，当前 FIFO 待播队列共 {orch.store.pending_count()} 条。动态调整 ecoxplain 模型与思考强度：")
    orch.execute_voice_command("把 ecoxplain 的模型改成 neon，思考强度调成极高", speak=False)
    print(render_dashboard(orch))

    print("\n3️⃣ 按严格到达先后顺序（FIFO）逐条弹出播报并处理：")
    step = 1
    while orch.store.pending_count() > 0:
        res = orch.pop_and_announce(speak=not args.no_speak)
        if not res:
            break
        item, announcement = res
        print(f"  [{step}] 🔊 {announcement}")
        step += 1
        time.sleep(0.05)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="voicepilot",
        description="VoicePilot: 跨 AI Agent 平台（Antigravity / ChatGPT / Claude Code）语音总控与严格 FIFO 听审队列",
    )
    parser.add_argument("--config", help="TOML 配置文件路径 (默认 ./voicepilot.toml 或 ~/.voicepilot/config.toml)")
    parser.add_argument("--db", help="SQLite 状态库路径 (默认 ~/.voicepilot/state.db)")
    parser.add_argument("--no-speak", action="store_true", help="禁用本地 TTS 语音朗读（仅文本输出）")

    sub = parser.add_subparsers(dest="subcommand")

    policy = sub.add_parser("policy", help="查看或切换权限拦截策略")
    policy.add_argument("policy", choices=(*PERMISSION_POLICIES, "status"))
    sub.add_parser("console", help="启动交互式终端语音调度总台 (默认)")
    sub.add_parser("sync", help="自动扫描并接管本机正在运行/已有的 Antigravity / ChatGPT / Claude 会话")
    sub.add_parser("doctor", help="检测本机 Antigravity / ChatGPT(Codex) / Claude Code 登录复用状态")
    sub.add_parser("mcp", help="作为 MCP Server 启动，让当前 Antigravity/ChatGPT 主窗口直接指挥跨平台多会话")
    p_http = sub.add_parser("mcp-http", help="作为 Streamable HTTP MCP Server 启动 (/mcp)，供 ChatGPT Web/App Connector 接入")
    p_http.add_argument("--host", default="127.0.0.1", help="监听地址 (默认 127.0.0.1)")
    p_http.add_argument("--port", type=int, default=8765, help="监听端口 (默认 8765)")
    sub.add_parser("install-plugin", help="一键安装 VoicePilot 总控插件与 MCP 到 Antigravity / ChatGPT(Codex) / Claude Code")
    sub.add_parser("install-mcp", help="输出一键挂载到 Antigravity / Claude Code 主窗口的 MCP 配置命令")
    p_list = sub.add_parser("list", help="查看所有纳管项目会话、FIFO 队列面板与未闭环任务告警")
    p_list.add_argument("--json", action="store_true", dest="as_json", help="以 JSON 格式输出（含 unresolved_tasks）")

    p_audit = sub.add_parser("audit", help="审计所有未闭环的异常失败或崩溃恢复任务（绝对零漏指令账本）")
    p_audit.add_argument("session", nargs="?", help="可选：只审计指定会话")
    p_audit.add_argument("--json", action="store_true", dest="as_json", help="以 JSON 格式输出")

    p_resolve = sub.add_parser("resolve", help="显式关闭/消警已人工核查或确认放弃的未闭环异常任务")
    p_resolve.add_argument("session", nargs="?", help="要关闭未闭环告警的会话名称")
    p_resolve.add_argument("--all", action="store_true", dest="resolve_all", help="关闭当前所有未闭环异常任务")
    p_resolve.add_argument("--reason", "-r", help="关闭原因/审计备注")
    p_resolve.add_argument("--json", action="store_true", dest="as_json", help="以 JSON 格式输出")

    sub.add_parser("demo", help="运行跨项目并发派活 + 模型/思考强度切换 + FIFO 顺序播报演示")

    p_add = sub.add_parser("add", help="注册一个项目目录会话")
    p_add.add_argument("name", help="会话短名称 (如 frontend, backend, paper)")
    p_add.add_argument("--provider", "-p", required=True, help="Agent 平台: antigravity(agy) | chatgpt(codex) | claude | mock")
    p_add.add_argument("--dir", "-d", required=True, help="项目文件夹路径")
    p_add.add_argument("--model", "-m", help="指定模型 (如 neon, carbon, o3, gpt-5, sonnet, opus)")
    p_add.add_argument("--effort", "-e", default="medium", help="思考强度: none | low | medium | high | xhigh | max")
    p_add.add_argument("--mode", default="auto", help="执行模式: auto | plan | accept-edits")

    p_set = sub.add_parser("set", help="动态调整已有会话的模型、思考强度或平台")
    p_set.add_argument("name", help="会话短名称")
    p_set.add_argument("--model", "-m", help="新模型名 (传空串恢复默认)")
    p_set.add_argument("--effort", "-e", help="新思考强度: none | low | medium | high | xhigh | max")
    p_set.add_argument("--mode", help="新执行模式: auto | plan | accept-edits")
    p_set.add_argument("--provider", "-p", help="切换底层 Agent 平台")
    p_set.add_argument("--dir", "-d", help="切换项目目录")
    p_set.add_argument("--reset", action="store_true", help="重置底层多轮会话 ID")

    p_send = sub.add_parser("send", help="向指定项目会话发送指令")
    p_send.add_argument("name", help="目标会话短名称")
    p_send.add_argument("prompt", nargs="+", help="指令内容")
    p_send.add_argument("--wait", action="store_true", default=True, help="等待完成后入队")
    p_send.add_argument("--detach", action="store_true", help="脱离父窗口进程组后台运行 (start_new_session=True)")
    p_send.add_argument("--timeout", type=int, default=0, help="单次任务执行超时秒数 (默认 0 = 无硬杀上限)")
    p_send.add_argument("--announce", action="store_true", help="完成后立即弹出并朗读")

    p_check = sub.add_parser("check", help="查看当前运行中会话的存活状态、已运行时长与最新流式进展")
    p_check.add_argument("session", nargs="?", help="可选：只查看指定会话的运行状态与流式进展")
    p_check.add_argument("--json", action="store_true", dest="as_json", help="以 JSON 格式输出")

    p_next = sub.add_parser("next", aliases=["pop"], help="按严格 FIFO 顺序取出并朗读下一条返回消息")
    p_next.add_argument("--raw", action="store_true", help="原样输出完整回复，不加摘要、标题或换行")
    p_next.add_argument("--skip", action="store_true", help="跳过当前消息并播报下一条")
    p_next.add_argument("--repeat", action="store_true", help="重新朗读当前消息")
    p_next.add_argument("--details", action="store_true", help="打印当前消息的完整原始输出/Diff")

    p_wait = sub.add_parser("wait", help="阻塞监听，一旦后台会话完成入队立即返回唤醒（事件驱动，免固定定时器）")
    p_wait.add_argument("--count", "-c", type=int, default=1, help="至少到达多少条消息时立即返回 (默认 1)")
    p_wait.add_argument("--timeout", "-t", type=int, default=180, help="最长等待秒数 (默认 180)")

    p_say = sub.add_parser("say", help="直接解析并执行一句自然语言多意图语音口令")
    p_say.add_argument("utterance", nargs="+", help="口语指令文本")

    p_speak = sub.add_parser("speak", help="持久化切换自动语音朗读开关 (on=语音念出, off=仅接收文本)")
    p_speak.add_argument("state", choices=["on", "off", "status"], default="status", nargs="?", help="on | off | status")

    return parser


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    cmd = args.subcommand or "console"

    dispatch_map = {
        "policy": cmd_policy,
        "console": cmd_console,
        "sync": cmd_sync,
        "doctor": cmd_doctor,
        "add": cmd_add,
        "set": cmd_set,
        "list": cmd_list,
        "audit": cmd_audit,
        "resolve": cmd_resolve,
        "send": cmd_send,
        "check": cmd_check,
        "next": cmd_next,
        "pop": cmd_next,
        "wait": cmd_wait,
        "say": cmd_say,
        "speak": cmd_speak,
        "mcp": cmd_mcp,
        "mcp-http": cmd_mcp_http,
        "install-plugin": cmd_install_plugin,
        "install-mcp": cmd_install_mcp,
        "demo": cmd_demo,
    }
    handler = dispatch_map.get(cmd)
    if not handler:
        parser.print_help()
        return 1
    try:
        return handler(args)
    except (KeyError, ValueError) as exc:
        print(f"❌ 错误: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
