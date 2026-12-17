# src/agokit/route_definition.py
"""YAML workflow definition validation."""

import yaml


class StrictLoader(yaml.SafeLoader):
    def construct_mapping(self, node, deep=False):
        result = {}
        for key, value in node.value:
            label = self.construct_object(key, deep=True)
            if not isinstance(label, str) or not label.strip() or label in result:
                raise DefinitionError(f"Invalid or duplicate key: {label}")
            result[label] = self.construct_object(value, deep=True)
        return result


class DefinitionError(ValueError):
    """Raised when workflow definition is invalid."""


def validate(source: str, roles: set[str]) -> dict:
    """Validate YAML workflow definition.

    Args:
        source: YAML source string
        roles: Set of allowed roles

    Returns:
        dict: Parsed and validated workflow definition

    Raises:
        DefinitionError: If definition is invalid
    """
    try:
        data = yaml.load(source, Loader=StrictLoader)
    except yaml.YAMLError as e:
        raise DefinitionError(f"YAML parse error: {e}")

    if not isinstance(data, dict):
        raise DefinitionError("Definition must be a YAML mapping")

    # Required top-level keys
    required_keys = {"name", "version", "start", "steps"}
    missing = required_keys - set(data.keys())
    if missing:
        raise DefinitionError(f"Missing required keys: {missing}")

    # Check for unknown keys
    allowed_keys = required_keys
    unknown = set(data.keys()) - allowed_keys
    if unknown:
        raise DefinitionError(f"Unknown keys: {unknown}")

    # Validate steps
    steps = data["steps"]
    if not isinstance(steps, dict):
        raise DefinitionError("steps must be a mapping")

    for key in ("name", "version", "start"):
        if not isinstance(data[key], str) or not data[key].strip():
            raise DefinitionError(key)
    if "$end" in steps:
        raise DefinitionError("reserved step")
    reverse = {key: set() for key in [*steps, "$end"]}
    for name, step in steps.items():
        if not isinstance(step, dict):
            raise DefinitionError(f"Step '{name}' must be a mapping")

        # Required step keys
        step_required = {"role", "kind", "choices"}
        step_missing = step_required - set(step.keys())
        if step_missing:
            raise DefinitionError(f"Step '{name}' missing required keys: {step_missing}")

        # Check step unknown keys
        step_allowed = step_required | {"inputs", "handoff", "contacts", "limit", "policy"}
        step_unknown = set(step.keys()) - step_allowed
        if step_unknown:
            raise DefinitionError(f"Step '{name}' has unknown keys: {step_unknown}")

        # Validate role
        if not isinstance(step["role"], str) or step["role"] not in roles:
            raise DefinitionError(f"Step '{name}' references unknown role: {step['role']}")

        # Validate kind
        valid_kinds = {"work", "consult", "order", "meeting", "approval", "change"}
        if not isinstance(step["kind"], str) or step["kind"] not in valid_kinds:
            raise DefinitionError(f"Step '{name}' has invalid kind: {step['kind']}")

        # Validate choices
        choices = step["choices"]
        if not isinstance(choices, dict):
            raise DefinitionError(f"Step '{name}' choices must be a mapping")
        if not choices:
            raise DefinitionError(f"Step '{name}' must have at least one choice")

        # Check for arbitrary expressions (not allowed in initial version)
        if any(not isinstance(k, str) or not isinstance(v, str) for k, v in choices.items()):
            raise DefinitionError(
                f"Step '{name}' does not support arbitrary expressions in choices"
            )

        for target in choices.values():
            if target not in reverse:
                raise DefinitionError(target)
            reverse[target].add(name)
        for key in ("contacts", "inputs", "handoff"):
            items = step.get(key, [])
            if not isinstance(items, list) or not all(
                isinstance(v, str) and v.strip() for v in items
            ):
                raise DefinitionError(key)
        if set(step.get("contacts", [])) - roles:
            raise DefinitionError("contacts")
        if type(step.get("limit", 1)) is not int or step.get("limit", 1) < 1:
            raise DefinitionError("limit")
        if "policy" in step:
            from .workflow_gate import validate_policy

            try:
                validate_policy(step, roles, steps)
            except (KeyError, TypeError, ValueError, AttributeError) as exc:
                raise DefinitionError(f"invalid policy {name}") from exc
    # Check reachability from start
    start = data["start"]
    if start not in steps:
        raise DefinitionError(f"Start step '{start}' is not defined")

    # Check for unreachable steps
    reachable = set()
    stack = [start]
    while stack:
        current = stack.pop()
        if current in reachable:
            continue
        if current not in steps:
            continue
        reachable.add(current)
        for choice in steps[current]["choices"].values():
            if choice != "$end" and choice in steps:
                stack.append(choice)

    unreachable = set(steps.keys()) - reachable
    if unreachable:
        raise DefinitionError(f"Unreachable steps: {unreachable}")

    exits = set()
    stack = ["$end"]
    while stack:
        node = stack.pop()
        if node not in exits:
            exits.add(node)
            stack.extend(reverse[node])
    if set(steps) - exits:
        raise DefinitionError("Cycle without exit")
    return data
