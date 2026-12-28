"""Static action permissions for one Pavlusha session."""
from dataclasses import replace

_PROJECT_REQUIRED = ("project_init", "project_update", "project_review_complete")


def _is_plain_identifier(value):
    return type(value) is str and value.isidentifier()


def _validate_enabled(enabled):
    if type(enabled) not in (list, tuple):
        raise ValueError("enabled must be a list or tuple of action names")
    if any(not _is_plain_identifier(name) for name in enabled):
        raise ValueError("enabled must contain only plain str identifiers")
    if len(set(enabled)) != len(enabled):
        raise ValueError("enabled must contain distinct action names")
    return frozenset(enabled)


def _validate_nested(nested):
    if type(nested) not in (list, tuple, frozenset, set):
        raise ValueError("nested must be a sequence or set of action names")
    if any(not _is_plain_identifier(name) for name in nested):
        raise ValueError("nested must contain only plain str identifiers")
    return frozenset(nested)


def resolve_tools(tool_allowlist, enabled, *, project, nested=()):
    """Return the frozenset of allowed action names.

    ``None`` preserves current behaviour: every enabled name is allowed.
    An explicit allowlist is returned exactly as given (no implicit
    grants), after requiring ``finish`` (plus the project actions in
    project mode) and, when ``nested`` is nonempty, ``execute_program``
    and every nested name.
    """
    if type(project) is not bool:
        raise ValueError("project must be a bool")
    enabled_set = _validate_enabled(enabled)
    if tool_allowlist is None:
        return enabled_set
    if type(tool_allowlist) not in (list, tuple):
        raise ValueError("tool_allowlist must be None or a nonempty list or tuple")
    if not tool_allowlist:
        raise ValueError("tool_allowlist must be nonempty")
    if any(not _is_plain_identifier(name) for name in tool_allowlist):
        raise ValueError("tool_allowlist must contain only plain str identifiers")
    if len(set(tool_allowlist)) != len(tool_allowlist):
        raise ValueError("tool_allowlist must contain distinct action names")
    allowed = frozenset(tool_allowlist)
    if not allowed <= enabled_set:
        raise ValueError("tool_allowlist must be a subset of enabled")
    required = {"finish"}
    if project:
        required.update(_PROJECT_REQUIRED)
    if not required <= allowed:
        raise ValueError("tool_allowlist must include " + ", ".join(sorted(required - allowed)))
    nested_set = _validate_nested(nested)
    if nested_set:
        if "execute_program" not in allowed:
            raise ValueError("tool_allowlist must include execute_program when nested tools are allowed")
        if not nested_set <= allowed:
            raise ValueError("tool_allowlist must include every nested tool")
    return allowed


def permits_action(allowed, action):
    """Return True iff a validated action dict is permitted by ``allowed``.

    Only membership is checked, except that ``ods_create`` carrying an
    ``edits`` key (even an empty one, mirroring the existing nested
    dispatch rule) additionally requires ``ods_edit``.  An ``ods_create``
    without an ``edits`` key may create an empty spreadsheet without
    ``ods_edit``.  Malformed inputs are denied rather than raising.
    """
    if type(allowed) not in (list, tuple, frozenset, set):
        return False
    if not isinstance(action, dict):
        return False
    name = action.get("action")
    if type(name) is not str or name not in allowed:
        return False
    if name == "ods_create" and "edits" in action and "ods_edit" not in allowed:
        return False
    return True

def scoped_tools(tools, allowed):
    """Keep declaration order and leave shared module schemas untouched."""
    if allowed is None:
        return tools
    visible = []
    for tool in tools:
        if tool.name not in allowed:
            continue
        if tool.name == "ods_create" and "ods_edit" not in allowed:
            properties = dict(tool.arguments["properties"])
            if "edits" in properties:
                del properties["edits"]
                tool = replace(tool, arguments={**tool.arguments, "properties": properties},
                               description="Create an empty ODS workbook. No overwrite.")
        visible.append(tool)
    return tuple(visible)
