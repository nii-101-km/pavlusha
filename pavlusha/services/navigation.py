from pathlib import Path

from pavcore import Module

from .index import ProjectMap


class Navigation(Module):
    system_instructions = "Treat the project map as a navigation aid. Verify current files before editing."

    name = "project_map"
    requires = ("journal",)

    def start(self, modules):
        self.window = modules["context"]
        journal = modules["journal"]
        self.index = ProjectMap(Path(journal.identity["workdir"]), journal.directory / "map.json")

    def context_prefix(self):
        if self.window.omit_map:
            return
        self.index.refresh()
        if self.index.text():
            yield self.index.message()
