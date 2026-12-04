# 여러 프로세스가 같은 데이터 폴더에 동시에 기억을 추가해도 유실·위치 충돌 없이 검증되는지 확인하는 시험 (docs/decisions.md V3)
import multiprocessing

from gonlith.config import load_settings
from gonlith.store import Store
from gonlith.verify import read_content, replay

PROCESSES = 8
APPENDS_PER_PROCESS = 100


def _writer(home, worker):
    store = Store.open(home, load_settings(home))
    for index in range(APPENDS_PER_PROCESS):
        store.append_memory(
            f"worker {worker} memory {index}",
            space="default",
            category="fact",
            valid_from=None,
            valid_to=None,
            writer="agent",
            client=f"client-{worker}",
            session=f"session-{worker}",
            source="conversation",
            derived_from=[],
            tags=[],
        )
    store.close()


def test_concurrent_processes_append_without_loss(store, home):
    context = multiprocessing.get_context("spawn")
    workers = [context.Process(target=_writer, args=(home, worker)) for worker in range(PROCESSES)]
    for process in workers:
        process.start()
    for process in workers:
        process.join()
    assert [process.exitcode for process in workers] == [0] * PROCESSES
    state = replay(store)
    assert state.ok
    assert state.size == 1 + PROCESSES * APPENDS_PER_PROCESS
    contents = {read_content(state, store, position) for position in state.memories}
    expected = {f"worker {w} memory {i}" for w in range(PROCESSES) for i in range(APPENDS_PER_PROCESS)}
    assert contents == expected


def _duplicate_remember_worker(home, barrier, queue, worker):
    from gonlith.service import MemoryService

    settings = load_settings(home)
    service = MemoryService(home, settings, session=f"dup-{worker}")
    try:
        barrier.wait()
        outcome = service.remember(
            "동시 중복 저장 시험 문장",
            category="fact",
            source="conversation",
            client=f"client-{worker}",
        )
        queue.put(outcome)
    finally:
        service.close()


def test_concurrent_duplicate_remember_saves_once(home):
    from gonlith.service import MemoryService

    settings = load_settings(home)
    seed = MemoryService(home, settings, session="seed")
    seed.close()
    context = multiprocessing.get_context("spawn")
    barrier = context.Barrier(PROCESSES)
    queue = context.Queue()
    workers = [
        context.Process(target=_duplicate_remember_worker, args=(home, barrier, queue, worker))
        for worker in range(PROCESSES)
    ]
    for process in workers:
        process.start()
    for process in workers:
        process.join()
    assert [process.exitcode for process in workers] == [0] * PROCESSES
    outcomes = [queue.get() for _ in range(PROCESSES)]
    created = [o for o in outcomes if not o["duplicate"]]
    assert len(created) == 1
    assert {o["id"] for o in outcomes} == {created[0]["id"]}
    store = Store.open(home, settings)
    state = replay(store)
    store.close()
    assert state.ok and len(state.memories) == 1


def _forget_worker(home, target_id, barrier, queue, worker):
    from gonlith.service import MemoryService, ServiceError

    settings = load_settings(home)
    service = MemoryService(home, settings, session=f"forget-{worker}")
    try:
        barrier.wait()
        try:
            service.forget(target_id, client=f"client-{worker}")
            queue.put("ok")
        except ServiceError:
            queue.put("error")
    finally:
        service.close()


def test_concurrent_forget_same_memory_never_corrupts_log(home):
    from gonlith.service import MemoryService

    settings = load_settings(home)
    seed = MemoryService(home, settings, session="seed")
    saved = seed.remember("동시 보관 시험", category="fact", source="conversation", client="seed")
    seed.close()
    context = multiprocessing.get_context("spawn")
    barrier = context.Barrier(PROCESSES)
    queue = context.Queue()
    workers = [
        context.Process(target=_forget_worker, args=(home, saved["id"], barrier, queue, worker))
        for worker in range(PROCESSES)
    ]
    for process in workers:
        process.start()
    for process in workers:
        process.join()
    assert [process.exitcode for process in workers] == [0] * PROCESSES
    statuses = [queue.get() for _ in range(PROCESSES)]
    assert statuses.count("ok") == 1
    assert statuses.count("error") == PROCESSES - 1
    store = Store.open(home, settings)
    state = replay(store)
    store.close()
    assert state.ok and state.memories[saved["id"]]["status"] == "archived"
