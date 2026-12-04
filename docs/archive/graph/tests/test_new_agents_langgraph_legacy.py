"""
[ARCHIVED - P05/B09] Historical LangGraph integration check extracted from tests/ad_hoc/test_new_agents.py.

Kept in docs/archive/graph/tests/ for historical traceability only; requires archived
graph.build_graph and langgraph packages which are not part of Vanilla Agentic AI runtime.
"""


def test_integration_with_langgraph():
    """اختبار التكامل التاريخي مع LangGraph (مؤرشف)."""
    print("\n" + "=" * 60)
    print("اختبار التكامل مع LangGraph (مؤرشف)")
    print("=" * 60)

    from graph.build_graph import build_graph
    from langgraph.checkpoint.memory import MemorySaver

    print("\n1. بناء Graph مع checkpointer...")
    graph = build_graph(checkpointer=MemorySaver())

    print("2. اختبار استعلام عبر Graph...")
    result = graph.invoke(
        {
            "chat_id": "test_1",
            "user_query": "كم عدد الموظفين؟",
            "user_name": "مختبر",
        },
        config={"configurable": {"thread_id": "test_thread_1"}},
    )

    print(f"\nالإجابة: {result.get('answer', 'لا توجد إجابة')}")
    print("\n" + "=" * 60)
    return result

