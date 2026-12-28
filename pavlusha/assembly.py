from pathlib import Path

from pavcore import (
    Agent,
    AllowTools,
    ExecutionLimits,
    ModelConfig,
    ToolModule,
)

from .modules.android9 import create_extension as create_android9
from .modules.browser import Browser
from .modules.collaboration import Collaboration
from .modules.expert import Expert
from .modules.gpu_shell import GpuShell, gpu_access
from .modules.gui import Gui
from .modules.images import Images
from .modules.interactive import completion, interactive
from .modules.office import Office
from .modules.orchestration import Orchestration
from .modules.processes import Processes
from .modules.programmatic import Programmatic
from .modules.project_state import ProjectState
from .modules.reasoning_code import ReasoningCode
from .modules.shell import Shell
from .modules.workspace import Drawio, Filesystem
from .services.browser import BrowserService
from .services.collaboration import Mailbox
from .services.context import ClassicGeneration, WorkingContext
from .services.expert import ExpertService
from .services.gui import GuiService
from .services.journal import Journal
from .services.live import LiveConsole
from .services.model_server import ModelServer
from .services.navigation import Navigation
from .services.observations import Observations
from .services.office import OfficeService
from .services.orchestration import Delegation, child_profile
from .services.recovery import GenerationRecovery
from .services.reasoning_loop import ReasoningGuard
from .services.request_trace import RequestTrace
from .services.retention import RecentMessages, TokenWindow
from .services.sandbox import Access, SandboxService, select_backend
from .services.turns import ClassicActions, ClassicTaskLoop, JournalSession, Repetition


