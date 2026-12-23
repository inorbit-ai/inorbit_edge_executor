import asyncio
import json
import time
from datetime import datetime, timedelta

import httpx
import pytest
import pytest_asyncio
from pytest_httpx import HTTPXMock
from inorbit_edge_executor import behavior_tree
from inorbit_edge_executor.behavior_tree import NODE_STATE_PAUSED, NODE_STATE_RUNNING, WaitNode
from inorbit_edge_executor.datatypes import MissionRuntimeOptions
from inorbit_edge_executor.exceptions import (
    InvalidMissionStateException,
    MissionNotFoundException,
)
from inorbit_edge_executor.inorbit import InOrbitAPI, MissionState
from inorbit_edge_executor.mission import Mission
from inorbit_edge_executor.sqlite_backend import SqliteDB
from inorbit_edge_executor.worker import Worker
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
    # Already saved when pause_mission() returns
    assert (await pool._db.fetch_mission(MISSION_ID)).state["paused"]


async def submit_mission(pool: WorkerPool):
    mission = Mission(
        id=MISSION_ID,
        robot_id="robot1",
        definition={"label": "Long wait", "steps": [{"timeoutSecs": 60}]},
    )
    await pool.submit_work(mission, MissionRuntimeOptions())


async def submit_and_pause_mission(pool: WorkerPool):
    """Leaves a mission paused in the middle of a long wait step"""
    await submit_mission(pool)
    await pause_mission(pool)


def last_tracked_state(httpx_mock: HTTPXMock):
    """Returns the last mission state sent to Mission Tracking"""
    return json.loads(httpx_mock.get_requests()[-1].content)["state"]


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


@pytest.mark.asyncio
@pytest.mark.parametrize("resumed", [True, False])
async def test_mission_paused_before_its_task_is_created_stays_paused(
    httpx_mock: HTTPXMock, start_pool, monkeypatch, resumed
):
    httpx_mock.add_response(json={}, is_reusable=True)
    pool = await start_pool()
    if resumed:
        await submit_and_pause_mission(pool)

    can_start = asyncio.Event()

    async def blocked_start(self):
        await can_start.wait()

    with monkeypatch.context() as m:
        m.setattr(Worker, "start", blocked_start)
        await (pool.resume_mission(MISSION_ID) if resumed else submit_mission(pool))
        worker = pool._workers[MISSION_ID]
        await pool.pause_mission(MISSION_ID)
        # Already saved when pause_mission() returns
        assert (await pool._db.fetch_mission(MISSION_ID)).state["paused"]
        assert last_tracked_state(httpx_mock) == str(MissionState.paused)
        can_start.set()
        await pool.shutdown()

    pool = await start_pool()
    assert MISSION_ID not in pool._workers
    assert (await pool._db.fetch_mission(MISSION_ID)).state["paused"]
    assert worker.get_task() is None

    await pool.resume_mission(MISSION_ID)
    await wait_until_running(pool)


@pytest.mark.asyncio
@pytest.mark.parametrize("resumed", [True, False])
async def test_mission_paused_before_its_tree_starts_stays_paused(
    httpx_mock: HTTPXMock, start_pool, monkeypatch, resumed
):
    httpx_mock.add_response(json={}, is_reusable=True)
    pool = await start_pool()
    if resumed:
        await submit_and_pause_mission(pool)

    pauses = []

    async def start_and_pause(self):
        # Runs after the task for the tree is created, but before the tree starts
        pauses.append(asyncio.create_task(pool.pause_mission(MISSION_ID)))

    async def is_tracked_as_paused():
        return last_tracked_state(httpx_mock) == str(MissionState.paused)

    with monkeypatch.context() as m:
        m.setattr(Worker, "start", start_and_pause)
        await (pool.resume_mission(MISSION_ID) if resumed else submit_mission(pool))
        await wait_until(lambda: asyncio.sleep(0, bool(pauses)))
        await pauses[0]
        assert (await pool._db.fetch_mission(MISSION_ID)).state["paused"]
        await wait_until(is_tracked_as_paused)
        await pool.shutdown()

    pool = await start_pool()
    assert MISSION_ID not in pool._workers
    assert (await pool._db.fetch_mission(MISSION_ID)).state["paused"]

    await pool.resume_mission(MISSION_ID)
    await wait_until_running(pool)


