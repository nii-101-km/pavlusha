"""Office access for one agent session."""
from pavcore import Module


class OfficeService(Module):
    name = "office_service"
    requires = ("sandbox",)

    def __init__(self, *, basic_macro=False):
        self.basic_macro = basic_macro

    def start(self, modules):
        self.sandbox = modules["sandbox"]

    def call(self, name, args):
        if name == "calc_basic_macro" and not self.basic_macro:
            return {"ok": False, "error": {"code": "macro_disabled", "message": "Requires --office-basic"}}
        return self.sandbox.office(name, args)
