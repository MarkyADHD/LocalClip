from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

from src.repositories.task_run_guard import exclusive_task_run


class Service:
    def __init__(self, owner):
        self.db = None
        self.ran = []
        self.task_repo = SimpleNamespace(
            get_task_by_id=AsyncMock(return_value={"status": "queued"}),
            load_source_metadata=AsyncMock(return_value={"processing_job_id": owner}),
        )

    @asynccontextmanager
    async def _task_run_guard(self, task_id):
        yield

    @exclusive_task_run
    async def process_task(self, task_id, url):
        self.ran.append(url)
        return {"ok": True}


async def test_a_job_cut_off_before_a_resume_does_not_run_the_resumed_task():
    service = Service(owner="t1:new")
    assert (await service.process_task("t1", "u", job_id="t1:old"))["skipped"]
    assert await service.process_task("t1", "u", job_id="t1:new") == {"ok": True}
    assert await service.process_task("t1", "u") == {"ok": True}  # direct calls (no ARQ job)
    assert service.ran == ["u", "u"]