@pytest.mark.asyncio
async def test_resumed_mission_aborted_before_its_tree_starts_is_finished(
    httpx_mock: HTTPXMock, start_pool, monkeypatch
):
    httpx_mock.add_response(json={}, is_reusable=True)
    pool = await start_pool()
    await submit_and_pause_mission(pool)

    async def start_and_abort(self):
        # Runs after the task for the tree is created, but before the tree starts
        asyncio.get_running_loop().call_soon(pool.abort_mission, MISSION_ID)

    async def is_finished():
        return (await pool._db.fetch_mission(MISSION_ID)).state["finished"]

    monkeypatch.setattr(Worker, "start", start_and_abort)
    await pool.resume_mission(MISSION_ID)
    await wait_until(is_finished)
    await pool.shutdown()

    pool = await start_pool()
    assert MISSION_ID not in pool._workers


@pytest.mark.asyncio
async def test_pause_queued_during_resume_is_saved_when_it_returns(
    httpx_mock: HTTPXMock, start_pool, monkeypatch
):
    httpx_mock.add_response(json={}, is_reusable=True)
    pool = await start_pool()
    await submit_and_pause_mission(pool)

    save_mission = pool._db.save_mission
    pauses = []

    async def save_and_queue_pause(mission):
        if not pauses and not mission.paused:
            # The resume is being saved: the pause waits for it, and the tree starts meanwhile
            pauses.append(asyncio.create_task(pool.pause_mission(MISSION_ID)))
            await wait_until_running(pool)
        await save_mission(mission)

    monkeypatch.setattr(pool._db, "save_mission", save_and_queue_pause)
    await pool.resume_mission(MISSION_ID)
    await pauses[0]
    # Restart right away, without waiting for the DB
    await pool.shutdown()

    pool = await start_pool()
    assert MISSION_ID not in pool._workers
    assert (await pool._db.fetch_mission(MISSION_ID)).state["paused"]


@pytest.mark.asyncio
async def test_pause_raises_if_saving_fails_and_can_be_retried(
    httpx_mock: HTTPXMock, start_pool, monkeypatch
):
    httpx_mock.add_response(json={}, is_reusable=True)
    pool = await start_pool()
    await submit_mission(pool)
    await wait_until_running(pool)

    async def failing_save(mission):
        raise Exception("database is locked")

    with monkeypatch.context() as m:
        m.setattr(pool._db, "save_mission", failing_save)
        task = pool._workers[MISSION_ID].get_task()
        with pytest.raises(Exception, match="database is locked"):
            await pool.pause_mission(MISSION_ID)
        # The mission is stopped anyway
        await asyncio.wait([task], timeout=10)
        assert task.done()

    await pool.pause_mission(MISSION_ID)
    await pool.shutdown()
    pool = await start_pool()
    assert MISSION_ID not in pool._workers
    await pool.resume_mission(MISSION_ID)
    await wait_until_running(pool)


class FakeInOrbit:
    """Replies to all requests, and keeps the actions and mission states it receives"""

    def __init__(self, httpx_mock: HTTPXMock):
        self.actions = []
        self.states = []
        self.expressions = {}
        httpx_mock.add_callback(self._reply, is_reusable=True)

    def _reply(self, request: httpx.Request):
        body = json.loads(request.content or "{}")
        if "actionId" in body:
            self.actions.append(body["actionId"])
        if "state" in body:
            self.states.append(body["state"])
        if "expression" in body:
            value = self.expressions.get(body["expression"])
            return httpx.Response(200, json={"success": value is not None, "value": value})
        return httpx.Response(200, json={})


def find_node(node, label):
    """Finds the innermost node with a label in a serialized tree"""
    if isinstance(node, list):
        return next((found for n in node if (found := find_node(n, label))), None)
    if not isinstance(node, dict):
        return None
    found = find_node(list(node.values()), label)
    return found or (node if node.get("label") == label else None)


def starting(label):
    def matches(tree):
        node = find_node(tree, label)
        # It is still marked as paused if a previous pause was received here
        return node.get("start_ts") and node["state"] in ("", NODE_STATE_PAUSED)

    return matches


def ended(label, state):
    return lambda tree: find_node(tree, label)["state"] == state


