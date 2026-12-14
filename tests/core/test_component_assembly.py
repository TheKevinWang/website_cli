from website_cli import ExecutionRuntime, SuppliedAccount
from website_cli.jobs import DefaultJobRunner


async def test_selected_runner_is_used_for_both_public_paths(tmp_path):
    calls = []

    class Runner(DefaultJobRunner):
        async def run(self, items, process, **options):
            calls.append(tuple(items))
            return await super().run(items, process, **options)

    runtime = ExecutionRuntime(root=tmp_path, job_runner=Runner())

    async def process(item, worker):
        return item * 2

    async def account(item):
        return item.key

    assert (await runtime.run_jobs([2], process)).results[0].data == 4
    assert (await runtime.run_many([SuppliedAccount("echo", "a")], "echo", account)).ok
    assert len(calls) == 2
    assert runtime.browser_engine is None
