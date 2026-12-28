"""One private display per agent, owned by the sandbox implementation."""
from pavcore import Module


class GuiService(Module):
    name = "gui_service"
    requires = ("sandbox",)

    def __init__(self):
        self.display = None

    def start(self, modules):
        sandbox = modules["sandbox"]
        self.network = sandbox.access.gui_network
        self.display = sandbox.open_gui()

    def perform_dexter(self, port, instruction, cancelled=None):
        if self.display is None:
            return {"action": "gui_act", "error": "gui_session_not_started"}, None
        return self.display.perform_dexter(port, instruction, cancelled)

    def perform(self, kind, args):
        if kind == "gui_start" and args.get("network") and not self.network:
            return dict(error="network_not_granted", hint="Requires --gui-network at launch"), None
        return self.display.perform(kind, args)

    def close(self):
        if self.display is not None:
            self.display.close()
            self.display = None