async def interrupt_save(pool: WorkerPool, matches, interrupt, after_commit=False):
    """
    Calls `interrupt` while the mission is being saved, the first time that its serialized tree
    matches the condition. That save never ends by itself, although it can be already committed.
    """
    save_mission = pool._db.save_mission
    saving = asyncio.Event()

    async def blocked_save(mission):
        if not saving.is_set() and matches(mission.state["tree"]):
            if after_commit:
                await save_mission(mission)
            saving.set()
            await asyncio.Event().wait()
        await save_mission(mission)

    pool._db.save_mission = blocked_save

    async def wait_and_interrupt():
        await asyncio.wait_for(saving.wait(), timeout=10)
        result = interrupt(MISSION_ID)
        if asyncio.iscoroutine(result):
            await result

    return asyncio.create_task(wait_and_interrupt())


async def submit_steps(pool: WorkerPool, steps, options=None):
    mission = Mission(
        id=MISSION_ID, robot_id="robot1", definition={"label": "Steps", "steps": steps}
    )
    await pool.submit_work(mission, options or MissionRuntimeOptions())


async def wait_until_finished(pool: WorkerPool):
    async def is_finished():
        return (await pool._db.fetch_mission(MISSION_ID)).state["finished"]

    await wait_until(is_finished)


ACTION_STEPS = [
    {"label": "first", "runAction": {"actionId": "A1", "arguments": {}}},
    {
        "label": "if",
        "if": {
            "expression": "yes",
            "then": [
                {
                    "label": "nested",
                    "runAction": {"actionId": "A2", "arguments": {}},
                    "timeoutSecs": 60,
                }
            ],
        },
    },
    {"label": "last", "runAction": {"actionId": "A3", "arguments": {}}},
]
FAILING_STEPS = [
    {"label": "bad", "data": {"key": {"expression": "invalid"}}},
    {"label": "last", "runAction": {"actionId": "A3", "arguments": {}}},
]
MISSION_LABEL = f"mission {MISSION_ID}"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "pauses",
    [
        [starting(MISSION_LABEL)],
        [starting("mission start")],
        [starting("first")],
        [ended("first", "success")],
        [starting("nested")],
        [ended("nested", "success")],
        [starting("last")],
        [starting("mission completed")],
        # Resumed missions, and pausing twice at the same place
        [starting(MISSION_LABEL), starting(MISSION_LABEL)],
        [starting("first"), starting("first"), starting("nested"), starting("last")],
    ],
)
async def test_mission_paused_while_saving_a_node_stays_paused(
    httpx_mock: HTTPXMock, start_pool, pauses
):
    inorbit = FakeInOrbit(httpx_mock)
    inorbit.expressions["yes"] = True

    async def is_tracked_as_paused():
        return inorbit.states[-1:] == [str(MissionState.paused)]

    pool = await start_pool()
    for i, matches in enumerate(pauses):
        pause = await interrupt_save(pool, matches, pool.pause_mission)
        await (pool.resume_mission(MISSION_ID) if i else submit_steps(pool, ACTION_STEPS))
        worker = pool._workers.get(MISSION_ID)
        await pause
        assert (await pool._db.fetch_mission(MISSION_ID)).state["paused"]
        await wait_until(is_tracked_as_paused)
        await wait_until(lambda: asyncio.sleep(0, worker.get_task().done()))
        actions = list(inorbit.actions)
        await pool.shutdown()

        pool = await start_pool()
        assert MISSION_ID not in pool._workers
        state = (await pool._db.fetch_mission(MISSION_ID)).state
        assert state["paused"] and not state["finished"]
        assert inorbit.actions == actions

    await pool.resume_mission(MISSION_ID)
    await wait_until_finished(pool)
    # No step was skipped or repeated
    assert inorbit.actions == ["A1", "A2", "A3"]
    assert inorbit.states[-1] == str(MissionState.completed)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "steps,matches",
    [
        (ACTION_STEPS, starting(MISSION_LABEL)),
        (ACTION_STEPS, starting("mission start")),
        (ACTION_STEPS, starting("first")),
        (ACTION_STEPS, starting("nested")),
        (FAILING_STEPS, ended("bad", "error")),
        (FAILING_STEPS, ended(MISSION_LABEL, "error")),
        (FAILING_STEPS, starting("error handlers")),
    ],
)
async def test_mission_aborted_while_saving_a_node_is_finished(
    httpx_mock: HTTPXMock, start_pool, steps, matches
):
    inorbit = FakeInOrbit(httpx_mock)
    inorbit.expressions["yes"] = True
    pool = await start_pool()
    abort = await interrupt_save(pool, matches, pool.abort_mission)
    await submit_steps(pool, steps)
    await abort
    await wait_until_finished(pool)
    assert inorbit.states[-1] == str(MissionState.aborted)
    assert "A3" not in inorbit.actions


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "matches",
    [
        ended("bad", "error"),
        ended(MISSION_LABEL, "error"),
        starting("error handlers"),
        starting("mission aborted"),
    ],
)
async def test_mission_paused_while_a_step_fails_fails_when_resumed(
    httpx_mock: HTTPXMock, start_pool, matches
):
    inorbit = FakeInOrbit(httpx_mock)
    pool = await start_pool()
    pause = await interrupt_save(pool, matches, pool.pause_mission)
    await submit_steps(pool, FAILING_STEPS)
    worker = pool._workers[MISSION_ID]
    await pause
    await wait_until(lambda: asyncio.sleep(0, worker.get_task().done()))
    await pool.shutdown()
    assert inorbit.states[-1] == str(MissionState.paused)

    pool = await start_pool()
    assert MISSION_ID not in pool._workers
    await pool.resume_mission(MISSION_ID)
    await wait_until_finished(pool)
    # The failed step is not skipped
    assert inorbit.states[-1] == str(MissionState.aborted)
    assert inorbit.actions == []


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["pause_mission", "abort_mission"])
async def test_mission_interrupted_in_its_last_save_is_finished(
    httpx_mock: HTTPXMock, start_pool, action
):
    inorbit = FakeInOrbit(httpx_mock)
    inorbit.expressions["yes"] = True
    pool = await start_pool()
    interrupt = await interrupt_save(
        pool, lambda tree: tree["state"] == "success", getattr(pool, action)
    )
    await submit_steps(pool, ACTION_STEPS)
    await interrupt
    await wait_until_finished(pool)
    assert inorbit.states[-1] == str(MissionState.completed)


