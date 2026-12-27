from __future__ import annotations

import os


def pytest_collection_modifyitems(config, items) -> None:  # noqa: ANN001
    """PLAINBOARD_TEST_SHARD=i/n (build-server.yml): every n-th test, starting with the i-th, so that n jobs
    together run each test. The last one looks at what the others left behind: it runs in every job."""
    shard = os.environ.get("PLAINBOARD_TEST_SHARD", "")
    if not shard:
        return
    index, count = (int(part) for part in shard.split("/"))
    assert items[-1].name == "test_a_deleted_project_leaves_nothing"
    mine = [item for i, item in enumerate(items[:-1]) if i % count == index - 1] + items[-1:]
    config.hook.pytest_deselected(items=[item for item in items if item not in mine])
    items[:] = mine
