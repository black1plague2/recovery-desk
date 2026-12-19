"""Care stage machine. Illegal moves raise."""
from enum import Enum


class Stage(str, Enum):
    ENROLLED = "Enrolled"
    QUERY_OPEN = "Query open"
    WITH_NURSE = "With nurse"
    URGENT = "Urgent"
    RESOLVED = "Resolved"
    RECOVERED = "Recovered"


class IllegalTransition(ValueError):
    pass


ALLOWED = {
    Stage.ENROLLED: {Stage.QUERY_OPEN, Stage.RECOVERED},
    Stage.QUERY_OPEN: {Stage.RESOLVED, Stage.WITH_NURSE, Stage.URGENT, Stage.RECOVERED},
    Stage.WITH_NURSE: {Stage.RESOLVED, Stage.RECOVERED},
    Stage.URGENT: {Stage.WITH_NURSE, Stage.RECOVERED},
    Stage.RESOLVED: {Stage.QUERY_OPEN, Stage.RECOVERED},
    Stage.RECOVERED: set(),
}


def move(current, target) -> Stage:
    current, target = Stage(current), Stage(target)
    if target not in ALLOWED[current]:
        raise IllegalTransition(f"{current.value} -> {target.value}")
    return target


def advance(current, *targets) -> Stage:
    """Walk through targets in order; stop quietly at the first illegal step."""
    stage = Stage(current)
    for t in targets:
        try:
            stage = move(stage, t)
        except IllegalTransition:
            break
    return stage