@pytest.mark.asyncio
async def test_pausing_a_finished_mission_raises(httpx_mock: HTTPXMock, start_pool):
    inorbit = FakeInOrbit(httpx_mock)
    inorbit.expressions["yes"] = True
    pool = await start_pool()
    await submit_steps(pool, ACTION_STEPS)
    await wait_until_finished(pool)
    for _ in range(2):
        with pytest.raises(MissionNotFoundException):
            await pool.pause_mission(MISSION_ID)


@pytest.mark.asyncio
async def test_time_paused_before_a_step_starts_does_not_count(httpx_mock: HTTPXMock, start_pool):
    FakeInOrbit(httpx_mock)
    pool = await start_pool()
    pause = await interrupt_save(pool, starting("wait"), pool.pause_mission)
    await submit_steps(pool, [{"label": "wait", "timeoutSecs": 60}])
    worker = pool._workers[MISSION_ID]
    await pause
    await wait_until(lambda: asyncio.sleep(0, worker.get_task().done()))
    assert find_node(worker.dump_object()["tree"], "wait").get("start_ts") is None


def exit_when_pause_is_saved(pool: WorkerPool, pause: asyncio.Task):
    """Drops all the saves done after the one in pause_mission(), as if the process ended there"""
    save_mission = pool._db.save_mission

    async def save_until_pause(mission):
        if not mission.paused or asyncio.current_task() is pause:
            await save_mission(mission)

    pool._db.save_mission = save_until_pause


def collect_nodes(node):
    """Lists all the nodes in a serialized tree"""
    if isinstance(node, list):
        return [found for n in node for found in collect_nodes(n)]
    if not isinstance(node, dict):
        return []
    return ([node] if "type" in node else []) + collect_nodes(list(node.values()))


