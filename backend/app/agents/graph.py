import time
from typing import Any, Awaitable, Callable
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph import END, START, StateGraph
from app.agents.bible_updater import bible_updater_node
from app.agents.critic import critic_node
from app.agents.localizer import localizer_node
from app.agents.planner import planner_node
from app.agents.router import should_revise
from app.agents.state import KathaEpisodeState
from app.agents.voice_caster import voice_caster_node
from app.agents.writer import writer_node
from app.core.telemetry import telemetry_tracer
from app.providers.base import BaseLLMProvider


def _wrap_node(
    node_name: str,
    node_fn: Callable[[KathaEpisodeState, BaseLLMProvider], Awaitable[dict[str, Any]]],
    llm: BaseLLMProvider,
) -> Callable[[KathaEpisodeState], Awaitable[dict[str, Any]]]:
    """Wrap a LangGraph node to measure actual node execution duration in Langfuse/local telemetry."""
    async def _wrapped(state: KathaEpisodeState) -> dict[str, Any]:
        episode_id = state.get("episode_id", "unknown")
        span = telemetry_tracer.start_span(
            name=f"node.{node_name}",
            span_id=f"{episode_id}:{node_name}:{int(time.perf_counter() * 1000)}",
            as_type="agent",
            metadata={"episode_id": episode_id, "node": node_name},
        )
        try:
            result = await node_fn(state, llm)
            status = "ERROR" if result.get("status") == "FAILED" else "SUCCESS"
            span.finish(status=status)
            return result
        except Exception as exc:
            span.finish(status="ERROR", error_message=str(exc))
            raise

    return _wrapped


def create_katha_graph(
    llm: BaseLLMProvider,
    checkpointer: BaseCheckpointSaver[Any] | None = None,
) -> Any:
    """Construct and compile the cyclical LangGraph episodic pipeline for Katha Studio."""
    workflow = StateGraph(KathaEpisodeState)

    # Register Nodes with true execution-time telemetry spans
    workflow.add_node("planner", _wrap_node("planner", planner_node, llm))
    workflow.add_node("writer", _wrap_node("writer", writer_node, llm))
    workflow.add_node("critic", _wrap_node("critic", critic_node, llm))
    workflow.add_node("localizer", _wrap_node("localizer", localizer_node, llm))
    workflow.add_node("voice_caster", _wrap_node("voice_caster", voice_caster_node, llm))
    workflow.add_node("bible_updater", _wrap_node("bible_updater", bible_updater_node, llm))

    # Standard Transitions
    workflow.add_edge(START, "planner")
    workflow.add_edge("planner", "writer")
    workflow.add_edge("writer", "critic")

    # Conditional Revision Edge after Critic (Max 2 Revisions)
    workflow.add_conditional_edges(
        "critic",
        should_revise,
        {
            "writer": "writer",
            "localizer": "localizer",
            "failed": END,
        },
    )

    workflow.add_edge("localizer", "voice_caster")
    workflow.add_edge("voice_caster", "bible_updater")
    workflow.add_edge("bible_updater", END)

    # Compile with checkpointer for pause/resume and fault tolerance
    return workflow.compile(checkpointer=checkpointer)

