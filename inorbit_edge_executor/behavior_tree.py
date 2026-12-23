"""
Behavior Trees: Implementation for execution of . Mission steps are (loosely) mapped to
nodes in a tree, that often execute in sequence (e.g. BehaviorTreeSequential). There may also
be additional nodes, implicit in the mission definition (e.g. marking the mission as started or
completed in Mission Tracking), or inherent to the execution (an error handler, or a timeout
wrapping another node or step). They are also designed to be extensible to new types of nodes,
including in the future conditionals, iterations, etc. -- there's extensive literature on BTs.

To learn how Mission steps are mapped to which Behavior Tree nodes, see build_tree_for_mission()
and NodeFromStepBuilder.

Behavior Trees must be serializable, since their execution state is persisted in a database in
case the execution service or worker is killed. The mission execution should resume from the point
it was left. (Note that the initial version may have some limitations around this; see comments).

TODOs in this file:
 - Correctly resume timeout/wait nodes, taking into account the time left
 - For Action nodes, read API response and fail if the action was not executed. (Even better: wait
   for completion if the state is 'running')
"""

import asyncio
import sys
import traceback
from datetime import datetime
from typing import Dict
from typing import List
from typing import Union
from typing import Callable

from async_timeout import timeout

from .datatypes import MissionRuntimeOptions
from .datatypes import MissionRuntimeSharedMemory
from .datatypes import MissionStep
from .datatypes import MissionStepPoseWaypoint
from .datatypes import MissionStepRunAction
from .datatypes import MissionStepSetData
from .datatypes import MissionStepWait
from .datatypes import MissionStepWaitUntil
from .datatypes import MissionStepIf
from .datatypes import Target
from .exceptions import TaskPausedException
from .inorbit import ACTION_CANCEL_NAV_ID
from .inorbit import ACTION_NAVIGATE_TO_ID
from .inorbit import MissionStatus
from .inorbit import MissionTrackingMission
from .inorbit import RobotApi
from .inorbit import RobotApiFactory
from .logger import setup_logger
from .mission import Mission
from .observable import Observable

logger = setup_logger(name="BehaviorTree")

# Shared message between Workers and Behavior Trees
# This message is used in the Behavior Trees to differentiate a cancelled task from a paused task.
CANCEL_TASK_PAUSE_MESSAGE = "pause"

# Tree node states
NODE_STATE_RUNNING = "running"
NODE_STATE_CANCELLED = "cancelled"
NODE_STATE_ERROR = "error"
NODE_STATE_SUCCESS = "success"
NODE_STATE_PAUSED = "paused"

# Arguments that modify behavior
WAYPOINT_DISTANCE_TOLERANCE = "waypointDistanceTolerance"
WAYPOINT_DISTANCE_TOLERANCE_DEFAULT = 1
WAYPOINT_ANGULAR_TOLERANCE = "waypointAngularTolerance"
WAYPOINT_ANGULAR_TOLERANCE_DEFAULT = 1


class BehaviorTreeBuilderContext:
    """
    This object represent all context necessary to build ANY behavior tree node, whether this
    happens during dispatching a mission or de-serializing incomplete missions from storage.
    """

    def __init__(
        self,
        robot_api: RobotApi = None,
        mt: MissionTrackingMission = None,
        mission: Mission = None,
        error_context: Dict[str, str] = {},
        robot_api_factory: RobotApiFactory = None,
        options: MissionRuntimeOptions = None,
        shared_memory: MissionRuntimeSharedMemory = None,
    ):
        self._robot_api = robot_api
        self._mt = mt
        self._mission = mission
        self._error_context = error_context
        self._robot_api_factory = robot_api_factory
        self._options = options
        self._shared_memory = shared_memory

    @property
    def robot_api(self) -> RobotApi:
        return self._robot_api

    @robot_api.setter
    def robot_api(self, robot_api: RobotApi):
        self._robot_api = robot_api

    @property
    def robot_api_factory(self) -> RobotApiFactory:
        return self._robot_api_factory

    @robot_api_factory.setter
    def robot_api_factory(self, robot_api_factory: RobotApiFactory):
        self._robot_api_factory = robot_api_factory

    @property
    def mt(self) -> MissionTrackingMission:
        return self._mt

    @mt.setter
    def mt(self, mt: MissionTrackingMission):
        self._mt = mt

    @property
    def mission(self) -> Mission:
        return self._mission

    @mission.setter
    def mission(self, mission: Mission):
        self._mission = mission

    @property
    def error_context(self):
        return self._error_context

    @error_context.setter
    def error_context(self, error_context: Dict[str, str]):
        self._error_context = error_context

    # Options come from the svc-mission-dispatcher and are parsed in this service
    # as MissionRuntimeOptions. Used for locks and waypoint's tolerances in
    # behavior trees
    @property
    def options(self):
        return self._options

    @options.setter
    def options(self, options: MissionRuntimeOptions):
        self._options = options

    @property
    def shared_memory(self):
        return self._shared_memory

    @shared_memory.setter
    def shared_memory(self, shared_memory: MissionRuntimeSharedMemory):
        self._shared_memory = shared_memory