@pytest.mark.asyncio
@pytest.mark.parametrize("after_commit", [False, True])
@pytest.mark.parametrize(
    "label",
    [
        MISSION_LABEL,
        "if",
        "if - then",
        "timeout for nested",
        "nested",
        "wait",
        "timeout for go",
        "go",
        "Wait until waypoint is reached 'go'",
    ],
)
async def test_first_saved_pause_has_no_start_for_a_node_that_did_not_run(
    httpx_mock: HTTPXMock, start_pool, label, after_commit
):
    FakeInOrbit(httpx_mock).expressions["yes"] = True
    waypoint = {"x": 1, "y": 2, "theta": 0, "frameId": "map"}
    steps = [
        ACTION_STEPS[1],
        {"label": "wait", "timeoutSecs": 0},
        {"label": "go", "waypoint": waypoint, "timeoutSecs": 60},
    ]
    pool = await start_pool()
    # The second time, the mission is resumed and paused again in the same place
    for resumed in (False, True):
        interrupted = []

        def matches(tree):
            if starting(label)(tree):
                interrupted.extend(collect_nodes(tree))
            return bool(interrupted)

        pause = await interrupt_save(pool, matches, pool.pause_mission, after_commit)
        exit_when_pause_is_saved(pool, pause)
        await (pool.resume_mission(MISSION_ID) if resumed else submit_steps(pool, steps))
        await pause
        await pool.shutdown()

        pool = await start_pool()
        assert MISSION_ID not in pool._workers
        state = (await pool._db.fetch_mission(MISSION_ID)).state
        assert state["paused"]
        assert find_node(state["tree"], label).get("start_ts") is None
        # Nodes that were really running, or had ended, keep their start
        for before, saved in zip(interrupted, collect_nodes(state["tree"]), strict=True):
            assert saved.get("start_ts") == (before.get("start_ts") if before["state"] else None)


