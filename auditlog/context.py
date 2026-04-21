import contextlib
import time
from collections import defaultdict
from contextvars import ContextVar
from functools import partial
from typing import Any

from django.contrib.auth import get_user_model
from django.db.models.signals import pre_save

from auditlog import get_logentry_model

auditlog_value = ContextVar("auditlog_value")
auditlog_disabled = ContextVar("auditlog_disabled", default=False)
auditlog_m2m_changes = ContextVar[
    "defaultdict[tuple[int, str], dict[str, Any]]"
]("auditlog_m2m_changes")
auditlog_m2m_enabled = ContextVar("auditlog_m2m_enabled", default=False)


@contextlib.contextmanager
def set_actor(actor, remote_addr=None, remote_port=None):
    context_data = {
        "actor": actor,
        "remote_addr": remote_addr,
        "remote_port": remote_port,
    }
    return call_context_manager(context_data)


@contextlib.contextmanager
def set_extra_data(context_data):
    return call_context_manager(context_data)


def call_context_manager(context_data):
    """Connect a signal receiver with current user attached."""
    LogEntry = get_logentry_model()
    # Initialize thread local storage
    context_data["signal_duid"] = ("set_actor", time.time())
    auditlog_value.set(context_data)

    # Connect signal for automatic logging
    set_extra_data = partial(
        _set_extra_data,
        signal_duid=context_data["signal_duid"],
    )
    pre_save.connect(
        set_extra_data,
        sender=LogEntry,
        dispatch_uid=context_data["signal_duid"],
        weak=False,
    )

    try:
        yield
    finally:
        try:
            auditlog = auditlog_value.get()
        except LookupError:
            pass
        else:
            pre_save.disconnect(sender=LogEntry, dispatch_uid=auditlog["signal_duid"])


def _set_actor(auditlog, instance, sender):
    LogEntry = get_logentry_model()
    auth_user_model = get_user_model()
    if "actor" in auditlog:
        actor = auditlog.get("actor")
        if (
            sender == LogEntry
            and isinstance(actor, auth_user_model)
            and instance.actor is None
        ):
            instance.actor = actor
            instance.actor_email = getattr(actor, "email", None)


def _set_extra_data(sender, instance, signal_duid, **kwargs):
    """Signal receiver with extra 'user' and 'signal_duid' kwargs.

    This function becomes a valid signal receiver when it is curried with the actor and a dispatch id.
    """
    LogEntry = get_logentry_model()
    try:
        auditlog = auditlog_value.get()
    except LookupError:
        pass
    else:
        if signal_duid != auditlog["signal_duid"]:
            return

        _set_actor(auditlog, instance, sender)

        for key in auditlog:
            if key != "actor" and hasattr(LogEntry, key):
                if callable(auditlog[key]):
                    setattr(instance, key, auditlog[key]())
                else:
                    setattr(instance, key, auditlog[key])


@contextlib.contextmanager
def disable_auditlog():
    token = auditlog_disabled.set(True)
    try:
        yield
    finally:
        try:
            auditlog_disabled.reset(token)
        except LookupError:
            pass


@contextlib.contextmanager
def collect_m2m_changes():
    """
    Context manager to collect and merge multiple m2m changes into single log entries.

    When this context manager is active, all m2m_changed signals will be collected
    instead of immediately creating log entries. When the context exits, all collected
    changes will be merged into a single log entry per object per field, showing
    both added and removed objects.

    Example:
        with collect_m2m_changes():
            obj.tags.add(tag1, tag2)
            obj.tags.remove(tag3)
            obj.categories.add(cat1)
        # Results in one log entry for obj with:
        # - tags: added [tag1, tag2], removed [tag3]
        # - categories: added [cat1]
    """
    from auditlog import get_logentry_model
    from django.contrib.contenttypes.models import ContentType

    LogEntry = get_logentry_model()

    m2m_changes: defaultdict[
        tuple[int, str], dict[str, Any]
    ] = defaultdict(dict)

    token_enabled = auditlog_m2m_enabled.set(True)
    token_changes = auditlog_m2m_changes.set(m2m_changes)

    try:
        yield
    finally:
        try:
            auditlog_m2m_enabled.reset(token_enabled)
        except LookupError:
            pass

        try:
            auditlog_m2m_changes.reset(token_changes)
        except LookupError:
            pass

        for (object_id, app_label_model), obj_data in m2m_changes.items():
            app_label, model = app_label_model.split(".", 1)
            try:
                content_type = ContentType.objects.get_by_natural_key(
                    app_label, model
                )
            except ContentType.DoesNotExist:
                continue

            object_repr = obj_data.get("object_repr", "")
            additional_data = obj_data.get("additional_data")
            fields = obj_data.get("fields", {})

            for field_name, changes in fields.items():
                added = changes.get("added", [])
                removed = changes.get("removed", [])

                added_set = set(added)
                removed_set = set(removed)

                final_added = list(added_set - removed_set)
                final_removed = list(removed_set)

                if not final_added and not final_removed:
                    continue

                LogEntry.objects.log_merged_m2m_changes(
                    object_id=object_id,
                    content_type=content_type,
                    field_name=field_name,
                    added=final_added,
                    removed=final_removed,
                    object_repr=object_repr,
                    additional_data=additional_data,
                )
