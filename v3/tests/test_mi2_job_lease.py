import threading

from test_mi2_admission import _run, _verdict

from mgar_v3.memory import jobs


def test_heartbeat_extends_owned_lease_and_cannot_extend_after_takeover(settings):
    run = _run(settings, "Read the project configuration")
    _verdict(settings, run)
    job = jobs.claim(settings)
    with jobs.connect(settings) as conn:
        previous = conn.execute(
            "UPDATE knowledge.memory_jobs SET lease_deadline="
            "clock_timestamp()+interval '15 seconds' "
            "WHERE job_id=%s RETURNING lease_deadline",
            (job["job_id"],),
        ).fetchone()["lease_deadline"]
    stop = threading.Event()
    lease = threading.Thread(target=jobs._renew_lease, args=(settings, job, stop, 0.02))
    lease.start()
    try:
        for _ in range(50):
            stop.wait(0.04)
            with jobs.connect(settings) as conn:
                deadline = conn.execute(
                    "SELECT lease_deadline FROM knowledge.memory_jobs WHERE job_id=%s",
                    (job["job_id"],),
                ).fetchone()["lease_deadline"]
            if (deadline - previous).total_seconds() > 60:
                break
        assert (deadline - previous).total_seconds() > 60
        with jobs.connect(settings) as conn:
            conn.execute(
                "UPDATE knowledge.memory_jobs SET lease_deadline=now()-interval '1 second' "
                "WHERE job_id=%s",
                (job["job_id"],),
            )
        successor = jobs.claim(settings)
        assert successor["lease_epoch"] == job["lease_epoch"] + 1
        lease.join(timeout=2)
        assert not lease.is_alive()
        with jobs.connect(settings) as conn:
            current = conn.execute(
                "SELECT lease_owner,lease_deadline FROM knowledge.memory_jobs WHERE job_id=%s",
                (job["job_id"],),
            ).fetchone()
        assert current["lease_owner"] == successor["lease_owner"]
        assert current["lease_deadline"] == successor["lease_deadline"]
    finally:
        stop.set()
        lease.join(timeout=2)