@pytest.mark.asyncio
async def test_wait_lasts_its_full_time_if_paused_while_saving_its_start(
    httpx_mock: HTTPXMock, start_pool, monkeypatch
):
    FakeInOrbit(httpx_mock)
    wait_seconds = 0.3
    pool = await start_pool()
    pause = await interrupt_save(pool, starting("wait"), pool.pause_mission)
    exit_when_pause_is_saved(pool, pause)
    await submit_steps(pool, [{"label": "wait", "timeoutSecs": wait_seconds}])
    await pause
    await pool.shutdown()

    class OneHourLater(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.now(tz) + timedelta(hours=1)

    monkeypatch.setattr(behavior_tree, "datetime", OneHourLater)
    pool = await start_pool()
    resumed_at = time.monotonic()
    await pool.resume_mission(MISSION_ID)
    await wait_until_finished(pool)
    assert time.monotonic() - resumed_at >= wait_seconds


@pytest.mark.asyncio
async def test_waypoint_is_sent_again_after_restarting_right_after_a_pause(
    httpx_mock: HTTPXMock, start_pool
):
    inorbit = FakeInOrbit(httpx_mock)
    pool = await start_pool()
    waypoint = {"x": 1, "y": 2, "theta": 0, "frameId": "map"}
    await submit_steps(pool, [{"label": "go", "waypoint": waypoint}])
    wait_label = "Wait until waypoint is reached 'go'"

    async def is_waiting():
        tree = pool._workers[MISSION_ID].dump_object()["tree"]
        return find_node(tree, wait_label)["state"] == NODE_STATE_RUNNING

    await wait_until(is_waiting)
    await pool.pause_mission(MISSION_ID)
    # Pausing cancels the navigation, but its last changes are not saved
    await pool.shutdown()

    pool = await start_pool()
    assert MISSION_ID not in pool._workers
    await pool.resume_mission(MISSION_ID)
    await wait_until(is_waiting)
    assert [a for a in inorbit.actions if a.startswith("NavigateTo")] == ["NavigateTo-000000"] * 2


class SlowAbortInOrbit(FakeInOrbit):
    """Doesn't reply to the requests of the cancel handlers until told to"""

    def __init__(self, httpx_mock: HTTPXMock):
        self.can_reply = asyncio.Event()
        self.waiting = 0
        # Requests that were replied, i.e. not interrupted
        self.aborted = 0
        self.unlocked = 0
        super().__init__(httpx_mock)

    async def _reply(self, request: httpx.Request):
        response = super()._reply(request)
        aborting = b'"aborted"' in request.content or b"CancelNavGoal" in request.content
        if aborting:
            self.waiting += 1
            await self.can_reply.wait()
        self.aborted += aborting
        if request.url.path.endswith("/lock"):
            self.unlocked += request.method == "DELETE"
            return httpx.Response(204 if request.method == "DELETE" else 201)
        return response

    async def wait_for_requests(self, count):
        await wait_until(lambda: asyncio.sleep(0, self.waiting == count))


USE_LOCKS = MissionRuntimeOptions(useLocks=True)
WAIT_STEPS = [{"label": "wait", "timeoutSecs": 60}]


async def submit_and_abort(pool: WorkerPool, inorbit: SlowAbortInOrbit, steps):
    """Leaves a mission in the middle of its cancel handlers"""
    await submit_steps(pool, steps, USE_LOCKS)
    if steps is FAILING_STEPS:
        # Abort it while it runs the error handlers
        await inorbit.wait_for_requests(1)
    else:
        await wait_until_running(pool)
    assert pool.abort_mission(MISSION_ID) == {"id": MISSION_ID, "cancelled": True}
    await inorbit.wait_for_requests(2 if steps is FAILING_STEPS else 1)


@pytest.mark.asyncio
@pytest.mark.parametrize("steps", [WAIT_STEPS, FAILING_STEPS])
async def test_aborting_again_does_not_interrupt_the_cancel_handlers(
    httpx_mock: HTTPXMock, start_pool, steps
):
    inorbit = SlowAbortInOrbit(httpx_mock)
    pool = await start_pool()
    await submit_and_abort(pool, inorbit, steps)
    for _ in range(2):
        assert pool.abort_mission(MISSION_ID) == {"id": MISSION_ID, "cancelled": True}
    inorbit.can_reply.set()
    await wait_until_finished(pool)
    assert (inorbit.aborted, inorbit.unlocked) == (1, 1)


@pytest.mark.asyncio
@pytest.mark.parametrize("steps", [WAIT_STEPS, FAILING_STEPS])
async def test_mission_being_aborted_cannot_be_paused(httpx_mock: HTTPXMock, start_pool, steps):
    inorbit = SlowAbortInOrbit(httpx_mock)
    pool = await start_pool()
    await submit_and_abort(pool, inorbit, steps)
    with pytest.raises(InvalidMissionStateException):
        await pool.pause_mission(MISSION_ID)
    inorbit.can_reply.set()
    await wait_until_finished(pool)
    assert (inorbit.aborted, inorbit.unlocked) == (1, 1)
    assert not (await pool._db.fetch_mission(MISSION_ID)).state["paused"]
    with pytest.raises(MissionNotFoundException):
        await pool.pause_mission(MISSION_ID)


@pytest.mark.asyncio
async def test_shutdown_does_not_wait_for_the_handlers_of_an_aborted_mission(
    httpx_mock: HTTPXMock, start_pool
):
    inorbit = SlowAbortInOrbit(httpx_mock)
    pool = await start_pool()
    await submit_and_abort(pool, inorbit, WAIT_STEPS)
    # The handlers never end by themselves, and the timeout for shutting down is longer than this
    await asyncio.wait_for(pool.shutdown(timeout=60), timeout=10)


@pytest.mark.asyncio
@pytest.mark.parametrize("restart", [False, True])
async def test_mission_paused_after_it_was_completed_is_completed_when_resumed(
    httpx_mock: HTTPXMock, start_pool, restart
):
    inorbit = SlowAbortInOrbit(httpx_mock)
    inorbit.expressions["yes"] = True
    pool = await start_pool()
    pause = await interrupt_save(
        pool, starting("unlock robot after mission completed"), pool.pause_mission
    )
    await submit_steps(pool, ACTION_STEPS, USE_LOCKS)
    worker = pool._workers[MISSION_ID]
    await pause
    await wait_until(lambda: asyncio.sleep(0, worker.get_task().done()))
    assert inorbit.states[-2:] == [str(MissionState.completed), str(MissionState.paused)]
    assert inorbit.unlocked == 0
    if restart:
        await pool.shutdown()
        pool = await start_pool()

    await pool.resume_mission(MISSION_ID)
    await wait_until_finished(pool)
    assert inorbit.states[-1] == str(MissionState.completed)
    assert inorbit.actions == ["A1", "A2", "A3"]
    assert inorbit.unlocked == 1


@pytest.mark.asyncio
async def test_mission_paused_after_its_tree_ended_is_completed_when_resumed(
    httpx_mock: HTTPXMock, start_pool, monkeypatch
):
    inorbit = FakeInOrbit(httpx_mock)
    inorbit.expressions["yes"] = True
    pool = await start_pool()
    finishing = asyncio.Event()

    async def blocked_finish(self):
        finishing.set()
        await asyncio.Event().wait()

    with monkeypatch.context() as m:
        m.setattr(Worker, "finish", blocked_finish)
        await submit_steps(pool, ACTION_STEPS)
        await asyncio.wait_for(finishing.wait(), timeout=10)
        await pool.pause_mission(MISSION_ID)
        await pool.shutdown()

    pool = await start_pool()
    await pool.resume_mission(MISSION_ID)
    await wait_until_finished(pool)
    assert inorbit.states[-1] == str(MissionState.completed)
    assert inorbit.actions == ["A1", "A2", "A3"]


async def abort_and_shutdown(pool: WorkerPool, inorbit: SlowAbortInOrbit):
    """Aborts the mission and shuts down right away. Then forgets what was sent until now"""

    async def reply():
        # The abort is being saved by the time its handlers wait for a reply
        await inorbit.wait_for_requests(1)
        inorbit.can_reply.set()

    replying = asyncio.create_task(reply())
    assert pool.abort_mission(MISSION_ID) == {"id": MISSION_ID, "cancelled": True}
    await pool.shutdown()
    await replying
    inorbit.can_reply = asyncio.Event()
    inorbit.actions, inorbit.states, inorbit.waiting, inorbit.unlocked = [], [], 0, 0


WAYPOINT_STEP = {
    "label": "waypoint",
    "waypoint": {"x": 1, "y": 2, "theta": 0, "frameId": "map"},
    "timeoutSecs": 60,
}
LAST_STEP = {"label": "last", "runAction": {"actionId": "A3", "arguments": {}}}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "steps, label",
    [
        (WAIT_STEPS, "mission start"),
        ([*WAIT_STEPS, LAST_STEP], "wait"),
        ([WAYPOINT_STEP, LAST_STEP], "Wait until waypoint is reached 'waypoint'"),
        (
            [{"label": "if", "if": {"expression": "yes", "then": [WAYPOINT_STEP]}}, LAST_STEP],
            "Wait until waypoint is reached 'waypoint'",
        ),
        (FAILING_STEPS, "mission aborted"),
    ],
)
async def test_abort_before_a_restart_only_runs_the_cancel_handlers(
    httpx_mock: HTTPXMock, start_pool, steps, label
):
    inorbit = SlowAbortInOrbit(httpx_mock)
    inorbit.expressions["yes"] = True
    pool = await start_pool()
    interrupt = await interrupt_save(pool, starting(label), lambda _: None)
    await submit_steps(pool, steps, USE_LOCKS)
    await interrupt
    navigates = any(a.startswith("NavigateTo") for a in inorbit.actions)
    await abort_and_shutdown(pool, inorbit)
    pool = await start_pool()
    try:
        await inorbit.wait_for_requests(1)
        assert pool.abort_mission(MISSION_ID) == {"id": MISSION_ID, "cancelled": True}
        with pytest.raises(InvalidMissionStateException):
            await pool.pause_mission(MISSION_ID)
    finally:
        inorbit.can_reply.set()
    await wait_until_finished(pool)
    assert inorbit.states == [str(MissionState.aborted)]
    assert inorbit.unlocked == 1
    assert [a.split("-")[0] for a in inorbit.actions] == (["CancelNavGoal"] if navigates else [])


