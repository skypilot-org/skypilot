"""Unit tests for sky.dag."""
import threading

import pytest

from sky import dag as dag_lib
from sky import task as task_lib


@pytest.fixture
def empty_dag():
    """Fixture for an empty DAG."""
    with dag_lib.Dag() as dag:
        yield dag


@pytest.fixture
def single_task_dag():
    """Fixture for a DAG with single task."""
    with dag_lib.Dag() as dag:
        task_lib.Task()
        yield dag


@pytest.fixture
def linear_three_task_dag():
    """Fixture for a DAG with three tasks in a linear chain."""
    with dag_lib.Dag() as dag:
        task1 = task_lib.Task()
        task2 = task_lib.Task()
        task3 = task_lib.Task()
        dag.add_edge(task1, task2)
        dag.add_edge(task2, task3)
        yield dag


@pytest.fixture
def branching_dag():
    """Fixture for a DAG with one task branching into two tasks."""
    with dag_lib.Dag() as dag:
        dag._tasks = [task_lib.Task() for _ in range(3)]
        dag.add_edge(dag.tasks[0], dag.tasks[1])
        dag.add_edge(dag.tasks[0], dag.tasks[2])
        yield dag


@pytest.fixture
def merging_dag():
    """Fixture for a DAG with two tasks merging into one task."""
    with dag_lib.Dag() as dag:
        dag._tasks = [task_lib.Task() for _ in range(3)]
        dag.add_edge(dag.tasks[0], dag.tasks[2])
        dag.add_edge(dag.tasks[1], dag.tasks[2])
        yield dag


@pytest.fixture
def multi_parent_dag():
    """Fixture for a DAG with two tasks merging into one task."""
    with dag_lib.Dag() as dag:
        dag._tasks = [task_lib.Task() for _ in range(3)]
        dag.add_edge(dag.tasks[0], dag.tasks[2])
        dag.add_edge(dag.tasks[1], dag.tasks[2])
        yield dag


@pytest.fixture
def diamond_dag():
    """Fixture for a diamond-shaped DAG: A -> (B,C) -> D."""
    with dag_lib.Dag() as dag:
        dag._tasks = [task_lib.Task() for _ in range(4)]
        dag.add_edge(dag.tasks[0], dag.tasks[1])
        dag.add_edge(dag.tasks[0], dag.tasks[2])
        dag.add_edge(dag.tasks[1], dag.tasks[3])
        dag.add_edge(dag.tasks[2], dag.tasks[3])
        yield dag


@pytest.fixture
def cyclic_dag():
    """Fixture for a DAG with a cycle (invalid DAG)."""
    with dag_lib.Dag() as dag:
        task1 = task_lib.Task()
        task2 = task_lib.Task()
        dag.add_edge(task1, task2)
        dag.add_edge(task2, task1)  # Create cycle
        yield dag


@pytest.mark.parametrize('dag_fixture,description', [
    ('empty_dag', 'Empty DAG'),
    ('single_task_dag', 'Single task DAG'),
    ('linear_three_task_dag', 'Linear chain of three tasks'),
])
def test_is_chain_true_cases(request, dag_fixture, description):
    """Test cases where is_chain() should return True."""
    dag = request.getfixturevalue(dag_fixture)
    assert dag.is_chain(), f"Failed for case: {description}"


@pytest.mark.parametrize('dag_fixture,description', [
    ('branching_dag', 'Branching DAG'),
    ('merging_dag', 'Merging DAG'),
    ('diamond_dag', 'Diamond DAG'),
])
def test_is_chain_false_cases(request, dag_fixture, description):
    """Test cases where is_chain() should return False."""
    dag = request.getfixturevalue(dag_fixture)
    assert not dag.is_chain(), f"Failed for case: {description}"


