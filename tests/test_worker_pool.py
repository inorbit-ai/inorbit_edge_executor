import asyncio
import json

import httpx
import pytest
import pytest_asyncio
from pytest_httpx import HTTPXMock
from inorbit_edge_executor.behavior_tree import NODE_STATE_RUNNING, WaitNode
from inorbit_edge_executor.datatypes import MissionRuntimeOptions
from inorbit_edge_executor.inorbit import InOrbitAPI, MissionState
from inorbit_edge_executor.mission import Mission
from inorbit_edge_executor.sqlite_backend import SqliteDB
from inorbit_edge_executor.worker_pool import WorkerPool

SHORT_SLEEP_TIME = 0.1
MISSION_ID = "mission1"


@pytest_asyncio.fixture
async def start_pool(inorbit_api: InOrbitAPI, tmp_path):
    """Starts worker pools that share the same DB file, and shuts them down after the test"""
    pools = []

    async def start() -> WorkerPool:
        db = SqliteDB(str(tmp_path / "missions.db"))
        await db.connect()
        pool = WorkerPool(inorbit_api, db)
        pools.append(pool)
        await pool.start()
        return pool

    yield start
    for pool in pools:
        await pool.shutdown()


async def wait_until(condition):
    """Waits until the async function `condition` returns True"""

    async def poll():
        while not await condition():
            await asyncio.sleep(0.01)

    await asyncio.wait_for(poll(), timeout=10)


async def wait_until_running(pool: WorkerPool):
    """Waits until the mission is executing its wait step"""
    nodes = []
    pool._workers[MISSION_ID]._behavior_tree.collect_nodes(nodes)
    wait_node = next(node for node in nodes if isinstance(node, WaitNode))

    async def is_running():
        return wait_node.state == NODE_STATE_RUNNING

    await wait_until(is_running)


async def pause_mission(pool: WorkerPool):
    """Pauses the mission in the middle of its wait step"""
    await wait_until_running(pool)
    await pool.pause_mission(MISSION_ID)

    async def is_paused():
        return (await pool._db.fetch_mission(MISSION_ID)).state["paused"]

    await wait_until(is_paused)


async def submit_and_pause_mission(pool: WorkerPool):
    """Leaves a mission paused in the middle of a long wait step"""
    mission = Mission(
        id=MISSION_ID,
        robot_id="robot1",
        definition={"label": "Long wait", "steps": [{"timeoutSecs": 60}]},
    )
    await pool.submit_work(mission, MissionRuntimeOptions())
    await pause_mission(pool)


@pytest.mark.asyncio
async def test_resumed_mission_is_picked_up_after_restart(httpx_mock: HTTPXMock, start_pool):
    httpx_mock.add_response(json={}, is_reusable=True)
    pool = await start_pool()
    await submit_and_pause_mission(pool)

    # The wait step is still running after resuming, so no node changes its state
    await pool.resume_mission(MISSION_ID)
    await pool.shutdown()

    pool = await start_pool()
    assert MISSION_ID in pool._workers


@pytest.mark.asyncio
async def test_mission_resumed_while_still_pausing_is_not_left_paused(
    httpx_mock: HTTPXMock, start_pool
):
    pausing = asyncio.Event()
    finish_pausing = asyncio.Event()

    async def slow_pause(request: httpx.Request):
        if json.loads(request.content)["state"] == str(MissionState.paused):
            pausing.set()
            await finish_pausing.wait()
        return httpx.Response(status_code=200, json={})

    httpx_mock.add_callback(slow_pause, is_reusable=True)
    pool = await start_pool()
    await submit_and_pause_mission(pool)
    await asyncio.wait_for(pausing.wait(), timeout=10)
    await pool.resume_mission(MISSION_ID)
    # The worker that was paused finishes after the mission was resumed by a new one
    finish_pausing.set()
    await asyncio.sleep(SHORT_SLEEP_TIME)
    assert not (await pool._db.fetch_mission(MISSION_ID)).state["paused"]


@pytest.mark.asyncio
async def test_resumed_mission_can_be_paused_again(httpx_mock: HTTPXMock, start_pool):
    httpx_mock.add_response(json={}, is_reusable=True)
    pool = await start_pool()
    await submit_and_pause_mission(pool)

    await pool.resume_mission(MISSION_ID)
    await pause_mission(pool)
    await pool.shutdown()

    # A paused mission must stay paused after a restart
    pool = await start_pool()
    assert MISSION_ID not in pool._workers
    assert (await pool._db.fetch_mission(MISSION_ID)).state["paused"]


@pytest.mark.asyncio
async def test_resumed_mission_keeps_running_if_persisting_fails(
    httpx_mock: HTTPXMock, start_pool, monkeypatch
):
    httpx_mock.add_response(json={}, is_reusable=True)
    pool = await start_pool()
    await submit_and_pause_mission(pool)

    async def failing_save(mission):
        raise Exception("database is locked")

    monkeypatch.setattr(pool._db, "save_mission", failing_save)
    await pool.resume_mission(MISSION_ID)
    await wait_until_running(pool)
    assert not pool._workers[MISSION_ID].get_task().done()
    # It must not be removed from the DB either
    assert await pool._db.fetch_mission(MISSION_ID)
