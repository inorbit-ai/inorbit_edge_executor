import asyncio

from .behavior_tree import CANCEL_TASK_PAUSE_MESSAGE
from .behavior_tree import BehaviorTreeErrorHandler
from .behavior_tree import MissionAbortedNode
from .behavior_tree import MissionCompletedNode
from .behavior_tree import NODE_STATE_ERROR
from .behavior_tree import NODE_STATE_SUCCESS
from .datatypes import MissionRuntimeOptions
from .datatypes import MissionRuntimeSharedMemory
from .datatypes import MissionWorkerState
from .exceptions import TaskPausedException
from .logger import setup_logger
from .observable import Observable

logger = setup_logger(name="Worker")


class Worker(Observable):
    """
    Worker is responsible for executing a mission and sending updates through
    Mission Tracking APIs and (in the future) persisting execution state so it can later be resumed
    if the process dies.

    Each worker keeps a state with the current mission step.

    This simple implementation uses "local" workers, in the same process
    """

    def __init__(
        self,
        mission,
        options: MissionRuntimeOptions,
        shared_memory: MissionRuntimeSharedMemory,
    ):
        super().__init__()
        self._mission = mission
        self._options = options
        self._finished = False
        self._paused = False
        self._mt = None
        self._robot = None
        self._robot_api_factory = None
        self._behavior_tree = None
        self._shared_memory = shared_memory
        self._task: asyncio.Task = None
        # Set once the behavior tree starts executing, which happens after creating its task
        self._tree_started = False
        # Set by cancel(). The cancel handlers may still be running
        self._cancelled = False
        # Set by abort() and saved, so that a restart finishes the abort. Not set by shutdown()
        self._aborted = False

    def id(self):
        return self._mission.id

    def set_behavior_tree(self, tree):
        if self._behavior_tree:
            raise Exception("Already initialized")
        self._behavior_tree = tree
        self.subscribe_to_tree_changes()

    def subscribe_to_tree_changes(self):
        # subscribe to changes in *any* node in the tree
        nodes = []
        self._behavior_tree.collect_nodes(nodes)
        for node in nodes:
            node.subscribe(self)

    def set_finished(self, finished):
        self._finished = finished

    def set_paused(self, paused):
        self._paused = paused

    def set_aborted(self, aborted):
        """Restore a saved abort: execute() will only run the cancel handlers"""
        self._aborted = self._cancelled = aborted

    def set_mt(self, mt):
        """Set the MissionTrackingAPI for this worker"""
        self._mt = mt

    async def notify(self, behavior_tree):
        """Notified when the behavior tree changed. Just propagate the event"""
        await self.notify_observers()

    async def execute(self):
        await self.start()
        if self.paused:
            # Paused before starting. pause_mission() takes care of saving it
            return
        # Only set here if it was aborted before a restart: abort() needs a task
        run = self._finish_abort if self._aborted else self._behavior_tree.execute
        self._task = asyncio.create_task(self._execute_tree(run))
        try:
            await self._task
            # if an unhandled exception is possible in a task (outside CancelledError),
            # result() allows to handle  the exception when awaiting the task.
            # In this case, it's needed to handle TaskPausedException and avoid marking
            # the task as finished if it was paused in the middle of its execution.
            self._task.result()
            await self.finish()
            self.set_finished(True)
        except TaskPausedException as e:
            # The task was paused, mission isn't finished
            logger.debug(f"Mission {self._mission.id} paused.")
        try:
            await self.notify_observers()
        except Exception as e:
            logger.error(f"error notifying observers worker={self.id()}", exc_info=True)
        logger.debug(
            f"finished. State {self._behavior_tree.state}. Last error "
            f" {self._behavior_tree.last_error}"
        )

    async def _execute_tree(self, run):
        self._tree_started = True
        try:
            await run()
        except asyncio.CancelledError:
            if not self._behavior_tree.already_executed():
                raise
            # The tree already ended, and only its last save was interrupted. execute() saves again

    async def _finish_abort(self):
        """Runs the cancel handlers of the nodes that were running, inner ones first, and no steps"""
        nodes = []
        self._behavior_tree.collect_nodes(nodes)
        if self._reported_as_completed(nodes):
            # Don't report it as aborted. The abort may have done it before the restart
            if self._mt is not None:
                await self._mt.completed()
            for node in nodes:
                if isinstance(node, MissionAbortedNode):
                    node.state = NODE_STATE_SUCCESS
        for node in reversed(nodes):
            if not isinstance(node, BehaviorTreeErrorHandler) or not node.cancelled_handler:
                continue
            # A cancelled node may not have run its handlers yet. If it did, they won't run again
            ended = node.state in (NODE_STATE_SUCCESS, NODE_STATE_ERROR)
            if not ended and (node is self._behavior_tree or node.start_ts):
                if node.error_context is not None:
                    node.error_context["last_error"] = node.behavior.last_error or "cancelled"
                await node.cancelled_handler.execute()

    @staticmethod
    def _reported_as_completed(nodes):
        return any(
            isinstance(node, MissionCompletedNode) and node.state == NODE_STATE_SUCCESS
            for node in nodes
        )

    async def start(self):
        """
        Prepare for execution. Includes changing the robot to "in mission" state.
        """
        # NOTE(mike) Consider moving this functionality to a behavior tree node
        if self._options.start_mode:
            try:
                await self._robot.add_tag(self._options.start_mode)
            except Exception:
                # The api already prints an error and there is not anything this service can do:
                # the mission gets executed anyway.
                pass

    async def finish(self):
        """
        Performs any cleanup task after the mission ended, including changing robot back to initial
        mode
        """
        # NOTE(mike) Consider moving this functionality to a behavior tree node
        if self._options.end_mode:
            try:
                await self._robot.add_tag(self._options.end_mode)
            except Exception:
                # The api already prints an error and there is not anything this service can do:
                # the mission gets executed anyway.
                pass

    def abort(self):
        """
        Cancel the worker execution, only once: cancelling again would interrupt the cancel
        handlers. Returns True if the worker was running or already cancelled, False otherwise.
        """
        cancelled = self._cancelled or self.cancel()
        self._aborted = self._aborted or cancelled
        return cancelled

    def cancel(self):
        """
        Cancel the worker execution, including any cancel handlers that are already running.
        Returns True if the worker was running, False otherwise.
        """
        if self._task:
            self._cancelled = True
            if self._tree_started:
                self._task.cancel()
            else:
                # A task cancelled before its first step never runs, so the cancel handlers would be
                # skipped. That step is already scheduled: cancel right after it.
                self._task.get_loop().call_soon(self._task.cancel)
            return True
        return False

    async def pause(self):
        """
        Mark the worker as paused and stop its execution. Returns False if the behavior tree had not
        started: it won't run, so nothing else will report it as paused.
        """
        already_paused = self.paused
        self.set_paused(True)
        if self._task and not already_paused:
            self._task.cancel(CANCEL_TASK_PAUSE_MESSAGE)
            # A node that is still saving its start won't run. The mission is saved before the node
            # handles the pause, so discard its start now: time spent paused must not count.
            nodes = []
            self._behavior_tree.collect_nodes(nodes)
            for node in nodes:
                if not node.state:
                    node.start_ts = None
        return self._tree_started

    async def report_paused(self):
        """Mark the mission as paused in Mission Tracking, when there is no tree running to do it"""
        if self._mt is not None:
            await self._mt.pause()

    def get_task(self) -> asyncio.Task | None:
        """Get the task associated with the worker. This is used to wait for the task to complete during shutdown."""
        return self._task

    async def resume(self):
        """
        Resumes the worker if it was paused. Returns True if the worker was paused and resumed, False otherwise.
        """
        if self.paused:
            self.set_paused(False)
            # Clears any exception hadlers so that the pause handlers can execute again
            self._behavior_tree.reset_handlers_execution()
            nodes = []
            self._behavior_tree.collect_nodes(nodes)
            for node in nodes:
                node.prepare_to_resume()
            # Mark the mission as un-paused in Mission Tracking
            # TODO(mike) Use null object pattern instead of checking for None everytime
            if self._mt is not None:
                if self._reported_as_completed(nodes):
                    # Paused after it was reported as completed. That node won't run again
                    await self._mt.completed()
                else:
                    await self._mt.resume()
            return True
        return False

    def serialize(self) -> MissionWorkerState:
        return MissionWorkerState(
            mission_id=self._mission.id,
            state=self.dump_object(),
            finished=self._finished,
            robot_id=self.robot_id,
            paused=self._paused,
        )

    def dump_object(self):
        """
        Used for serializing and debugging.
        It dumps a representation of the mission, its behavior tree and the execution status
        in a raw object (dict). This is serialized as an opaque JSON object to persistence DB.
        Some fields may be duplicated in their own columns in the DB for convenience (queries);
        see serialize().
        """
        return {
            "mission": self._mission.model_dump(by_alias=True, exclude_none=True),
            "shared_memory": self._shared_memory.model_dump(by_alias=True, exclude_none=True),
            "options": self._options.model_dump(by_alias=True, exclude_none=True),
            "tree": self._behavior_tree.dump_object(),
            "finished": self._finished,
            "paused": self._paused,
            "aborted": self._aborted,
            "robot_id": self.robot_id,
        }

    @property
    def paused(self):
        return self._paused

    @property
    def aborting(self):
        """True from the moment it is aborted until its cancel handlers finish"""
        return self._aborted and not self._paused and not self._finished

    @property
    def finished(self):
        return self._finished

    @property
    def robot_id(self):
        return self._mission.robot_id

    @property
    def shared_memory(self):
        return self._shared_memory