class BehaviorTree(Observable):
    """
    Superclass for all Behavior Tree nodes.

    When adding a new subclass, make sure to:
      - call super.__init__() with all **kwargs accepted in this constructor
      - reimplement _execute()
      - implement dump_object() if there is any property that needs to be persisted
      - implement a @classmethod FromObject(), which must receive as args exactly the fields
        added by dump_object(). (See examples in various classes in this file)
      - List the class in accepted_node_types[] list (by the end of this file) to register it
        for (de)serialization
      - Any node type with sub-nodes (non-leaf node) must reimplement collect_nodes to list
        all nodes in the tree
    """

    def __init__(self, label=None, state="", last_error="", start_ts=None):
        super().__init__()
        self.state = state
        self.label = label
        self.last_error = last_error
        self.start_ts = start_ts

    def already_executed(self):
        """
        Determines if this node has already ran. We currently represent it with various states,
        exceptthe initial empty one or "running" or "paused" (meaning it is running, or it
        was persisted while running or it was intentionally paused)
        """
        return self.state and self.state != NODE_STATE_RUNNING and self.state != NODE_STATE_PAUSED

    async def on_pause(self):
        pass

    async def _execute(self):
        pass

    async def _notify_start(self):
        """Notifies that this node starts executing for the first time"""
        await self.notify_observers()

    def prepare_to_resume(self):
        """
        Called on every node of a paused tree before executing it again. Nodes that need to finish
        what a pause started, in case it was saved before the tree stopped, reimplement this call.
        """
        pass

    def reset_execution(self):
        """
        Completely reset any "finished" state. This is internally used to mark nodes that already
        executed (e.g. a pause handler) as not executed.

        Most subclasses do not need to reimplement this call; but most importantly,
        BehaviorTreeErrorHandler and BehaviorTreeSequential implement it.
        """
        self.state = ""
        self.start_ts = None
        self.last_error = ""

    def reset_handlers_execution(self):
        """
        Clears any "finished" state on error or pause handlers. This is done so in case we retry
        a mission (after errors) or resume a mission (after pausing), the handlers can be executed
        again and do not ignore calls to execute()

        Most subclasses do not need to reimplement this call; but most importantly,
        BehaviorTreeErrorHandler implements it.
        """
        pass

    async def execute(self):
        if self.already_executed():
            logger.debug(
                f"BT: Called execute on an already executed node; ignoring {self.label} "
                f"state={self.state}"
            )
            # It already ran! ignore
            return
        # Every time a node gets executed for the first time, it stores the start_ts.
        # This happens because some times a Node can start its execution and for
        # some reason it could get paused or interruped, in that case, when the node
        # is about to get executed again the start_ts should remain the same one
        # that was set the first time it tried to execute.
        started = bool(self.start_ts)
        try:
            if not started:
                # Empty until it runs, also if it was paused here before. See Worker.pause()
                self.state = ""
                self.start_ts = datetime.now().timestamp()
                await self._notify_start()
                started = True
            self.state = NODE_STATE_RUNNING
            await self._execute()
        except asyncio.CancelledError as e:
            if not started:
                # Interrupted while saving its start. Time spent paused must not count as execution
                # time of a node that didn't run yet.
                self.start_ts = None
            if str(e) == CANCEL_TASK_PAUSE_MESSAGE:
                if started:
                    await self.on_pause()
                self.state = NODE_STATE_PAUSED
                self.last_error = "paused"
            else:
                self.state = NODE_STATE_CANCELLED
                self.last_error = "cancelled"
            await self.notify_observers()
            return
        except Exception as e:
            self.state = NODE_STATE_ERROR
            self.last_error = str(e)
        if self.state == NODE_STATE_RUNNING and not self.state == NODE_STATE_PAUSED:
            self.state = NODE_STATE_SUCCESS
        await self.notify_observers()

    def dump_object(self):
        """
        Serializes this tree. Used for persisting tree states.
        """
        obj = {
            "type": self.__class__.__name__,
            "state": self.state,
        }
        if self.label:
            obj["label"] = self.label
        if self.last_error:
            obj["last_error"] = self.last_error
        if self.start_ts:
            obj["start_ts"] = self.start_ts
        return obj

    def collect_nodes(self, nodes_list: List):  # TODO how to define List[BehaviorTree], same class?
        """
        Collects all tree nodes (including self) to the list nodes.
        Subclasses with children must reimplement this method to recursively visit children nodes.
        """
        nodes_list.append(self)


class BehaviorTreeSequential(BehaviorTree):
    """
    Sequential execution of several nodes (or trees). Normally part of the "steps" sequence of
    a mission, although also used anywhere we need multiple nodes to execute in sequence.
    Failing to execute any node will stop the sequence and mark this tree node also as failed.
    """

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.nodes = []

    def add_node(self, node: BehaviorTree):
        self.nodes.append(node)

    async def _execute(self):
        for node in self.nodes:
            # skip nodes that already ran. Necessary when resuming execution of a persisted tree.
            # TODO(herchu) move to a model where we can execute arbitrary nodes keeping track
            # of current one, without requiring to execute everything in a single asyncio task
            if not node.already_executed():
                await node.execute()
            else:
                logger.debug(
                    f"BTSequential: Skipping execution of already executed node {node.label} "
                    f"state={node.state}"
                )
            # Also checked for nodes that already ran: the mission may have been paused after a node
            # failed, but before the failure was handled.
            if node.state != NODE_STATE_SUCCESS:
                self.state = node.state
                self.last_error = f"{node.label}: {node.last_error}"
                return

    def reset_execution(self):
        super().reset_execution()
        for node in self.nodes:
            node.reset_execution()

    def reset_handlers_execution(self):
        super().reset_handlers_execution()
        for node in self.nodes:
            node.reset_handlers_execution()

    def dump_object(self):
        object = super().dump_object()
        object["children"] = [n.dump_object() for n in self.nodes]
        return object

    @classmethod
    def from_object(cls, context: BehaviorTreeBuilderContext, children, **kwargs):
        tree = BehaviorTreeSequential(**kwargs)
        for child in children:
            tree.add_node(build_tree_from_object(context, child))
        return tree

    def collect_nodes(self, nodes_list: List):
        super().collect_nodes(nodes_list)
        for node in self.nodes:
            node.collect_nodes(nodes_list)


