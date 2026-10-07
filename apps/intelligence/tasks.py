"""Celery tasks for the intelligence layer. Every task is routed to queue `intelligence` (settings
INTELLIGENCE_TASK_ROUTES). Phase 1 defines none; Phase 2 adds the fill sweep and episode builder.
Tasks must catch their own errors: intelligence never affects trading (R2)."""
