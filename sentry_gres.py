"""Translate Gres's OTel spans to children of native, sampled Sentry 2.x spans."""

from collections.abc import Generator, Iterable, Mapping
from contextlib import contextmanager
from typing import Never

from opentelemetry.context import Context
from opentelemetry.trace import (
    INVALID_SPAN,
    Link,
    Span,
    SpanContext,
    SpanKind,
    Status,
    StatusCode,
    TraceFlags,
    Tracer,
    TracerProvider,
    use_span,
)
from opentelemetry.util.types import AnyValue, Attributes
from sentry_sdk import get_current_span
from sentry_sdk.tracing import Span as SentrySpan


class _DbSpan(Span):
    __slots__ = ('_child', '_has_query_text')

    def __init__(self, child: SentrySpan) -> None:
        self._child = child
        self._has_query_text = False

    def is_recording(self) -> bool:
        return self._child.timestamp is None

    def get_span_context(self) -> SpanContext:
        return SpanContext(
            int(self._child.trace_id, 16), int(self._child.span_id, 16), False, TraceFlags(TraceFlags.SAMPLED)
        )

    def set_attribute(self, key: str, value: AnyValue) -> None:
        if key == 'db.query.text' and isinstance(value, str):
            self._child.description = value
            self._has_query_text = True
        self._child.set_data(key, value)

    def set_attributes(self, attributes: Mapping[str, AnyValue]) -> None:
        for key, value in attributes.items():
            self.set_attribute(key, value)

    def update_name(self, name: str) -> None:
        if not self._has_query_text:
            self._child.description = name

    def set_status(self, status: Status | StatusCode, description: str | None = None) -> None:
        code = status.status_code if isinstance(status, Status) else status
        if code is StatusCode.ERROR:
            self._child.set_status('internal_error')
        elif code is StatusCode.OK:
            self._child.set_status('ok')

    def add_event(self, name: str, attributes: Attributes = None, timestamp: int | None = None) -> None:
        if name == 'gres.stream.first_result':
            self._child.set_data(name, True)

    def record_exception(
        self,
        exception: BaseException,
        attributes: Attributes = None,
        timestamp: int | None = None,
        escaped: bool = False,
    ) -> None:
        # Gres owns which failure details cross the telemetry boundary.
        pass

    def end(self, end_time: int | None = None) -> None:
        self._child.finish()


class _GresTracer(Tracer):
    # Gres starts and ends operations explicitly. The native Sentry scope, not
    # the global OTel context, owns parenting and the sampling decision.
    def start_span(
        self,
        name: str,
        context: Context | None = None,
        kind: SpanKind = SpanKind.INTERNAL,
        attributes: Attributes = None,
        links: Iterable[Link] | None = None,
        start_time: int | None = None,
        record_exception: bool = True,
        set_status_on_exception: bool = True,
        *,
        _type: str | None = None,
        **_kwargs: Never,
    ) -> Span:
        parent = get_current_span()
        if parent is None or parent.sampled is not True:
            return INVALID_SPAN
        span = _DbSpan(parent.start_child(op='db', name=name, origin='auto.db.gres'))
        if attributes:
            span.set_attributes(attributes)
        return span

    @contextmanager
    def start_as_current_span(
        self,
        name: str,
        context: Context | None = None,
        kind: SpanKind = SpanKind.INTERNAL,
        attributes: Attributes = None,
        links: Iterable[Link] | None = None,
        start_time: int | None = None,
        record_exception: bool = True,
        set_status_on_exception: bool = True,
        end_on_exit: bool = True,
    ) -> Generator[Span]:
        span = self.start_span(name, context, kind, attributes, links, start_time)
        with use_span(
            span, end_on_exit=end_on_exit, record_exception=False, set_status_on_exception=set_status_on_exception
        ):
            yield span


class SentryGresProvider(TracerProvider):
    """Use only as Gres's tracer provider; never install it globally."""

    _tracer = _GresTracer()

    def get_tracer(
        self,
        instrumenting_module_name: str,
        instrumenting_library_version: str | None = None,
        schema_url: str | None = None,
        attributes: Attributes = None,
        **_kwargs: Never,
    ) -> Tracer:
        return self._tracer