class BehaviorTreeErrorHandler(BehaviorTree):
    """
    Wrapper to control error conditions in trees. It allows catching exceptions from a wrapped
    tree, and executing one "error handler" (also a tree) when that exception happens. Those errors
    are caught from exceptions; and the "cancelled" exception is distinguished from any other
    arbitrary exception, given its own error handler tree.
    """

    def __init__(
        self,
        context,
        behavior: BehaviorTree,
        error_handler: BehaviorTree,
        cancelled_handler: BehaviorTree,
        pause_handler: BehaviorTree = None,
        error_context: Dict[str, str] = None,
        # If true, this flag makes the pause handler reset
        # the whole behavior tree and handlers when a pause is triggered.
        reset_execution_on_pause=False,
        **kwargs,
    ):
        super().__init__(**kwargs)
        self.behavior = behavior
        self.error_handler = error_handler
        self.cancelled_handler = cancelled_handler
        self.error_context = error_context
        self.pause_handler = pause_handler
        self.reset_execution_on_pause = reset_execution_on_pause

    async def _notify_start(self):
        # The start of this node is saved together with the start of its behavior, which follows.
        # Handlers only run for the behavior, so a pause or abort must not be received before it.
        pass

    async def _execute(self):
        try:
            await self.behavior.execute()
            state = self.behavior.state
        except asyncio.CancelledError as e:
            # Interrupted while the behavior was saving its final state
            state = self.behavior.state
            if state == NODE_STATE_SUCCESS:
                raise
            if state == NODE_STATE_ERROR:
                paused = str(e) == CANCEL_TASK_PAUSE_MESSAGE
                state = NODE_STATE_PAUSED if paused else NODE_STATE_CANCELLED
        if state == NODE_STATE_ERROR:
            if self.error_context is not None:
                self.error_context["last_error"] = self.behavior.last_error
            await self.error_handler.execute()
            self.state = self.error_handler.state
            self.last_error = self.error_handler.last_error
            if self.state in (NODE_STATE_CANCELLED, NODE_STATE_PAUSED):
                # Interrupted before the error was handled
                state = self.state
        if state == NODE_STATE_CANCELLED:
            if self.error_context is not None:
                self.error_context["last_error"] = self.behavior.last_error
            if self.cancelled_handler is not None:
                await self.cancelled_handler.execute()
                self.state = self.cancelled_handler.state
                self.last_error = self.cancelled_handler.last_error
            else:
                self.state = state
                self.last_error = self.behavior.last_error
        elif state == NODE_STATE_PAUSED:
            if self.pause_handler is not None:
                await self.pause_handler.execute()
                # Resets the execution of the behavior tree and handlers
                if self.reset_execution_on_pause:
                    self.behavior.reset_execution()
                    self.reset_handlers_execution()
                # After executing pause_handler, TaskPausedException is raised to stop
                # the execution of worker.execute() and make sure the worker is not marked
                # as finished.
                # Currently running node is serialized and stored in "Paused" state, and it
                # will be executed again when the worker resumes its execution.
                raise TaskPausedException
            else:
                self.state = state
                self.last_error = self.behavior.last_error

    def prepare_to_resume(self):
        if (
            self.reset_execution_on_pause
            and not self.already_executed()
            and self.behavior.state != NODE_STATE_SUCCESS
        ):
            # The pause handler may have run without saving this reset
            self.behavior.reset_execution()
            self.reset_handlers_execution()

    def reset_handlers_execution(self):
        if self.error_handler:
            self.error_handler.reset_execution()
        if self.cancelled_handler:
            self.cancelled_handler.reset_execution()
        if self.pause_handler:
            self.pause_handler.reset_execution()

    def reset_execution(self):
        # No other child nodes, only handlers
        self.reset_handlers_execution()

    def collect_nodes(self, nodes_list: List):
        super().collect_nodes(nodes_list)
        if self.behavior:
            self.behavior.collect_nodes(nodes_list)
        if self.error_handler:
            self.error_handler.collect_nodes(nodes_list)
        if self.cancelled_handler:
            self.cancelled_handler.collect_nodes(nodes_list)
        if self.pause_handler:
            self.pause_handler.collect_nodes(nodes_list)

    def dump_object(self):
        object = super().dump_object()
        object["children"] = [self.behavior.dump_object()]
        object["error_handler"] = self.error_handler.dump_object() if self.error_handler else None
        object["cancelled_handler"] = (
            self.cancelled_handler.dump_object() if self.cancelled_handler else None
        )
        object["pause_handler"] = self.pause_handler.dump_object() if self.pause_handler else None
        object["reset_execution_on_pause"] = self.reset_execution_on_pause
        return object

    @classmethod
    def from_object(
        cls,
        context: BehaviorTreeBuilderContext,
        children,
        error_handler,
        cancelled_handler,
        pause_handler=None,
        reset_execution_on_pause=False,
        **kwargs,
    ):
        behavior_tree: BehaviorTree = build_tree_from_object(context, children[0])
        cancelled_handler_tree: BehaviorTree = (
            build_tree_from_object(context, cancelled_handler) if cancelled_handler else None
        )
        error_handler_tree: BehaviorTree = (
            build_tree_from_object(context, error_handler) if error_handler else None
        )
        error_context = context.error_context
        # NOTE (Elvio): This validation was added for backward compatibility when the pause/resume
        # feature was added
        if pause_handler:
            pause_handler_tree: BehaviorTree = build_tree_from_object(context, pause_handler)
        else:
            pause_handler_tree = None
        tree = BehaviorTreeErrorHandler(
            context,
            behavior_tree,
            error_handler_tree,
            cancelled_handler_tree,
            pause_handler_tree,
            error_context,
            reset_execution_on_pause,
            **kwargs,
        )
        return tree


class TimeoutNode(BehaviorTree):
    """
    Node that wraps the execution of an arbitrary tree, with a given timeout. If this timeout
    triggers before the node is completed, its asyncio.task gets cancelled. The node is marked
    as failed when timing out.
    It is used in any mission step with a "timeoutSecs" property.
    """

    def __init__(self, timeout_seconds, wrapped_bt, **kwargs):
        super().__init__(**kwargs)
        self.timeout_seconds = timeout_seconds
        self.wrapped_bt = wrapped_bt

    async def _execute(self):
        real_timeout = self.start_ts + self.timeout_seconds - datetime.now().timestamp()
        if real_timeout < 0 and not self.wrapped_bt.already_executed():
            # Timeout time has elapsed, the service could have stopped or restarted.
            raise asyncio.TimeoutError(f"timeout after waiting {self.timeout_seconds} seconds")
        try:
            async with timeout(real_timeout) as cm:
                await self.wrapped_bt.execute()
                if cm.expired:
                    raise asyncio.TimeoutError(
                        f"timeout after waiting {self.timeout_seconds} seconds"
                    )
                if self.wrapped_bt.state == NODE_STATE_ERROR:
                    raise Exception(self.wrapped_bt.last_error)
                if self.wrapped_bt.state == NODE_STATE_CANCELLED:
                    raise asyncio.CancelledError()
                if self.wrapped_bt.state == NODE_STATE_PAUSED:
                    self.state = NODE_STATE_PAUSED
                    self.last_error = self.wrapped_bt.last_error
        except asyncio.TimeoutError as e:
            raise e

    def collect_nodes(self, nodes_list: List):
        super().collect_nodes(nodes_list)
        self.wrapped_bt.collect_nodes(nodes_list)

    def dump_object(self):
        object = super().dump_object()
        object["wrapped_bt"] = self.wrapped_bt.dump_object()
        object["timeout_seconds"] = self.timeout_seconds
        return object

    @classmethod
    def from_object(cls, context, timeout_seconds, wrapped_bt, **kwargs):
        wrapped_bt = build_tree_from_object(context, wrapped_bt)
        return TimeoutNode(timeout_seconds, wrapped_bt, **kwargs)


