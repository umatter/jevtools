"""LangChain / LangGraph interop (spec §7.2.3); needs the ``langchain`` extra (``langchain-core``).

.. code-block:: python

    from jevtools.adapters.langchain import JevChatModel
    llm = JevChatModel(router=router, context=ctx)                 # a BaseChatModel
    agent = create_react_agent(llm.bind_tools(tools), tools)       # unchanged ToolNode loop

- :meth:`JevChatModel.bind_tools` binds ``tools=[convert_to_openai_tool(t) …]`` and ``tool_choice``.
- ``_generate``/``_agenerate`` convert the messages (Human → user, AI → assistant with its tool calls, Tool →
  ``role: tool`` observation, System → system, which reaches Jev only with ``Context.include_system``), decide with
  the router (or resume a pending prompt, matched by the ``pending_id`` in the previous ``AIMessage``'s
  ``response_metadata["jev"]`` or by the prefix hash) and return an ``AIMessage`` with ``tool_calls`` on execute,
  else the templated prompt or handoff text, and ``response_metadata={"jev": <native decision document>}``.
- A per-call context: ``config={"configurable": {"jev_context": Context | {field: value}}}`` (a mapping only
  narrows ``shareable``).
- ``text_llm``: another chat model that answers abstain handoffs (``NO_TOOL``) with text.
- :func:`confirm_node`: a LangGraph node mapping CONFIRM/CLARIFY to ``interrupt()`` (``langgraph`` imported lazily).
"""

from __future__ import annotations

import contextvars
import json
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from pydantic import ConfigDict, Field

try:
    from langchain_core.callbacks import AsyncCallbackManagerForLLMRun, CallbackManagerForLLMRun
    from langchain_core.language_models import LanguageModelInput
    from langchain_core.language_models.chat_models import BaseChatModel
    from langchain_core.messages import (
        AIMessage,
        BaseMessage,
        ChatMessage,
        HumanMessage,
        SystemMessage,
        ToolMessage,
    )
    from langchain_core.outputs import ChatGeneration, ChatResult
    from langchain_core.runnables import Runnable, RunnableConfig
    from langchain_core.runnables.config import ensure_config
    from langchain_core.tools import BaseTool
    from langchain_core.utils.function_calling import convert_to_openai_tool
except ModuleNotFoundError as exc:  # pragma: no cover - exercised only without the extra
    raise ImportError("jevtools.adapters.langchain needs langchain-core: pip install 'jevtools[langchain]'") from exc

from jevtools.adapters._router import as_output_tool, merge_context, router_for
from jevtools.adapters.pending import InMemoryPendingStore, PendingStore, adecide_turn, decide_turn
from jevtools.canonical import jsonable
from jevtools.context import Context
from jevtools.decision import Decision
from jevtools.errors import ConfigError, ToolChoiceError, unknown_name
from jevtools.explain import NOT_SHOWN
from jevtools.policy import Outcome
from jevtools.prompts import OPTION_NO, OPTION_YES
from jevtools.redact import SECRET_MARKER
from jevtools.router import Router
from jevtools.templates import OPTION_CANCEL, OPTION_CHANGE, SOMETHING_ELSE

CONFIG_KEY = "jev_context"
"""``config["configurable"][CONFIG_KEY]`` carries a per-call context."""

REQUESTER_PROMPT_KEY = "jev_prompt"
"""``AIMessage.additional_kwargs`` key of the prompt as the requester sees it (``{"kind", "text", "options"}``), set
only on the message of a decision without its record view (rebuilt from a dump), whose ``response_metadata`` prompt
is not shown: :func:`confirm_node` shows the human that card and sends a click as its option text (DECISIONS "§3.10 /
§14 a decision without its record view")."""

_FIXED_OPTION_TEXTS = {"change": OPTION_CHANGE, "cancel": OPTION_CANCEL, "other": SOMETHING_ELSE, "yes": OPTION_YES,
                       "no": OPTION_NO}  # fmt: skip
