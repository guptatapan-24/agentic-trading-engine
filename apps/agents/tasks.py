"""Celery tasks on the dedicated `agents` queue (worker `celery-agents`). Never part of execution readiness."""
from celery import shared_task


@shared_task(ignore_result=True)
def supervisor_tick():
    from .supervisor import tick

    return tick()


@shared_task(ignore_result=True)
def run_agent_task(name, trigger="SCHEDULE", detail=""):
    from .runtime import run_agent

    run = run_agent(name, trigger, detail)
    return run.pk if run else None


@shared_task(ignore_result=True)
def wake_task(name, reason=""):
    from .supervisor import wake

    wake(name, reason)