class WaitNode(BehaviorTree):
    """
    Node that simply waits for certain number of seconds, and then succeeds.
    It is used for mission steps using timeoutSecs without any other property, meaning they are
    simply waits -- the execution state is always success (unless this node is interrupted by
    some other condition).
    """

    def __init__(self, context, wait_seconds, **kwargs):
        super().__init__(**kwargs)
        self.wait_seconds = wait_seconds

    async def _execute(self):
        wait_time = self.start_ts + self.wait_seconds - datetime.now().timestamp()
        if wait_time < 0:
            # Waiting time has elapsed, the service could have stopped or restarted.
            return
        await asyncio.sleep(wait_time)

    def dump_object(self):
        object = super().dump_object()
        object["wait_seconds"] = self.wait_seconds
        return object

    @classmethod
    def from_object(cls, context, wait_seconds, **kwargs):
        return WaitNode(context, wait_seconds, **kwargs)


class RunActionNode(BehaviorTree):
    """
    Runs an action through REST APIs. This is one of the most common mission steps, running actions
    on the robot executing the mission. It also supports running actions on a different "target"
    (in this first version: another robot).
    """

    def __init__(
        self,
        context: BehaviorTreeBuilderContext,
        action_id,
        arguments,
        target: Target = None,
        max_retries: int = 3,
        retry_wait_seconds: float = 5.0,
        **kwargs,
    ):
        super().__init__(**kwargs)
        self.mt = context.mt
        self.action_id = action_id
        self.arguments = arguments
        self.target = target
        self.max_retries = max_retries
        self.retry_wait_seconds = retry_wait_seconds
        if self.target is None:
            self.robot = context.robot_api
        else:
            self.robot = context.robot_api_factory.build(self.target.robot_id)

    async def _execute(self):
        arguments = await self.mt.resolve_arguments(self.arguments)

        last_exception = None
        for attempt in range(self.max_retries + 1):
            try:
                resp = await self.robot.execute_action(self.action_id, arguments=arguments)
                # TODO track action execution, as done in the app. This JSON response only guarantees
                # the action was *started*.
                return  # Success, exit retry loop
            except Exception as e:
                last_exception = e
                if attempt < self.max_retries:
                    logger.warning(
                        f"Action execution failed (attempt {attempt + 1}/{self.max_retries + 1}): {e}. "
                        f"Retrying in {self.retry_wait_seconds} seconds..."
                    )
                    await asyncio.sleep(self.retry_wait_seconds)
                else:
                    logger.error(
                        f"Action execution failed after {self.max_retries + 1} attempts: {e}"
                    )

        # All retries exhausted, raise the last exception
        raise last_exception

    async def on_pause(self):
        # TODO (Elvio): Here goes the logic to stop an action when a Mission is paused
        # e.g. Cancel the navigation if a waypoint action is paused.
        logger.debug("TODO: Implement on_pause in RunActionNode")

    def dump_object(self):
        object = super().dump_object()
        object["action_id"] = self.action_id
        object["arguments"] = self.arguments
        object["max_retries"] = self.max_retries
        object["retry_wait_seconds"] = self.retry_wait_seconds
        if self.target is not None:
            object["target"] = self.target.dump_object()
        return object

    @classmethod
    def from_object(
        cls,
        context,
        action_id,
        arguments,
        target=None,
        max_retries=3,
        retry_wait_seconds=5.0,
        **kwargs,
    ):
        if target is not None:
            target = Target.from_object(**target)
        return RunActionNode(
            context, action_id, arguments, target, max_retries, retry_wait_seconds, **kwargs
        )


class WaitExpressionNode(BehaviorTree):
    """
    Node that evaluates an expression, waiting for its value to be true.
    The expression is evaluated through REST APIs, normally in the same robot that executes the
    mission.
    In this version, it simply re-evaluates the expression every few seconds (not reactive to
    data source changes).
    """

    def __init__(
        self,
        context: BehaviorTreeBuilderContext,
        expression: str,
        target: Target = None,
        retry_wait_secs: float = 3,
        **kwargs,
    ):
        super().__init__(**kwargs)
        self.expression = expression
        self.target = target
        if self.target is None:
            self.robot = context.robot_api
        else:
            self.robot = context.robot_api_factory.build(self.target.robot_id)
        self.retry_wait_secs = retry_wait_secs

    async def _execute(self):
        result = False
        logger.debug(f"waiting for expression {self.expression} on {self.robot.robot_id}")
        while not result:
            try:
                result = await self.robot.evaluate_expression(self.expression)
            except Exception as e:
                logger.error(f"Error evaluating expression {self.expression}: {e}")
            if not result:
                await asyncio.sleep(self.retry_wait_secs)
        logger.debug(f"expression {self.expression} == true")

    def dump_object(self):
        object = super().dump_object()
        object["expression"] = self.expression
        if self.target is not None:
            object["target"] = self.target.dump_object()
        object["retry_wait_secs"] = self.retry_wait_secs
        return object

    @classmethod
    def from_object(cls, context, expression, target=None, **kwargs):
        if target is not None:
            target = Target.from_object(**target)
        return WaitExpressionNode(context, expression, target, **kwargs)


