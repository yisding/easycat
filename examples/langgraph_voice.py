"""Talk to a LangGraph agent through your microphone. It has two tools, and one ends the call.

Setup:
  uv sync --extra quickstart --extra langchain --extra langgraph --group dev
  export OPENAI_API_KEY="..."
Run:
  uv run python examples/langgraph_voice.py

Ask for the opening hours, and then say goodbye.
"""

from langchain_core.messages import SystemMessage
from langchain_core.tools import tool
from langchain_openai import ChatOpenAI
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import START, MessagesState, StateGraph
from langgraph.prebuilt import ToolNode, tools_condition

from easycat import SessionActions, VoiceApp

actions = SessionActions()


@tool
def opening_hours(day: str) -> str:
    """Look up when the shop is open on a day of the week."""
    return "closed" if day.lower() == "sunday" else "9 am to 6 pm"


@tool
def end_call(reason: str = "") -> str:
    """End the call. Use this when the caller says goodbye."""
    actions.end_call(reason=reason)
    return "The call ends after your next sentence."


INSTRUCTIONS = SystemMessage("You answer the phone of a flower shop, in one or two sentences.")
tools = [opening_hours, end_call]
model = ChatOpenAI(model="gpt-5.5").bind_tools(tools)


async def think(state: MessagesState) -> MessagesState:
    return {"messages": [await model.ainvoke([INSTRUCTIONS, *state["messages"]])]}


graph = (
    StateGraph(MessagesState)
    .add_node("think", think)
    .add_node("tools", ToolNode(tools))
    .add_edge(START, "think")
    .add_conditional_edges("think", tools_condition)
    .add_edge("tools", "think")
    .compile(checkpointer=InMemorySaver())
)
app = VoiceApp(graph, session_actions=actions)

if __name__ == "__main__":
    app.run()
