from dataclasses import dataclass

from gres import PgPoint


@dataclass(frozen=True, slots=True)
class MapChange:
    before: PgPoint | None
    after: PgPoint | None
    render_changed: bool
    counts_changed: bool