class IfNode(BehaviorTree):
    """
    Node that evaluates an expression once and conditionally executes either a "then" or "else"
    branch based on the result. The expression is evaluated through REST APIs, normally in the same
    robot that executes the mission.
    """

    def __init__(
        self,
        context: BehaviorTreeBuilderContext,
        expression: str,
        then_branch: BehaviorTree,
        else_branch: BehaviorTree = None,
        target: Target = None,
        retry_wait_secs: float = 3,
        **kwargs,
    ):
        super().__init__(**kwargs)
        self.expression = expression
        self.retry_wait_secs = retry_wait_secs
        self.then_branch = then_branch
        self.else_branch = else_branch
        self.target = target
        if self.target is None:
            self.robot = context.robot_api
        else:
            self.robot = context.robot_api_factory.build(self.target.robot_id)

    async def _execute(self):
        logger.debug(f"evaluating expression {self.expression} on {self.robot.robot_id}")
        try:
            result = None
            max_attempts = 5
            for attempt in range(1, max_attempts + 1):
                try:
                    logger.debug(
                        f"Attempt {attempt}/{max_attempts} to evaluate expression: {self.expression}"
                    )
                    result = await self.robot.evaluate_expression(self.expression)
                    break
                except Exception as e:
                    logger.warning(
                        f"Attempt {attempt} failed for expression {self.expression}: {e}"
                    )
                    if attempt < max_attempts:
                        await asyncio.sleep(self.retry_wait_secs)
                    else:
                        logger.error(
                            f"All {max_attempts} attempts failed for expression {self.expression}"
                        )
                        raise
        except Exception as e:
            logger.error(f"Error evaluating expression {self.expression}: {e}")
            raise e

        if result:
            logger.debug(f"expression {self.expression} == true, executing then branch")
            await self.then_branch.execute()
            self.state = self.then_branch.state
            self.last_error = self.then_branch.last_error
        else:
            if self.else_branch is not None:
                logger.debug(f"expression {self.expression} == false, executing else branch")
                await self.else_branch.execute()
                self.state = self.else_branch.state
                self.last_error = self.else_branch.last_error
            else:
                logger.debug(f"expression {self.expression} == false, no else branch, succeeding")
                # No else branch, succeed (no-op)
                self.state = NODE_STATE_SUCCESS
                self.last_error = ""

    def reset_execution(self):
        super().reset_execution()
        if self.then_branch:
            self.then_branch.reset_execution()
        if self.else_branch:
            self.else_branch.reset_execution()

    def reset_handlers_execution(self):
        super().reset_handlers_execution()
        if self.then_branch:
            self.then_branch.reset_handlers_execution()
        if self.else_branch:
            self.else_branch.reset_handlers_execution()

    def collect_nodes(self, nodes_list: List):
        super().collect_nodes(nodes_list)
        if self.then_branch:
            self.then_branch.collect_nodes(nodes_list)
        if self.else_branch:
            self.else_branch.collect_nodes(nodes_list)

    def dump_object(self):
        object = super().dump_object()
        object["expression"] = self.expression
        object["then_branch"] = self.then_branch.dump_object()
        if self.else_branch is not None:
            object["else_branch"] = self.else_branch.dump_object()
        if self.target is not None:
            object["target"] = self.target.dump_object()
        object["retry_wait_secs"] = self.retry_wait_secs
        return object

    @classmethod
    def from_object(cls, context, expression, then_branch, else_branch=None, target=None, **kwargs):
        then_branch_tree = build_tree_from_object(context, then_branch)
        else_branch_tree = build_tree_from_object(context, else_branch) if else_branch else None
        if target is not None:
            target = Target.from_object(**target)
        return IfNode(context, expression, then_branch_tree, else_branch_tree, target, **kwargs)


class DummyNode(BehaviorTree):
    async def _execute(self):
        pass

    @classmethod
    def from_object(
        cls,
        context,
        **kwargs,
    ):
        return DummyNode(**kwargs)


