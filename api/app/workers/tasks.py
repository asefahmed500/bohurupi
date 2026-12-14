"""ARQ worker: background TTS jobs, voice training, and durable agent execution/scheduling."""

from __future__ import annotations

import logging
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta

from arq.connections import RedisSettings
from arq.cron import cron
from sqlmodel import Session, select

from app.agents.rbac import resolve_autonomy_mode
from app.config import settings
from app.db.models import AgentAutomationRule, AgentRun, User, Voice
from app.db.session import engine

logger = logging.getLogger("bohurupi.worker")
_bg_agent_pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="bohurupi-agent-bg")


async def synthesize_job(ctx: dict, payload: dict) -> dict:
    """Render text to a WAV asset off the request path.

    payload: {text, lang, voice_id, user_id, message_id?, speed?, effect?}
    """
    from app.services.tts import synthesize_to_wav_file

    with Session(engine) as session:
        asset, meta = await synthesize_to_wav_file(
            session,
            text=payload["text"],
            lang=payload["lang"],
            voice_id=payload["voice_id"],
            message_id=payload.get("message_id"),
            user_id=payload["user_id"],
            speed=float(payload.get("speed") or 1.0),
            effect=payload.get("effect"),
        )
        return {
            "audio_id": asset.id,
            "duration": asset.duration,
            "engine": meta.engine,
            "fallback": meta.fallback_used,
        }


async def train_voice_job(ctx: dict, payload: dict) -> dict:
    """Learn a voice-adaptation profile from the owner's consented samples."""
    from app.services.voice_profile import train_voice

    voice_id = payload["voice_id"]
    with Session(engine) as session:
        try:
            job = train_voice(session, voice_id)
            return {
                "job_id": job.id,
                "voice_id": voice_id,
                "status": "ready",
                "version": job.version,
            }
        except Exception as e:
            logger.exception("Voice training failed for %s", voice_id)
            from app.db.models import VoiceTrainingJob

            failed = VoiceTrainingJob(voice_id=voice_id, status="failed", error=str(e)[:500])
            session.add(failed)
            session.commit()
            return {"voice_id": voice_id, "status": "failed", "error": str(e)[:200]}


async def nightly_cleanup(ctx: dict) -> dict:
    from app.services.conversation_cleanup import cleanup_expired_conversations

    return {"deleted_conversations": cleanup_expired_conversations()}


async def nightly_voice_improvement(ctx: dict) -> dict:
    """Re-train every approved cloned voice once per day (self-improvement)."""
    with Session(engine) as session:
        voices = session.exec(
            select(Voice).where(Voice.is_preset == False, Voice.status == "ready")  # noqa: E712
        ).all()
        ids = [v.id for v in voices]
    for voice_id in ids:
        redis = ctx.get("redis")
        if redis is not None:
            await redis.enqueue_job("train_voice_job", {"voice_id": voice_id})
        else:
            await train_voice_job({}, {"voice_id": voice_id})
    return {"scheduled": len(ids)}


def _execute_queued_run_sync(payload: dict) -> dict:
    """Execute a durable queued agent run inside a fresh DB session."""
    from app.agents.orchestrator import run_orchestrated
    from app.agents.runtime import execute_agent_run

    with Session(engine) as session:
        user = session.get(User, payload["user_id"])
        if user is None or not user.is_active:
            return {"status": "failed", "error": "User not found or inactive"}
        agent_slug = payload.get("agent_slug")
        queued_run_id = payload.get("queued_run_id")

        try:
            if not agent_slug or agent_slug == "auto":
                run = run_orchestrated(
                    session,
                    user=user,
                    goal=payload["goal"],
                    autonomy_mode=payload.get("autonomy_mode"),
                    idempotency_key=payload.get("idempotency_key"),
                )
            else:
                run = execute_agent_run(
                    session,
                    user=user,
                    agent_slug=agent_slug,
                    goal=payload["goal"],
                    autonomy_mode=payload.get("autonomy_mode"),
                    idempotency_key=payload.get("idempotency_key"),
                )
            if queued_run_id and queued_run_id != run.id:
                placeholder = session.get(AgentRun, queued_run_id)
                if placeholder is not None:
                    placeholder.status = run.status
                    placeholder.understood_intent = run.understood_intent
                    placeholder.result_summary = run.result_summary
                    placeholder.result_data = {
                        "delegated_run_id": run.id,
                        **(run.result_data or {}),
                    }
                    placeholder.accessed_resources = run.accessed_resources
                    placeholder.actions_taken = run.actions_taken
                    placeholder.tokens_used = run.tokens_used
                    placeholder.cost_usd = run.cost_usd
                    placeholder.finished_at = run.finished_at
                    session.add(placeholder)
                    session.commit()
            return {"run_id": run.id, "status": run.status}
        except Exception as e:
            logger.exception("Background agent job failed")
            if queued_run_id:
                placeholder = session.get(AgentRun, queued_run_id)
                if placeholder is not None:
                    placeholder.status = "failed"
                    placeholder.error = str(e)[:300]
                    placeholder.finished_at = datetime.now(UTC)
                    session.add(placeholder)
                    session.commit()
            return {"status": "failed", "error": str(e)[:200]}