"""The options whose text is the same on every prompt, by id: a click on one is sent as its text even when neither the
metadata nor the message holds it."""

_CALL_CONTEXT: contextvars.ContextVar[Any] = contextvars.ContextVar("jevtools_langchain_context", default=None)


# --------------------------------------------------------------------------------------------------------------------
# Message conversion
# --------------------------------------------------------------------------------------------------------------------


def _text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = [p if isinstance(p, str) else str(p.get("text", "")) for p in content
                 if isinstance(p, str) or (isinstance(p, Mapping) and p.get("type", "text") == "text")]  # fmt: skip
        return "\n".join(p for p in parts if p)
    return "" if content is None else str(content)


def to_openai_messages(messages: Sequence[BaseMessage]) -> list[dict[str, Any]]:
    """LangChain messages as OpenAI-style messages (Human → user, AI → assistant, Tool → tool, System → system).

    An ``AIMessage`` produced by :class:`JevChatModel` keeps its ``pending_id`` as ``x_jev`` so a reply to its
    prompt resumes it.
    """
    out: list[dict[str, Any]] = []
    for message in messages:
        if isinstance(message, HumanMessage):
            out.append({"role": "user", "content": _text(message.content)})
        elif isinstance(message, AIMessage):
            doc: dict[str, Any] = {"role": "assistant", "content": _text(message.content) or None}
            calls = [{"id": call.get("id"), "type": "function",
                      "function": {"name": call["name"], "arguments": json.dumps(call.get("args") or {},
                                                                                 ensure_ascii=False)}}
                     for call in message.tool_calls]  # fmt: skip
            if calls:
                doc["tool_calls"] = calls
            jev = message.response_metadata.get("jev") if message.response_metadata else None
            if isinstance(jev, Mapping) and jev.get("pending_id"):
                doc["x_jev"] = {"pending_id": jev["pending_id"]}
            out.append(doc)
        elif isinstance(message, ToolMessage):
            content = message.content if isinstance(message.content, str) else _text(message.content)
            doc = {"role": "tool", "tool_call_id": message.tool_call_id, "content": content}
            if message.name:
                doc["name"] = message.name
            if getattr(message, "status", None) == "error":
                doc["status"] = "error"  # a failed lookup vouches for nothing (Observation.vouches)
            out.append(doc)
        elif isinstance(message, SystemMessage):
            out.append({"role": "system", "content": _text(message.content)})
        elif isinstance(message, ChatMessage) and message.role in ("user", "assistant", "system", "developer"):
            out.append({"role": message.role, "content": _text(message.content)})
    return out


def tool_choice_to_openai(tool_choice: Any, tools: Sequence[Mapping[str, Any]] = ()) -> Any:
    """LangChain ``tool_choice`` → OpenAI: ``None``/``"auto"`` → ``auto``; ``"any"``/``True``/``"required"`` →
    ``required``; ``"none"``/``False`` → ``none``; a tool name → named; OpenAI dicts pass unchanged."""
    if tool_choice is None or tool_choice == "auto":
        return "auto"
    if tool_choice is True or tool_choice in ("any", "required"):
        return "required"
    if tool_choice is False or tool_choice == "none":
        return "none"
    if isinstance(tool_choice, str):
        names = {t.get("function", {}).get("name") for t in tools}
        if names and tool_choice not in names:
            message, suggestion = unknown_name("tool_choice is not a bound tool", tool_choice,
                                               [n for n in names if isinstance(n, str)])  # fmt: skip
            raise ToolChoiceError(message, suggestion=suggestion)
        return {"type": "function", "function": {"name": tool_choice}}
    if isinstance(tool_choice, Mapping) and tool_choice.get("type") == "tool" and "name" in tool_choice:
        return {"type": "function", "function": {"name": tool_choice["name"]}}
    return tool_choice


