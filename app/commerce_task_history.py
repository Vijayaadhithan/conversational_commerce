"""Finish and resume shopping tasks without losing their saved results."""

import re
from decimal import InvalidOperation

from pydantic import ValidationError

from app.commerce_discovery import question
from app.commerce_errors import IntentError
from app.commerce_models import ACTIVE_TASK_LIMIT, ARCHIVED_TASK_LIMIT, PendingSearch
from app.commerce_replies import recommendation_reply
from app.commerce_text import normalized, task_matches


def make_search_room(state, slots, protected=()):
    """Keep recent searches available without requiring the shopper to manage slots."""
    if not state.storefront_id or len(state.archived_tasks) + slots > ARCHIVED_TASK_LIMIT:
        return False
    candidates = [
        item for item in state.tasks if item.id != state.active_task_id and item.id not in protected
    ]
    if len(candidates) < slots:
        return False
    for item in candidates[:slots]:
        state.tasks.remove(item)
        state.archived_tasks.append(item)
        state.displayed_task_ids = [
            item_id for item_id in state.displayed_task_ids if item_id != item.id
        ]
    return True


def task_limit_reply(state, message, plan, slots=1):
    if len(state.archived_tasks) >= ARCHIVED_TASK_LIMIT:
        return state, question(
            state,
            "This conversation's saved searches are full. Open a new conversation for this request. You can still revisit the searches saved here.",
            "task_limit",
        )
    state.pending_request = PendingSearch(message=message, plan=plan.model_copy(deep=True))
    if state.storefront_id:
        return state, question(
            state,
            "Which search should I put aside? You can reopen it later. "
            + ", ".join(task.query for task in state.tasks if task.query),
            "task_limit",
        )
    tasks = ", ".join(f"task {task.id} ({task.query or 'untitled search'})" for task in state.tasks)
    return state, question(
        state,
        f"Which {'searches' if slots > 1 else 'search'} are you finished with? "
        f"I need {'one free slot' if slots == 1 else f'{slots} free slots'} to continue. "
        f"Say “archive task {state.tasks[0].id}” or choose from {tasks}. You can reopen archived searches later.",
        "task_limit",
    )


def archive_task(state, task_id, search, handle_turn):
    task = next((item for item in state.tasks if item.id == task_id), None)
    if task is None:
        return state, question(
            state, "Which active search would you like to archive?", "task_limit"
        )
    if len(state.archived_tasks) >= ARCHIVED_TASK_LIMIT:
        return state, question(
            state,
            "This conversation's archive is full. Open a new conversation for a fresh search.",
            "task_limit",
        )
    state.tasks.remove(task)
    state.archived_tasks.append(task)
    state.displayed_task_ids = [item for item in state.displayed_task_ids if item != task_id]
    if task_id == state.active_task_id:
        selected = next((item for item in state.tasks if item.id in state.displayed_task_ids), None)
        state.active_task_id = selected.id if selected else None
    active = state.active()
    state.pending_kind = active.pending_kind if active else ""
    state.pending_question = active.pending_question if active else ""
    pending = state.pending_request
    state.pending_request = None
    prefix = f"I archived {task.query or f'task {task_id}'}."
    if pending:
        try:
            state, reply = handle_turn(state.model_dump(), pending.plan, pending.message, search)
        except (IntentError, ValidationError, InvalidOperation):
            state.turns += 1
            return state, question(
                state,
                prefix + " Which part of your earlier shopping request should I look for first?",
                "product_type",
            )
        reply["reply"] = prefix + " " + reply["reply"]
        if state.pending_kind == "task_limit":
            state.pending_question = reply["reply"]
        return state, reply
    state.turns += 1
    return state, {
        "action": "preferences",
        "reply": prefix + " You can reopen it any time.",
        "products": [],
        "search": None,
    }


def restore_archived_task(state, name, message, plan):
    tasks = [*state.tasks, *state.archived_tasks]
    number = re.fullmatch(r"task (\d+)", name)
    exact = [
        task
        for task in tasks
        if (task.id == int(number[1]) if number else normalized(task.query) == name)
    ]
    matches = exact or ([] if number else [task for task in tasks if task_matches(task, name)])
    if len(matches) > 1:
        state.turns += 1
        choices = ", ".join(f"task {task.id} ({task.query})" for task in matches)
        return state, question(
            state, f"Which saved search do you mean? I found {choices}.", "task_selection"
        )
    if not matches and number:
        state.turns += 1
        return state, question(
            state,
            "I couldn't find that saved search. Which task would you like to reopen?",
            "task_selection",
        )
    if not matches or matches[0] in state.tasks:
        return None
    task = matches[0]
    state.turns += 1
    displaced = None
    if (
        len(state.tasks) >= ACTIVE_TASK_LIMIT
        and len(state.archived_tasks) < ARCHIVED_TASK_LIMIT
        and not make_search_room(state, 1)
    ):
        return task_limit_reply(state, message, plan)
    if len(state.tasks) >= ACTIVE_TASK_LIMIT:
        displaced = state.active() or state.tasks[-1]
        state.tasks.remove(displaced)
        state.archived_tasks.append(displaced)
    state.archived_tasks.remove(task)
    state.tasks.append(task)
    state.active_task_id = task.id
    state.displayed_task_ids = [task.id]
    state.pending_kind, state.pending_question = task.pending_kind, task.pending_question
    reply = f"Back to {task.query or f'task {task.id}'}."
    if displaced:
        reply += f" I archived {displaced.query or f'task {displaced.id}'} to reopen it."
    if task.pending_question:
        reply += " " + task.pending_question
    elif task.shown:
        reply += " Here are the options you saw last time."
    if task.shown and task.last_search.get("filters_applied") != task.filters.model_dump(
        mode="json"
    ):
        reply += (
            " These are saved results. Ask for a fresh search to apply your latest requirements."
        )
    if task.shown and not state.storefront_id:
        reply += "\n" + recommendation_reply(task, task.shown, plan)
    return state, {
        "action": "recommend" if task.shown else "preferences",
        "reply": reply,
        "products": task.shown,
        "search": task.last_search or None,
    }
