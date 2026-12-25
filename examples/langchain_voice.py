"""Talk to a LangChain chain through your microphone.

A chain, a ``RunnableWithMessageHistory`` or an ``AgentExecutor`` all work. EasyCat calls it with
what the caller said as ``input``, and with the conversation so far as ``history``.
``langgraph_voice.py`` shows an agent with tools.

Setup:
  uv sync --extra quickstart --extra langchain --group dev
  export OPENAI_API_KEY="..."
Run:
  uv run python examples/langchain_voice.py
"""

from langchain_core.prompts import ChatPromptTemplate
from langchain_openai import ChatOpenAI

from easycat import VoiceApp

prompt = ChatPromptTemplate.from_messages(
    [
        ("system", "You are a helpful voice assistant. Keep answers short."),
        ("placeholder", "{history}"),
        ("user", "{input}"),
    ]
)
app = VoiceApp(prompt | ChatOpenAI(model="gpt-5.5"))

if __name__ == "__main__":
    app.run()