@pytest.mark.asyncio
async def test_abort_after_it_was_completed_stays_completed_after_a_restart(
    httpx_mock: HTTPXMock, start_pool
):
    inorbit = SlowAbortInOrbit(httpx_mock)
    pool = await start_pool()
    interrupt = await interrupt_save(
        pool, starting("unlock robot after mission completed"), lambda _: None
    )
    await submit_steps(pool, [LAST_STEP], USE_LOCKS)
    await interrupt
    assert inorbit.actions == ["A3"]
    await abort_and_shutdown(pool, inorbit)
    pool = await start_pool()
    await wait_until_finished(pool)
    assert inorbit.states == [str(MissionState.completed)]
    assert inorbit.actions == []
    assert inorbit.unlocked == 1


@pytest.mark.asyncio
async def test_abort_after_it_was_completed_unlocks_the_robot_without_mission_tracking(
    httpx_mock: HTTPXMock, start_pool, monkeypatch
):
    inorbit = SlowAbortInOrbit(httpx_mock)
    pool = await start_pool()
    interrupt = await interrupt_save(
        pool, starting("unlock robot after mission completed"), lambda _: None
    )
    await submit_steps(pool, [LAST_STEP], USE_LOCKS)
    await interrupt
    await abort_and_shutdown(pool, inorbit)
    # The restored worker has no Mission Tracking
    monkeypatch.setattr(Worker, "set_mt", lambda self, mt: None)
    pool = await start_pool()
    await wait_until_finished(pool)
    assert inorbit.states == []
    assert inorbit.unlocked == 1


