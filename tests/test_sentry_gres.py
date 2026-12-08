import sentry_sdk
from opentelemetry.trace import INVALID_SPAN, StatusCode
from sentry_sdk.transport import Transport

from sentry_gres import SentryGresProvider


def test_gres_spans_follow_native_sentry_sampling_and_parenting():
    transactions = []

    class Capture(Transport):
        def capture_envelope(self, envelope):
            if event := envelope.get_transaction_event():
                transactions.append(event)

    tracer = SentryGresProvider().get_tracer('gres')
    with (
        sentry_sdk.Client(
            dsn='http://public@127.0.0.1:1/1',
            transport=Capture,
            default_integrations=False,
            traces_sample_rate=1.0,
        ) as client,
        sentry_sdk.isolation_scope() as scope,
    ):
        scope.set_client(client)
        assert tracer.start_span('no parent') is INVALID_SPAN
        with sentry_sdk.start_transaction(name='unsampled', sampled=False):
            assert tracer.start_span('unsampled DB') is INVALID_SPAN
        with (
            sentry_sdk.start_transaction(name='sampled', sampled=True) as transaction,
            sentry_sdk.start_span(op='function', name='read node') as parent,
        ):
            with tracer.start_span('fetch_one') as span:
                assert span.is_recording()
                span.set_attributes({'db.system.name': 'postgresql', 'db.query.text': 'SELECT $1::integer'})
                span.update_name('SELECT')
                span.add_event('gres.stream.first_result')
                span.record_exception(ValueError('do not export exception text'))
                span.set_status(StatusCode.ERROR)
                assert span.get_span_context().trace_id == int(transaction.trace_id, 16)
            assert not span.is_recording()

    (event,) = transactions
    assert event['transaction'] == 'sampled'
    (db_span,) = (span for span in event['spans'] if span['op'] == 'db')
    assert db_span['parent_span_id'] == parent.span_id
    assert db_span['trace_id'] == transaction.trace_id
    assert db_span['description'] == db_span['data']['db.query.text'] == 'SELECT $1::integer'
    assert db_span['data']['db.system.name'] == 'postgresql'
    assert db_span['data']['gres.stream.first_result'] is True
    assert db_span['timestamp'] >= db_span['start_timestamp']
    assert db_span['status'] == 'internal_error'
    assert 'do not export exception text' not in str(event)
