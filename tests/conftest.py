"""Shared pytest options. Integration tests need a lab VM; unit tests do not."""

PLATFORMS = ("vs", "vpp", "mir")  # mlab.runtime.platforms(); mir: lab/topo/fabric-mir.yml


def pytest_addoption(parser):
    parser.addoption("--platform", action="store", default="vs", choices=PLATFORMS,
                     help="switch platform for integration tests (default: vs)")


def pytest_configure(config):
    config.addinivalue_line("markers", "last_in_module: run after the module's other tests "
                            "(it leaves the module's fabric unusable)")


def pytest_collection_modifyitems(config, items):
    """`last_in_module` tests run after the rest of their module, whatever the order in the
    file or of -k / node ids; modules keep their order, so module fixtures are made once."""
    modules = {}
    for item in items:
        modules.setdefault(item.module, len(modules))
    items.sort(key=lambda i: (modules[i.module], i.get_closest_marker("last_in_module") is not None))
