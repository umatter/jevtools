"""A card as its requester sees it, for the framework adapters whose messages are records (LangChain, Pydantic AI).

An adapter's message carries the decision document as a record (``Decision.to_doc(redacted=True)``): a profile secret
the requester typed is the marker there. The requester's own card (:attr:`Decision.prompt`) shows it as written, so a
host must render that one, or the marker beside the value tells the requester which value is the secret; and a click
on an option the record shows only as the marker would send the marker, which matches no option. Putting the
requester's card into the message beside the record would make the persisted message itself say which value is the
secret (checkpointers and tracing keep every field of it), so the adapters keep it here, in process memory, by the
decision's ids: :func:`remember` when the message is built, :func:`requester_prompt` when the card is shown. A card
whose requester view this process does not hold (another worker, a restart, more than :data:`PROMPTS_MAX` cards since)
is shown from the record with every text it hides as :data:`~jevtools.explain.NOT_SHOWN`, and a click on such an
option is sent as its id, which the resume reads (DECISIONS "§3.5.1 / §14 the requester's card stays out of the
message").
"""

from __future__ import annotations

import threading
from collections import OrderedDict
from collections.abc import Mapping, Sequence
from typing import Any

from jevtools.canonical import jsonable
from jevtools.decision import Decision
from jevtools.explain import NOT_SHOWN
from jevtools.prompts import OPTION_NO, OPTION_YES
from jevtools.redact import SECRET_MARKER
from jevtools.templates import OPTION_CANCEL, OPTION_CHANGE, SOMETHING_ELSE

PROMPTS_MAX = 4096
"""Requester cards kept in memory (the newest)."""

FIXED_OPTION_TEXTS = {"change": OPTION_CHANGE, "cancel": OPTION_CANCEL, "other": SOMETHING_ELSE, "yes": OPTION_YES,
                      "no": OPTION_NO}  # fmt: skip
"""The options whose text is the same on every prompt, by id: shown and sent as that text even when the record does
not show it."""


class _Prompts:
    """A bounded, thread-safe map of ``(decision_id, pending_id)`` to the requester's card (``{"kind", "text",
    "options"}``)."""

    def __init__(self, limit: int = PROMPTS_MAX) -> None:
        self._items: OrderedDict[tuple[str, str], dict[str, Any]] = OrderedDict()
        self._limit = limit
        self._lock = threading.Lock()

    def put(self, key: tuple[str, str], prompt: dict[str, Any]) -> None:
        with self._lock:
            self._items[key] = prompt
            self._items.move_to_end(key)
            while len(self._items) > self._limit:
                self._items.popitem(last=False)

    def get(self, key: tuple[str, str]) -> dict[str, Any] | None:
        with self._lock:
            return self._items.get(key)

    def clear(self) -> None:
        with self._lock:
            self._items.clear()

    def __len__(self) -> int:
        return len(self._items)

    def __repr__(self) -> str:
        return f"_Prompts({len(self)} cards)"  # never the texts


PROMPTS = _Prompts()


def _key(decision_id: Any, pending_id: Any) -> tuple[str, str]:
    return str(decision_id or ""), str(pending_id or "")


def remember(decision: Decision) -> None:
    """Keep ``decision``'s card as its requester sees it, for :func:`requester_prompt` (nothing without a prompt)."""
    if decision.prompt is not None:
        PROMPTS.put(_key(decision.decision_id, decision.pending_id), jsonable(decision.prompt))


def unshown(text: Any) -> bool:
    """Whether a text of the record's prompt is not the requester's: not shown (a decision without its record view)
    or holding the marker (a record hides a secret the requester may have typed)."""
    return text == NOT_SHOWN or (isinstance(text, str) and SECRET_MARKER in text)


def _marked(text: Any) -> bool:
    return isinstance(text, str) and SECRET_MARKER in text


def requester_prompt(doc: Mapping[str, Any], content: Any = None, *, beside_record: bool = False) -> dict[str, Any]:
    """The prompt of the decision document ``doc`` (a record) as its requester sees it: the card :func:`remember`
    kept, its texts by option id, when its options are the record's; else the record's texts, each one it hides
    replaced by ``content`` (the message's text, the requester's) for the prompt's text, a fixed option's fixed text,
    else :data:`~jevtools.explain.NOT_SHOWN` (:func:`reply_text` sends such an option as its id).

    ``beside_record``: the prompt is persisted beside the record (LangGraph keeps an interrupt's value in the thread's
    checkpoint), so a text the record shows as the marker is never the requester's there, which would say which value
    the record hides; it reads as if the card were not held (DECISIONS "§3.5.1 / §14 a persisted interrupt labels no
    secret")."""
    prompt = doc.get("prompt") if isinstance(doc.get("prompt"), Mapping) else {}
    assert isinstance(prompt, Mapping)
    options = [dict(o) for o in prompt.get("options") or [] if isinstance(o, Mapping)]
    own = PROMPTS.get(_key(doc.get("decision_id"), doc.get("pending_id"))) or {}
    texts = {o["id"]: o["text"] for o in own.get("options") or []
             if isinstance(o, Mapping) and isinstance(o.get("id"), str) and isinstance(o.get("text"), str)}  # fmt: skip
    if set(texts) != {o.get("id") for o in options}:  # another card under these ids: not this one's view
        own, texts = {}, {}
    text = prompt.get("text")
    if isinstance(own.get("text"), str) and not (beside_record and _marked(text)):
        text = own["text"]
    elif unshown(text):
        text = (content if isinstance(content, str) else "") or NOT_SHOWN
    for option in options:
        oid = option.get("id")
        if isinstance(oid, str) and oid in texts and not (beside_record and _marked(option.get("text"))):
            option["text"] = texts[oid]
        elif unshown(option.get("text")):
            option["text"] = FIXED_OPTION_TEXTS.get(oid, NOT_SHOWN) if isinstance(oid, str) else NOT_SHOWN
    return {**prompt, "text": text, "options": options}


def reply_text(answer: Any, options: Sequence[Mapping[str, Any]]) -> str:
    """The user message an answer to a card sends: a click (``{"selection": "<option id>"}``) as the option's text,
    or as its id when no text of it is the requester's (an option no message part names, or one shown as the marker,
    a value the requester does not see), so the resume matches it exactly and an id never stands for a value whose
    text reads like it; a reply (``{"reply": "…"}`` or a string) as it is (DECISIONS "§3.10 / §14 a decision without
    its record view")."""
    if isinstance(answer, Mapping):
        if "selection" in answer:
            selection = str(answer["selection"])
            return next((str(o["text"]) for o in options if o.get("id") == selection and not unshown(o.get("text"))),
                        selection)  # fmt: skip
        if "reply" in answer:
            return str(answer["reply"])
    return str(answer)