@pytest.mark.parametrize('dag_fixture,description,expected_old,expected_new', [
    ('linear_three_task_dag', 'Linear chain of three tasks', True, True),
    ('multi_parent_dag', 'DAG with two tasks merging into one task', True,
     False),
])
def test_is_chain_regression(request, dag_fixture, description, expected_old,
                             expected_new):
    """Regression test comparing new implementation with old behavior."""
    dag = request.getfixturevalue(dag_fixture)

    def old_is_chain(dag):
        # Old implementation
        is_chain = True
        visited_zero_out_degree = False
        for node in dag.graph.nodes:
            out_degree = dag.graph.out_degree(node)
            if out_degree > 1:
                is_chain = False
                break
            elif out_degree == 0:
                if visited_zero_out_degree:
                    is_chain = False
                    break
                else:
                    visited_zero_out_degree = True
        return is_chain

    assert dag.is_chain() == expected_new, f"Failed for case: {description}"
    assert old_is_chain(dag) == expected_old, f"Failed for case: {description}"


# TODO(andy): Currently cyclic DAGs are not detected and is_chain() simply
# returns False. Once we implement cycle detection that raises an error,
# update this test to use pytest.raises.
@pytest.mark.xfail(reason="Cycle detection not implemented yet")
def test_is_chain_with_cycle(cyclic_dag):
    """Test is_chain() with cyclic graph.
    """
    with pytest.raises(ValueError):
        cyclic_dag.is_chain()


def test_is_chain_disconnected_cycle():
    """Disconnected components containing a cycle must not be treated as a chain."""
    with dag_lib.Dag() as dag:
        t1 = task_lib.Task()
        t2 = task_lib.Task()
        t3 = task_lib.Task()
        dag.add_edge(t2, t3)
        dag.add_edge(t3, t2)
    assert not dag.is_chain()

    with dag_lib.Dag() as dag_self_loop:
        a = task_lib.Task()
        b = task_lib.Task()
        c = task_lib.Task()
        dag_self_loop.add_edge(a, b)
        dag_self_loop.add_edge(c, c)
    assert not dag_self_loop.is_chain()


def test_dag_context_thread_isolation():
    """Nested Dag contexts in one thread must not leak across threads."""
    nested_entered = threading.Event()
    other_thread_exited = threading.Event()
    errors = []
    thread_b_after_exit = {}
    thread_a_after_inner = {}

    def worker_a():
        try:
            with dag_lib.Dag() as dag_a1:
                with dag_lib.Dag() as dag_a2:
                    assert dag_lib.get_current_dag() is dag_a2
                    nested_entered.set()
                    assert other_thread_exited.wait(timeout=5.0)
                thread_a_after_inner['dag'] = dag_lib.get_current_dag()
                thread_a_after_inner['expected'] = dag_a1
                trailing_task = task_lib.Task(name='trailing')
                thread_a_after_inner[
                    'in_dag_a1'] = trailing_task in dag_a1.tasks
            thread_a_after_inner['after_outer'] = dag_lib.get_current_dag()
        except BaseException as exc:  # pylint: disable=broad-except
            errors.append(exc)

    def worker_b():
        try:
            assert nested_entered.wait(timeout=5.0)
            with dag_lib.Dag() as dag_b:
                assert dag_lib.get_current_dag() is dag_b
            thread_b_after_exit['dag'] = dag_lib.get_current_dag()
            stray_task = task_lib.Task(name='stray')
            thread_b_after_exit['stray_task'] = stray_task
        except BaseException as exc:  # pylint: disable=broad-except
            errors.append(exc)
        finally:
            other_thread_exited.set()

    t_a = threading.Thread(target=worker_a)
    t_b = threading.Thread(target=worker_b)
    t_a.start()
    t_b.start()
    t_a.join(timeout=5.0)
    t_b.join(timeout=5.0)

    assert not errors, errors
    assert thread_b_after_exit['dag'] is None
    assert thread_a_after_inner['dag'] is thread_a_after_inner['expected']
    assert thread_a_after_inner['in_dag_a1'] is True
    assert thread_a_after_inner['after_outer'] is None
    assert (thread_b_after_exit['stray_task']
            not in thread_a_after_inner['expected'].tasks)
