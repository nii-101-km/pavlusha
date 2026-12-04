# Pavlusha 0.11.1

Changes since 0.11.0:

- Added an example configuration for Qwen4-35B-A3B served by NInfer-all. The
  server and model files are managed separately; see [NInfer setup](ninfer.md).
- Added the optional `recover_interrupted_reasoning` runtime setting. It saves
  streamed reasoning fragments and supplies them when the same session resumes
  after an interrupted generation. See [NInfer setup](ninfer.md) for details.
- Moved the image and GPU shell modules' fixed instructions to the stable
  system prompt, allowing consecutive requests to share a longer prefix.
- Removed the Inkling llama.cpp example and simplified the Inkling model label.

The Qwen4 configuration was exercised with NInfer-all on RTX 3060 and RTX 5060 Ti
using a locally modified NInfer adapter. The exact release adapter has not been
validated in a live Qwen4 run. Cache reuse depends on the server, prompt history,
and available checkpoints.