def assemble(
    model,
    workdir,
    session_dir,
    task,
    *,
    project=True,
    resume=False,
    review_every=10,
    max_steps=100,
    live=False,
    request_trace=True,
    ask=False,
    backend="auto",
    network=False,
    gpu_uuid=None,
    kvm=False,
    timeout=120,
    context_tokens=32768,
    history_high=200,
    history_context_high=0.85,
    recent_messages=False,
    token_window=None,
    images=None,
    gui=False,
    gui_network=False,
    browser_config=None,
    android9=None,
    office=False,
    office_basic=False,
    filesystem=False,
    drawio=False,
    drawio_executable=None,
    reasoning_code=False,
    programmatic=None,
    expert_config=None,
    reasoning_loop=True,
    shell=True,
    processes=None,
    project_map=None,
    extensions=None,
    llama_server=None,
    keep_server=False,
    enable_server_control=False,
    server_control_path=None,
    api_key="",
    api_key_env="PAVLUSHA_API_KEY",
    gpu_shell=None,
    orchestration=None,
    child_window=False,
    collaboration=None,
):
    work = Path(workdir).resolve(strict=True)
    directory = Path(session_dir).resolve()
    if not work.is_dir() or work.is_relative_to(directory) or directory.is_relative_to(work):
        raise ValueError("Use separate, non-nested workspace and session directories")
    if not task.strip() or max_steps < 0:
        raise ValueError("Provide a task and a nonnegative step limit")
    window = WorkingContext(
        task,
        context_tokens=context_tokens,
        history_high=history_high,
        project=project,
        history_context_high=history_context_high,
    )
    provider = select_backend(backend) if isinstance(backend, str) else backend
    if gui_network and not gui:
        raise ValueError("--gui-network requires --gui")
    if drawio_executable and not drawio:
        raise ValueError("--drawio-executable requires --drawio")
    access = Access(network, gpu_uuid, kvm, gui_network, drawio_executable)
    special = gpu_access(access, gpu_shell) if gpu_shell is not None else None
    sandbox = SandboxService(provider, work, access, timeout, gpu_shell_access=special)
    model_config = model if isinstance(model, ModelConfig) else None
    server = None
    if (
        llama_server is not None
        or keep_server is not False
        or enable_server_control is not False
        or server_control_path is not None
    ):
        if not isinstance(model, ModelConfig):
            raise ValueError("Pass ModelConfig to manage a llama-server")
        server = ModelServer(
            llama_server,
            model,
            work,
            directory,
            api_key,
            keep=keep_server,
            control=enable_server_control,
            control_path=server_control_path,
        )
    if isinstance(model, ModelConfig):
        model = model.build(api_key=api_key, llama_server=server.controller if server else None)
    caps = sandbox.capabilities
    features = [Shell(caps, access)] if shell else []
    if reasoning_loop is True:
        reasoning_loop = {}
    if reasoning_loop is not False:
        if not isinstance(reasoning_loop, dict) or set(reasoning_loop) - {
            "max_interruptions",
            "reasoning_window_words",
            "reasoning_stride_words",
            "reasoning_min_lag_words",
        }:
            raise ValueError("Invalid reasoning loop settings")
        features.append(ReasoningGuard(**reasoning_loop))
    features.append(ProjectState(review_every) if project else completion())
    if (filesystem or drawio or reasoning_code) and not caps.workspace_tools:
        raise ValueError("Selected sandbox cannot provide workspace tools")
    if filesystem:
        features.append(Filesystem())
    if drawio:
        features.append(Drawio())
    if reasoning_code:
        features.append(ReasoningCode())
    if programmatic is not None:
        if not caps.programmatic:
            raise ValueError("Selected sandbox cannot run programs")
        if not isinstance(programmatic, dict) or set(programmatic) - {
            "allowed_tools",
            "timeout_seconds",
            "max_calls",
            "output_limit",
        }:
            raise ValueError("Invalid programmatic settings")
        features.append(Programmatic(**programmatic))
    if images is None:
        images = (project or office or drawio) and caps.read_files
    if images:
        if not caps.read_files:
            raise ValueError("Selected sandbox cannot read workspace files")
        features.append(Images())
    services = []
    if type(recent_messages) is not bool or (recent_messages and token_window is not None):
        raise ValueError("Choose only one of recent_messages and token_window")
    if recent_messages:
        services.append(RecentMessages())
    if token_window is not None:
        services.append(
            TokenWindow(model_config.url if model_config else "", context_tokens, token_window, api_key)
        )
    if special is not None:
        features.append(GpuShell(special, server is not None))
    if expert_config is not None:
        services.append(ExpertService(expert_config, work))
        features.append(Expert())
    if office_basic and not office:
        raise ValueError("--office-basic requires --office")
    if office:
        if not caps.office:
            raise ValueError("Selected sandbox cannot run LibreOffice")
        services.append(OfficeService(basic_macro=office_basic))
        features.append(Office(basic_macro=office_basic))
    if gui:
        if not caps.gui:
            raise ValueError("Selected sandbox cannot provide a private GUI")
        services.append(GuiService())
        features.append(Gui())
    if browser_config is not None:
        browser = BrowserService(browser_config, work)
        services.append(browser)
        features.append(Browser(allow_evaluate=browser.allow_evaluate))
    if android9 is not None:
        if not (caps.processes and caps.read_files and caps.workspace == "/work"):
            raise ValueError("Android 9 requires sandboxed processes and file access in /work")
        features.append(create_android9(settings=android9, context={"workdir": work}))
    if extensions is not None:
        extra = extensions(
            workdir=str(work),
            session_dir=str(directory),
            task=task,
            network=network,
            review_every=review_every,
        )
        for extension in extra:
            (features if isinstance(extension, ToolModule) else services).append(extension)
    visual = any("observations" in module.requires for module in (*services, *features))
    if visual:
        services.append(Observations(directory))
    journal = Journal(directory, work, task, resume=resume, project=project, visual=visual)
    if processes and not caps.processes:
        raise ValueError("Selected sandbox cannot run processes")
    if processes or (processes is None and project and caps.processes):
        features.append(Processes(caps))
    if ask:
        features.append(interactive())
    if orchestration is not None:
        if isinstance(orchestration, dict) and "child_window" in orchestration:
            orchestration = dict(orchestration)
            configured = orchestration.pop("child_window")
            if type(configured) is not bool:
                raise ValueError("child_window must be boolean")
            child_window = child_window or configured
        if type(child_window) is not bool:
            raise ValueError("child_window must be boolean")
        profile = child_profile(
            orchestration, work, model_config, features, context_tokens, max_steps, api_key_env
        )
        if enable_server_control and not orchestration and special is not None:
            # Only expose release; never inherit device, network or KVM grants.
            profile["modules"].append({"factory": "gpu_shell"})
        delegation = Delegation(profile, work, directory, child_window=child_window)
        services.append(delegation)
        features.append(Orchestration(delegation))
    if collaboration is not None:
        if not isinstance(collaboration, dict) or set(collaboration) != {
            "participant",
            "partner",
            "database",
        }:
            raise ValueError("Expected database, participant and partner")
        box = Mailbox(**collaboration)
        if box.database.is_relative_to(work):
            raise ValueError("Keep the shared database outside the workspace")
        journal.identity["collaboration"] = dict(
            database=str(box.database), participant=box.participant, partner=box.partner
        )
        services.append(box)
        features.append(Collaboration(box))
    policy = AllowTools(*(tool.name for module in features if isinstance(module, ToolModule) for tool in module.tools))
    modules = [
        sandbox,
        *services,
        journal,
        JournalSession(storage=journal),
        model,
        ClassicTaskLoop(),
        window,
        GenerationRecovery(),
        ClassicActions(policy, recover_invalid_actions=True),
        Repetition(),
        *features,
        ClassicGeneration(),
    ]
    if project_map or (project_map is None and project):
        modules.append(Navigation())
    if max_steps:
        modules.append(ExecutionLimits(max_steps))
    if server is not None:
        modules.append(server)
    if type(request_trace) is not bool or type(live) is not bool:
        raise ValueError("live and request_trace must be boolean")
    if request_trace:
        modules.append(RequestTrace())
    if live:
        label = model_config.model if model_config else type(getattr(model, "provider", model)).__name__
        modules.append(LiveConsole(label, task, max_steps, context_tokens))
    return Agent(modules=modules)
