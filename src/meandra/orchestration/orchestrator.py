"""
meandra.orchestration.orchestrator
==================================

Workflow execution orchestration.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Callable, Dict, List, Optional
from uuid import uuid4
import inspect
import logging

from meandra.checkpoint.manager import CheckpointManager, ResumePlan
from meandra.configuration.mod import ConfigProvider
from meandra.core.errors import DependencyResolutionError, NodeExecutionError
from meandra.core.node import Node
from meandra.core.workflow import Workflow
from meandra.logging.context import LogContextManager
from meandra.monitoring.progress import ProgressTracker
from meandra.monitoring.retry import RetryConfig, execute_with_retry
from meandra.monitoring.state_tracker import InMemoryStateTracker, StateTracker
from meandra.scheduling.scheduler import DAGScheduler, Scheduler

logger = logging.getLogger(__name__)


class HookEvent(str, Enum):
    """Lifecycle events for workflow execution."""

    BEFORE_WORKFLOW = "before_workflow"
    AFTER_WORKFLOW = "after_workflow"
    BEFORE_NODE = "before_node"
    AFTER_NODE = "after_node"
    ON_ERROR = "on_error"


# Type aliases for hook callbacks
BeforeWorkflowHook = Callable[[Workflow, Dict[str, Any]], None]
AfterWorkflowHook = Callable[[Workflow, Dict[str, Any], Dict[str, Any]], None]
BeforeNodeHook = Callable[[Node, Dict[str, Any]], None]
AfterNodeHook = Callable[[Node, Dict[str, Any], Dict[str, Any]], None]
OnErrorHook = Callable[[Node, Exception, Dict[str, Any]], None]


class WorkflowExecutionError(NodeExecutionError):
    """
    Raised when workflow execution fails.

    Parameters
    ----------
    message : str
        Human-readable error description.
    workflow_name : str
        Name of the workflow that failed.
    node_name : str
        Name of the node that caused the failure.
    original_error : Exception
        The underlying exception.
    """

    def __init__(
        self,
        message: str,
        workflow_name: str,
        node_name: str,
        original_error: Exception,
    ):
        super().__init__(
            message,
            workflow_name=workflow_name,
            node_name=node_name,
            original_error=original_error,
        )


class Orchestrator(ABC):
    """
    Abstract base class for workflow execution.

    An orchestrator controls how a workflow is executed, managing
    node ordering, input/output flow, and error handling.
    """

    @abstractmethod
    def run(self, workflow: Workflow, inputs: Dict[str, Any]) -> Dict[str, Any]:
        """
        Execute a workflow with given inputs.

        Parameters
        ----------
        workflow : Workflow
            The workflow to execute.
        inputs : Dict[str, Any]
            Initial inputs for the workflow.

        Returns
        -------
        Dict[str, Any]
            All outputs from all nodes.
        """
        raise NotImplementedError


@dataclass
class WorkflowState:
    """
    Explicit runtime state segmented into workflow inputs and produced artifacts.

    """

    inputs: Dict[str, Any]
    """Initial workflow inputs."""
    artifacts: Dict[str, Any] = field(default_factory=dict)
    """Outputs produced by executed nodes."""
    node_outputs: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    """Per-node output mapping."""

    @classmethod
    def from_resume(
        cls,
        inputs: Dict[str, Any],
        snapshot: Dict[str, Dict[str, Any]],
    ) -> "WorkflowState":
        """
        Create a state from a checkpoint snapshot merged with new inputs.

        Parameters
        ----------
        inputs : Dict[str, Any]
            New inputs to overlay on the resumed state.
        snapshot : Dict[str, Dict[str, Any]]
            Serialized checkpoint containing prior inputs and artifacts.

        Returns
        -------
        WorkflowState
            Reconstituted state ready for resumed execution.
        """
        resumed_inputs = dict(snapshot.get("inputs", {}))
        resumed_inputs.update(inputs)
        artifacts = dict(snapshot.get("artifacts", {}))
        for key in resumed_inputs:
            artifacts.pop(key, None)
        return cls(inputs=resumed_inputs, artifacts=artifacts)

    def available_context(self) -> Dict[str, Any]:
        """
        Return the full context of inputs and artifacts.

        Returns
        -------
        Dict[str, Any]
            Merged mapping of workflow inputs and produced artifacts.
        """
        context = dict(self.inputs)
        context.update(self.artifacts)
        return context

    def record_node_outputs(self, node: Node, outputs: Dict[str, Any]) -> None:
        """
        Store outputs produced by a node.

        Parameters
        ----------
        node : Node
            The node that produced the outputs.
        outputs : Dict[str, Any]
            Mapping of output names to values.
        """
        self.node_outputs[node.name] = dict(outputs)
        self.artifacts.update(outputs)

    def snapshot(self) -> Dict[str, Dict[str, Any]]:
        """
        Serialize the current state for checkpointing.

        Returns
        -------
        Dict[str, Dict[str, Any]]
            Mapping with ``inputs`` and ``artifacts`` keys.
        """
        return {
            "inputs": dict(self.inputs),
            "artifacts": dict(self.artifacts),
        }


class InputResolver:
    """Resolve node inputs from the explicit workflow state."""

    def resolve(self, node: Node, workflow: Workflow, state: WorkflowState) -> Dict[str, Any]:
        """
        Determine the inputs for a node from the current workflow state.

        Parameters
        ----------
        node : Node
            The node whose inputs are being resolved.
        workflow : Workflow
            The workflow containing the node.
        state : WorkflowState
            Current runtime state with inputs and artifacts.

        Returns
        -------
        Dict[str, Any]
            Resolved input mapping for the node.
        """
        context = state.available_context()
        if node.contract.input_names:
            missing = [key for key in node.contract.input_names if key not in context]
            if missing:
                raise KeyError(f"Missing inputs for node '{node.name}': {missing}")
            return {key: context[key] for key in node.contract.input_names}

        if node.contract.accepts_context:
            return context

        if node.dependencies:
            inferred: Dict[str, Any] = {}
            for dep_name in node.dependencies:
                dep = workflow.get_node(dep_name)
                for output_name in dep.contract.output_names:
                    if output_name in context:
                        inferred[output_name] = context[output_name]
            if not inferred:
                raise KeyError(
                    f"Node '{node.name}' has no explicit inputs and no dependency outputs"
                )
            return inferred

        return {}


class LifecycleEvents:
    """Manage lifecycle hooks separately from execution policy."""

    def __init__(self) -> None:
        self._hooks: Dict[HookEvent, List[Callable[..., Any]]] = {event: [] for event in HookEvent}

    def add_hook(self, event: HookEvent, callback: Callable[..., Any]) -> None:
        """
        Register a callback for a lifecycle event.

        Parameters
        ----------
        event : HookEvent
            The event to listen for.
        callback : Callable[..., Any]
            Function to invoke when the event fires.
        """
        self._validate_hook_signature(event, callback)
        self._hooks[event].append(callback)

    def remove_hook(self, event: HookEvent, callback: Callable[..., Any]) -> None:
        """
        Unregister a previously added callback.

        Parameters
        ----------
        event : HookEvent
            The event the callback was registered for.
        callback : Callable[..., Any]
            The callback to remove.
        """
        if callback in self._hooks[event]:
            self._hooks[event].remove(callback)

    def emit(self, event: HookEvent, *args: Any) -> None:
        """
        Fire all callbacks registered for an event.

        Parameters
        ----------
        event : HookEvent
            The event to emit.
        *args : Any
            Positional arguments forwarded to each callback.
        """
        for callback in self._hooks[event]:
            try:
                callback(*args)
            # A hook runs code of the user, whose failure must not stop the workflow.
            except Exception as exc:  # pylint: disable=broad-exception-caught
                logger.warning("Hook callback failed for %s: %s", event.value, exc)

    def _validate_hook_signature(self, event: HookEvent, callback: Callable[..., Any]) -> None:
        """Check that a callback accepts the positional arguments that its event emits.

        Parameters
        ----------
        event : HookEvent
            Event to listen for.
        callback : Callable[..., Any]
            Function to register.

        Raises
        ------
        ValueError
            If the callback does not accept the number of arguments of the event.
        """
        expected_args = {
            HookEvent.BEFORE_WORKFLOW: 2,
            HookEvent.AFTER_WORKFLOW: 3,
            HookEvent.BEFORE_NODE: 2,
            HookEvent.AFTER_NODE: 3,
            HookEvent.ON_ERROR: 3,
        }
        required = expected_args[event]
        try:
            inspect.signature(callback).bind_partial(*([object()] * required))
        except TypeError as exc:
            raise ValueError(
                f"Hook callback for {event.value} must accept {required} positional arguments"
            ) from exc


class ResumePolicy:
    """
    Build explicit resume plans from checkpoint state.

    Parameters
    ----------
    checkpoint_manager : Optional[CheckpointManager]
        Manager for loading checkpoint data, or ``None`` to disable.
    enabled : bool
        Whether resume-from-checkpoint is active.
    """

    def __init__(
        self,
        checkpoint_manager: Optional[CheckpointManager],
        enabled: bool,
    ) -> None:
        self._checkpoint_manager = checkpoint_manager
        self._enabled = enabled

    def load(self, workflow: Workflow) -> Optional[ResumePlan]:
        """
        Attempt to load a resume plan for the given workflow.

        Parameters
        ----------
        workflow : Workflow
            The workflow to resume.

        Returns
        -------
        Optional[ResumePlan]
            A resume plan if a valid checkpoint exists, otherwise ``None``.
        """
        if self._checkpoint_manager is None or not self._enabled:
            return None
        checkpoint = self._checkpoint_manager.load_latest(workflow.name)
        if checkpoint is None:
            return None
        return self._checkpoint_manager.build_resume_plan(workflow, checkpoint)


class ExecutionEngine:
    """
    Runtime engine composed from smaller collaborators instead of one sink object.

    Parameters
    ----------
    lifecycle : LifecycleEvents
        Hook manager for workflow lifecycle callbacks.
    input_resolver : InputResolver
        Strategy for resolving node inputs from state.
    checkpoint_manager : Optional[CheckpointManager]
        Manager for persisting node checkpoints, or ``None``.
    progress_tracker : Optional[ProgressTracker]
        Tracker for execution progress reporting, or ``None``.
    retry_config : Optional[RetryConfig]
        Retry policy for node execution, or ``None``.
    fail_fast : bool
        If ``True``, abort the workflow on the first node failure.
    max_workers : Optional[int]
        Maximum threads for parallel layer execution, or ``None`` for serial.
    """

    def __init__(
        self,
        *,
        lifecycle: LifecycleEvents,
        input_resolver: InputResolver,
        checkpoint_manager: Optional[CheckpointManager],
        progress_tracker: Optional[ProgressTracker],
        retry_config: Optional[RetryConfig],
        fail_fast: bool,
        max_workers: Optional[int],
    ) -> None:
        self._lifecycle = lifecycle
        self._input_resolver = input_resolver
        self._checkpoint_manager = checkpoint_manager
        self._progress_tracker = progress_tracker
        self._retry_config = retry_config
        self._fail_fast = fail_fast
        self._max_workers = max_workers

    def run(
        self,
        workflow: Workflow,
        layers: List[List[Node]],
        inputs: Dict[str, Any],
        state_tracker: StateTracker,
        run_id: str,
        resume_plan: Optional[ResumePlan] = None,
    ) -> WorkflowState:
        """
        Execute all layers of a workflow.

        Parameters
        ----------
        workflow : Workflow
            The workflow being executed.
        layers : List[List[Node]]
            Topologically sorted layers of nodes.
        inputs : Dict[str, Any]
            Initial workflow inputs.
        state_tracker : StateTracker
            Tracker for per-node execution state.
        run_id : str
            Unique identifier for this execution run.
        resume_plan : Optional[ResumePlan]
            Plan describing which nodes to skip on resume, or ``None``.

        Returns
        -------
        WorkflowState
            Final state containing all inputs and produced artifacts.
        """
        state = (
            WorkflowState.from_resume(inputs, resume_plan.state)
            if resume_plan is not None
            else WorkflowState(inputs=dict(inputs))
        )
        completed_nodes = set(resume_plan.completed_nodes) if resume_plan is not None else set()
        failed_nodes: set[str] = set()
        node_index = 0

        if self._progress_tracker is not None:
            self._progress_tracker.total_nodes = len(workflow)

        for layer in layers:
            self._execute_layer(
                layer=layer,
                workflow=workflow,
                state=state,
                state_tracker=state_tracker,
                failed_nodes=failed_nodes,
                completed_nodes=completed_nodes,
                run_id=run_id,
                start_node_index=node_index,
            )
            node_index += len(layer)

        return state

    def _execute_layer(
        self,
        layer: List[Node],
        workflow: Workflow,
        state: WorkflowState,
        state_tracker: StateTracker,
        failed_nodes: set[str],
        completed_nodes: set[str],
        run_id: str,
        start_node_index: int,
    ) -> None:
        """Execute the nodes of one layer, in parallel when several threads are allowed.

        A node that is already completed, or that depends on a failed node, is marked as skipped.

        Parameters
        ----------
        layer : List[Node]
            Nodes without dependencies among them.
        workflow : Workflow
            The workflow being executed.
        state : WorkflowState
            Runtime state, which receives the outputs of each node.
        state_tracker : StateTracker
            Tracker for per-node execution state.
        failed_nodes : set[str]
            Names of the failed nodes, completed in place.
        completed_nodes : set[str]
            Names of the completed nodes, completed in place.
        run_id : str
            Unique identifier for this execution run.
        start_node_index : int
            Index of the first node of the layer in the execution order.

        Raises
        ------
        WorkflowExecutionError
            If a node fails and the engine stops at the first failure.
        """
        if self._max_workers is not None and len(layer) > 1:
            self._execute_layer_parallel(
                layer,
                workflow,
                state,
                state_tracker,
                failed_nodes,
                completed_nodes,
                run_id,
                start_node_index,
            )
            return

        for index, node in enumerate(layer):
            node_index = start_node_index + index
            if node.name in completed_nodes:
                state_tracker.mark_skipped(node.name)
                if self._progress_tracker is not None:
                    self._progress_tracker.skip_node(node.name)
                continue
            if self._has_failed_dependency(node, failed_nodes):
                state_tracker.mark_skipped(node.name)
                if self._progress_tracker is not None:
                    self._progress_tracker.skip_node(node.name)
                continue
            try:
                outputs = self._execute_single_node(
                    node=node,
                    workflow=workflow,
                    state=state,
                    state_tracker=state_tracker,
                    run_id=run_id,
                )
            except WorkflowExecutionError:
                failed_nodes.add(node.name)
                if self._fail_fast:
                    raise
                continue
            completed_nodes.add(node.name)
            state.record_node_outputs(node, outputs)
            self._save_checkpoint(
                workflow=workflow,
                node=node,
                node_index=node_index,
                outputs=outputs,
                run_id=run_id,
                state=state,
                completed_nodes=completed_nodes,
            )

    def _execute_layer_parallel(
        self,
        layer: List[Node],
        workflow: Workflow,
        state: WorkflowState,
        state_tracker: StateTracker,
        failed_nodes: set[str],
        completed_nodes: set[str],
        run_id: str,
        start_node_index: int,
    ) -> None:
        """Execute the nodes of one layer in a pool of threads.

        The outputs are recorded in the order of the layer, whatever the order of completion. The
        parameters are those of `_execute_layer`.

        Raises
        ------
        WorkflowExecutionError
            If a node fails and the engine stops at the first failure, after cancelling the nodes
            that have not started.
        """
        nodes_to_execute = [
            (index, node)
            for index, node in enumerate(layer)
            if node.name not in completed_nodes
            and not self._has_failed_dependency(node, failed_nodes)
        ]
        for node in layer:
            if node.name in completed_nodes or self._has_failed_dependency(node, failed_nodes):
                state_tracker.mark_skipped(node.name)
                if self._progress_tracker is not None:
                    self._progress_tracker.skip_node(node.name)
        if not nodes_to_execute:
            return

        with ThreadPoolExecutor(max_workers=self._max_workers) as executor:
            futures = [
                (
                    index,
                    node,
                    executor.submit(
                        self._execute_single_node,
                        node,
                        workflow,
                        state,
                        state_tracker,
                        run_id,
                    ),
                )
                for index, node in nodes_to_execute
            ]
            for index, node, future in futures:
                try:
                    outputs = future.result()
                except WorkflowExecutionError:
                    failed_nodes.add(node.name)
                    if self._fail_fast:
                        for _, _, pending in futures:
                            pending.cancel()
                        raise
                    continue
                completed_nodes.add(node.name)
                state.record_node_outputs(node, outputs)
                self._save_checkpoint(
                    workflow=workflow,
                    node=node,
                    node_index=start_node_index + index,
                    outputs=outputs,
                    run_id=run_id,
                    state=state,
                    completed_nodes=completed_nodes,
                )

    def _execute_single_node(
        self,
        node: Node,
        workflow: Workflow,
        state: WorkflowState,
        state_tracker: StateTracker,
        run_id: str,
    ) -> Dict[str, Any]:
        """Resolve the inputs of a node, execute it, and report its progress and its hooks.

        Parameters
        ----------
        node : Node
            The node to execute.
        workflow : Workflow
            The workflow that contains the node.
        state : WorkflowState
            Runtime state from which the inputs are resolved.
        state_tracker : StateTracker
            Tracker for per-node execution state.
        run_id : str
            Unique identifier for this execution run.

        Returns
        -------
        Dict[str, Any]
            Outputs of the node.

        Raises
        ------
        WorkflowExecutionError
            If the execution of the node raises an exception, given as the cause.
        """
        logger.debug("Executing node %s", node.name)
        node_inputs = self._input_resolver.resolve(node, workflow, state)
        self._lifecycle.emit(HookEvent.BEFORE_NODE, node, node_inputs)
        if self._progress_tracker is not None:
            self._progress_tracker.start_node(node.name)
        try:
            with LogContextManager(
                run_id=run_id,
                workflow_name=workflow.name,
                node_name=node.name,
            ):
                outputs = self._execute_node(node, state_tracker, node_inputs)
            self._lifecycle.emit(HookEvent.AFTER_NODE, node, node_inputs, outputs)
            if self._progress_tracker is not None:
                self._progress_tracker.complete_node(node.name, outputs)
            return outputs
        except Exception as exc:
            self._lifecycle.emit(HookEvent.ON_ERROR, node, exc, state.available_context())
            if self._progress_tracker is not None:
                self._progress_tracker.fail_node(node.name, str(exc))
            state_tracker.mark_failed(node.name, str(exc))
            raise WorkflowExecutionError(
                f"Node '{node.name}' failed: {exc}",
                workflow_name=workflow.name,
                node_name=node.name,
                original_error=exc,
            ) from exc

    def _execute_node(
        self,
        node: Node,
        state_tracker: StateTracker,
        node_inputs: Dict[str, Any],
    ) -> Dict[str, Any]:
        """Call the function of a node, under the retry policy if any, and track its state.

        Parameters
        ----------
        node : Node
            The node to execute.
        state_tracker : StateTracker
            Tracker for per-node execution state.
        node_inputs : Dict[str, Any]
            Resolved inputs of the node.

        Returns
        -------
        Dict[str, Any]
            Outputs of the node.
        """
        state_tracker.mark_running(node.name)
        if self._retry_config is not None:
            outputs = execute_with_retry(node.execute, self._retry_config, None, node_inputs)
        else:
            outputs = node.execute(node_inputs)
        state_tracker.mark_completed(node.name, outputs)
        return outputs

    def _save_checkpoint(
        self,
        *,
        workflow: Workflow,
        node: Node,
        node_index: int,
        outputs: Dict[str, Any],
        run_id: str,
        state: WorkflowState,
        completed_nodes: set[str],
    ) -> None:
        """Save the outputs of a node and the state of the run, if the node is checkpointable.

        Nothing is saved without a checkpoint manager.

        Parameters
        ----------
        workflow : Workflow
            The workflow being executed.
        node : Node
            The node that has just been executed.
        node_index : int
            Index of the node in the execution order.
        outputs : Dict[str, Any]
            Outputs of the node.
        run_id : str
            Unique identifier for this execution run.
        state : WorkflowState
            Runtime state after the node.
        completed_nodes : set[str]
            Names of the nodes completed so far.
        """
        if self._checkpoint_manager is None or not node.is_checkpointable:
            return
        self._checkpoint_manager.save(
            workflow_name=workflow.name,
            node_name=node.name,
            node_index=node_index,
            data=outputs,
            run_id=run_id,
            context=state.available_context(),
            workflow_hash=workflow.structure_hash(),
            workflow_state=state.snapshot(),
            completed_nodes=sorted(completed_nodes),
        )

    @staticmethod
    def _has_failed_dependency(node: Node, failed_nodes: set[str]) -> bool:
        """Tell whether a node depends directly on one of the failed nodes.

        Parameters
        ----------
        node : Node
            The node to check.
        failed_nodes : set[str]
            Names of the failed nodes.

        Returns
        -------
        bool
            True if one dependency of the node has failed.
        """
        return bool(set(node.dependencies) & failed_nodes)


class SchedulingOrchestrator(Orchestrator):
    """
    Execute workflows using explicit runtime services and a scheduler.

    Parameters
    ----------
    scheduler : Optional[Scheduler]
        Scheduling strategy for node ordering. Defaults to ``DAGScheduler``.
    state_tracker : Optional[StateTracker]
        Tracker for per-node execution state, or ``None`` for an in-memory default.
    checkpoint_manager : Optional[CheckpointManager]
        Manager for persisting node checkpoints, or ``None``.
    progress_tracker : Optional[ProgressTracker]
        Tracker for execution progress reporting, or ``None``.
    retry_config : Optional[RetryConfig]
        Retry policy for node execution, or ``None``.
    fail_fast : bool
        If ``True``, abort the workflow on the first node failure.
    resume_from_checkpoint : bool
        Whether to attempt resuming from the latest checkpoint.
    max_workers : Optional[int]
        Maximum threads for parallel layer execution, or ``None`` for serial.

    """

    def __init__(
        self,
        scheduler: Optional[Scheduler] = None,
        state_tracker: Optional[StateTracker] = None,
        checkpoint_manager: Optional[CheckpointManager] = None,
        progress_tracker: Optional[ProgressTracker] = None,
        retry_config: Optional[RetryConfig] = None,
        fail_fast: bool = True,
        resume_from_checkpoint: bool = True,
        max_workers: Optional[int] = None,
    ):
        self.scheduler = scheduler or DAGScheduler()
        self._state_tracker = state_tracker
        self._progress_tracker = progress_tracker
        self._lifecycle = LifecycleEvents()
        self._resume_policy = ResumePolicy(checkpoint_manager, resume_from_checkpoint)
        self._engine = ExecutionEngine(
            lifecycle=self._lifecycle,
            input_resolver=InputResolver(),
            checkpoint_manager=checkpoint_manager,
            progress_tracker=progress_tracker,
            retry_config=retry_config,
            fail_fast=fail_fast,
            max_workers=max_workers,
        )

    def add_hook(self, event: HookEvent, callback: Callable[..., Any]) -> None:
        """
        Register a lifecycle hook callback.

        Parameters
        ----------
        event : HookEvent
            The event to listen for.
        callback : Callable[..., Any]
            Function to invoke when the event fires.
        """
        self._lifecycle.add_hook(event, callback)

    def remove_hook(self, event: HookEvent, callback: Callable[..., Any]) -> None:
        """
        Unregister a lifecycle hook callback.

        Parameters
        ----------
        event : HookEvent
            The event the callback was registered for.
        callback : Callable[..., Any]
            The callback to remove.
        """
        self._lifecycle.remove_hook(event, callback)

    def run(self, workflow: Workflow, inputs: Dict[str, Any] | ConfigProvider) -> Dict[str, Any]:
        """
        Execute a workflow with given inputs.

        Parameters
        ----------
        workflow : Workflow
            The workflow to execute.
        inputs : Dict[str, Any] | ConfigProvider
            Initial inputs or a configuration provider to resolve.

        Returns
        -------
        Dict[str, Any]
            All outputs from all nodes.
        """
        run_id = str(uuid4())[:8]
        state_tracker = self._state_tracker or InMemoryStateTracker(workflow.name, run_id)
        logger.info("Starting workflow '%s' (run_id=%s)", workflow.name, run_id)

        if isinstance(inputs, ConfigProvider):
            inputs.resolve()
            inputs_dict = inputs.to_dict()
        else:
            inputs_dict = dict(inputs)

        with LogContextManager(run_id=run_id, workflow_name=workflow.name):
            self._lifecycle.emit(HookEvent.BEFORE_WORKFLOW, workflow, inputs_dict)
            try:
                layers = self.scheduler.resolve(workflow)
            except Exception as exc:
                raise DependencyResolutionError(str(exc), workflow_name=workflow.name) from exc
            resume_plan = self._resume_policy.load(workflow)
            state = self._engine.run(
                workflow=workflow,
                layers=layers,
                inputs=inputs_dict,
                state_tracker=state_tracker,
                run_id=run_id,
                resume_plan=resume_plan,
            )
            outputs = state.available_context()
            self._lifecycle.emit(HookEvent.AFTER_WORKFLOW, workflow, inputs_dict, outputs)
            if self._progress_tracker is not None:
                self._progress_tracker.finish()
            logger.info("Workflow '%s' completed (run_id=%s)", workflow.name, run_id)
            return outputs