async def run_agent_job(ctx: dict, payload: dict) -> dict:
    """Execute a durable agent run in the ARQ background worker."""
    return _execute_queued_run_sync(payload)


def enqueue_agent_run_background(payload: dict) -> str:
    """Enqueue a background agent run on ARQ/Redis when reachable, else thread-pool fallback."""
    try:
        import asyncio

        from arq import create_pool

        async def _push():
            pool = await create_pool(RedisSettings.from_dsn(settings.redis_url))
            try:
                job = await pool.enqueue_job(
                    "run_agent_job",
                    payload,
                    _job_id=payload.get("queued_run_id") or payload.get("idempotency_key"),
                )
                return job.job_id if job else "duplicate"
            finally:
                await pool.aclose()

        try:
            loop = asyncio.get_running_loop()
            # If called from inside an active FastAPI async loop, avoid blocking it
            loop.create_task(_push())
            return "arq"
        except RuntimeError:
            asyncio.run(_push())
            return "arq"
    except Exception:
        # Local dev without Redis / ARQ worker: run durably in local background executor
        _bg_agent_pool.submit(_execute_queued_run_sync, payload)
        return "local_pool"


async def scheduled_agent_rules(ctx: dict) -> dict:
    """Execute active scheduled AgentAutomationRule rows honoring interval_minutes."""
    from app.agents.runtime import execute_agent_run

    executed = 0
    now = datetime.now(UTC)
    with Session(engine) as session:
        rules = session.exec(
            select(AgentAutomationRule).where(
                AgentAutomationRule.is_active == True,  # noqa: E712
                AgentAutomationRule.trigger_type == "schedule",
            )
        ).all()
        for rule in rules:
            interval_min = int((rule.trigger_config or {}).get("interval_minutes") or 60)
            if rule.last_run_at is not None:
                last = (
                    rule.last_run_at
                    if rule.last_run_at.tzinfo
                    else rule.last_run_at.replace(tzinfo=UTC)
                )
                if now - last < timedelta(minutes=max(1, interval_min)):
                    continue
            owner = session.get(User, rule.owner_id)
            if owner is None or not owner.is_active:
                continue
            try:
                execute_agent_run(
                    session,
                    user=owner,
                    agent_slug=rule.agent_slug,
                    goal=rule.goal_template,
                    autonomy_mode=resolve_autonomy_mode(None, rule.autonomy_mode, owner.role),
                    skip_rate_limit=True,
                )
                rule.last_run_at = now
                session.add(rule)
                session.commit()
                executed += 1
            except Exception:
                logger.exception("Scheduled agent rule %s failed", rule.id)
    return {"executed_rules": executed}


async def agent_maintenance_sweep(ctx: dict) -> dict:
    """Recover interrupted agent runs and expire overdue approval gates."""
    from app.agents.runtime import expire_stale_approvals, recover_interrupted_runs

    with Session(engine) as session:
        recovered = recover_interrupted_runs(session)
        expired = expire_stale_approvals(session)
    return {"recovered_runs": recovered, "expired_approvals": expired}


async def on_startup(ctx: dict) -> None:
    """Worker boot hook: recover any interrupted runs before pulling new jobs."""
    from app.db.session import init_db

    init_db()
    await agent_maintenance_sweep(ctx)


class WorkerSettings:
    functions = [
        synthesize_job,
        train_voice_job,
        nightly_voice_improvement,
        nightly_cleanup,
        run_agent_job,
        scheduled_agent_rules,
        agent_maintenance_sweep,
    ]
    redis_settings = RedisSettings.from_dsn(settings.redis_url)
    max_jobs = 4
    job_timeout = 600
    keep_result = 3600
    on_startup = on_startup
    cron_jobs = [
        cron(nightly_voice_improvement, hour=3, minute=0, run_at_startup=False),
        cron(nightly_cleanup, hour=4, minute=0, run_at_startup=False),
        cron(scheduled_agent_rules, minute={0, 15, 30, 45}, run_at_startup=False),
        cron(agent_maintenance_sweep, minute={5, 20, 35, 50}, run_at_startup=True),
    ]