def to_ai_message(decision: Decision, *, content: str | None = None) -> AIMessage:
    """The ``AIMessage`` of a decision: ``tool_calls`` on execute, else the prompt or handoff text;
    ``response_metadata["jev"]`` is the native decision document, its secrets redacted
    (``Decision.to_doc(redacted=True)``: metadata is what checkpointers and tracing persist; the executable call is in
    ``tool_calls``). That document is a record: it shows a hidden secret as the marker, and that of a decision without
    its record view (rebuilt from a dump) no prompt text at all. So a card's prompt as the requester sees it (as
    ``content`` and ``to_openai_message()["x_jev"]`` do, no record) goes in ``additional_kwargs[REQUESTER_PROMPT_KEY]``
    for :func:`confirm_node` (DECISIONS "§3.5.1 / §14 the requester sees no hidden value")."""
    text = content if content is not None else (decision.prompt.text if decision.prompt else decision.content or "")
    tokens = decision.usage.jev_input_tokens
    own = {REQUESTER_PROMPT_KEY: jsonable(decision.prompt)} if decision.prompt is not None else {}
    return AIMessage(
        content="" if decision.tool_calls else text,
        additional_kwargs=own,
        tool_calls=[
            {"name": c.name, "args": dict(c.arguments), "id": c.id, "type": "tool_call"} for c in decision.tool_calls
        ],
        response_metadata={
            "jev": decision.to_doc(redacted=True),
            "finish_reason": decision.finish_reason,
            "model_name": "jevtools",
        },
        usage_metadata={"input_tokens": tokens, "output_tokens": 0, "total_tokens": tokens},
    )


# --------------------------------------------------------------------------------------------------------------------
# The chat model
# --------------------------------------------------------------------------------------------------------------------