class MissionStartNode(BehaviorTree):
    """
    Node that marks missions as started in Mission Tracking. Used at the start of a behavior tree
    execution of a mission.
    """

    def __init__(self, context: BehaviorTreeBuilderContext, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.mt = context.mt

    async def _execute(self):
        await self.mt.start()

    # dump_object(): inherited

    @classmethod
    def from_object(cls, context, **kwargs):
        return MissionStartNode(context, **kwargs)


class MissionInProgressNode(BehaviorTree):
    """
    Node that marks missions as in progress in Mission Tracking.
    """

    def __init__(self, context: BehaviorTreeBuilderContext, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.mt = context.mt

    async def _execute(self):
        await self.mt.mark_in_progress()

    @classmethod
    def from_object(cls, context, **kwargs):
        return MissionInProgressNode(context, **kwargs)


class MissionCompletedNode(BehaviorTree):
    """
    Node that marks missions as completed in Mission Tracking. Normally used at the end of a normal
    behavior tree execution of a mission.
    """

    def __init__(self, context: BehaviorTreeBuilderContext, *args, **kwargs):
        self.mt = context.mt
        super().__init__(*args, **kwargs)

    async def _execute(self):
        await self.mt.completed()

    # dump_object(): inherited

    @classmethod
    def from_object(cls, context, **kwargs):
        return MissionCompletedNode(context, **kwargs)


class MissionPausedNode(BehaviorTree):
    """
    Node that marks missions as paused in Mission Tracking. Used when a behavior tree node
    execution gets paused.
    """

    def __init__(self, context: BehaviorTreeBuilderContext, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.mt = context.mt

    async def _execute(self):
        await self.mt.pause()

    # dump_object(): inherited

    @classmethod
    def from_object(cls, context, **kwargs):
        return MissionPausedNode(context, **kwargs)


class MissionAbortedNode(BehaviorTree):
    """
    Node that marks missions as aborted in Mission Tracking. Normally used in the error handler
    trees.
    """

    def __init__(
        self,
        context: BehaviorTreeBuilderContext,
        status: MissionStatus = MissionStatus.error,
        **kwargs,
    ):
        self.mt = context.mt
        self.error_context = context.error_context
        self.status = status
        super().__init__(**kwargs)

    async def _execute(self):
        await self.mt.add_data(dict(last_error=self.error_context.get("last_error", "unknown")))
        await self.mt.abort(self.status)

    def dump_object(self):
        object = super().dump_object()
        # Note: Enums are not (de)serializable, so we serialize status and str
        object["status"] = str(self.status)
        return object

    @classmethod
    def from_object(cls, context, status, **kwargs):
        # Note: Enums are not (de)serializable, so we serialize status and str
        return MissionAbortedNode(context, MissionStatus(status), **kwargs)


class TaskStartedNode(BehaviorTree):
    """
    Node to mark a Mission Tracking task as completed. Created at the start of mission definition
    steps containing the flag to complete tasks.
    """

    def __init__(self, context: BehaviorTreeBuilderContext, task_id: str, **kwargs):
        self.mt = context.mt
        self.mission = context.mission
        self.task_id = task_id
        super().__init__(**kwargs)

    async def _execute(self):
        self.mission.mark_task_in_progress(self.task_id)
        await self.mt.report_tasks()

    def dump_object(self):
        object = super().dump_object()
        object["task_id"] = self.task_id
        return object

    @classmethod
    def from_object(cls, context, task_id, **kwargs):
        return TaskStartedNode(context, task_id, **kwargs)


class TaskCompletedNode(BehaviorTree):
    """
    Node to mark a Mission Tracking task as completed. Created at the end of mission definition
    steps containing the flag to complete tasks.
    """

    def __init__(self, context: BehaviorTreeBuilderContext, task_id: str, *args, **kwargs):
        self.mt = context.mt
        self.mission = context.mission
        self.task_id = task_id
        super().__init__(*args, **kwargs)

    async def _execute(self):
        self.mission.mark_task_completed(self.task_id)
        await self.mt.report_tasks()

    def dump_object(self):
        object = super().dump_object()
        object["task_id"] = self.task_id
        return object

    @classmethod
    def from_object(cls, context, task_id, **kwargs):
        node = TaskCompletedNode(context, task_id, **kwargs)
        return node


class SetDataNode(BehaviorTree):
    """
    Node to set or append freeform user data to the Mission Tracking mission.
    Directly mapped from setData steps.
    """

    def __init__(
        self, context: BehaviorTreeBuilderContext, data: Dict[str, Union[str, int]], *args, **kwargs
    ):
        self.mt = context.mt
        self.data = data
        self.robot = context.robot_api
        self.robot_api_factory = context.robot_api_factory
        super().__init__(*args, **kwargs)

    async def _execute(self):
        data_dict = {}
        for key, value in self.data.items():
            if isinstance(value, dict):
                expression = value.get("expression")
                target_robot_id = value.get("target", {}).get("robotId")
                robot = (
                    self.robot_api_factory.build(target_robot_id) if target_robot_id else self.robot
                )
                evaluated_data = await robot.evaluate_expression(expression)
                data_dict[key] = evaluated_data
            else:
                data_dict[key] = value
        await self.mt.add_data(data_dict)

    def dump_object(self):
        object = super().dump_object()
        object["data"] = self.data.copy()
        return object

    @classmethod
    def from_object(cls, context, data, **kwargs):
        node = SetDataNode(context, data, **kwargs)
        return node


class LockRobotNode(BehaviorTree):
    """
    Node to lock the robot (and keep it locked; it renews locks if necessary)
    """

    def __init__(self, context: BehaviorTreeBuilderContext, *args, **kwargs):
        self.robot = context.robot_api
        self.use_locks = context.options.use_locks
        super().__init__(*args, **kwargs)

    async def _execute(self):
        # Locks the robot only if it's explicitly sent in mission runtime options
        if self.use_locks:
            logger.debug(f"MissionRuntimeOptions: use_locks = {self.use_locks}. Locking the robot.")
            await self.robot.lock_robot(True)

    @classmethod
    def from_object(cls, context, **kwargs):
        return LockRobotNode(context, **kwargs)


class UnlockRobotNode(BehaviorTree):
    """
    Node to release a robot lock
    """

    def __init__(self, context: BehaviorTreeBuilderContext, *args, **kwargs):
        self.robot = context.robot_api
        self.use_locks = context.options.use_locks
        super().__init__(*args, **kwargs)

    async def _execute(self):
        # Unlocks the robot only if it's explicitly sent in mission runtime options
        if self.use_locks:
            logger.debug(
                f"MissionRuntimeOptions: use_locks = {self.use_locks}. Unlocking the robot."
            )
            await self.robot.unlock_robot(True)

    @classmethod
    def from_object(cls, context, **kwargs):
        return UnlockRobotNode(context, **kwargs)


class MissionStepCancelledNode(BehaviorTree):
    """
    Node to cancel the entire mission when a mission step is cancelled.
    It's only necessary for steps which have subtrees (e.g. waypoints).
    """

    def __init__(
        self,
        context: BehaviorTreeBuilderContext,
        node_state: str,
        *args,
        **kwargs,
    ):
        self.context = context
        self.node_state = node_state
        super().__init__(*args, **kwargs)

    async def _execute(self):
        self.state = (
            self.node_state
            if self.node_state in [NODE_STATE_ERROR, NODE_STATE_CANCELLED]
            else NODE_STATE_ERROR
        )

    def dump_object(self):
        object = super().dump_object()
        object["node_state"] = self.node_state
        return object

    @classmethod
    def from_object(cls, context, node_state, **kwargs):
        return MissionStepCancelledNode(context, node_state, **kwargs)


class NodeFromStepBuilder:
    def __init__(self, context: BehaviorTreeBuilderContext):
        """
        Implements the visitor pattern for building behavior tree nodes from mission steps.
        Args:
            context: The behavior tree builder context.
        """
        self.context = context
        self.waypoint_distance_tolerance = WAYPOINT_DISTANCE_TOLERANCE_DEFAULT
        self.waypoint_angular_tolerance = WAYPOINT_ANGULAR_TOLERANCE_DEFAULT
        args = context.mission.arguments
        options = context.options
        if options.waypoint_angular_tolerance:
            self.waypoint_angular_tolerance = float(options.waypoint_angular_tolerance)
        if options.waypoint_distance_tolerance:
            self.waypoint_distance_tolerance = float(options.waypoint_distance_tolerance)
        # NOTE(elvio): Waypoint default tolerance can be configured. The default value can be
        # overwritten by account's missions config (coming in MissionRuntimeOptions) or also
        # for a specific mission using its arguments, which takes precedence" over the previous.
        if args is not None:
            if WAYPOINT_DISTANCE_TOLERANCE in args:
                self.waypoint_distance_tolerance = float(args[WAYPOINT_DISTANCE_TOLERANCE])
            if WAYPOINT_ANGULAR_TOLERANCE in args:
                self.waypoint_angular_tolerance = float(args[WAYPOINT_ANGULAR_TOLERANCE])

    def add_step_node_decorator(
        self, step_decorator_fn: Callable[[MissionStep, BehaviorTree], BehaviorTree]
    ):
        # Patch all visit_* methods so that they call the step decorator around the real core node
        for attr_name in dir(self):
            if attr_name.startswith("visit_") and callable(getattr(self, attr_name)):
                orig_method = getattr(self, attr_name)
                # Don't double-wrap if it's already wrapped (avoid recursion)
                if hasattr(orig_method, "__wrapped_with_step_wrapper__"):
                    continue

                def make_wrapped(orig_method):
                    def visit_method(step):
                        core_node = orig_method(step)
                        return step_decorator_fn(step, core_node)

                    visit_method.__wrapped_with_step_wrapper__ = True
                    return visit_method

                setattr(self, attr_name, make_wrapped(orig_method))

    def visit_wait(self, step: MissionStepWait):
        return WaitNode(self.context, step.timeout_secs, label=step.label)

    def visit_pose_waypoint(self, step: MissionStepPoseWaypoint):
        waypoint = step.waypoint
        # InOrbit allows for heading-less waypoint goals, which may be interpreted by integrations
        # that override this behavior.
        # When interpreting a pose waypoint using the waypoint navigation action, default
        # the theta value to 0.
        # The arrival check below stays keyed off the original waypoint.theta, so a null theta
        # still skips the angular check and the waypoint is reached on position alone.
        pose_theta = waypoint.theta if waypoint.theta is not None else 0.0
        arguments = dict(
            pose=dict(
                x=waypoint.x,
                y=waypoint.y,
                theta=pose_theta,
                frameId=waypoint.frame_id,
            ),
            **({"routeSegment": step.routeSegment.model_dump()} if step.routeSegment else {}),
        )
        go_node = RunActionNode(
            context=self.context,
            action_id=ACTION_NAVIGATE_TO_ID,
            arguments=arguments,
            label=step.label,
        )
        if waypoint.theta is not None:
            expr = f"pose = getValue('pose'); theta = pose.theta; pose and pose.frameId == '{waypoint.frame_id}' and sqrt(pow(pose.x-{waypoint.x}, 2) + pow(pose.y-{waypoint.y}, 2)) < {self.waypoint_distance_tolerance} and abs(angularDistance(theta, {waypoint.theta})) < {self.waypoint_angular_tolerance}"
        else:
            expr = f"pose = getValue('pose'); pose and pose.frameId == '{waypoint.frame_id}' and sqrt(pow(pose.x-{waypoint.x}, 2) + pow(pose.y-{waypoint.y}, 2)) < {self.waypoint_distance_tolerance}"
        wait_node = WaitExpressionNode(
            self.context,
            expr,
            label=f"Wait until waypoint is reached '{step.label}'",
        )
        bt_sequential = BehaviorTreeSequential(label=step.label)
        bt_sequential.add_node(go_node)
        bt_sequential.add_node(wait_node)
        # Pause handler
        on_pause = BehaviorTreeSequential(label="Waypoint pause handler")
        # NOTE: since tree can't share nodes, the cancel navigation node
        # needs to be declared for each handler (pause, cancel, error)
        cancel_nav_on_pause = RunActionNode(
            context=self.context,
            action_id=ACTION_CANCEL_NAV_ID,
            arguments={},
            label="Cancel navigation goal",
        )
        on_pause.add_node(cancel_nav_on_pause)
        on_pause.add_node(MissionPausedNode(self.context, label="mission paused"))
        # Cancel handler
        on_cancel = BehaviorTreeSequential(label="cancel handlers")
        cancel_nav_on_cancel = RunActionNode(
            context=self.context,
            action_id=ACTION_CANCEL_NAV_ID,
            arguments={},
            label="Cancel navigation goal",
        )
        on_cancel.add_node(cancel_nav_on_cancel)
        on_cancel.add_node(
            MissionStepCancelledNode(
                self.context,
                node_state=NODE_STATE_CANCELLED,
                label=f"mission canceled pose waypoint - {step.waypoint}",
            )
        )
        on_error = BehaviorTreeSequential(label="error handlers")
        cancel_nav_on_error = RunActionNode(
            context=self.context,
            action_id=ACTION_CANCEL_NAV_ID,
            arguments={},
            label="Cancel navigation goal",
        )
        # Error handler
        on_error.add_node(cancel_nav_on_error)
        on_error.add_node(
            MissionStepCancelledNode(
                self.context,
                node_state=NODE_STATE_ERROR,
                label=f"mission error pose waypoint: {step.waypoint}",
            )
        )
        tree = BehaviorTreeErrorHandler(
            context=self.context,
            behavior=bt_sequential,
            error_handler=on_error,
            cancelled_handler=on_cancel,
            pause_handler=on_pause,
            error_context=self.context.error_context,
            reset_execution_on_pause=True,
            label=bt_sequential.label,
        )
        return tree

    def visit_set_data(self, step: MissionStepSetData):
        # HACK(mike) allow setting the waypoint tolerance using SetData
        # Modifying tolerances with a data step is just a quick hack instead of adding support for
        # defaults for mission arguments.
        # I don't think it's conceptually correct to use data to set waypoint tolerances
        if WAYPOINT_DISTANCE_TOLERANCE in step.data:
            self.waypoint_distance_tolerance = float(step.data[WAYPOINT_DISTANCE_TOLERANCE])
        if WAYPOINT_ANGULAR_TOLERANCE in step.data:
            self.waypoint_angular_tolerance = float(step.data[WAYPOINT_ANGULAR_TOLERANCE])
        # END HACK
        return SetDataNode(self.context, step.data, label=step.label)

    def visit_named_waypoint(self, step):
        raise Exception("Untranslated named waypoint: " + step.waypoint)

    def visit_wait_event(self, step):
        return DummyNode(label=step.label)

    def visit_run_action(self, step: MissionStepRunAction):
        return RunActionNode(
            context=self.context,
            action_id=step.action_id,
            arguments=step.arguments,
            target=step.target,
            label=step.label,
        )

    def visit_wait_until(self, step: MissionStepWaitUntil):
        return WaitExpressionNode(
            context=self.context, expression=step.expression, target=step.target, label=step.label
        )

    def visit_if(self, step: MissionStepIf):
        # Build the behavior tree nodes for the then branch
        then_label = f"{step.label} - then" if step.label else "then"
        then_branch = BehaviorTreeSequential(label=then_label)
        for then_step in step.then:
            node = then_step.accept(self)
            if node:
                then_branch.add_node(node)
        # Build the behavior tree nodes for the else branch (if it exists)
        else_branch = None
        if step.else_ is not None:
            else_label = f"{step.label} - else" if step.label else "else"
            else_branch = BehaviorTreeSequential(label=else_label)
            for else_step in step.else_:
                node = else_step.accept(self)
                if node:
                    else_branch.add_node(node)
        # Create the if node
        if_node = IfNode(
            context=self.context,
            expression=step.expression,
            then_branch=then_branch,
            else_branch=else_branch,
            target=step.target,
            label=step.label,
        )
        return if_node


# List of accepted node types (classes). With register_accepted_node_types(),
# this defines how to build nodes from their type fields (strings)
accepted_node_types = [
    BehaviorTreeSequential,
    BehaviorTreeErrorHandler,
    WaitNode,
    RunActionNode,
    WaitExpressionNode,
    IfNode,
    DummyNode,
    TimeoutNode,
    MissionStartNode,
    MissionCompletedNode,
    MissionAbortedNode,
    TaskStartedNode,
    TaskCompletedNode,
    SetDataNode,
    LockRobotNode,
    UnlockRobotNode,
    MissionPausedNode,
    MissionInProgressNode,
    MissionStepCancelledNode,
]
tree_node_class_map = {}


def register_accepted_node_types(node_type_classes):
    logger.debug(f"Registering accepted node types: {node_type_classes}")
    for clazz in node_type_classes:
        tree_node_class_map[clazz.__name__] = clazz


register_accepted_node_types(accepted_node_types)


def build_tree_from_object(context: BehaviorTreeBuilderContext, object: dict):
    node_type = object["type"] if object else None
    if node_type not in tree_node_class_map:
        traceback.print_stack(file=sys.stdout)
        raise Exception(f"Unknown node type from serialized state: {node_type}")

    clazz = tree_node_class_map[node_type]
    del object["type"]
    node = clazz.from_object(context=context, **object)
    return node


class TreeBuilder:
    def build_tree_for_mission(self, context: BehaviorTreeBuilderContext) -> BehaviorTree:
        raise Exception("Implemented by subclass")


class DefaultTreeBuilder(TreeBuilder):
    """Default tree builder for the edge executor that uses the behavior tree nodes provided in
    this package"""

    def __init__(self, step_builder_factory: NodeFromStepBuilder = None, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._step_builder_factory = (
            step_builder_factory if step_builder_factory else NodeFromStepBuilder
        )

    def _build_step_decorator_for_context(
        self, context: BehaviorTreeBuilderContext
    ) -> Callable[[MissionStep, BehaviorTree], BehaviorTreeSequential]:
        def _step_decorator_fn(
            step: MissionStep, core_node: BehaviorTree
        ) -> BehaviorTreeSequential:
            """
            Wraps a step node with lock robot, timeout, and task tracking nodes.
            Returns a BehaviorTreeSequential containing all necessary nodes for the step.
            """
            sequential = BehaviorTreeSequential(label=step.label)

            # Always add lock robot node before the step
            sequential.add_node(LockRobotNode(context, label="lock robot"))

            # Add task started node if complete_task is set
            if step.complete_task is not None:
                sequential.add_node(
                    TaskStartedNode(
                        context,
                        step.complete_task,
                        label=f"report task {step.complete_task} started",
                    )
                )

            # Wrap core node in TimeoutNode if timeout_secs is set and node is not already WaitNode or TimeoutNode
            if step.timeout_secs is not None and type(core_node) not in (WaitNode, TimeoutNode):
                core_node = TimeoutNode(
                    step.timeout_secs, core_node, label=f"timeout for {step.label}"
                )

            # Add the core node (possibly wrapped in TimeoutNode)
            if core_node:
                sequential.add_node(core_node)

            # Add task completed node if complete_task is set
            if step.complete_task is not None:
                sequential.add_node(
                    TaskCompletedNode(
                        context,
                        step.complete_task,
                        label=f"report task {step.complete_task} completed",
                    )
                )

            return sequential

        return _step_decorator_fn

    def build_tree_for_mission(self, context: BehaviorTreeBuilderContext) -> BehaviorTree:
        mission = context.mission
        tree = BehaviorTreeSequential(label=f"mission {mission.id}")
        tree.add_node(MissionInProgressNode(context, label="mission start"))
        step_builder = self._step_builder_factory(context)
        step_builder.add_step_node_decorator(self._build_step_decorator_for_context(context))

        for step, ix in zip(mission.definition.steps, range(len(mission.definition.steps))):
            try:
                node = step.accept(step_builder)
            except Exception as e:  # TODO
                raise Exception(f"Error building step #{ix} [{step}]: {str(e)}")
            if node:
                tree.add_node(node)

        tree.add_node(MissionCompletedNode(context, label="mission completed"))
        tree.add_node(UnlockRobotNode(context, label="unlock robot after mission completed"))
        # add error handlers
        on_error = BehaviorTreeSequential(label="error handlers")
        on_error.add_node(
            MissionAbortedNode(context, status=MissionStatus.error, label="mission aborted")
        )
        on_error.add_node(UnlockRobotNode(context, label="unlock robot after mission abort"))
        on_cancel = BehaviorTreeSequential(label="cancel handlers")
        on_cancel.add_node(
            MissionAbortedNode(context, status=MissionStatus.error, label="mission cancelled")
        )
        on_cancel.add_node(UnlockRobotNode(context, label="unlock robot after mission cancel"))
        on_pause = BehaviorTreeSequential(label="pause handlers")
        on_pause.add_node(MissionPausedNode(context, label="mission paused"))
        tree = BehaviorTreeErrorHandler(
            context,
            tree,
            on_error,
            on_cancel,
            on_pause,
            context.error_context,
            label=tree.label,
        )
        return tree
