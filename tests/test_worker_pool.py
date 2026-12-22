import asyncio
import json

import httpx
import pytest
from pytest_httpx import HTTPXMock
from inorbit_edge_executor.datatypes import MissionRuntimeOptions
from inorbit_edge_executor.inorbit import InOrbitAPI, MissionState
from inorbit_edge_executor.mission import Mission
from inorbit_edge_executor.sqlite_backend import SqliteDB
from inorbit_edge_executor.worker_pool import WorkerPool

SHORT_SLEEP_TIME = 0.1
MISSION_ID = "mission1"


async def start_pool(api: InOrbitAPI, db_path) -> WorkerPool:
    db = SqliteDB(str(db_path))
    await db.connect()
    pool = WorkerPool(api, db)
    await pool.start()
    return pool


async def submit_and_pause_mission(pool: WorkerPool):
    """Leaves a mission paused in the middle of a long wait step"""
    mission = Mission(
        id=MISSION_ID,
        robot_id="robot1",
        definition={"label": "Long wait", "steps": [{"timeoutSecs": 60}]},
    )
    await pool.submit_work(mission, MissionRuntimeOptions())
    await asyncio.sleep(SHORT_SLEEP_TIME)
    await pool.pause_mission(MISSION_ID)
    await asyncio.sleep(SHORT_SLEEP_TIME)
    assert (await pool._db.fetch_mission(MISSION_ID)).state["paused"]


@pytest.mark.asyncio
async def test_resumed_mission_is_picked_up_after_restart(
    httpx_mock: HTTPXMock, inorbit_api: InOrbitAPI, tmp_path
):
    httpx_mock.add_response(json={}, is_reusable=True)
    db_path = tmp_path / "missions.db"
    pool = await start_pool(inorbit_api, db_path)
    await submit_and_pause_mission(pool)

    # The wait step is still running after resuming, so no node changes its state
    await pool.resume_mission(MISSION_ID)
    await pool.shutdown()

    pool = await start_pool(inorbit_api, db_path)
    try:
        assert MISSION_ID in pool._workers
    finally:
        await pool.shutdown()


@pytest.mark.asyncio
async def test_mission_resumed_while_still_pausing_is_not_left_paused(
    httpx_mock: HTTPXMock, inorbit_api: InOrbitAPI, tmp_path
):
    finish_pausing = asyncio.Event()

    async def slow_pause(request: httpx.Request):
        if json.loads(request.content)["state"] == str(MissionState.paused):
            await finish_pausing.wait()
        return httpx.Response(status_code=200, json={})

    httpx_mock.add_callback(slow_pause, is_reusable=True)
    pool = await start_pool(inorbit_api, tmp_path / "missions.db")
    try:
        await submit_and_pause_mission(pool)
        await pool.resume_mission(MISSION_ID)
        # The worker that was paused finishes after the mission was resumed by a new one
        finish_pausing.set()
        await asyncio.sleep(SHORT_SLEEP_TIME)
        assert not (await pool._db.fetch_mission(MISSION_ID)).state["paused"]
    finally:
        await pool.shutdown()


@pytest.mark.asyncio
async def test_resumed_mission_can_be_paused_again(
    httpx_mock: HTTPXMock, inorbit_api: InOrbitAPI, tmp_path
):
    httpx_mock.add_response(json={}, is_reusable=True)
    db_path = tmp_path / "missions.db"
    pool = await start_pool(inorbit_api, db_path)
    await submit_and_pause_mission(pool)

    await pool.resume_mission(MISSION_ID)
    await pool.pause_mission(MISSION_ID)
    await asyncio.sleep(SHORT_SLEEP_TIME)
    await pool.shutdown()

    # A paused mission must stay paused after a restart
    pool = await start_pool(inorbit_api, db_path)
    try:
        assert MISSION_ID not in pool._workers
        assert (await pool._db.fetch_mission(MISSION_ID)).state["paused"]
    finally:
        await pool.shutdown()


@pytest.mark.asyncio
async def test_resumed_mission_keeps_running_if_persisting_fails(
    httpx_mock: HTTPXMock, inorbit_api: InOrbitAPI, tmp_path, monkeypatch
):
    httpx_mock.add_response(json={}, is_reusable=True)
    pool = await start_pool(inorbit_api, tmp_path / "missions.db")
    await submit_and_pause_mission(pool)

    async def failing_save(mission):
        raise Exception("database is locked")

    monkeypatch.setattr(pool._db, "save_mission", failing_save)
    try:
        await pool.resume_mission(MISSION_ID)
        await asyncio.sleep(SHORT_SLEEP_TIME)
        assert not pool._workers[MISSION_ID].get_task().done()
        # It must not be removed from the DB either
        assert await pool._db.fetch_mission(MISSION_ID)
    finally:
        await pool.shutdown()