class JevChatModel(BaseChatModel):
    """A LangChain chat model whose tool calls are elected by Jev through a :class:`~jevtools.router.Router`."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    router: Router
    context: Any = None
    """A :class:`~jevtools.context.Context` (replaces the router's context) or a mapping of context fields laid over
    it (:func:`~jevtools.adapters._router.merge_context`): a mapping only narrows ``shareable`` (``None`` keeps the
    router's list), so pass a ``Context`` to share more."""
    text_llm: Any = None
    """A LangChain chat model (anything with ``invoke``/``ainvoke``) that answers abstain handoffs with text."""
    store: Any = Field(default_factory=InMemoryPendingStore)
    """The :class:`~jevtools.adapters.pending.PendingStore` of pending prompts."""

    @property
    def _llm_type(self) -> str:
        return "jevtools"

    @property
    def _identifying_params(self) -> dict[str, Any]:
        return {"model_name": "jevtools", "backend": self.router.backend_name, "model": self.router.model}

    def bind_tools(
        self,
        tools: Sequence[dict[str, Any] | type | Callable[..., Any] | BaseTool],
        *,
        tool_choice: str | None = None,
        **kwargs: Any,
    ) -> Runnable[LanguageModelInput, AIMessage]:
        """``self.bind(tools=[convert_to_openai_tool(t) for t in tools], tool_choice=tool_choice, **kwargs)``.

        ``with_structured_output`` binds its schema here with ``ls_structured_output_format``: that schema is an
        output tool (returning the result has no side effect), declared ``risk: read`` like Pydantic AI's output
        tools unless it declares a risk itself; otherwise its name falls to the fail-safe critical tier, whose
        ``authorized`` gate and confirm-only band turn a confident extraction into a prompt and the parser's ``None``.
        """
        converted = [convert_to_openai_tool(t) for t in tools]
        if kwargs.get("ls_structured_output_format") is not None:
            converted = [as_output_tool(t) for t in converted]
        return self.bind(tools=converted, tool_choice=tool_choice, **kwargs)

    # -- config → context ---------------------------------------------------------------------------------------

    def invoke(
        self, input: LanguageModelInput, config: RunnableConfig | None = None, *, stop: list[str] | None = None,
        **kwargs: Any,
    ) -> AIMessage:  # fmt: skip
        token = _CALL_CONTEXT.set(_configured_context(config))
        try:
            return super().invoke(input, config, stop=stop, **kwargs)
        finally:
            _CALL_CONTEXT.reset(token)

    async def ainvoke(
        self, input: LanguageModelInput, config: RunnableConfig | None = None, *, stop: list[str] | None = None,
        **kwargs: Any,
    ) -> AIMessage:  # fmt: skip
        token = _CALL_CONTEXT.set(_configured_context(config))
        try:
            return await super().ainvoke(input, config, stop=stop, **kwargs)
        finally:
            _CALL_CONTEXT.reset(token)

    def _context(self, kwargs: Mapping[str, Any]) -> Context:
        ctx = merge_context(self.router.context, self.context)
        per_call = kwargs.get(CONFIG_KEY)
        if per_call is None:
            per_call = _CALL_CONTEXT.get()
        if per_call is None:
            per_call = _configured_context(None)
        merged = merge_context(ctx, per_call)
        return merged if merged is not None else Context()

    # -- generation ---------------------------------------------------------------------------------------------

    def _prepare(self, messages: list[BaseMessage], kwargs: Mapping[str, Any]) -> dict[str, Any]:
        tools = list(kwargs.get("tools") or ())
        return {
            "router": router_for(self.router, tools),
            "messages": to_openai_messages(messages),
            "context": self._context(kwargs),
            "tool_choice": tool_choice_to_openai(kwargs.get("tool_choice"), tools),
            "parallel_tool_calls": bool(kwargs.get("parallel_tool_calls") or False),
            "store": self.store,
        }

    def _needs_text(self, decision: Decision) -> bool:
        return self.text_llm is not None and decision.outcome is Outcome.ABSTAIN and not decision.content

    def _text_view(self, messages: list[BaseMessage], args: Mapping[str, Any]) -> tuple[list[BaseMessage], Any]:
        """The messages ``text_llm`` reads, in the outward view the router's own text LLM reads (DECISIONS "§3.5.1 /
        §14 secrets in every outward text": every profile secret the marker, the history's calls redacted), and how
        to give its reply back to the requester (:meth:`jevtools.redact.Redactor.restore_in`)."""
        from jevtools.redact import Redactor

        router: Router = args["router"]
        ctx = router.context_for(args["messages"], args["context"])
        redactor = Redactor.of(router.catalog, ctx)

        def restore(text: str | None) -> str | None:
            return redactor.restore_in(text, ctx)[0] if text else text

        return [_outward_message(m, redactor) for m in messages], restore

    def _generate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: CallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> ChatResult:
        args = self._prepare(messages, kwargs)
        decision = decide_turn(args["router"], args["messages"], **_decide_args(args))
        content = None
        if self._needs_text(decision):
            view, restore = self._text_view(messages, args)
            content = restore(_text(self.text_llm.invoke(view).content))
        return _result(decision, content)

    async def _agenerate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: AsyncCallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> ChatResult:
        args = self._prepare(messages, kwargs)
        decision = await adecide_turn(args["router"], args["messages"], **_decide_args(args))
        content = None
        if self._needs_text(decision):
            view, restore = self._text_view(messages, args)
            content = restore(_text((await self.text_llm.ainvoke(view)).content))
        return _result(decision, content)


def _decide_args(args: Mapping[str, Any]) -> dict[str, Any]:
    """The keyword arguments of :func:`~jevtools.adapters.pending.decide_turn` among ``args`` (:meth:`JevChatModel.
    _prepare`)."""
    return {k: v for k, v in args.items() if k not in ("router", "messages")}


def _outward_message(message: BaseMessage, redactor: Any) -> BaseMessage:
    """``message`` as an outward text shows it (:class:`jevtools.redact.Redactor`): its content and extra fields with
    every profile secret the marker, an AI message's tool calls redacted as the router's history shows them."""
    update: dict[str, Any] = {"content": redactor.outward_text(message.content)}
    if message.additional_kwargs:
        update["additional_kwargs"] = redactor.outward_text(dict(message.additional_kwargs))
    calls = getattr(message, "tool_calls", None)
    if calls:
        shown_args = redactor.outward_arguments
        update["tool_calls"] = [{**call, "args": shown_args(call.get("name"), dict(call.get("args") or {}))}
                                for call in calls]  # fmt: skip
    shown = message.model_copy(update=update)
    return message if shown == message else shown


def _configured_context(config: RunnableConfig | None) -> Any:
    configurable = ensure_config(config).get("configurable") or {}
    return configurable.get(CONFIG_KEY)


def _result(decision: Decision, content: str | None) -> ChatResult:
    message = to_ai_message(decision, content=content)
    info = {"finish_reason": decision.finish_reason}
    return ChatResult(generations=[ChatGeneration(message=message, generation_info=info)],
                      llm_output={"model_name": "jevtools"})  # fmt: skip


# --------------------------------------------------------------------------------------------------------------------
# LangGraph human-in-the-loop
# --------------------------------------------------------------------------------------------------------------------


def pending_prompt(message: Any) -> dict[str, Any] | None:
    """The jevtools decision document of an ``AIMessage`` that asks the user (CONFIRM/CLARIFY), else ``None``."""
    metadata = getattr(message, "response_metadata", None) or {}
    jev = metadata.get("jev") if isinstance(metadata, Mapping) else None
    if not isinstance(jev, Mapping) or jev.get("outcome") not in ("confirm", "clarify") or not jev.get("prompt"):
        return None
    return dict(jev)


def needs_confirmation(state: Any) -> bool:
    """Whether the last message of a graph state is a jevtools CONFIRM/CLARIFY (for conditional edges)."""
    messages = _messages(state)
    return bool(messages) and pending_prompt(messages[-1]) is not None


def _messages(state: Any) -> list[Any]:
    if isinstance(state, Mapping):
        return list(state.get("messages") or [])
    if isinstance(state, Sequence):
        return list(state)
    return list(getattr(state, "messages", []) or [])


def _unshown(text: Any) -> bool:
    """Whether a text of the metadata's prompt is not the requester's: not shown (a decision without its record view)
    or holding the marker (a record hides a secret the requester may have typed)."""
    return text == NOT_SHOWN or (isinstance(text, str) and SECRET_MARKER in text)


def _shown_prompt(prompt: Mapping[str, Any], message: Any) -> dict[str, Any]:
    """The prompt ``confirm_node`` shows: the requester's own card from the message (:data:`REQUESTER_PROMPT_KEY`,
    which :func:`to_ai_message` puts on every card), its texts by option id in place of the metadata's. The metadata is
    a record: a secret the requester typed is the marker there, and showing it beside the value would tell them which
    value is the secret (DECISIONS "§3.5.1 / §14 the requester sees no hidden value"); a decision without its record
    view shows no text at all. A message without it (stripped of ``additional_kwargs``) keeps the metadata's texts,
    except one not shown or holding the marker: the prompt text from ``content``, a fixed option's fixed text, else
    :data:`NOT_SHOWN` (sent as its id)."""
    options = [dict(o) for o in prompt.get("options") or [] if isinstance(o, Mapping)]
    kwargs = getattr(message, "additional_kwargs", None)
    own = kwargs.get(REQUESTER_PROMPT_KEY) if isinstance(kwargs, Mapping) else None
    own = own if isinstance(own, Mapping) else {}
    texts = {o["id"]: o["text"] for o in own.get("options") or []
             if isinstance(o, Mapping) and isinstance(o.get("id"), str) and isinstance(o.get("text"), str)}  # fmt: skip
    text = prompt.get("text")
    if isinstance(own.get("text"), str):
        text = own["text"]
    elif _unshown(text):
        text = _text(getattr(message, "content", None)) or NOT_SHOWN
    for option in options:
        oid = option.get("id")
        if isinstance(oid, str) and oid in texts:
            option["text"] = texts[oid]
        elif _unshown(option.get("text")):
            option["text"] = _FIXED_OPTION_TEXTS.get(oid, NOT_SHOWN) if isinstance(oid, str) else NOT_SHOWN
    return {**prompt, "text": text, "options": options}


def _reply_text(answer: Any, options: Sequence[Mapping[str, Any]]) -> str:
    if isinstance(answer, Mapping):
        if "selection" in answer:
            selection = str(answer["selection"])
            # an option whose text no part of the message holds (a stripped message of a rebuilt decision), or whose
            # text holds the marker (a value the requester does not see), is sent as its id; a fixed option (other,
            # change, cancel) has its fixed text, so an id never stands for a value whose text reads like it
            # (DECISIONS "§3.10 / §14 a decision without its record view")
            return next((str(o["text"]) for o in options if o.get("id") == selection and not _unshown(o.get("text"))),
                        selection)  # fmt: skip
        if "reply" in answer:
            return str(answer["reply"])
    return str(answer)


def confirm_node(state: Any, config: RunnableConfig | None = None, *, interrupt: Callable[[Any], Any] | None = None
                 ) -> dict[str, Any]:  # fmt: skip
    """LangGraph node: when the last ``AIMessage`` is a CONFIRM/CLARIFY, ``interrupt()`` with
    ``{"kind": "jevtools", "outcome", "prompt": {kind, text, options}, "pending_id", "decision_id"}``.

    Resume the graph with ``Command(resume=…)``: a string (the user's reply), ``{"selection": "<option id>"}`` (a
    click, sent as the option text so it matches exactly) or ``{"reply": "…"}``. The node returns the reply as a
    ``HumanMessage``; routing it back to the model resumes the pending prompt (no Jev call for a click).
    """
    messages = _messages(state)
    jev = pending_prompt(messages[-1]) if messages else None
    if jev is None:
        return {}
    ask = interrupt if interrupt is not None else _langgraph_interrupt()
    prompt = _shown_prompt(jev["prompt"], messages[-1])
    answer = ask({"kind": "jevtools", "outcome": jev["outcome"], "prompt": prompt, "pending_id": jev.get("pending_id"),
                  "decision_id": jev.get("decision_id")})  # fmt: skip
    return {"messages": [HumanMessage(content=_reply_text(answer, prompt.get("options") or []))]}


def _langgraph_interrupt(caller: str = "confirm_node") -> Callable[[Any], Any]:
    try:
        from langgraph.types import interrupt  # type: ignore[import-not-found, unused-ignore]
    except ModuleNotFoundError as exc:
        raise ImportError(
            f"{caller} needs LangGraph to ask the user (pip install langgraph), or pass interrupt="
        ) from exc
    return interrupt  # type: ignore[no-any-return, unused-ignore]


def _graph_control_flow() -> tuple[type[BaseException], ...]:
    """LangGraph's control-flow exceptions (``interrupt()`` inside a tool, ``Command`` to a parent graph), which a node
    must let through rather than turn into an error ``ToolMessage``."""
    try:
        from langgraph.errors import GraphBubbleUp  # type: ignore[import-not-found, unused-ignore]
    except ModuleNotFoundError:
        return ()
    return (GraphBubbleUp,)


class GuardedToolNode:
    """A LangGraph node in place of ``ToolNode``: runs the last AI message's tool calls that the
    :class:`~jevtools.guard.Guard` grounds, and answers each other one with an error ``ToolMessage`` naming the value
    the conversation does not support, so the model can look it up or ask. Read tools pass unchecked. No model call.

    No tool's results are trusted unless ``trusted_tools`` names it (or pass your own ``guard=Guard(...)``).

    Grounded critical-tier calls (a refund, a payment) and writes with an amount or count only the model states are
    held: before any tool runs, the node calls LangGraph's
    ``interrupt()`` with ``{"kind": "jevtools_guard", "outcome": "confirm", "calls": [{"id", "name", "args"}, ...]}``.
    Resume with ``Command(resume=...)``: ``True`` or ``{"approve": True}`` runs them all; ``{"approve": ["<id>", ...]}``
    or a bare list of ids runs the listed ones; anything else declines (each declined call is answered with an error
    ``ToolMessage``). Without LangGraph installed, pass ``interrupt``, a callable that takes that request and returns
    the answer (tests, other runtimes). It returns ``{"messages": [ToolMessage, ...]}``, one
    per tool call, as ``ToolNode`` does."""

    def __init__(self, tools: Sequence[BaseTool], *, guard: Any = None, trusted_tools: Sequence[str] | None = None,
                 interrupt: Callable[[Any], Any] | None = None) -> None:  # fmt: skip
        from jevtools.guard import Guard

        if guard is not None and trusted_tools is not None:
            raise ConfigError("pass trusted_tools to your Guard, not to GuardedToolNode")
        self.tools = {t.name: t for t in tools}
        self.guard = guard if guard is not None else Guard(list(tools), trusted_tools=trusted_tools)
        self.interrupt = interrupt

    def _approved(self, held: Sequence[Mapping[str, Any]]) -> set[str]:
        """Ask the user (``interrupt``) about the held calls; the ids they approved. Runs before any tool does,
        because LangGraph re-runs the node from the start when it resumes."""
        if not held:
            return set()
        ask = self.interrupt if self.interrupt is not None else _langgraph_interrupt("GuardedToolNode")
        calls = [{"id": c["id"], "name": c["name"], "args": dict(c.get("args") or {})} for c in held]
        answer = ask({"kind": "jevtools_guard", "outcome": "confirm", "calls": calls})
        ids = {str(c["id"]) for c in held}
        approve = answer.get("approve") if isinstance(answer, Mapping) else answer
        if approve is True:
            return ids
        if isinstance(approve, Sequence) and not isinstance(approve, str):
            return ids & {str(i) for i in approve}
        return set()

    def __call__(self, state: Any, config: RunnableConfig | None = None) -> dict[str, list[ToolMessage]]:
        messages = _messages(state)
        last = messages[-1] if messages else None
        calls = list(getattr(last, "tool_calls", None) or [])
        if not calls:
            return {"messages": []}
        screened = self.guard.screen(to_openai_messages(messages[:-1]), calls)
        approved = self._approved(screened.confirm)
        runs = [*screened.allowed, *(c for c in screened.confirm if str(c["id"]) in approved)]
        control_flow = _graph_control_flow()
        out: list[ToolMessage] = []
        for call in runs:
            tool = self.tools.get(call["name"])
            try:
                if tool is None:
                    raise KeyError(f"no tool named {call['name']!r}")
                result = tool.invoke(call.get("args") or {}, config=config)
                content = result if isinstance(result, str) else json.dumps(result, default=str)
                out.append(ToolMessage(content=content, tool_call_id=call["id"], name=call["name"]))
            except control_flow:
                raise  # an interrupt() inside the tool pauses the graph, as with ToolNode
            except Exception as exc:  # noqa: BLE001 - a failing tool answers its call, as ToolNode does
                out.append(ToolMessage(content=f"Error: {exc}", tool_call_id=call["id"], name=call["name"],
                                       status="error"))  # fmt: skip
        for refusal, verdict in zip(screened.refusals, [v for v in screened.verdicts if not v.allowed], strict=True):
            content = refusal["content"]
            if verdict.needs_confirmation:
                if str(refusal["tool_call_id"]) in approved:
                    continue  # it ran: its result answers it
                content = f"Not executed: the user did not confirm {verdict.name}."
            out.append(ToolMessage(content=content, tool_call_id=refusal["tool_call_id"], name=verdict.name,
                                   status="error"))  # fmt: skip
        order = {call["id"]: i for i, call in enumerate(calls)}
        return {"messages": sorted(out, key=lambda m: order.get(m.tool_call_id, len(order)))}


__all__ = [
    "GuardedToolNode",
    "CONFIG_KEY",
    "JevChatModel",
    "PendingStore",
    "REQUESTER_PROMPT_KEY",
    "confirm_node",
    "needs_confirmation",
    "pending_prompt",
    "to_ai_message",
    "to_openai_messages",
    "tool_choice_to_openai",
]
