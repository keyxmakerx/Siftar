from siftar.health import BreakerState, Health


def test_opens_after_consecutive_failures_and_probes(breaker, clock, logbuf):
    for _ in range(4):
        breaker.failure()
    assert breaker.state is BreakerState.CLOSED
    breaker.failure()
    assert breaker.state is BreakerState.OPEN
    assert not breaker.allow()
    assert breaker.health() is Health.DOWN
    clock.sleep(300)
    assert breaker.state is BreakerState.HALF_OPEN
    assert breaker.ready()
    assert breaker.allow()  # the one probe
    assert not breaker.allow()  # no second probe
    breaker.success()
    assert breaker.state is BreakerState.CLOSED


def test_failed_probe_reopens(breaker, clock, logbuf):
    for _ in range(5):
        breaker.failure()
    clock.sleep(300)
    assert breaker.allow()
    breaker.failure()
    assert breaker.state is BreakerState.OPEN
    assert breaker.open_count == 2


def test_success_resets_the_run(breaker, logbuf):
    for _ in range(4):
        breaker.failure()
    breaker.success()
    for _ in range(4):
        breaker.failure()
    assert breaker.state is BreakerState.CLOSED


def test_health_is_windowed_not_sticky(breaker, clock, logbuf):
    assert breaker.health() is Health.UNKNOWN
    for _ in range(3):
        breaker.failure()
    breaker.success()
    assert breaker.health() is Health.DOWN  # 3 of 4 bad
    clock.sleep(301)  # old failures age out of the window
    breaker.success()
    assert breaker.health() is Health.OK