async def abort_with_blocked_save(pool: WorkerPool):
    """Aborts the mission while the DB doesn't reply. Returns an event that unblocks it"""
    await submit_mission(pool)
    await wait_until_running(pool)
    save_mission = pool._db.save_mission
    can_save = asyncio.Event()

    async def blocked_save(mission):
        await can_save.wait()
        await save_mission(mission)

    pool._db.save_mission = blocked_save
    assert pool.abort_mission(MISSION_ID) == {"id": MISSION_ID, "cancelled": True}
    return can_save


@pytest.mark.asyncio
async def test_shutdown_waits_until_an_abort_is_saved(httpx_mock: HTTPXMock, start_pool):
    inorbit = FakeInOrbit(httpx_mock)
    pool = await start_pool()
    can_save = await abort_with_blocked_save(pool)
    task = pool._workers[MISSION_ID].get_task()
    shutdown = asyncio.create_task(pool.shutdown())
    # Unblock it when there is nothing else to wait for
    await wait_until(lambda: asyncio.sleep(0, task.done() and not pool._workers))
    can_save.set()
    await shutdown
    pool = await start_pool()
    await wait_until_finished(pool)
    assert inorbit.states[-1] == str(MissionState.aborted)


@pytest.mark.asyncio
async def test_shutdown_does_not_wait_forever_to_save_an_abort(httpx_mock: HTTPXMock, start_pool):
    FakeInOrbit(httpx_mock)
    pool = await start_pool()
    await abort_with_blocked_save(pool)
    await asyncio.wait_for(pool.shutdown(timeout=0.01), timeout=10)


@pytest.mark.asyncio
async def test_abort_can_be_overridden_as_async(
    httpx_mock: HTTPXMock, inorbit_api: InOrbitAPI, tmp_path
):
    class AsyncAbortPool(WorkerPool):
        async def abort_mission(self, mission_id):
            return super().abort_mission(mission_id)

    inorbit = FakeInOrbit(httpx_mock)
    for abort in (True, False):
        db = SqliteDB(str(tmp_path / "missions.db"))
        await db.connect()
        pool = AsyncAbortPool(inorbit_api, db)
        await pool.start()
        if abort:
            await submit_mission(pool)
            await wait_until_running(pool)
            result = await pool.abort_mission(MISSION_ID)
            assert result == {"id": MISSION_ID, "cancelled": True}
        else:
            await wait_until_finished(pool)
        await pool.shutdown()
    assert inorbit.states[-1] == str(MissionState.aborted)
    assert inorbit.states.count(str(MissionState.in_progress)) == 1


@pytest.mark.asyncio
async def test_mission_saved_without_the_abort_mark_is_resumed(httpx_mock: HTTPXMock, start_pool):
    FakeInOrbit(httpx_mock)
    pool = await start_pool()
    await submit_mission(pool)
    await wait_until_running(pool)
    saved = await pool._db.fetch_mission(MISSION_ID)
    # As saved by previous versions
    saved.state.pop("aborted", None)
    saved.finished = False
    await pool._db.save_mission(saved)
    await pool.shutdown()
    pool = await start_pool()
    await wait_until_running(pool)
